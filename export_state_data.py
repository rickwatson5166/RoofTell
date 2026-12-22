#!/usr/bin/env python3
"""
Rooftell -- state data exporter

Snapshots every hand-built ArcGIS permit + parcel source for a set of states
into one local SQLite file per state, for the one-time-purchase/no-live-API
product model: a customer downloads this file once, and every search after
that runs entirely offline against it.

Deliberately stores the raw underlying fact (the actual permit date, or the
property's year built) rather than a baked-in "years old" number -- age is
just today's year minus that fact, so the eventual app can compute it live
off the current date with zero data staleness, instead of every exported
file slowly drifting wrong the day after it's generated.

Fetches every source concurrently (each is an independent, unrelated ArcGIS
endpoint, so this is almost entirely network-wait time, not CPU) -- running
them one at a time was tried first and would have taken hours for the
larger counties (Fort Worth alone is ~780K total rows); this cuts real
wall-clock time down to roughly the slowest single source, not the sum of
all of them.

Usage:
    python3 export_state_data.py CO [--out exports/CO.sqlite]
    python3 export_state_data.py --all-strong-tier
"""
import argparse
import re
import sqlite3
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import date
from pathlib import Path

import roof_lead_finder as rlf
from fl_zip_codes import FL_ZIP_CODES

# Last-resort fallback for the rare lead whose source has no dedicated zip field
# at all (so rlf.extract_raw_zip legitimately returned None) but whose combined
# 'address' string happens to end in one anyway -- costs nothing to also try.
_ADDRESS_TAIL_ZIP_RE = re.compile(r"\b(\d{5})(?:-\d{4})?\s*$")

# Large enough that no real source's own page count ever exercises the cap --
# the fetch functions already stop on their own once a source runs out of
# rows (exceededTransferLimit goes false) or a page comes back empty, so an
# oversized max_pages here is free headroom, not a risk. The CLI's own
# smaller defaults are tuned for interactive speed, not a one-time full
# export, so they're intentionally not reused here.
EXPORT_MAX_PAGES_PERMIT = 2000
EXPORT_MAX_PAGES_PARCEL = 2000

# A roof permitted last month will never be a usable lead -- this floor just skips
# fetching/storing rows too fresh to ever matter, without baking in a final age
# (last_permit_date/year_built are still stored raw, so real age is still computed
# live off today's date, same as everything older than this floor).
EXPORT_MIN_AGE_FLOOR_YEARS = 3

# How many sources to fetch at once across the whole run, not per state -- each
# is a different, unrelated ArcGIS host, so this is just concurrent network
# waits, not a load concern for any single government service.
MAX_WORKERS = 16

SCHEMA = """
CREATE TABLE IF NOT EXISTS leads (
    address TEXT NOT NULL,
    zip_code TEXT,                     -- 5-digit ZIP, from the source's own field when it has one
                                        -- (see rlf.extract_raw_zip); NULL when no source really has
                                        -- it for this row, never a guess.
    latitude REAL,
    longitude REAL,
    confidence TEXT NOT NULL,          -- 'high' (real permit) or 'medium' (assessor year-built only)
    last_permit_date TEXT,             -- the raw permit date string, high-confidence leads only
    year_built INTEGER,                -- the raw assessor year, medium-confidence leads only
    roofing_material TEXT,             -- classify_material's result; 'Unknown' for parcel leads
    reasoning TEXT NOT NULL,
    source_dataset TEXT NOT NULL,
    state TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_leads_state ON leads(state);
CREATE INDEX IF NOT EXISTS idx_leads_zip ON leads(zip_code);
"""


def _lead_zip(lead: dict) -> str | None:
    z = lead.get("zip")
    if z:
        return z
    m = _ADDRESS_TAIL_ZIP_RE.search(lead.get("address") or "")
    return m.group(1) if m else None

STRONG_TIER_STATES = ["SD", "KS", "OH", "PA", "CO", "NC", "WA", "TX", "MT", "FL"]


def _fetch_one_source(state: str, source, is_permit: bool, log) -> tuple[str, list[tuple]]:
    """Runs in a worker thread -- fetches one source and returns its rows, ready
    to insert. No DB access happens here; writing is serialized in the main
    thread per state (see export_states) since SQLite doesn't handle concurrent
    writers from multiple threads safely."""
    kind = "permits" if is_permit else "parcels"
    log(f"[{state}] fetching {kind}: {source.name} ...")
    try:
        if is_permit:
            leads = rlf.fetch_arcgis_permits(source, min_age_years=EXPORT_MIN_AGE_FLOOR_YEARS,
                                              max_pages=EXPORT_MAX_PAGES_PERMIT)
            rows = [(l["address"], _lead_zip(l), l.get("latitude"), l.get("longitude"), l["confidence"],
                     l.get("last_known_roof_permit_date") or None, None, l.get("roofing_material"),
                     l["reasoning"], l["source_dataset"], state) for l in leads]
        else:
            leads = rlf.fetch_arcgis_parcel_leads(source, min_age_years=EXPORT_MIN_AGE_FLOOR_YEARS,
                                                   max_pages=EXPORT_MAX_PAGES_PARCEL)
            rows = []
            for l in leads:
                # The parcel path never puts year_built in the dict directly (see
                # _arcgis_parcel_to_lead) -- but age_years = today.year - year_built is
                # exact (both are whole years), so it's recoverable without re-deriving
                # from attrs.
                year_built = date.today().year - l["estimated_roof_age_years"]
                rows.append((l["address"], _lead_zip(l), l.get("latitude"), l.get("longitude"), l["confidence"],
                             None, year_built, l.get("roofing_material"),
                             l["reasoning"], l["source_dataset"], state))
    except Exception as e:
        log(f"[{state}] {source.name} FAILED: {e!r} -- skipping this source for this run.")
        return state, []
    log(f"[{state}] {source.name}: {len(rows)} leads")
    return state, rows


# This layer's PHY_ZIPCD queries are confirmed live to be flaky in two different
# ways -- a slow genuine full-table scan that sometimes times out, and (seen while
# wiring up this export) a fast "Cannot perform query" 400 for a ZIP that has real
# data and succeeds moments later on retry -- so a single empty result from one
# attempt isn't trustworthy enough to record as "this ZIP has zero leads." A few
# retries, spaced out, costs nothing on a genuinely empty ZIP and recovers most of
# the flaky ones; EXPORT_FL_ZIP_RETRIES is how many extra attempts after the first.
EXPORT_FL_ZIP_RETRIES = 3
EXPORT_FL_ZIP_RETRY_DELAY_SECONDS = 5

# MAX_WORKERS (16) is tuned for the normal case -- every task hitting a different,
# unrelated host -- but every FL task hits this SAME single layer, so it's capped
# separately. Live-tested directly with curl (zero concurrency, fully serial) during
# a bad patch and found every query -- regardless of ZIP -- took ~55s and failed the
# same way, confirming the remote service's own slowness isn't caused by our
# concurrency. But raising this to 10 crashed the run a different way: this
# session's own outbound proxy started refusing/dropping connections
# ("Unable to connect to proxy", bare resets -- see /root/.ccr/README.md's 429/503
# and "unexpected disconnect" sections) once too many were open at once. So the
# real ceiling isn't the remote service, it's our own proxy's concurrent-connection
# limit -- keep this modest.
_fl_concurrency_limit = threading.Semaphore(6)


def _fetch_fl_zip(zip_code: str, log) -> tuple[str, list[tuple]]:
    """Runs in a worker thread -- fetches one Florida ZIP's statewide-parcel-
    fallback leads via the same public entry point a live Florida search uses
    (fetch_fl_statewide_leads). Florida has no per-city ArcGIS source in
    ARCGIS_PERMIT_SOURCES/ARCGIS_PARCEL_SOURCES by design (its single statewide
    cadastral layer already covers every city -- see fetch_fl_statewide_parcels),
    but that layer can only be queried one ZIP at a time, so a full-state export
    needs one task per ZIP in FL_ZIP_CODES instead of one task per registered
    source."""
    leads = []
    with _fl_concurrency_limit:
        for attempt in range(1 + EXPORT_FL_ZIP_RETRIES):
            try:
                leads = rlf.fetch_fl_statewide_leads(zip_code, min_age_years=EXPORT_MIN_AGE_FLOOR_YEARS)
            except Exception as e:
                log(f"[FL] zip {zip_code} attempt {attempt + 1} FAILED: {e!r}")
                leads = []
            if leads:
                break
            if attempt < EXPORT_FL_ZIP_RETRIES:
                time.sleep(EXPORT_FL_ZIP_RETRY_DELAY_SECONDS)
    rows = []
    for l in leads:
        year_built = date.today().year - l["estimated_roof_age_years"]
        rows.append((l["address"], _lead_zip(l), l.get("latitude"), l.get("longitude"), l["confidence"],
                     None, year_built, l.get("roofing_material"),
                     l["reasoning"], l["source_dataset"], "FL"))
    if rows:
        log(f"[FL] zip {zip_code}: {len(rows)} leads")
    return "FL", rows


def _fl_zips_already_captured(out_dir: Path) -> set[str]:
    """Reads back which ZIPs already have at least one lead in an existing FL.sqlite
    from a prior (interrupted) run -- used so re-running the export resumes instead
    of re-fetching ZIPs already done. The live FL source this drives is slow and
    flaky enough (see _fetch_fl_zip) that a full 1,013-ZIP sweep can take several
    runs to finish; without this, each re-run would wipe and redo all the earlier
    work. A legitimately-empty ZIP leaves no row and so isn't recorded as done --
    it'll just be retried again next run too, which only costs one extra request,
    not a correctness problem."""
    db_path = out_dir / "FL.sqlite"
    if not db_path.exists():
        return set()
    try:
        conn = sqlite3.connect(db_path)
        rows = conn.execute("SELECT DISTINCT zip_code FROM leads WHERE state = 'FL' "
                             "AND zip_code IS NOT NULL").fetchall()
        conn.close()
        return {r[0] for r in rows}
    except sqlite3.DatabaseError:
        return set()


def export_states(states: list[str], out_dir: Path, log=print) -> dict[str, int]:
    states = [s.strip().upper() for s in states]
    futures_specs = []  # (state, fn, args) -- submitted to the shared worker pool below
    fl_resume_skip: set[str] = set()
    for state in states:
        if state == "FL":
            fl_resume_skip = _fl_zips_already_captured(out_dir)
            if fl_resume_skip:
                log(f"[FL] resuming: {len(fl_resume_skip)} ZIP(s) already captured in a prior "
                    f"run, skipping those and fetching the rest.")
            for zip_code in FL_ZIP_CODES:
                if zip_code in fl_resume_skip:
                    continue
                futures_specs.append((state, _fetch_fl_zip, (zip_code, log)))
            continue
        for src in rlf.ARCGIS_PERMIT_SOURCES:
            if src.state == state:
                futures_specs.append((state, _fetch_one_source, (state, src, True, log)))
        for src in rlf.ARCGIS_PARCEL_SOURCES:
            if src.state == state:
                futures_specs.append((state, _fetch_one_source, (state, src, False, log)))
    if not futures_specs:
        if fl_resume_skip:
            log(f"[FL] all {len(FL_ZIP_CODES)} ZIPs already captured in a prior run -- nothing left to fetch.")
        else:
            log(f"No hand-built ArcGIS source registered for any of {states}.")
        return {s: 0 for s in states}

    log(f"Fetching {len(futures_specs)} source(s)/zip(s) across {len(states)} state(s) "
        f"with {MAX_WORKERS} workers...")

    out_dir.mkdir(parents=True, exist_ok=True)
    conns = {}
    locks = {}
    for state in states:
        conn = sqlite3.connect(out_dir / f"{state}.sqlite", check_same_thread=False)
        conn.executescript(SCHEMA)
        if not (state == "FL" and fl_resume_skip):
            # Fresh start, same as every other state -- except a resumed FL run,
            # which must keep the rows already captured in an earlier, interrupted
            # run (see _fl_zips_already_captured) rather than wiping them again.
            conn.execute("DELETE FROM leads WHERE state = ?", (state,))
        conn.commit()
        conns[state] = conn
        locks[state] = threading.Lock()

    totals = {s: 0 for s in states}
    with ThreadPoolExecutor(max_workers=MAX_WORKERS) as ex:
        futures = {ex.submit(fn, *args): state for state, fn, args in futures_specs}
        for fut in as_completed(futures):
            state, rows = fut.result()
            if not rows:
                continue
            with locks[state]:
                conns[state].executemany(
                    "INSERT INTO leads (address, zip_code, latitude, longitude, confidence, "
                    "last_permit_date, year_built, roofing_material, reasoning, source_dataset, state) "
                    "VALUES (?,?,?,?,?,?,?,?,?,?,?)", rows)
                conns[state].commit()
            totals[state] += len(rows)

    for conn in conns.values():
        conn.close()
    for state, n in totals.items():
        log(f"[{state}] done: {n} total leads written to {out_dir / f'{state}.sqlite'}")
    return totals


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("state", nargs="?", help="Two-letter state abbreviation (e.g. CO)")
    ap.add_argument("--out-dir", default="exports", help="Output directory (default: exports/)")
    ap.add_argument("--all-strong-tier", action="store_true",
                     help=f"Export every state in the current launch-ready tier: {STRONG_TIER_STATES}")
    args = ap.parse_args()

    out_dir = Path(args.out_dir)
    if args.all_strong_tier:
        results = export_states(STRONG_TIER_STATES, out_dir)
    elif args.state:
        results = export_states([args.state], out_dir)
    else:
        ap.error("Provide a state abbreviation, or --all-strong-tier.")
        return

    print("\n--- summary ---")
    for state, n in results.items():
        print(f"{state}: {n} leads")


if __name__ == "__main__":
    main()
