"""
Zamunda Torrent Scraper  v7  —  Playwright edition  (correctness + clean files)
===============================================================================
Fixes the reasons v6 collected only 177,088 of 448,023 torrents (39.5%).

Bug 1 — page size vs offset step  (the big one, ~60% of everything lost)
    The API returns 20 rows by default; `limit` raises it to a maximum of 50.
    v6 never sent `limit` but advanced `offset` by PAGE_SIZE = 50, so on every
    page it fetched rows 0-19 and then jumped to row 50.  Rows 20-49 of every
    50 were never requested: exactly 40% of each result set, which is why the
    grand total stalled at 39.5% of the site total.
    Fix: send `limit=50` and advance `offset` by the number of rows actually
    returned.

Bug 2 — the server's hard offset cap
    `offset > 50000` returns HTTP 400.  v6 treated that as a fetch error and
    marked the query/category as *done*, so everything past row 50,000 of any
    single partition was silently written off.
    Fix: the cap is detected up front, reported loudly as TRUNCATED, and never
    silently counted as complete.

Bug 3 — ID mode queried with all four category flags ON
    The flags are an OR-union filter, not "search everything".  An ID query
    with all four true only ever finds rows that are BG-audio / BG-movie /
    arena / zelka.  Plain Zamunda releases are invisible to it.
    Measured: range 300,000-300,119 has 71 real torrents, v6 captured 24;
    600,000-600,119 has 71, v6 captured 35.
    Fix: ID mode queries with NO flags, so `q=<id>` is a straight exact-ID
    lookup (verified: returns the row, or nothing).

Bug 4 — ID range started at 100,000
    Real IDs go down to 595, so the low range was never probed at all
    (measured: IDs 50,000-50,059 contain 6 torrents, 0 collected).
    Fix: ID_START = 1.

Bug 5 — transient errors were permanent
    A failed fetch marked the unit of work finished.  Fix: retries with
    backoff, and work is only marked done after it completes cleanly.

Bug 6 — checkpoint reuse made the loss sticky
    v6's "done" markers already claim the lossy runs are complete.  v7 keeps
    its own progress in its own folder, so old markers can never suppress work.

File layout — everything v7 writes lives in one folder, beside this script
-------------------------------------------------------------------------
    v7/latin.checkpoint.json   <->  v7/latin.json
    v7/category.checkpoint.json<->  v7/category.json
    v7/cyrillic.checkpoint.json<->  v7/cyrillic.json
    v7/ids.checkpoint.json     <->  v7/ids.json
                                    v7/all_torrents.json   <- THE OUTPUT

  * One checkpoint and one output per mode, and a mode's output contains only
    that mode's rows.  Nothing is ever appended or merged into another mode's
    file.
  * v7/all_torrents.json is the single merged result: every source deduplicated
    by external_id, so no torrent appears twice.
  * No v6 file is ever written.  If the old merged file exists it is read once
    as a seed so the ID sweep skips torrents you already have:
    V6_SEED below (set V6_SEED = None to ignore it completely).

Modes  (the menu offers two entries; the sampling passes hide under [2])
-----
    [1] ID sweep        — exact-ID lookup for every ID 1..860000, flags OFF.
                          THE ONLY MODE THAT CAN REACH 100%: the API has no
                          id-range/cursor parameter, no ordering parameter and
                          no substring guarantee, so the primary key is the only
                          complete partition of the catalogue.

    [2] ADVANCED  (not recommended)
        These only sample the catalogue — every one of them stops at the 50,000
        offset cap — so none of them can be complete.  They exist to pre-fill
        IDs for the sweep, nothing more.
          [1] Latin search    — aa-zz + keywords + vowel-led 3-char combos
          [2] Category browse — one flag per pass, one pass per category
          [3] Cyrillic search — аа-яя combos + vowel-led Cyrillic triples

    CLI: --mode id | latin | category | cyrillic   (digits 1-4 also accepted)

Requirements
------------
    pip install playwright
    playwright install chromium

Usage
-----
    python zamunda_scraper_v7.py                     (then type 1 or 2)
    python zamunda_scraper_v7.py --mode id           (mode chosen from argv)
    python zamunda_scraper_v7.py --mode latin        (or category / cyrillic)
    python zamunda_scraper_v7.py --no-browser --mode id
    Digits still work: 1=latin 2=category 3=cyrillic 4=ID sweep.

Headless servers (Raspberry Pi, Ubuntu server over SSH)
-------------------------------------------------------
    Mode 4 needs no browser and no login: the API is public and answers plain
    HTTP.  --no-browser uses urllib only, so the machine needs nothing but
    Python 3.9+ (no Playwright, no Chromium, no pip installs).  Run it under
    nohup or tmux so it survives the SSH session:

        nohup python3 zamunda_scraper_v7.py --no-browser --mode id \
            > v7/run.log 2>&1 &
"""

import asyncio
import http.client
import json
import random
import string
import sys
import threading
import time
import urllib.error
import urllib.request
from itertools import product
from pathlib import Path
from urllib.parse import quote, urlencode, urlsplit

try:
    from playwright.async_api import async_playwright, BrowserContext, Page
    HAVE_PLAYWRIGHT = True
except Exception:            # headless server without a browser — HTTP mode only
    async_playwright = None
    BrowserContext   = object
    Page             = object
    HAVE_PLAYWRIGHT  = False


# ══════════════════════════════════════════════════════════════
#  Configuration
# ══════════════════════════════════════════════════════════════

BASE_URL        = "https://zamunda.life"
API_ENDPOINT    = f"{BASE_URL}/api/torrents"
STATS_ENDPOINT  = f"{BASE_URL}/api/stats"

HERE     = Path(__file__).resolve().parent
DATA_DIR = HERE / "v7"

LATIN_CP  = DATA_DIR / "latin.checkpoint.json"
LATIN_OUT = DATA_DIR / "latin.json"

CAT_CP    = DATA_DIR / "category.checkpoint.json"
CAT_OUT   = DATA_DIR / "category.json"

CYR_CP    = DATA_DIR / "cyrillic.checkpoint.json"
CYR_OUT   = DATA_DIR / "cyrillic.json"

ID_CP     = DATA_DIR / "ids.checkpoint.json"
ID_OUT    = DATA_DIR / "ids.json"

ALL_OUT   = DATA_DIR / "all_torrents.json"


# Internal mode ids.  Nothing is preset: every path above is built from HERE,
# the folder this file sits in, so copying the script anywhere moves its data
# with it.  The menu only ever shows two entries (ID sweep / ADVANCED).
MODE_LATIN    = 1
MODE_CATEGORY = 2
MODE_CYRILLIC = 3
MODE_ID       = 4
MODE_NAMES    = {
    MODE_LATIN:    "Latin search  (advanced)",
    MODE_CATEGORY: "Category browse  (advanced)",
    MODE_CYRILLIC: "Cyrillic search  (advanced)",
    MODE_ID:       "ID sweep",
}


def rel(path) -> str:
    """Path rendered relative to the script folder, so the banner reads the
    same wherever the script is copied."""
    try:
        return str(Path(path).relative_to(HERE))
    except ValueError:
        return str(path)

# v6's merged result, read-only.  Used only to seed the ID sweep's skip list so
# you do not re-request the 177k torrents you already have.  Set to None to
# ignore v6 entirely.
V6_SEED   = HERE / "zamunda_id_final.json"

PAGE_SIZE           = 50        # API maximum; the default without it is 20
MAX_OFFSET          = 50_000    # server returns HTTP 400 above this

MAX_LATIN_QUERIES   = 676       # full aa–zz
MAX_CYR_TRIPLES     = 300       # cap on vowel-led Cyrillic triples

ID_START            = 1         # real IDs go down to 595
ID_END              = 860_000   # buffer beyond the current max ID (853,784)
ID_BATCH_SAVE       = 5_000     # save checkpoint every N IDs checked, per worker
                                # (raises = less SD-card churn: the whole result list is
                                #  rewritten on every save; 1000 caused ~8 GB/h of writes)
ID_WORKERS          = 8         # parallel ID lookups (8 ≈ 5-7h for the full sweep)

MIN_DELAY           = 0.2
MAX_DELAY           = 0.4
ID_DELAY_MIN        = 0.0       # per worker; keep low, the workers pace themselves
ID_DELAY_MAX        = 0.05

RETRIES             = 5
RETRY_BACKOFF       = 2.0       # seconds, doubled per attempt

HEADLESS            = False
LOGIN_TIMEOUT       = 120_000
REQUEST_TIMEOUT     = 30_000

# Browser mode opens Chromium (needs a display or a working headless Chromium).
# HTTP mode talks to the same API with plain urllib — no browser, no Playwright,
# standard library only.  Use it on a headless box (Raspberry Pi / Ubuntu server):
#     python zamunda_scraper_v7.py --no-browser 4
USE_BROWSER         = True

_HTTP_UA            = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/124.0.0.0 Safari/537.36"
)

# Search flags — all off for full-catalogue search
SEARCH_FLAGS = {
    "bg_audio":  "false",
    "bg_movies": "false",
    "bg_arena":  "false",
    "zelka":     "false",
}

# ID sweep flags — ALL OFF.  The flags are an OR-union filter: turning them on
# hides every row that is not in one of those categories, which is what broke
# v6's ID mode.
ID_FLAGS: dict = {}

TRACKER_LIST = [
    "udp://tracker.opentrackr.org:1337/announce",
    "udp://opentracker.io:80/announce",
    "udp://tracker.openbittorrent.com:6969/announce",
]

EXTRA_SEEDS = [
    # years
    "2015", "2016", "2017", "2018", "2019",
    "2020", "2021", "2022", "2023", "2024", "2025",
    # formats & quality
    "hd", "4k", "720p", "1080p", "bluray", "bdrip",
    "dvdrip", "webrip", "x264", "x265", "mp4",
    # content types
    "movie", "series", "season", "episode",
    "documentary", "sport", "music", "game", "software", "tv", "bg",
    # digit prefixes
    "1", "2", "3", "4", "5", "6", "7", "8", "9",
    "10", "11", "12", "13", "20", "21",
]

# One flag per pass.  Sending several at once is not "all categories" — the
# server ORs them into one union that is far larger than the 50,000 offset cap.
CATEGORIES = [
    {
        "label":     "с българско аудио  (bg_audio)",
        "bg_audio":  "true",
        "bg_movies": "false",
        "bg_arena":  "false",
        "zelka":     "false",
    },
    {
        "label":     "български филми  (bg_movies)",
        "bg_audio":  "false",
        "bg_movies": "true",
        "bg_arena":  "false",
        "zelka":     "false",
    },
    {
        "label":     "българско аудио от Arena  (bg_arena)",
        "bg_audio":  "false",
        "bg_movies": "false",
        "bg_arena":  "true",
        "zelka":     "false",
    },
    {
        "label":     "видеотека от Zelka  (zelka)",
        "bg_audio":  "false",
        "bg_movies": "false",
        "bg_arena":  "false",
        "zelka":     "true",
    },
]

# Bulgarian Cyrillic alphabet (30 letters)
CYRILLIC      = "абвгдежзийклмнопрстуфхцчшщъьюя"
CYR_VOWELS    = "аеиоуя"


class PageTooDeep(Exception):
    """The server refused the offset (offset > MAX_OFFSET, HTTP 400)."""


class FetchFailed(Exception):
    """The request failed even after every retry."""


# ══════════════════════════════════════════════════════════════
#  Query generation
# ══════════════════════════════════════════════════════════════

def generate_latin_queries() -> list[str]:
    """aa-zz combos + EXTRA_SEEDS + vowel-led 3-char combos."""
    chars  = string.ascii_lowercase
    combos = ["".join(p) for p in product(chars, repeat=2)][:MAX_LATIN_QUERIES]
    seen   = set(combos)
    extras = [s for s in EXTRA_SEEDS if s not in seen]
    seen.update(extras)
    triples = ["".join(p) for p in product("aeiou", chars, chars)][:200]
    triples = [t for t in triples if t not in seen]
    seen.update(triples)
    return combos + extras + triples


def generate_cyrillic_queries() -> list[str]:
    """
    аа-яя (all 900 two-char Cyrillic combos)
    + vowel-led Cyrillic triples (capped at MAX_CYR_TRIPLES).
    """
    combos  = ["".join(p) for p in product(CYRILLIC, repeat=2)]
    seen    = set(combos)
    triples = ["".join(p) for p in product(CYR_VOWELS, CYRILLIC, CYRILLIC)]
    triples = [t for t in triples if t not in seen][:MAX_CYR_TRIPLES]
    seen.update(triples)
    return combos + triples


# ══════════════════════════════════════════════════════════════
#  Shared data helpers
# ══════════════════════════════════════════════════════════════

def build_magnet(info_hash: str, name: str) -> str:
    trackers = "".join(f"&tr={quote(t, safe='')}" for t in TRACKER_LIST)
    return f"magnet:?xt=urn:btih:{info_hash}&dn={quote(name, safe='')}{trackers}"


def extract_torrent(item: dict) -> dict:
    return {
        "external_id": item.get("external_id"),
        "title":       item.get("title"),
        "category":    item.get("category"),
        "size":        item.get("size"),
        "description": item.get("description"),
        "source":      item.get("source"),
        "is_bgaudio":  item.get("is_bgaudio"),
        "magnet":      item.get("link"),
    }


def process_items(items: list[dict], seen: set, results: list) -> int:
    """Deduplicate by external_id and append new items. Returns added count."""
    added = 0
    for raw in items:
        key = raw.get("external_id")
        if key is None:
            continue
        if key in seen:
            continue
        seen.add(key)
        t = extract_torrent(raw)
        results.append(t)
        added += 1
        print(f"    [+] external_id={key!r}  title={t.get('title')!r}", flush=True)
    return added


# ══════════════════════════════════════════════════════════════
#  Browser-side fetch
# ══════════════════════════════════════════════════════════════

_FETCH_JS = """
async ({ url, timeoutMs }) => {
    const ctrl  = new AbortController();
    const timer = setTimeout(() => ctrl.abort(), timeoutMs);
    try {
        const res = await fetch(url, {
            credentials: "include",
            signal: ctrl.signal,
            headers: { "Accept": "application/json" }
        });
        clearTimeout(timer);
        if (!res.ok) return { error: "HTTP " + res.status, data: null };
        const data = await res.json();
        return { error: null, data };
    } catch (e) {
        clearTimeout(timer);
        return { error: e.message, data: null };
    }
}
"""

_first_call_done = False


_tls = threading.local()


def _http_get_json(url: str, timeout_s: float) -> dict:
    """
    HTTP GET returning the same {error, data} shape as _FETCH_JS.

    Keeps one TLS connection per thread and reuses it: a fresh handshake per
    request costs ~0.8 s on a Raspberry Pi, where keep-alive brings it to ~0.2 s.
    """
    parts = urlsplit(url)
    path  = parts.path + ("?" + parts.query if parts.query else "")
    host  = parts.netloc

    for attempt in (1, 2):            # one silent retry on a dropped connection
        conn = getattr(_tls, "conn", None)
        if conn is None or getattr(_tls, "host", None) != host:
            conn = http.client.HTTPSConnection(host, timeout=timeout_s)
            _tls.conn, _tls.host = conn, host
        try:
            conn.request("GET", path, headers={
                "Accept": "application/json",
                "User-Agent": _HTTP_UA,
                "Connection": "keep-alive",
            })
            resp = conn.getresponse()
            body = resp.read()
            if resp.status != 200:
                return {"error": f"HTTP {resp.status}", "data": None}
            return {"error": None, "data": json.loads(body.decode("utf-8", "replace"))}
        except Exception as e:
            try:
                conn.close()
            except Exception:
                pass
            _tls.conn = None           # rebuild the connection next attempt
            if attempt == 2:
                return {"error": str(e), "data": None}
    return {"error": "unreachable", "data": None}


def _unwrap(data):
    if isinstance(data, list):
        return data
    if isinstance(data, dict):
        for key in ("torrents", "results", "data", "items"):
            if key in data and isinstance(data[key], list):
                return data[key]
        print(f"    ⚠  Unrecognised dict keys: {list(data.keys())}", flush=True)
        return []
    print(f"    ⚠  Unexpected response type: {type(data)}", flush=True)
    return None


async def fetch_page(page: Page, params: dict) -> list[dict]:
    """
    Fetch one page.  Always sends limit=PAGE_SIZE.

    Raises PageTooDeep when the server rejects the offset (offset > 50,000)
    and FetchFailed when every retry failed — callers must NOT treat either as
    the end of the result set.
    """
    global _first_call_done

    params = {**params, "limit": str(PAGE_SIZE)}
    url    = f"{API_ENDPOINT}?{urlencode(params)}"

    last_error = "unknown"
    for attempt in range(1, RETRIES + 1):
        if page is None:
            # HTTP mode: no browser at all, just the same API over urllib.
            result = await asyncio.to_thread(_http_get_json, url, REQUEST_TIMEOUT / 1000)
        else:
            result = await page.evaluate(_FETCH_JS, {"url": url, "timeoutMs": REQUEST_TIMEOUT})
        error  = result.get("error")

        if error == "HTTP 400":
            # Only the offset cap produces this with our parameter set.
            raise PageTooDeep(url)

        if not error:
            data = result.get("data")

            if not _first_call_done:
                _first_call_done = True
                print("\n  ── First API response structure ──")
                if isinstance(data, list):
                    print(f"  Type  : list  (len={len(data)})")
                    if data:
                        print(f"  Keys  : {list(data[0].keys())}")
                elif isinstance(data, dict):
                    print(f"  Type  : dict  keys={list(data.keys())}")
                    for k in ("torrents", "results", "data", "items"):
                        if k in data and isinstance(data[k], list) and data[k]:
                            print(f"  Items under '{k}': {list(data[k][0].keys())}")
                print(f"  limit sent : {PAGE_SIZE}  (server max)")
                print("  ──────────────────────────────────\n", flush=True)

            return _unwrap(data)

        last_error = error
        wait = RETRY_BACKOFF ** attempt
        print(f"    ⚠  fetch error ({error}) — retry {attempt}/{RETRIES} in {wait:.0f}s",
              flush=True)
        await asyncio.sleep(wait)

    raise FetchFailed(f"{url} — last error: {last_error}")


async def fetch_stats(page: Page) -> dict | None:
    """Read /api/stats so the run can be checked against the site's own total."""
    try:
        if page is None:
            res = await asyncio.to_thread(_http_get_json, STATS_ENDPOINT, 20)
        else:
            res = await page.evaluate(_FETCH_JS, {"url": STATS_ENDPOINT,
                                                  "timeoutMs": REQUEST_TIMEOUT})
        if not res.get("error") and isinstance(res.get("data"), dict):
            return res["data"]
    except Exception:
        pass
    return None


# ══════════════════════════════════════════════════════════════
#  Login helper
# ══════════════════════════════════════════════════════════════

async def wait_for_login(page: Page) -> None:
    print("\n" + "=" * 56)
    print("  Browser opened.  Please:")
    print("  1.  Solve any Cloudflare challenge")
    print("  2.  Log in to Zamunda")
    print("  3.  Return here and press ENTER to begin scraping")
    print("=" * 56 + "\n")
    await page.goto(BASE_URL + "/", timeout=LOGIN_TIMEOUT, wait_until="networkidle")
    loop = asyncio.get_event_loop()
    await loop.run_in_executor(None, input, "Press ENTER when you are logged in ...\n")
    print("Session confirmed.\n")


# ══════════════════════════════════════════════════════════════
#  File helpers — one checkpoint + one output per mode
# ══════════════════════════════════════════════════════════════

def _load_json(path: Path, default):
    if not path.exists():
        return default
    try:
        with path.open(encoding="utf-8") as f:
            return json.load(f)
    except Exception as exc:
        print(f"  ⚠  Could not read {path.name} ({exc}).", flush=True)
        return default


def load_checkpoint(path: Path, done_key: str) -> tuple[set, set, list]:
    """Checkpoint shape: {done_key: [...], "torrents": [...]} -> (ids, done, rows)."""
    cp = _load_json(path, {})
    if not isinstance(cp, dict):
        cp = {}
    rows = cp.get("torrents", [])
    ids  = set(t["external_id"] for t in rows if t.get("external_id") is not None)
    done = set(cp.get(done_key, []))
    if rows:
        print(f"  {path.name:28s} {len(rows):7,} torrents, {len(done)} units done.",
              flush=True)
    return ids, done, rows


def save_checkpoint(path: Path, done_key: str, done_values, rows: list) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = {done_key: sorted(done_values), "torrents": rows}
    tmp = path.with_suffix(path.suffix + ".tmp")
    with tmp.open("w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False)
    tmp.replace(path)


def save_output(path: Path, rows: list) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    with tmp.open("w", encoding="utf-8") as f:
        json.dump(rows, f, ensure_ascii=False)
    tmp.replace(path)


def _load_torrent_file(path: Path) -> list:
    data = _load_json(path, [])
    return data if isinstance(data, list) else []


# ══════════════════════════════════════════════════════════════
#  Merge — the single output file, deduplicated
# ══════════════════════════════════════════════════════════════

def merge_all() -> list:
    """
    Builds v7/all_torrents.json from the v6 seed (if present) plus every v7
    mode output, deduplicated by external_id.  No other file is written to.
    """
    merged: dict = {}
    parts = []
    if V6_SEED is not None and V6_SEED.exists():
        parts.append(("v6 seed", V6_SEED))
    parts += [(p.name, p) for p in (LATIN_OUT, CAT_OUT, CYR_OUT, ID_OUT)]

    for label, path in parts:
        rows = _load_torrent_file(path)
        if not rows:
            continue
        new = 0
        for t in rows:
            key = t.get("external_id")
            if key is None:
                continue
            if key not in merged:
                new += 1
            merged[key] = t
        print(f"  merged {label:28s} {len(rows):7,} rows  (+{new:,} new)")

    out = sorted(merged.values(),
                 key=lambda t: t["external_id"] if isinstance(t["external_id"], int) else 0)
    save_output(ALL_OUT, out)
    return out


def seed_ids() -> set:
    """IDs already collected, so the ID sweep does not re-request them."""
    ids = set()
    for path in (V6_SEED, LATIN_OUT, CAT_OUT, CYR_OUT):
        if path is None:
            continue
        for t in _load_torrent_file(path):
            k = t.get("external_id")
            if isinstance(k, int):
                ids.add(k)
    return ids


# ══════════════════════════════════════════════════════════════
#  Generic search/query pagination helper
# ══════════════════════════════════════════════════════════════

async def scrape_queries(
    page:         Page,
    queries:      list[str],
    flags:        dict,
    seen:         set,
    results:      list,
    done_queries: set,
    save_fn,
    label:        str,
) -> int:
    """
    Shared pagination loop for any list of string queries.
    Returns the number of queries that had to be cut off at MAX_OFFSET.
    """
    total      = len(queries)
    truncated  = 0

    for q_idx, query in enumerate(queries, 1):
        if query in done_queries:
            continue

        print(f"\n[{q_idx}/{total}]  {label} query='{query}'", flush=True)
        offset         = 0
        new_this_query = 0
        incomplete     = False

        while True:
            if offset > MAX_OFFSET:
                print(f"\n    ⚠  TRUNCATED at offset {offset:,} — the server refuses "
                      f"offset > {MAX_OFFSET:,}.", flush=True)
                truncated += 1
                break

            print(f"  offset={offset}", end="  ", flush=True)
            try:
                items = await fetch_page(page, {**flags, "q": query, "offset": str(offset)})
            except PageTooDeep:
                print(f"\n    ⚠  TRUNCATED at offset {offset:,} (server cap).", flush=True)
                truncated += 1
                break
            except FetchFailed as exc:
                print(f"\n    ✗  giving up on '{query}' for now: {exc}", flush=True)
                incomplete = True
                break

            if not items:
                print("<- empty — end of results", flush=True)
                break

            added           = process_items(items, seen, results)
            new_this_query += added
            print(f"  <- {len(items)} items  |  +{added} new  |  "
                  f"total unique: {len(seen):,}", flush=True)

            offset += len(items)          # actual rows, not PAGE_SIZE
            await asyncio.sleep(random.uniform(MIN_DELAY, MAX_DELAY))

        if incomplete:
            # Do NOT mark it done — it is retried on the next run.
            save_fn(done_queries, results)
            continue

        done_queries.add(query)
        save_fn(done_queries, results)
        print(f"  + '{query}' complete — {new_this_query} new torrents", flush=True)

    return truncated


# ══════════════════════════════════════════════════════════════
#  Mode 1 — Latin search
# ══════════════════════════════════════════════════════════════

async def run_search_scrape(page: Page) -> None:
    queries                      = generate_latin_queries()
    seen, done_queries, results  = load_checkpoint(LATIN_CP, "done_queries")

    print(f"\n  Queries planned  : {len(queries)}")
    print(f"  Queries done     : {len(done_queries)}")
    print(f"  Unique torrents  : {len(seen):,}\n", flush=True)

    truncated = await scrape_queries(
        page, queries, SEARCH_FLAGS, seen, results, done_queries,
        save_fn=lambda dq, r: save_checkpoint(LATIN_CP, "done_queries", dq, r),
        label="latin",
    )

    save_output(LATIN_OUT, results)
    print(f"\n  Saved {len(results):,} torrents -> {LATIN_OUT}")
    if truncated:
        print(f"  ⚠  {truncated} queries hit the {MAX_OFFSET:,} offset cap; "
              f"their tails are missing. Run the ID sweep (menu 1) for full coverage.")


# ══════════════════════════════════════════════════════════════
#  Mode 2 — Category browse
# ══════════════════════════════════════════════════════════════

async def run_category_scrape(page: Page) -> None:
    seen, done_labels, results = load_checkpoint(CAT_CP, "done_categories")

    print(f"\n  Total known IDs  : {len(seen):,}")
    print(f"  Categories total : {len(CATEGORIES)}")
    print(f"  Categories done  : {len(done_labels)}", flush=True)
    print("  Note: each pass sends exactly ONE flag. Several flags at once are ORed\n"
          "        into one union, which is not a partition — one category per pass.",
          flush=True)

    for cat in CATEGORIES:
        label = cat["label"]
        flags = {k: v for k, v in cat.items() if k != "label"}

        if label in done_labels:
            print(f"  [SKIP] {label}", flush=True)
            continue

        print(f"\n  ── {label}", flush=True)
        offset       = 0
        new_this_cat = 0
        incomplete   = False

        while True:
            if offset > MAX_OFFSET:
                print(f"\n    ⚠  TRUNCATED at offset {offset:,} — more rows exist but "
                      f"the server refuses offset > {MAX_OFFSET:,}.", flush=True)
                break

            print(f"    offset={offset}", end="  ", flush=True)
            try:
                items = await fetch_page(page, {**flags, "q": "", "offset": str(offset)})
            except PageTooDeep:
                print(f"\n    ⚠  TRUNCATED at offset {offset:,} (server cap).", flush=True)
                break
            except FetchFailed as exc:
                print(f"\n    ✗  giving up on this category for now: {exc}", flush=True)
                incomplete = True
                break

            if not items:
                print("<- empty — end of category", flush=True)
                break

            added        = process_items(items, seen, results)
            new_this_cat += added
            print(f"    <- {len(items)} items  |  +{added} new  |  "
                  f"total unique: {len(seen):,}", flush=True)

            offset += len(items)
            await asyncio.sleep(random.uniform(MIN_DELAY, MAX_DELAY))

        if incomplete:
            save_checkpoint(CAT_CP, "done_categories", done_labels, results)
            continue

        done_labels.add(label)
        save_checkpoint(CAT_CP, "done_categories", done_labels, results)
        print(f"  ✓ Done — {new_this_cat} new torrents for this category", flush=True)

    save_output(CAT_OUT, results)
    print(f"\n  Saved {len(results):,} torrents -> {CAT_OUT}")


# ══════════════════════════════════════════════════════════════
#  Mode 3 — Cyrillic search
# ══════════════════════════════════════════════════════════════

async def run_cyrillic_scrape(page: Page) -> None:
    queries                      = generate_cyrillic_queries()
    seen, done_queries, results  = load_checkpoint(CYR_CP, "done_queries")

    print(f"\n  Cyrillic queries planned : {len(queries)}")
    print(f"  Queries done             : {len(done_queries)}")
    print(f"  Unique torrents          : {len(seen):,}\n", flush=True)

    truncated = await scrape_queries(
        page, queries, SEARCH_FLAGS, seen, results, done_queries,
        save_fn=lambda dq, r: save_checkpoint(CYR_CP, "done_queries", dq, r),
        label="cyrillic",
    )

    save_output(CYR_OUT, results)
    print(f"\n  Saved {len(results):,} torrents -> {CYR_OUT}")
    if truncated:
        print(f"  ⚠  {truncated} queries hit the {MAX_OFFSET:,} offset cap; "
              f"their tails are missing. Run the ID sweep (menu 1) for full coverage.")


# ══════════════════════════════════════════════════════════════
#  Mode 4 — ID sweep
# ══════════════════════════════════════════════════════════════

def split_chunks(lo: int, hi: int, workers: int) -> list[tuple[int, int]]:
    span = hi - lo + 1
    size = -(-span // workers)            # ceil
    chunks = []
    start = lo
    while start <= hi:
        chunks.append((start, min(hi, start + size - 1)))
        start += size
    return chunks


def load_id_state() -> tuple[set, list, dict, int]:
    """
    Returns (skip_ids, results, cursors, stored_workers).

    results are only this mode's rows; skip_ids additionally contains every ID
    already present in the v6 seed and the other v7 outputs, so those are never
    requested again.  Those rows are not copied into ids.json.
    """
    own_ids, _, results = load_checkpoint(ID_CP, "done_queries")
    cp        = _load_json(ID_CP, {})
    cursors   = {str(k): int(v) for k, v in cp.get("cursors", {}).items()} \
        if isinstance(cp, dict) else {}
    workers   = int(cp.get("workers", 0) or 0) if isinstance(cp, dict) else 0

    seeded    = seed_ids()
    skip_ids  = own_ids | seeded
    print(f"  {ID_CP.name:28s} {len(results):7,} torrents, {len(cursors)} cursors.")
    print(f"  skipping {len(skip_ids):,} known IDs "
          f"({len(own_ids):,} from v7 ids + {len(seeded - own_ids):,} from seed/other modes)",
          flush=True)
    return skip_ids, results, cursors, workers


def save_id_state(cursors: dict, results: list) -> None:
    ID_CP.parent.mkdir(parents=True, exist_ok=True)
    payload = {"cursors": cursors, "workers": ID_WORKERS,
               "done_queries": [], "torrents": results}
    tmp = ID_CP.with_suffix(ID_CP.suffix + ".tmp")
    with tmp.open("w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False)
    tmp.replace(ID_CP)


async def id_worker(
    page:        Page | None,
    w_idx:       int,
    lo:          int,
    hi:          int,
    seen:        set,
    new_results: list,
    cursors:     dict,
) -> None:
    """
    Walks its own contiguous ID chunk, exact-ID lookup, NO flags.
    The cursor means "next ID to try": it only moves past an ID once that ID
    was answered, so a failed request is retried on the next run instead of
    being lost.

    In browser mode every worker gets its own tab on the site's origin (fetch
    from about:blank is cross-origin).  In HTTP mode `page` is None and the
    shared fetch_page() just uses urllib.
    """
    own_page = None
    if page is not None:
        own_page = await page.context.new_page()
        await own_page.goto(BASE_URL + "/", wait_until="domcontentloaded",
                            timeout=LOGIN_TIMEOUT)
    work_page = own_page

    key  = str(w_idx)
    cur  = max(lo, min(hi + 1, cursors.get(key, lo)))
    checked = 0

    print(f"  [worker {w_idx}] IDs {cur:,} – {hi:,}", flush=True)

    try:
        for torrent_id in range(cur, hi + 1):
            cursors[key] = torrent_id            # stays here if the fetch fails

            if torrent_id in seen:
                cursors[key] = torrent_id + 1
                continue

            try:
                items = await fetch_page(work_page, {**ID_FLAGS, "q": str(torrent_id),
                                                     "offset": "0"})
            except PageTooDeep:                  # cannot happen here; be safe
                items = []
            except FetchFailed as exc:
                print(f"  ⚠  [worker {w_idx}] failed at ID {torrent_id:,}: {exc}\n"
                      f"      cursor left there — retried next run.", flush=True)
                return

            if items:
                added = process_items(items, seen, new_results)
                if added:
                    print(f"  [worker {w_idx}] ID {torrent_id:,} -> +{added}  "
                          f"total unique: {len(seen):,}", flush=True)

            cursors[key] = torrent_id + 1
            checked += 1

            if checked % ID_BATCH_SAVE == 0:
                save_id_state(cursors, new_results)
                print(f"  [checkpoint] worker {w_idx} at ID {torrent_id:,}  "
                      f"new found: {len(new_results):,}", flush=True)

            if ID_DELAY_MAX:
                await asyncio.sleep(random.uniform(ID_DELAY_MIN, ID_DELAY_MAX))
    finally:
        save_id_state(cursors, new_results)
        save_output(ID_OUT, new_results)
        if own_page is not None:
            await own_page.close()


async def run_id_scrape(page: Page | None) -> None:
    seen, new_results, cursors, stored_workers = load_id_state()

    if stored_workers and stored_workers != ID_WORKERS:
        print(f"  ⚠  Checkpoint was written with {stored_workers} workers, now "
              f"{ID_WORKERS}; restarting the ID sweep (collected torrents are kept).",
              flush=True)
        cursors = {}

    chunks = split_chunks(ID_START, ID_END, ID_WORKERS)

    known_in_range = len([eid for eid in seen if isinstance(eid, int)
                          and ID_START <= eid <= ID_END])
    pending = (ID_END - ID_START + 1) - known_in_range

    print(f"\n  ID range         : {ID_START:,} – {ID_END:,}")
    print(f"  Already known    : {known_in_range:,}  (skipped, not re-requested)")
    print(f"  IDs to request   : ~{pending:,}")
    print(f"  Workers          : {ID_WORKERS}")
    print(f"  Flags            : none (exact-ID lookup — flags would filter rows out)")
    print(f"  This mode's rows : {len(new_results):,}", flush=True)

    started = time.time()
    results = await asyncio.gather(*[
        id_worker(page, i, lo, hi, seen, new_results, cursors)
        for i, (lo, hi) in enumerate(chunks)
    ], return_exceptions=True)

    for i, res in enumerate(results):
        if isinstance(res, Exception):
            print(f"  ⚠  worker {i} crashed: {res}", flush=True)

    save_id_state(cursors, new_results)
    save_output(ID_OUT, new_results)

    elapsed = time.time() - started
    print(f"\n  Saved {len(new_results):,} torrents from the ID sweep -> {ID_OUT}")
    print(f"  Runtime          : {elapsed/3600:.1f} h")

    unfinished = [(i, lo, hi) for i, (lo, hi) in enumerate(chunks)
                  if cursors.get(str(i), lo) <= hi]
    if unfinished:
        print(f"  ⚠  Sweep not finished — {len(unfinished)} worker chunk(s) still open.\n"
              f"     Run the ID sweep again (menu 1 / --mode id); it resumes from the cursors.")


# ══════════════════════════════════════════════════════════════
#  Mode selection
# ══════════════════════════════════════════════════════════════

_MODE_BY_NAME = {
    "id": MODE_ID, "ids": MODE_ID, "sweep": MODE_ID,
    "latin": MODE_LATIN, "search": MODE_LATIN,
    "category": MODE_CATEGORY, "cat": MODE_CATEGORY,
    "cyrillic": MODE_CYRILLIC, "cyr": MODE_CYRILLIC,
}


def parse_mode(value: str) -> int | None:
    """'id'/'latin'/'category'/'cyrillic' or a digit 1-4 -> internal mode id.
    0 means ADVANCED chosen by name, which then asks for the pass.
    None means the value was not understood."""
    value = (value or "").strip().lower()
    if value.isdigit():
        n = int(value)
        return n if n in MODE_NAMES else None
    if value == "advanced":
        return 0
    return _MODE_BY_NAME.get(value)


def parse_cli() -> tuple[int | None, bool]:
    """
    --mode N | --mode id|latin|category|cyrillic : pick the mode without the
                                                  prompt (for nohup/systemd)
    --no-browser          : plain HTTP, no Chromium (headless servers)
    --browser             : force the Playwright path
    """
    mode       = None
    use_browser = USE_BROWSER
    args       = sys.argv[1:]
    i = 0
    while i < len(args):
        a = args[i]
        if a in ("--mode", "-m") and i + 1 < len(args):
            mode = parse_mode(args[i + 1])
            i += 2
            continue
        if a.isdigit():
            mode = parse_mode(a)
        elif a == "--no-browser":
            use_browser = False
        elif a == "--browser":
            use_browser = True
        i += 1
    return mode, use_browser


def pick_mode() -> int:
    print("  Choose scrape mode:")
    print()
    print("  [1]  ID sweep  ✓ the only complete mode")
    print(f"       Exact-ID lookup for every ID {ID_START:,}–{ID_END:,}, flags off,")
    print(f"       {ID_WORKERS} workers, resumable per worker.")
    print(f"       Output     : {rel(ID_OUT)}")
    print()
    print("  [2]  ADVANCED  (not recommended)")
    print("       Latin search / Category browse / Cyrillic search.")
    print("       These only sample the catalogue — each one stops at the")
    print(f"       {MAX_OFFSET:,} offset cap, so none of them can be complete.")
    print()
    print(f"  Every run also refreshes the merged output: {rel(ALL_OUT)}")
    print()
    while True:
        choice = input("  Enter 1 or 2: ").strip()
        if choice == "1":
            return MODE_ID
        if choice == "2":
            return pick_advanced()
        print("  Please type 1 or 2.")


def pick_advanced() -> int:
    print()
    print("  ADVANCED — these do NOT cover the catalogue (sampling only):")
    print()
    print("  [1]  Latin search scrape")
    print("       Queries aa-zz + keywords + vowel-led 3-char combos.")
    print(f"       Output     : {rel(LATIN_OUT)}")
    print()
    print("  [2]  Category browse")
    print("       One pass per Bulgarian category (one flag per pass).")
    print(f"       Output     : {rel(CAT_OUT)}")
    print()
    print("  [3]  Cyrillic search scrape")
    print("       Queries аа-яя (900 combos) + vowel-led Cyrillic triples.")
    print(f"       Output     : {rel(CYR_OUT)}")
    print()
    while True:
        choice = input("  Enter 1, 2 or 3  (0 = back): ").strip()
        if choice == "1":
            return MODE_LATIN
        if choice == "2":
            return MODE_CATEGORY
        if choice == "3":
            return MODE_CYRILLIC
        if choice == "0":
            return pick_mode()
        print("  Please type 1, 2, 3 or 0.")


# ══════════════════════════════════════════════════════════════
#  Entry point
# ══════════════════════════════════════════════════════════════

async def run_selected(mode: int, page: Page | None) -> None:
    if mode == 1:
        await run_search_scrape(page)
    elif mode == 2:
        await run_category_scrape(page)
    elif mode == 3:
        await run_cyrillic_scrape(page)
    else:
        await run_id_scrape(page)


async def finish(page: Page | None) -> None:
    stats = await fetch_stats(page)
    total = stats.get("total") if stats else None

    print(f"\n  ── Merging into {ALL_OUT} ──")
    merged = merge_all()

    print(f"\n  {'=' * 52}")
    print(f"  Merged unique torrents    : {len(merged):,}")
    if total:
        pct = len(merged) / total * 100
        print(f"  Site total (/api/stats)   : {total:,}")
        print(f"  Coverage                  : {pct:.1f}%   "
              f"({max(0, total - len(merged)):,} missing)")
    print(f"  {'=' * 52}")


async def main() -> None:
    print(r"""
 /$$   /$$                                        
| $$  | $$                                        
| $$  | $$  /$$$$$$  /$$    /$$ /$$$$$$  /$$$$$$$ 
| $$$$$$$$ /$$__  $$|  $$  /$$//$$__  $$| $$__  $$
| $$__  $$| $$$$$$$$ \  $$/$$/| $$$$$$$$| $$  \ $$
| $$  | $$| $$_____/  \  $$$/ | $$_____/| $$  | $$
| $$  | $$|  $$$$$$$   \  $/  |  $$$$$$$| $$  | $$
|__/  |__/ \_______/    \_/    \_______/|__/  |__/
                                                  
                                                  
 /$$$$$$$$                                        
| $$_____/                                        
| $$     /$$$$$$  /$$   /$$                       
| $$$$$ /$$__  $$|  $$ /$$/                       
| $$__/| $$  \ $$ \  $$$$/                        
| $$   | $$  | $$  >$$  $$                        
| $$   |  $$$$$$/ /$$/\  $$                       
|__/    \______/ |__/  \__/                       
    """)
    time.sleep(2)  # show it for 2 seconds before continuing
    print("=" * 56)
    print("  Zamunda Torrent Scraper  v7")
    print("=" * 56)
    print(f"  Page size {PAGE_SIZE} (server max), offset cap {MAX_OFFSET:,}.")
    print(f"  Script folder        : {HERE}")
    print(f"  Data folder          : {rel(DATA_DIR)}   (created next to the script)")
    print(f"  Merged output        : {rel(ALL_OUT)}")
    print("  Auto-saves progress - every mode is fully resumable.")
    print("=" * 56)
    print()

    mode_arg, want_browser = parse_cli()
    use_browser = want_browser and HAVE_PLAYWRIGHT
    if want_browser and not HAVE_PLAYWRIGHT:
        print("  Playwright not installed — falling back to HTTP mode (no browser).\n")

    if mode_arg == 0:                      # --mode advanced
        mode = pick_advanced()
    elif mode_arg in MODE_NAMES:
        mode = mode_arg
    else:
        mode = pick_mode()

    print()
    print("=" * 56)
    print(f"  Mode   : {MODE_NAMES[mode]}")
    print(f"  Engine : {'Chromium (Playwright)' if use_browser else 'plain HTTP (stdlib)'}")
    print("=" * 56 + "\n")

    if not use_browser:
        await run_selected(mode, None)
        await finish(None)
    else:
        async with async_playwright() as pw:
            browser = await pw.chromium.launch(
                headless=HEADLESS,
                args=["--disable-blink-features=AutomationControlled"],
            )
            context = await browser.new_context(
                user_agent=(
                    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                    "AppleWebKit/537.36 (KHTML, like Gecko) "
                    "Chrome/124.0.0.0 Safari/537.36"
                ),
                viewport={"width": 1280, "height": 900},
            )
            page = await context.new_page()
            await wait_for_login(page)

            await run_selected(mode, page)
            await finish(page)

            await browser.close()

    print(f"\n{'=' * 56}")
    print("  All done!")
    print(f"{'=' * 56}")


if __name__ == "__main__":
    asyncio.run(main())
