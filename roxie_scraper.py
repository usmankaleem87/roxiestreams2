import base64
import html
import json
import os
import random
import re
import threading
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
UA             = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/159.0.0.0 Safari/537.36"
ROXIE_BASE     = os.getenv("ROXIE_BASE", "https://roxiestreams.info").rstrip("/")
ROXIE_MIRRORS  = [
    u.strip().rstrip("/")
    for u in os.getenv(
        "ROXIE_MIRRORS",
        "https://roxiestreams.info,https://roxiestreams.su,https://roxiestreams.biz,https://roxiestreams.cc",
    ).split(",")
    if u.strip()
]
ROXIE_TZ       = "America/Los_Angeles"
DISPLAY_TZ     = os.getenv("DISPLAY_TZ", "Asia/Karachi")
TIME_FORMAT    = "%Y-%m-%d %I:%M %p"
OUTPUT_M3U     = os.getenv("OUTPUT_M3U", "playlist.m3u")
OUTPUT_JSON    = os.getenv("OUTPUT_JSON", "events.json")
OUTPUT_STATS   = os.getenv("OUTPUT_STATS", "stats.json")
LIVE_GRACE_MIN = 15
LIVE_MAX_HOURS = 18
MAX_WORKERS    = 10
VERIFY_WORKERS = 16
FORCE_PW       = os.getenv("FORCE_PW", "0") == "1"
KEEP_BLOCKED   = os.getenv("KEEP_BLOCKED", "1") == "1"  # 1 = keep 403/401/429 (geo/IP gated), 0 = strict 200/206 only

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

DOMAIN_LOCK = threading.Lock()


def candidate_bases() -> list[str]:
    seen = set()
    out = []
    for b in [ROXIE_BASE, *ROXIE_MIRRORS]:
        if b and b not in seen:
            seen.add(b)
            out.append(b)
    return out


def build_headers_for_url(url: str, referer: str | None = None, is_iframe: bool = False) -> dict[str, str]:
    parsed = urlparse(url)
    origin = f"{parsed.scheme}://{parsed.netloc}" if parsed.scheme and parsed.netloc else ROXIE_BASE
    return {
        "User-Agent": UA,
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,*/*;q=0.8",
        "Accept-Language": "en-GB,en-US;q=0.9,en;q=0.8",
        "Cache-Control": "no-cache",
        "Pragma": "no-cache",
        "Referer": referer or f"{origin}/",
        "Origin": origin,
        "Sec-Fetch-Dest": "iframe" if is_iframe else "document",
        "Sec-Fetch-Mode": "navigate",
        "Sec-Fetch-Site": "same-origin" if referer else "none",
        "Upgrade-Insecure-Requests": "1",
    }


def build_stream_headers(url: str) -> dict[str, str]:
    parsed = urlparse(url)
    origin = f"{parsed.scheme}://{parsed.netloc}" if parsed.scheme and parsed.netloc else ROXIE_BASE
    return {
        "User-Agent": UA,
        "Referer": f"{origin}/",
        "Origin": origin,
    }


# ==================== HELPERS ====================

def m3u_attr(val) -> str:
    text = html.unescape(str(val or "")).strip()
    text = text.replace('"', "'").replace("\r", " ").replace("\n", " ")
    return re.sub(r"\s+", " ", text)


def atomic_write(filepath: str, content: str):
    parent = os.path.dirname(os.path.abspath(filepath))
    if parent:
        os.makedirs(parent, exist_ok=True)
    tmp_file = f"{filepath}.tmp.{os.getpid()}.{threading.get_ident()}"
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
    headers = build_headers_for_url(url, referer=referer, is_iframe=is_iframe)
    try:
        resp = session.get(url, headers=headers, timeout=25, allow_redirects=True)
        return {"body": resp.text, "code": resp.status_code, "final_url": resp.url or url}
    except Exception as exc:
        return {"body": "", "code": 0, "final_url": url, "err": str(exc)}


def probe_stream(src: dict) -> tuple[bool, str]:
    """
    Verify whether a stream URL is actually working.
    Returns (is_working, reason).
    """
    url = src["url"]
    stype = src["type"]
    headers = src.get("headers") or build_stream_headers(url)

    if stype == "dash" and not src.get("keys"):
        return False, "no_clearkey"

    try:
        resp = requests.get(
            url,
            headers=headers,
            timeout=9,
            allow_redirects=True,
            stream=True,
        )
        code = resp.status_code

        if code in (404, 410, 400, 405, 500, 502, 503, 504):
            resp.close()
            return False, f"http_{code}"

        if code in (401, 403, 429):
            resp.close()
            if KEEP_BLOCKED:
                return True, f"blocked_{code}"
            return False, f"blocked_{code}"

        if code not in (200, 206):
            resp.close()
            return False, f"http_{code}"

        chunk = next(resp.iter_content(chunk_size=8192), b"")
        resp.close()
        text = chunk.decode("utf-8", errors="ignore").lstrip()
        if not text:
            return False, "empty_body"

        low = text.lower()
        if "<html" in low or "<!doctype html" in low or "404 not found" in low:
            return False, "html_error"

        if stype == "hls":
            if not text.startswith("#EXTM3U"):
                return False, "invalid_m3u8"
            # Check that a master playlist has at least one variant/segment reference
            if "#EXT-X-STREAM-INF" in text or "#EXTINF" in text:
                return True, "alive_hls"
            return False, "empty_m3u8"

        if stype == "dash":
            if "<MPD" not in text and "urn:mpeg:dash:schema:mpd" not in text:
                return False, "invalid_mpd"
            return True, "alive_mpd"

        return True, "alive"
    except requests.Timeout:
        return (True, "timeout_kept") if KEEP_BLOCKED else (False, "timeout")
    except Exception:
        return (True, "err_kept") if KEEP_BLOCKED else (False, "err")


def verify_sources(sources: list[dict]) -> list[dict]:
    if not sources:
        return []

    # Deduplicate by URL + sorted keys
    unique = []
    seen = set()
    for s in sources:
        key_sig = tuple(sorted((s.get("keys") or {}).items()))
        sig = (s["type"], s["url"], key_sig)
        if sig in seen:
            continue
        seen.add(sig)
        unique.append(s)

    working = []
    with ThreadPoolExecutor(max_workers=min(VERIFY_WORKERS, len(unique))) as pool:
        futs = {pool.submit(probe_stream, s): s for s in unique}
        for fut in as_completed(futs):
            src = futs[fut]
            try:
                ok, reason = fut.result()
            except Exception:
                ok, reason = (KEEP_BLOCKED, "probe_err")
            if ok:
                src["status"] = reason
                working.append(src)

    # Prefer verified alive streams ahead of blocked/timeout-kept ones
    working.sort(key=lambda s: (0 if str(s.get("status", "")).startswith("alive") else 1))
    return working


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

    for block in re.findall(r"clearkeys?\s*:\s*\{([^}]*)\}", searchable, re.IGNORECASE | re.DOTALL):
        for raw_kid, raw_key in re.findall(
            r'["\']?([0-9a-fA-F-]{32,36})["\']?\s*:\s*["\']([0-9a-fA-F-]{32,36})["\']',
            block,
        ):
            kid = normalize_hex_key(raw_kid)
            key = normalize_hex_key(raw_key)
            if kid and key:
                keys[kid] = key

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


def parse_events_from_html(html_body: str, target_url: str, slug: str, label: str) -> list[dict]:
    logo = CATEGORY_LOGOS.get(slug.lower(), CATEGORY_LOGOS["default"])
    events = []
    seen = set()

    soup = BeautifulSoup(html_body, "html.parser")
    tables = soup.select("table#eventsTable, table.schedule-table")
    if not tables:
        return []

    for table in tables:
        if is_hidden_node(table):
            continue

        rows = table.select("tbody tr") or table.find_all("tr")
        for tr in rows:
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


def scrape_category_requests(session: requests.Session, slug: str, label: str) -> list[dict]:
    clean_slug = slug.strip("/")
    for base in candidate_bases():
        target_url = f"{base}/{clean_slug}"
        page = fetch(session, target_url, referer=f"{base}/")
        if page["code"] != 200 or not page["body"]:
            continue
        final_path = urlparse(page["final_url"]).path.strip("/")
        if final_path != clean_slug:
            continue
        events = parse_events_from_html(page["body"], page["final_url"], slug, label)
        if events:
            return events
    return []


def scrape_categories_playwright(categories_to_fetch: dict[str, str]) -> dict[str, list[dict]]:
    if not HAS_PLAYWRIGHT or not categories_to_fetch:
        return {}

    results = {slug: [] for slug in categories_to_fetch}
    with sync_playwright() as p:
        browser = p.chromium.launch(
            headless=True,
            args=["--no-sandbox", "--disable-setuid-sandbox", "--disable-blink-features=AutomationControlled"],
        )
        context = browser.new_context(
            user_agent=UA,
            viewport={"width": 1280, "height": 720},
            ignore_https_errors=True,
        )
        context.add_init_script("Object.defineProperty(navigator, 'webdriver', {get: () => undefined});")
        page = context.new_page()

        for slug, label in categories_to_fetch.items():
            clean_slug = slug.strip("/")
            for base in candidate_bases():
                url = f"{base}/{clean_slug}"
                try:
                    resp = page.goto(url, wait_until="domcontentloaded", timeout=20000)
                    page.wait_for_timeout(1000)
                    status = resp.status if resp else 0
                    if status != 200:
                        continue
                    final_path = urlparse(page.url).path.strip("/")
                    if final_path != clean_slug:
                        continue
                    events = parse_events_from_html(page.content(), page.url, slug, label)
                    if events:
                        results[slug] = events
                        break
                except Exception:
                    continue

        browser.close()
    return results


def get_domains_cached(session: requests.Session, roxie_domains_box: dict) -> list[str]:
    with DOMAIN_LOCK:
        if roxie_domains_box["domains"] is not None:
            return roxie_domains_box["domains"]

        domains = []
        for base in candidate_bases():
            dpage = fetch(session, f"{base}/domainsz77.txt", referer=f"{base}/")
            if dpage["code"] == 200 and dpage["body"]:
                for d in dpage["body"].splitlines():
                    d = d.strip()
                    if d and "." in d and " " not in d and "<" not in d:
                        domains.append(d)
                if domains:
                    break
        roxie_domains_box["domains"] = domains
        return domains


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
        headers = build_stream_headers(final_url)

        # 1) DASH (.mpd) + ClearKey only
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
            if not mpd or mpd in seen_urls or not page_keys:
                continue
            seen_urls.add(mpd)
            candidates.append(
                {
                    "type": "dash",
                    "url": mpd,
                    "keys": dict(page_keys),
                    "headers": headers,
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
                    "headers": headers,
                }
            )

        # 3) getRandomStream('path', 'sub')
        rm = re.findall(
            r'getRandomStream\(\s*["\']([^"\']+)["\']\s*(?:,\s*["\']([^"\']+)["\'])?\s*\)',
            searchable,
            re.IGNORECASE,
        )
        if rm:
            roxie_domains = get_domains_cached(session, roxie_domains_box)
            for stream_path, sub in rm:
                sub = sub.strip() if sub else "admin"
                if not roxie_domains:
                    continue

                domains_try = list(roxie_domains)
                random.shuffle(domains_try)

                for domain in domains_try[:8]:
                    candidate = f"https://{sub}.{domain}/{stream_path.lstrip('/')}"
                    if candidate in seen_urls:
                        continue
                    seen_urls.add(candidate)
                    candidates.append(
                        {
                            "type": "hls",
                            "url": candidate,
                            "keys": {},
                            "headers": headers,
                        }
                    )

    if ev_state == "live":
        return verify_sources(candidates)

    # For upcoming events, still drop keyless DASH and verify reachable manifests if possible
    filtered = [s for s in candidates if not (s["type"] == "dash" and not s.get("keys"))]
    return verify_sources(filtered)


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
    err = "no_working_source" if not sources else None
    return {"sources": sources, "error": err, "sub_codes": debug_sub_codes}


def resolve_missing_dash_with_playwright(
    event_items: list[tuple[str, str]],
    resolve_cache: dict,
    roxie_domains_box: dict,
):
    if not HAS_PLAYWRIGHT or not event_items:
        return

    session = requests.Session()
    block_re = re.compile(
        r"(googletagmanager|google-analytics|doubleclick|chatango|favicon|\.(?:png|jpe?g|webp|gif|woff2?|css))",
        re.IGNORECASE,
    )

    with sync_playwright() as p:
        browser = p.chromium.launch(
            headless=True,
            args=["--no-sandbox", "--disable-setuid-sandbox", "--disable-blink-features=AutomationControlled"],
        )
        context = browser.new_context(
            user_agent=UA,
            viewport={"width": 1280, "height": 720},
            ignore_https_errors=True,
        )
        context.add_init_script("Object.defineProperty(navigator, 'webdriver', {get: () => undefined});")
        page = context.new_page()
        page.route("**/*", lambda route: route.abort() if block_re.search(route.request.url) else route.continue_())

        for idx, (ev_url, ev_state) in enumerate(event_items):
            captured_pages = []
            seen_raw_urls = set()

            def on_response(resp):
                u = resp.url
                if ("/raw/" in u.lower() or "roxiestreams" in u.lower()) and resp.status == 200:
                    if u not in seen_raw_urls:
                        try:
                            ctype = (resp.headers.get("content-type") or "").lower()
                            if "text/html" in ctype or "/raw/" in u.lower():
                                raw = resp.body()
                                if raw and len(raw) < 2_000_000:
                                    body = raw.decode("utf-8", errors="ignore")
                                    if body:
                                        seen_raw_urls.add(u)
                                        captured_pages.append({"url": u, "final_url": u, "body": body})
                        except Exception:
                            pass

            parsed = urlparse(ev_url)
            rel_path = parsed.path + (f"?{parsed.query}" if parsed.query else "")
            try_urls = [ev_url] + [
                f"{b}{rel_path}" for b in candidate_bases() if not ev_url.startswith(b + "/")
            ]

            loaded = False
            page.on("response", on_response)
            try:
                for attempt_url in try_urls[:2]:
                    for wait_mode in ("domcontentloaded", "commit"):
                        try:
                            page.goto(attempt_url, wait_until=wait_mode, timeout=15000)
                            page.wait_for_timeout(1000)
                            captured_pages.append({"url": attempt_url, "final_url": page.url, "body": page.content()})
                            loaded = True
                            break
                        except Exception:
                            time.sleep(0.8)
                    if loaded:
                        break

                if loaded:
                    btns = page.locator("[onclick*='playIframePlayer']")
                    count = min(btns.count(), 6)
                    for i in range(count):
                        try:
                            btns.nth(i).click(timeout=1500)
                            page.wait_for_timeout(900)
                        except Exception:
                            continue

                    for frame in page.frames:
                        try:
                            f_url = frame.url
                            if f_url and f_url != "about:blank":
                                captured_pages.append({"url": f_url, "final_url": f_url, "body": frame.content()})
                        except Exception:
                            continue
            finally:
                page.remove_listener("response", on_response)

            pw_sources = parse_pages_for_sources(captured_pages, session, roxie_domains_box, ev_state)
            existing = resolve_cache.get(ev_url, {"sources": [], "error": None, "sub_codes": {}})
            combined = verify_sources([*existing["sources"], *pw_sources])
            existing["sources"] = combined
            existing["error"] = None if combined else "no_working_source"
            resolve_cache[ev_url] = existing

            if idx + 1 < len(event_items):
                time.sleep(random.uniform(0.3, 0.8))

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
    stats = {
        "events": 0,
        "with_sources": 0,
        "no_source": 0,
        "mpd_count": 0,
        "hls_count": 0,
        "alive_count": 0,
        "blocked_kept_count": 0,
        "failures": [],
    }

    missing_cats = {}
    for slug, label in CATEGORIES.items():
        events = scrape_category_requests(session, slug, label)
        if events:
            for e in events:
                stats["events"] += 1
                st = event_state(e["start"], now, LIVE_GRACE_MIN, LIVE_MAX_HOURS)
                if st != "ended":
                    e["state"] = st
                    raw_events.append(e)
        else:
            missing_cats[slug] = label

    if missing_cats and HAS_PLAYWRIGHT:
        pw_cats = scrape_categories_playwright(missing_cats)
        for slug, label in missing_cats.items():
            events = pw_cats.get(slug, [])
            for e in events:
                stats["events"] += 1
                st = event_state(e["start"], now, LIVE_GRACE_MIN, LIVE_MAX_HOURS)
                if st != "ended":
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

    needs_pw = [
        (url, unique_urls[url])
        for url, res in resolve_cache.items()
        if FORCE_PW or not res.get("sources")
    ]
    if needs_pw and HAS_PLAYWRIGHT:
        resolve_missing_dash_with_playwright(needs_pw, resolve_cache, roxie_domains_box)

    all_events = []
    for e in raw_events:
        res = resolve_cache.get(e["url"], {"sources": [], "error": "no_working_source"})
        working_srcs = verify_sources(res.get("sources", []))
        e["sources"] = working_srcs
        e["error"] = None if working_srcs else (res.get("error") or "no_working_source")

        if not working_srcs:
            stats["no_source"] += 1
            stats["failures"].append(f"{e['cat']}: {e['title']} — {e['error']}")
            continue

        stats["with_sources"] += 1
        for s in working_srcs:
            if s["type"] == "dash":
                stats["mpd_count"] += 1
            else:
                stats["hls_count"] += 1
            st_tag = str(s.get("status", ""))
            if st_tag.startswith("alive"):
                stats["alive_count"] += 1
            else:
                stats["blocked_kept_count"] += 1
        all_events.append(e)

    if not all_events and os.path.exists(OUTPUT_M3U) and os.path.getsize(OUTPUT_M3U) > 32:
        atomic_write(OUTPUT_STATS, json.dumps(stats, indent=2, ensure_ascii=False))
        print(f"[WARN] 0 working streams; keeping existing {OUTPUT_M3U}")
        return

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
        f"OK: {stats['events']} events, {stats['with_sources']} with working streams "
        f"(alive: {stats['alive_count']}, blocked-kept: {stats['blocked_kept_count']}, "
        f"MPD: {stats['mpd_count']}, HLS: {stats['hls_count']}), "
        f"{stats['no_source']} dropped -> {OUTPUT_M3U}"
    )


if __name__ == "__main__":
    build_playlist()
