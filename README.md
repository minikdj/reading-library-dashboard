# Reading library

Dan's reading library: a Notion-backed replacement for Goodreads, with a dashboard that is iterated on by asking Claude for changes rather than by shipping an app.

- **Data store:** four Notion databases — Authors, Books (one row per work), Editions (one row per copy), Reads (one row per reading event). The rules live in the Notion page **"Library runbook (for Claude)"** (`3fb1b15c8b7781409d37e348858b0b04`); read it before touching anything.
- **Dashboard:** a claude.ai Dashboard artifact, https://claude.ai/artifact/MWyZwTrUV7bjpk2nNHTn6G. Its page is `dashboard/index.html`; its numbers are attached JSON files produced by the pipeline here.
- **Lists:** Books.Lists holds Goodreads WTR (the old want-to-read shelf), Steve 100 and Western Canon (two lists from Steve), Up next.

## Layout

```
pipeline/pull_merge.py raw connector pages -> data/raw/*.json + data/raw/meta.json (the pull date)
pipeline/analyze.py    raw Notion pulls -> data/out/*.json (every stat, sanity checks printed)
pipeline/bundle.py     data/out/*.json  -> data/out/ds/*.json (the files the dashboard attaches)
pipeline/refresh.py    analyze + bundle, then data/out/refresh_summary.json (sanity, changes vs HEAD, changed datasets)
pipeline/lists.py      matches Steve's lists against Books; duplicate-work checks
dashboard/index.html   the dashboard page (d3 v7 + the Dashboard type's `dash` API)
dashboard/datasets.json  dataset titles, descriptions and the artifact blob id each one points at
dashboard/make_docs.py   writes the store documents for an ArtifactData batch write
data/raw/              books, editions, reads, authors as pulled from Notion; meta.json holds the pull date (2026-10-16)
data/out/              computed stats; data/out/ds/ the attached datasets
docs/brief.md          the original brief and counting rules
docs/CHAT_HANDOFF.md   paste-ready brief for a claude.ai chat (publishing procedure, sync rule)
docs/REFRESH.md        the unattended refresh: pull queries, scripts, publish order, the weekly routine and its blockers
docs/lists/            Steve's lists as matched, the tag plan, the missing-works research
sync/goodreads_sync.py the nightly Goodreads → Notion sync (events into the Reading log, Reads created and closed, questions in the Sync queue); sync/README.md
sync/test_sync.py      its tests (python3 -m unittest discover sync); sync/fixtures/ saved feeds and the expected offline plan
sync/backfill.py       review-page timelines → Reading log rows (one-time backfill; docs/GAP_FILL.md for gaps)
.github/workflows/goodreads-sync.yml   the nightly job (04:45 UTC) and its manual dry run
skills/reading/SKILL.md  the claude.ai `reading` skill, kept here as the source copy
docs/SYNC_REVIEW.md    the sync's decided specification; docs/SYNC_HANDOFF.md the build order; docs/RUNBOOK_SYNC.md the runbook section
```

## Refreshing the dashboard

The repo is the source of truth and the artifact is a published copy: the artifact's page is the `files/index.html` document in its own store and its datasets are uploaded files, so nothing on it reads the repo. Change the repo, commit, then publish. Before overwriting `files/index.html`, read it from the store and compare its `text` with the committed file; a difference means the store has edits that aren't in git. `docs/CHAT_HANDOFF.md` is the paste-ready brief for a claude.ai chat.

1. **Pull** the four databases in **view mode**: page each database's unfiltered Default view with `page_size` 100 and `next_cursor`, saving each reply verbatim to `data/raw/pages/<db>_v<n>.json`, then `python3 pipeline/pull_merge.py --from-views --pulled YYYY-MM-DD`. View mode doesn't use the workspace's hourly SQL / rows-mode allowance; the old SQL pull (`LIMIT 100 OFFSET n`, about 35 calls) used all of it. The view ids and checks are in `docs/REFRESH.md` §1. Formula and rollup values don't come through; the pipeline rebuilds them from raw columns.
2. `python3 sync/goodreads_sync.py --export-queue data/out/sync_queue.json` (needs `sync/.env`) so the Unconfirmed tile is current; skip it to keep the last count.
3. `python3 pipeline/analyze.py` — its as-of date comes from `data/raw/meta.json` (or `--as-of YYYY-MM-DD`); the year range and tracking start are derived from the reads. Check the printed sanity numbers against the runbook (for the 2026-10-16 pull: 230 finished reads, 400 paper + 201 Kindle, 37 Classic / 287 Canonical work, 43 books without pages; for the 2026-12-04 view pull: 235 finished reads, 401 paper + 227 Kindle, 36 Classic / 287 Canonical work, 74 books without pages, 2026 pages 22,005).
4. `python3 pipeline/bundle.py`. (`python3 pipeline/refresh.py` does steps 3 and 4 and writes `data/out/refresh_summary.json` with the sanity lines, the headline changes against HEAD and the changed datasets.)
5. Upload each changed `data/out/ds/<id>.json` as an artifact asset (`Artifact` publish with `asset: true`), put the new blob id in `dashboard/datasets.json`, delete the old blob.
6. `python3 dashboard/make_docs.py`, then an `ArtifactData` batch write of `dashboard/docs/batch.json` to the artifact (pin `if_version` on every existing document).

Steps 1, 5 and 6 go through Claude's tools, not the shell.

## Reading this week (mobile dashboard)

A second, phone-first Dashboard artifact (https://claude.ai/artifact/7YDihQYr4THhr4bfQAr5zm) for the last week's reading, open reads and books finished this year. Unlike the main dashboard it reads Notion live. Since 2026-12-04 it uses no SQL: its two loaders page the "Dashboard feed" views on Reads (`view://42c1b15c-8b77-8189-8831-000cef744f06`) and the Reading log (`view://42c1b15c-8b77-8101-aa7e-000c6533d3aa`) in view mode, and results are cached per day and per `dash/params` `rev`. Don't filter, sort or delete those two views. The week arrows, and the date picker behind the week's dates (pick the first day; the week is that day and the 6 after, never past yesterday; added 2026-12-09), re-slice the cached data in the browser and never call Notion. Its page lives only in the artifact's store, not in this repo. Pages per day are the gaps between page updates; a read's first update counts from its Started row (Page = the page he began on, minus any Front matter), and a read with no Started row counts its first update as 0 (2026-12-09; see `sync/README.md`, *Derived start*).

Tapping a title opens a book card. Its details come from an attached snapshot, `data/out/ds/book_cards.json` (every Book with a Read: authors, year, pages, form, genres, lists, editions), built by `python3 pipeline/book_cards.py` from `data/raw/`. After a fresh pull, rebuild it, upload it as an asset on that artifact and point the `book_cards` dataset at the new blob. Read history on the card is live.

## Goodreads sync

Dan marks books started, finished and page-by-page on Goodreads; the nightly job in `sync/` copies those events into Notion (the Reading log), creates and closes Reads from them, keeps the wishlist tagged, and asks a question in the Notion **Sync queue** for every uncertain case with the default already applied. Answers come by chat ("anything to resolve?", "confirm all", "N: Paper") or by ticking `Confirm` in Notion; the next run applies them. The dashboard's **Unconfirmed** tile counts the open questions (dataset `sync_queue`, from `python3 sync/goodreads_sync.py --export-queue data/out/sync_queue.json` before a refresh). Details and invariants: `sync/README.md`; the specification: `docs/SYNC_REVIEW.md`.

## Counting rules (short form; the runbook is authoritative)

- Read = Outcome Finished. DNF never counts. "Books read" = distinct works; "reads" = events.
- Pages per read = Pages read if filled, else the largest linked-edition page count, else the Book's, else 0.
- Owned now = Owned ✓ and no Disposed date. Editions are copies, never books.
- Status precedence: Reading > Read > Abandoned > Unread (owned) > Previously owned > Wishlist.
- Classic = Greek and Roman antiquity to Augustine; Canonical work = other pre-1970 canon plus four exceptions; canon tags always sit beside content genres.

## Data caveats

- Dates estimated is ✓ on 229 of 230 finished reads: no per-read reading speed exists; pace is pages per calendar day.
- Acquired dates exist for Kindle copies only; 52 share 2023-11-15.
- 43 Books have no page count; 7 have no genre; genre tags on 925 of 1,064 books are Claude's (Genre auto ✓).
- History starts Aug 2021.

## Roadmap (ask for any of these)

- Scheduled refresh of the dashboard (weekly pull + republish): pipeline ready and the routine designed in `docs/REFRESH.md`; waiting on cadence, environment and connector confirmation before it is created.
- Logging reads and purchases by chat (the `reading` skill already does this against Notion); Goodreads events arrive by the nightly sync.
- Goodreads features still missing: ratings/reviews per read (Read Notes exists), reading challenges and yearly goals, shelves beyond Lists, a "what to read next" view ranked by list membership, era and length.
- Per-read reading speed from the Reading log's progress rows (the sync now records real Started dates and page-by-page progress going forward).
- Covers (Books.Cover via Open Library by ISBN).
