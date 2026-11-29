# Torrent Scraper

Two scrapers live in this repo:

| Script | Target | Notes |
|---|---|---|
| **`zamunda_scraper_v7.py`** | `zamunda.life` | Current. Complete ID sweep, resumable, runs headless. **Start here.** |
| `Torrent_scraper_v6.2.py` | configurable via `config.json` | Older, config-driven, kept for reference — see [V6_README.md](V6_README.md). |

The website that serves the collected data lives in `server/`.

---

## v7 — what it is and why it exists

v6 collected **177,088 of 448,023** torrents (39.5%). v7 fixes the reasons it stopped there.

| # | Bug in v6 | Consequence | Fix in v7 |
|---|---|---|---|
| 1 | API returns **20** rows by default, `limit` maxes at **50**, but v6 advanced `offset` by 50 | rows 20-49 of every page were never requested — exactly 40% of every result set | always send `limit=50`, advance by the number of rows actually returned |
| 2 | `offset > 50000` returns **HTTP 400**, and v6 treated that as a fetch error and marked the query done | everything past row 50,000 of any partition was silently written off | the cap is detected, reported as TRUNCATED, never counted as complete |
| 3 | mode 4 sent **all four category flags ON** | the flags are an OR-union filter, so only BG-audio / BG-movie / arena / zelka rows were ever visible | the ID sweep sends **no flags** at all |
| 4 | `ID_START = 100000` | every ID below 100k was never probed | `ID_START = 1` |
| 5 | a transient error marked the unit of work finished | the loss became permanent | retries with backoff; work is only marked done after a clean finish |

Measured against the live API: IDs 300,000-300,119 contain 71 torrents (v6 captured 24), and 600,000-600,119 contain 71 (v6 captured 35).

### Modes

**`[1] ID sweep`** — the only complete mode. Exact-ID lookup (`q=<id>`, no flags) for every ID 1-860,000 with 8 workers, resumable per worker. The API exposes no id-range, cursor or ordering parameter, so the primary key is the only complete partition of the catalogue.

**`[2] ADVANCED (not recommended)`** — Latin search, Category browse, Cyrillic search. Every one of them stops at the 50,000 offset cap, so they only sample the catalogue. They exist to pre-fill IDs for the sweep, nothing more.

### Running it

```
python zamunda_scraper_v7.py                     # then pick 1 or 2
python zamunda_scraper_v7.py --mode id           # no prompt (nohup/systemd)
python zamunda_scraper_v7.py --mode latin        # or category / cyrillic
```

Headless server (Raspberry Pi, Ubuntu Server, no display) — no Playwright and no Chromium needed, the HTTP engine is standard library only:

```
nohup python3 zamunda_scraper_v7.py --no-browser --mode id > v7/run.log 2>&1 &
```

Digits still work: `1` = latin, `2` = category, `3` = cyrillic, `4` = ID sweep.

### Files

Everything v7 writes goes into a single `v7/` folder next to the script, so the paths follow the script wherever you copy it. Nothing is preset and nothing overlaps.

| File | Purpose |
|---|---|
| `v7/ids.checkpoint.json` | ID sweep progress (worker cursors + rows so far) |
| `v7/ids.json` | ID sweep output |
| `v7/latin.checkpoint.json` / `v7/latin.json` | Latin search progress / output |
| `v7/category.checkpoint.json` / `v7/category.json` | Category browse progress / output |
| `v7/cyrillic.checkpoint.json` / `v7/cyrillic.json` | Cyrillic search progress / output |
| `v7/all_torrents.json` | **merged, deduplicated result — the file `server/` reads** |

One checkpoint and one output per mode, and a mode's output contains only that mode's rows. `all_torrents.json` deduplicates by `external_id` and keeps the same eight fields as v6 — `external_id`, `title`, `category`, `size`, `description`, `source`, `is_bgaudio`, `magnet` — so it drops into `server/` without changes.

No v6 file is ever written. If an old merged file sits next to the script it is read once as a seed, so the sweep skips the torrents you already have instead of re-requesting them.

### Resuming

Every mode is resumable: **run it again and pick the same mode.** The sweep continues from its saved cursors and never re-requests a known ID. A worker only advances past an ID once the server answered it, so a closed SSH session, a crash or a reboot costs no progress.
