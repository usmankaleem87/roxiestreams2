import base64
import html
import json
import os
import random
import re
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
from urllib.parse import urljoin, urlparse
from zoneinfo import ZoneInfo

import requests
from bs4 import BeautifulSoup

try:
    from playwright.sync_api import sync_playwright
    HAS_PLAYWRIGHT = True
except ImportError:
    HAS_PLAYWRIGHT = False

# ==================== CONFIGURATION ====================
UA             = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
ROXIE_BASE     = "https://roxiestreams.info"
ROXIE_TZ       = "America/Los_Angeles"
DISPLAY_TZ     = os.getenv("DISPLAY_TZ", "Asia/Karachi")
TIME_FORMAT    = "%Y-%m-%d %I:%M %p"
OUTPUT_M3U     = os.getenv("OUTPUT_M3U", "playlist.m3u")
OUTPUT_JSON    = os.getenv("OUTPUT_JSON", "events.json")
OUTPUT_STATS   = os.getenv("OUTPUT_STATS", "stats.json")
LIVE_GRACE_MIN = 15
LIVE_MAX_HOURS = 18
MAX_WORKERS    = 10

CATEGORIES = {
    "soccer": "Soccer",
    "mlb": "MLB",
    "nba": "NBA",
    "nfl": "NFL",
    "nhl": "NHL",
    "fighting": "Fighting",
    "motorsports": "Motorsports",
}

CATEGORY_LOGOS = {
    "soccer": "https://a.espncdn.com/i/leaguelogos/soccer/500/2.png",
    "mlb": "https://a.espncdn.com/i/teamlogos/leagues/500/mlb.png",
    "nba": "https://a.espncdn.com/i/teamlogos/leagues/500/nba.png",
    "nfl": "https://a.espncdn.com/i/teamlogos/leagues/500/nfl.png",
    "nhl": "https://a.espncdn.com/i/teamlogos/leagues/500/nhl.png",
    "fighting": "https://a.espncdn.com/i/teamlogos/leagues/500/ufc.png",
    "motorsports": "https://a.espncdn.com/i/teamlogos/leagues/500/f1.png",
    "default": f"{ROXIE_BASE}/imgs/iconn.png",
}

DEFAULT_HEADERS = {
    "User-Agent": UA,
    "Referer": f"{ROXIE_BASE}/",
    "Origin": ROXIE_BASE,
}


# ==================== HELPERS ====================

def m3u_attr(val) -> str:
    text = html.unescape(str(val or "")).strip()
    text = text.replace('"', "'").replace("\r", " ").replace("\n", " ")
    return re.sub(r"\s+", " ", text)


def atomic_write(filepath: str, content: str):
    tmp_file = f"{filepath}.tmp.{os.getpid()}"
    with open(tmp_file, "w", encoding="utf-8", newline="\n") as f:
        f.write(content)
    os.replace(tmp_file, filepath)


def decode_embedded_strings(page_html: str) -> str:
    chunks = [page_html]
    for b64 in re.findall(r'atob\(\s*[\'"]([A-Za-z0-9+/=]{16,})[\'"]\s*\)', page_html):
        try:
            raw = base64.b64decode(b64).decode("utf-8", errors="ignore")
            if raw:
                chunks.append(raw)
        except Exception:
            continue
    for b64 in re.findall(r'["\'](eyJ[A-Za-z0-9+/=]{20,})["\']', page_html):
        try:
            raw = base64.b64decode(b64).decode("utf-8", errors="ignore")
            if raw:
                chunks.append(raw)
        except Exception:
            continue
    return "\n".join(chunks)


def normalize_hex_key(raw: str) -> str:
    cleaned = re.sub(r"[^0-9a-fA-F]", "", str(raw or ""))
    return cleaned.lower() if len(cleaned) == 32 else ""


def fetch(session: requests.Session, url: str, referer: str | None = None, is_iframe: bool = False) -> dict:
    headers = {
        "User-Agent": UA,
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,*/*;q=0.8",
        "Accept-Language": "en-US,en;q=0.9",
        "Cache-Control": "no-cache",
        "Pragma": "no-cache",
        "Referer": referer or f"{ROXIE_BASE}/",
        "Sec-Fetch-Dest": "iframe" if is_iframe else "document",
        "Sec-Fetch-Mode": "navigate",
        "Sec-Fetch-Site": "same-origin" if referer else "none",
        "Upgrade-Insecure-Requests": "1",
    }
    try:
        resp = session.get(url, headers=headers, timeout=25, allow_redirects=True)
        return {"body": resp.text, "code": resp.status_code, "final_url": resp.url or url}
    except Exception as exc:
        return {"body": "", "code": 0, "final_url": url, "err": str(exc)}


def check_live_stream_status(url: str, stream_type: str) -> str:
    """
    Used ONLY for LIVE events:
      - 'alive'    : HTTP 200/206 with valid manifest
      - 'not_found': HTTP 404/410 or HTML 404 page -> EXCLUDE
      - 'blocked'  : HTTP 403/401/429 or runner timeout -> KEEP (works on residential IP)
    """
    try:
        resp = requests.get(
            url,
            headers=DEFAULT_HEADERS,
            timeout=8,
            allow_redirects=True,
            stream=True,
        )
        code = resp.status_code
        if code in (404, 410):
            resp.close()
            return "not_found"
        if code not in (200, 206):
            resp.close()
            return "blocked"

        chunk = next(resp.iter_content(chunk_size=4096), b"")
        resp.close()
        text = chunk.decode("utf-8", errors="ignore").lstrip()
        if not text:
            return "not_found"

        if stream_type == "hls":
            return "alive" if text.startswith("#EXTM3U") else "not_found"
        if stream_type == "dash":
            return "alive" if ("<MPD" in text or "urn:mpeg:dash:schema:mpd" in text or "<?xml" in text) else "not_found"
        return "alive"
    except Exception:
        return "blocked"


def url_abs(base: str, rel: str) -> str:
    if not rel:
        return ""
    rel = rel.strip()
    if re.match(r"^https?://", rel, re.IGNORECASE):
        return rel
    if rel.startswith("//"):
        return "https:" + rel
    return urljoin(base, rel)


def is_hidden_node(el) -> bool:
    for n in [el, *el.parents]:
        if not getattr(n, "attrs", None):
            continue
        if n.has_attr("hidden"):
            return True
        style = str(n.get("style") or "").lower()
        if re.search(r"(?:display\s*:\s*none|visibility\s*:\s*hidden)", style):
            return True
        classes = n.get("class") or []
        if isinstance(classes, str):
            classes = classes.split()
        class_str = " " + " ".join(c.lower() for c in classes) + " "
        if " d-none " in class_str or " hidden " in class_str:
            return True
    return False


def extract_subplayer_urls(page_html: str, base_url: str) -> list[str]:
    out = {}
    searchable = decode_embedded_strings(page_html)

    for m in re.finditer(
        r'<(?:iframe|embed)[^>]+(?:src|data)\s*=\s*["\']([^"\']+)["\']',
        searchable,
        re.IGNORECASE,
    ):
        u = m.group(1)
        if "youtube.com" in u.lower() or "chatango" in u.lower():
            continue
        abs_u = url_abs(base_url, u)
        if abs_u:
            out[abs_u] = True

    for m in re.finditer(
        r'playIframePlayer\s*\(\s*[\'"]([^\'"]+)[\'"]\s*\)',
        searchable,
        re.IGNORECASE,
    ):
        abs_u = url_abs(base_url, m.group(1))
        if abs_u:
            out[abs_u] = True

    for m in re.finditer(r'["\']((?:https?://[^"\']+)?/raw/[^"\']+)["\']', searchable, re.IGNORECASE):
        abs_u = url_abs(base_url, m.group(1))
        if abs_u:
            out[abs_u] = True

    return list(out.keys())


def extract_clearkeys(page_html: str) -> dict[str, str]:
    keys = {}
    searchable = decode_embedded_strings(page_html)

    # 1) Shaka / Dash.js: clearKeys: { "kid": "key", ... }
    for block in re.findall(r"clearkeys?\s*:\s*\{([^}]*)\}", searchable, re.IGNORECASE | re.DOTALL):
        for raw_kid, raw_key in re.findall(
            r'["\']?([0-9a-fA-F-]{32,36})["\']?\s*:\s*["\']([0-9a-fA-F-]{32,36})["\']',
            block,
        ):
            kid = normalize_hex_key(raw_kid)
            key = normalize_hex_key(raw_key)
            if kid and key:
                keys[kid] = key

    # 2) JW Player: clearkey: { keyId: "...", key: "..." }
    for block in re.findall(r"clearkey\s*:\s*\{([^}]*)\}", searchable, re.IGNORECASE | re.DOTALL):
        m_kid = re.search(r'keyId\s*:\s*["\']([0-9a-fA-F-]{32,36})["\']', block, re.IGNORECASE)
        m_key = re.search(r'\bkey\s*:\s*["\']([0-9a-fA-F-]{32,36})["\']', block, re.IGNORECASE)
        if m_kid and m_key:
            kid = normalize_hex_key(m_kid.group(1))
            key = normalize_hex_key(m_key.group(1))
            if kid and key:
                keys[kid] = key

    return keys


def parse_roxie_time(when_str: str):
    when_clean = re.sub(r"\s+", " ", str(when_str or "")).strip()
    if not when_clean:
        return None
    for fmt in (
        "%B %d, %Y %I:%M %p",
        "%b %d, %Y %I:%M %p",
        "%B %d, %Y %H:%M",
        "%Y-%m-%d %H:%M:%S",
        "%Y-%m-%d %H:%M",
    ):
        try:
            dt = datetime.strptime(when_clean, fmt).replace(tzinfo=ZoneInfo(ROXIE_TZ))
            return int(dt.timestamp())
        except ValueError:
            continue
    return None


def scrape_category(session: requests.Session, slug: str, label: str) -> list[dict]:
    target_url = f"{ROXIE_BASE}/{slug.lstrip('/')}"
    page = fetch(session, target_url)
    if page["code"] != 200 or not page["body"]:
        return []

    final_path = urlparse(page["final_url"]).path.strip("/")
    if final_path != slug.strip("/"):
        return []

    logo = CATEGORY_LOGOS.get(slug.lower(), CATEGORY_LOGOS["default"])
    events = []
    seen = set()

    soup = BeautifulSoup(page["body"], "html.parser")
    tables = soup.select("table#eventsTable, table.schedule-table")
    if not tables:
        return []

    for table in tables:
        if is_hidden_node(table):
            continue

        for tr in table.select("tbody tr"):
            if is_hidden_node(tr):
                continue

            first_td = tr.find("td")
            a = first_td.find("a", href=True) if first_td else None
            td_t = tr.select_one("td.event-start-time")
            if not a or not td_t:
                continue
            if is_hidden_node(a) or is_hidden_node(td_t):
                continue

            title = re.sub(r"\s+", " ", a.get_text(" ", strip=True)).strip()
            raw_href = str(a.get("href") or "").strip()
            if not title or not raw_href or raw_href == "#" or raw_href.lower().startswith("javascript:"):
                continue

            if re.match(r"^(?:no\s+events|tbd|coming\s+soon|test)", title, re.IGNORECASE):
                continue

            href = url_abs(target_url, raw_href)
            when = td_t.get_text(" ", strip=True).strip()
            ts = parse_roxie_time(when)
            if ts is None:
                continue

            dedup_key = f"{title.lower()}|{ts}"
            if dedup_key in seen:
                continue
            seen.add(dedup_key)

            row_logo = logo
            img = tr.find("img")
            if img and img.get("src"):
                row_logo = url_abs(target_url, str(img.get("src")))

            events.append(
                {
                    "title": title,
                    "url": href,
                    "start": ts,
                    "cat": label,
                    "slug": slug,
                    "logo": row_logo,
                }
            )

    return events


def parse_pages_for_sources(
    pages_html: list[dict],
    session: requests.Session,
    roxie_domains_box: dict,
    ev_state: str,
) -> list[dict]:
    candidates = []
    seen_urls = set()

    for pg in pages_html:
        searchable = decode_embedded_strings(pg["body"])
        final_url = pg["final_url"]
        page_keys = extract_clearkeys(searchable)

        # 1) DASH (.mpd) + ClearKey — skip keyless Widevine CENC streams (e.g. aiv-cdn.net)
        mpds = {}
        for u in re.findall(r'https?://[^\s"\'<>]+\.mpd(?:\?[^\s"\'<>]*)?', searchable, re.IGNORECASE):
            mpds[u] = True
        for u in re.findall(
            r'(?:manifest|file|src)\s*:\s*["\']([^"\']+\.mpd(?:\?[^"\']*)?)["\']',
            searchable,
            re.IGNORECASE,
        ):
            mpds[url_abs(final_url, u)] = True

        for mpd in mpds.keys():
            if not mpd or mpd in seen_urls:
                continue
            seen_urls.add(mpd)
            if not page_keys:
                continue
            candidates.append(
                {
                    "type": "dash",
                    "url": mpd,
                    "keys": dict(page_keys),
                    "headers": DEFAULT_HEADERS,
                }
            )

        # 2) Direct HLS (.m3u8)
        hls_urls = {}
        for u in re.findall(r'https?://[^\s"\'<>]+\.m3u8(?:\?[^\s"\'<>]*)?', searchable, re.IGNORECASE):
            hls_urls[u] = True
        for u in re.findall(
            r'(?:file|src|stream_url)\s*[=:]\s*["\']([^"\']+\.m3u8[^"\']*)["\']',
            searchable,
            re.IGNORECASE,
        ):
            hls_urls[url_abs(final_url, u)] = True

        for hls in hls_urls.keys():
            if not hls or hls in seen_urls:
                continue
            seen_urls.add(hls)
            candidates.append(
                {
                    "type": "hls",
                    "url": hls,
                    "keys": {},
                    "headers": DEFAULT_HEADERS,
                }
            )

        # 3) getRandomStream('path', 'sub')
        rm = re.findall(
            r'getRandomStream\(\s*["\']([^"\']+)["\']\s*(?:,\s*["\']([^"\']+)["\'])?\s*\)',
            searchable,
            re.IGNORECASE,
        )
        if rm:
            if roxie_domains_box["domains"] is None:
                domains = []
                dpage = fetch(session, f"{ROXIE_BASE}/domainsz77.txt")
                if dpage["code"] == 200 and dpage["body"]:
                    for d in dpage["body"].splitlines():
                        d = d.strip()
                        if d and "." in d:
                            domains.append(d)
                roxie_domains_box["domains"] = domains

            roxie_domains = roxie_domains_box["domains"]
            for stream_path, sub in rm:
                sub = sub.strip() if sub else "admin"
                if not roxie_domains:
                    continue

                domains_try = list(roxie_domains)
                random.shuffle(domains_try)

                if ev_state == "live":
                    dest = None
                    blocked_candidate = None
                    for domain in domains_try[:8]:
                        candidate = f"https://{sub}.{domain}/{stream_path.lstrip('/')}"
                        if candidate in seen_urls:
                            dest = candidate
                            break
                        status = check_live_stream_status(candidate, "hls")
                        if status == "alive":
                            dest = candidate
                            break
                        if status == "blocked" and blocked_candidate is None:
                            blocked_candidate = candidate
                    if not dest:
                        dest = blocked_candidate
                    if dest and dest not in seen_urls:
                        seen_urls.add(dest)
                        candidates.append(
                            {
                                "type": "hls",
                                "url": dest,
                                "keys": {},
                                "headers": DEFAULT_HEADERS,
                                "prevalidated": True,
                            }
                        )
                else:
                    candidate = f"https://{sub}.{domains_try[0]}/{stream_path.lstrip('/')}"
                    if candidate not in seen_urls:
                        seen_urls.add(candidate)
                        candidates.append(
                            {
                                "type": "hls",
                                "url": candidate,
                                "keys": {},
                                "headers": DEFAULT_HEADERS,
                            }
                        )

    # Apply 404 exclusion ONLY in LIVE; keep all UPCOMING streams intact
    if ev_state != "live":
        for s in candidates:
            s.pop("prevalidated", None)
        return candidates

    valid_sources = []
    for s in candidates:
        if s.pop("prevalidated", False):
            valid_sources.append(s)
            continue
        if check_live_stream_status(s["url"], s["type"]) != "not_found":
            valid_sources.append(s)
    return valid_sources


def resolve_event(session: requests.Session, event_url: str, roxie_domains_box: dict, ev_state: str) -> dict:
    seen_pages = set()
    queue = [(event_url, False)]
    pages_html = []
    debug_sub_codes = {}

    while queue:
        u, is_iframe = queue.pop(0)
        if u in seen_pages:
            continue
        seen_pages.add(u)

        r = fetch(session, u, event_url, is_iframe=is_iframe)
        if u != event_url:
            debug_sub_codes[u] = r["code"]
        if r["code"] != 200 or not r["body"]:
            continue

        pages_html.append({"url": u, "final_url": r["final_url"], "body": r["body"]})

        for sub_url in extract_subplayer_urls(r["body"], r["final_url"]):
            if sub_url not in seen_pages:
                queue.append((sub_url, True))

    sources = parse_pages_for_sources(pages_html, session, roxie_domains_box, ev_state)
    err = "no_source" if not sources else None
    return {"sources": sources, "error": err, "sub_codes": debug_sub_codes}


def resolve_missing_dash_with_playwright(
    event_items: list[tuple[str, str]],
    resolve_cache: dict,
    roxie_domains_box: dict,
):
    """
    Render events in real headless Chromium, click playIframePlayer buttons,
    and capture /raw/... iframe HTML + ClearKey + .mpd streams.
    """
    if not HAS_PLAYWRIGHT or not event_items:
        return

    print(f"[INFO] Running Playwright fallback on {len(event_items)} events...")
    session = requests.Session()

    with sync_playwright() as p:
        browser = p.chromium.launch(
            headless=True,
            args=["--no-sandbox", "--disable-setuid-sandbox", "--disable-blink-features=AutomationControlled"],
        )
        context = browser.new_context(user_agent=UA, viewport={"width": 1280, "height": 720})
        context.add_init_script("Object.defineProperty(navigator, 'webdriver', {get: () => undefined});")
        page = context.new_page()

        for ev_url, ev_state in event_items:
            captured_pages = []
            seen_raw_urls = set()

            def on_response(resp):
                u = resp.url
                if ("/raw/" in u.lower() or "roxiestreams" in u.lower()) and resp.status == 200:
                    if u not in seen_raw_urls:
                        try:
                            ctype = (resp.headers.get("content-type") or "").lower()
                            if "text/html" in ctype or "/raw/" in u.lower():
                                body = resp.text()
                                if body:
                                    seen_raw_urls.add(u)
                                    captured_pages.append({"url": u, "final_url": u, "body": body})
                        except Exception:
                            pass

            page.on("response", on_response)
            try:
                page.goto(ev_url, wait_until="domcontentloaded", timeout=20000)
                page.wait_for_timeout(1200)
                captured_pages.append({"url": ev_url, "final_url": page.url, "body": page.content()})

                btns = page.locator("[onclick*='playIframePlayer']")
                count = min(btns.count(), 8)
                for i in range(count):
                    try:
                        btns.nth(i).click(timeout=2000)
                        page.wait_for_timeout(1200)
                    except Exception:
                        continue

                for frame in page.frames:
                    try:
                        f_url = frame.url
                        if f_url and f_url != "about:blank":
                            captured_pages.append({"url": f_url, "final_url": f_url, "body": frame.content()})
                    except Exception:
                        continue
            except Exception as exc:
                print(f"[WARN] Playwright failed on {ev_url}: {exc}")
            finally:
                page.remove_listener("response", on_response)

            pw_sources = parse_pages_for_sources(captured_pages, session, roxie_domains_box, ev_state)
            existing = resolve_cache.get(ev_url, {"sources": [], "error": None, "sub_codes": {}})
            seen = {s["url"] for s in existing["sources"]}

            for s in pw_sources:
                if s["url"] not in seen:
                    seen.add(s["url"])
                    existing["sources"].append(s)

            if existing["sources"]:
                existing["error"] = None
            resolve_cache[ev_url] = existing

        browser.close()


def event_state(ts: int, now: int, grace_min: int, max_hours: int) -> str:
    if now < (ts - grace_min * 60):
        return "upcoming"
    if now <= (ts + max_hours * 3600):
        return "live"
    return "ended"


def emit_entry(m3u_lines: list[str], src: dict, state: str, time_str: str, display: str, group: str, logo: str):
    badge = "[LIVE]" if state == "Live" else "[UPCOMING]"
    full_title = f"{badge} {time_str} - {display}"
    safe_title = m3u_attr(full_title)

    m3u_lines.append(
        f'#EXTINF:-1 tvg-id=""'
        f' tvg-name="{safe_title}"'
        f' group-title="{m3u_attr(group)}"'
        f' tvg-logo="{m3u_attr(logo)}"'
        f' live="{"true" if state == "Live" else "false"}",'
        f'{safe_title}'
    )

    for hk, hv in src.get("headers", {}).items():
        if hk.lower() in {"user-agent", "referer", "origin"}:
            m3u_lines.append(f"#EXTVLCOPT:http-{hk.lower()}={hv}")

    if src.get("type") == "dash" and src.get("keys"):
        for kid, key in src["keys"].items():
            m3u_lines.append("#KODIPROP:inputstream.adaptive.license_type=clearkey")
            m3u_lines.append(f"#KODIPROP:inputstream.adaptive.license_key={kid}:{key}")

    m3u_lines.append(src["url"])
    m3u_lines.append("")


# ==================== BUILD ====================

def build_playlist():
    now = int(time.time())
    session = requests.Session()
    roxie_domains_box = {"domains": None}
    raw_events = []
    stats = {"events": 0, "with_sources": 0, "no_source": 0, "mpd_count": 0, "hls_count": 0, "failures": []}

    for slug, label in CATEGORIES.items():
        events = scrape_category(session, slug, label)
        for e in events:
            stats["events"] += 1
            st = event_state(e["start"], now, LIVE_GRACE_MIN, LIVE_MAX_HOURS)
            if st == "ended":
                continue
            e["state"] = st
            raw_events.append(e)

    unique_urls = {}
    for e in raw_events:
        unique_urls.setdefault(e["url"], e["state"])

    resolve_cache = {}
    with ThreadPoolExecutor(max_workers=MAX_WORKERS) as pool:
        futures = {
            pool.submit(resolve_event, requests.Session(), url, roxie_domains_box, st): url
            for url, st in unique_urls.items()
        }
        for fut in as_completed(futures):
            url = futures[fut]
            try:
                resolve_cache[url] = fut.result()
            except Exception as exc:
                resolve_cache[url] = {"sources": [], "error": str(exc), "sub_codes": {}}

    # Run Playwright fallback on any event that still has 0 ClearKey DASH sources
    needs_pw = [
        (url, unique_urls[url])
        for url, res in resolve_cache.items()
        if not any(s["type"] == "dash" and s.get("keys") for s in res.get("sources", []))
    ]
    if needs_pw and HAS_PLAYWRIGHT:
        resolve_missing_dash_with_playwright(needs_pw, resolve_cache, roxie_domains_box)

    all_events = []
    for e in raw_events:
        res = resolve_cache.get(e["url"], {"sources": [], "error": "no_source"})
        e["sources"] = res["sources"]
        e["error"] = res["error"]

        if not res["sources"]:
            stats["no_source"] += 1
            stats["failures"].append(
                f"{e['cat']}: {e['title']} — {res['error'] or '?'} (sub_codes={res.get('sub_codes', {})})"
            )
            continue

        stats["with_sources"] += 1
        for s in res["sources"]:
            if s["type"] == "dash":
                stats["mpd_count"] += 1
            else:
                stats["hls_count"] += 1
        all_events.append(e)

    all_events.sort(key=lambda ev: (0 if ev["state"] == "live" else 1, ev["start"]))

    atomic_write(OUTPUT_JSON, json.dumps(all_events, indent=2, ensure_ascii=False))
    atomic_write(OUTPUT_STATS, json.dumps(stats, indent=2, ensure_ascii=False))

    tz = ZoneInfo(DISPLAY_TZ)
    m3u_lines = ["#EXTM3U"]
    for e in all_events:
        state = "Live" if e["state"] == "live" else "Upcoming"
        dt_disp = datetime.fromtimestamp(e["start"], tz=timezone.utc).astimezone(tz)
        time_str = dt_disp.strftime(TIME_FORMAT)
        base = f"{e['cat']}: {e['title']}"
        group = e["cat"]
        logo = e.get("logo") or ""

        srcs = e["sources"]
        multi = len(srcs) > 1
        for s_idx, src in enumerate(srcs):
            num = f" {s_idx + 1}" if multi else ""
            suffix = (f" [HLS{num}]" if src["type"] == "hls" else f" [DASH{num}]") if multi else ""
            display = base + suffix
            emit_entry(m3u_lines, src, state, time_str, display, group, logo)

    atomic_write(OUTPUT_M3U, "\n".join(m3u_lines) + "\n")
    print(
        f"OK: {stats['events']} events, {stats['with_sources']} with sources "
        f"(MPD with ClearKey: {stats['mpd_count']}, HLS: {stats['hls_count']}), "
        f"{stats['no_source']} skipped/404 -> {OUTPUT_M3U}"
    )


if __name__ == "__main__":
    build_playlist()
