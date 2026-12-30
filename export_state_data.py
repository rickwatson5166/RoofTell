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
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import date
from pathlib import Path

import roof_lead_finder as rlf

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


def _fetch_one_source(state: str, source, is_permit: bool, log) -> tuple[str, list[tuple], None]:
    """Runs in a worker thread -- fetches one source and returns its rows, ready
    to insert. No DB access happens here; writing is serialized in the main
    thread per state (see export_states) since SQLite doesn't handle concurrent
    writers from multiple threads safely. The trailing None matches _fetch_fl_county's
    3-tuple shape (state, rows, fl_progress_meta) so export_states can handle both
    uniformly without caring which kind of task it is."""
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
        return state, [], None
    log(f"[{state}] {source.name}: {len(rows)} leads")
    return state, rows, None


def _fl_attrs_to_rows(records: list[dict]) -> list[tuple]:
    """Converts raw FL cadastral attribute dicts into leads-table row tuples.
    Shared by _fetch_fl_county's normal-path return and its on_batch_done
    callback (see _fetch_fl_county) so both go through the identical
    conversion/filtering (fl_parcel_to_lead) and row shape."""
    rows = []
    for attrs in records:
        lead = rlf.fl_parcel_to_lead(attrs, EXPORT_MIN_AGE_FLOOR_YEARS)
        if not lead:
            continue
        year_built = date.today().year - lead["estimated_roof_age_years"]
        rows.append((lead["address"], _lead_zip(lead), lead.get("latitude"), lead.get("longitude"),
                     lead["confidence"], None, year_built, lead.get("roofing_material"),
                     lead["reasoning"], lead["source_dataset"], "FL"))
    return rows


def _fetch_fl_county(co_no: int, log, conn: sqlite3.Connection,
                      lock: threading.Lock) -> tuple[str, list[tuple], tuple[int, bool]]:
    """Runs in a worker thread -- fetches one Florida county's (by DOR CO_NO, not a
    ZIP -- see fetch_fl_statewide_county_parcels) statewide-parcel-fallback leads,
    converts them, and tags each with its OWN real ZIP code read out of the row
    data (never a query filter -- PHY_ZIPCD can't be filtered on at all anymore,
    see the big comment in roof_lead_finder.py). Florida has no per-city ArcGIS
    source in ARCGIS_PERMIT_SOURCES/ARCGIS_PARCEL_SOURCES by design (its single
    statewide cadastral layer already covers every county), so a full-state export
    needs one task per county in FL_COUNTY_NUMBERS instead of one task per
    registered source. Retrying at the page level (same offset, not a full restart
    of the county) already happens inside fetch_fl_statewide_county_parcels itself,
    since an occasional single page still comes back with the old PHY_ZIPCD-style
    400 error even on an otherwise-working county (seen live: counties 14 and 16
    each hit this once) -- so there's no need for an extra outer retry loop here.

    The returned (co_no, success) tuple is for resume tracking in export_states:
    `success` is whether fetch_fl_statewide_county_parcels reports `complete` --
    i.e. every page was actually accounted for, not a partial result from giving
    up early. export_states only marks a county done in fl_export_progress when
    this is True, so an incomplete fetch gets retried on the next run instead of
    silently being treated as the whole county.

    conn/lock make the slow OBJECTID-fallback path (see
    fetch_fl_statewide_county_parcels) resumable at the BATCH level, not just the
    whole-county level fl_export_progress already covers: each successful batch's
    rows are written straight to conn (under lock, since many counties' callbacks
    can fire concurrently on this same connection) the moment it succeeds, via
    on_batch_done below, and its index recorded in fl_fallback_batches. This was
    added after confirming live that, for the biggest counties (Broward alone is
    ~1900 batches), the export process routinely gets killed (2-hour background
    limit) long before a single one of them finishes its fallback -- and without
    this, every restart threw the entire thing away and started that county's
    fallback over from batch 0, so several full export windows in a row finished
    zero new counties even though real (but previously-discarded) work was
    happening the whole time."""
    cutoff_year = date.today().year - EXPORT_MIN_AGE_FLOOR_YEARS
    with lock:
        # conn is shared across every FL county's worker thread (both this read and
        # on_batch_done's writes below) -- every touch of it must go through this
        # same lock, or two threads can hit the single underlying sqlite3.Connection
        # object at once.
        already_done_batches = {r[0] for r in conn.execute(
            "SELECT batch_index FROM fl_fallback_batches WHERE co_no = ?", (co_no,))}

    def on_batch_done(batch_index: int, batch_attrs: list[dict]) -> None:
        batch_rows = _fl_attrs_to_rows(batch_attrs)
        with lock:
            if batch_rows:
                conn.executemany(
                    "INSERT INTO leads (address, zip_code, latitude, longitude, confidence, "
                    "last_permit_date, year_built, roofing_material, reasoning, source_dataset, state) "
                    "VALUES (?,?,?,?,?,?,?,?,?,?,?)", batch_rows)
            conn.execute(
                "INSERT OR IGNORE INTO fl_fallback_batches (co_no, batch_index) VALUES (?, ?)",
                (co_no, batch_index))
            conn.commit()

    try:
        # Real request concurrency to this layer is capped inside
        # fetch_fl_statewide_county_parcels itself (_FL_REQUEST_LIMIT in
        # roof_lead_finder.py), not here -- it has to be, since that function's own
        # OBJECTID-fallback path spawns its own internal batch concurrency for a
        # single county, so gating at "one call per county" like this used to would
        # either double-limit or risk exceeding the real cap once nested.
        records, complete = rlf.fetch_fl_statewide_county_parcels(
            co_no, cutoff_year, already_done_batches=already_done_batches,
            on_batch_done=on_batch_done)
    except Exception as e:
        log(f"[FL] county {co_no} FAILED: {e!r}")
        records, complete = [], False
    # records only ever holds normal-path (non-fallback) rows now -- anything
    # fetched via the OBJECTID fallback was already written to conn above, batch
    # by batch, as it completed.
    rows = _fl_attrs_to_rows(records)
    log(f"[FL] county {co_no}: {len(rows)} leads this call{'' if complete else ' (INCOMPLETE -- will retry next run)'}")
    return "FL", rows, (co_no, complete)


def export_states(states: list[str], out_dir: Path, log=print) -> dict[str, int]:
    states = [s.strip().upper() for s in states]
    out_dir.mkdir(parents=True, exist_ok=True)

    # DB connections/locks are opened up front, before building futures_specs
    # below -- FL's per-county tasks now need conn/lock themselves (for the
    # OBJECTID-fallback batch checkpointing in _fetch_fl_county), not just the
    # main result loop at the bottom of this function.
    conns = {}
    locks = {}
    fl_resume_skip: set[int] = set()
    for state in states:
        conn = sqlite3.connect(out_dir / f"{state}.sqlite", check_same_thread=False)
        conn.executescript(SCHEMA)
        if state == "FL":
            conn.execute("CREATE TABLE IF NOT EXISTS fl_export_progress (co_no INTEGER PRIMARY KEY)")
            conn.execute("CREATE TABLE IF NOT EXISTS fl_fallback_batches "
                         "(co_no INTEGER, batch_index INTEGER, PRIMARY KEY (co_no, batch_index))")
            fl_resume_skip = {r[0] for r in conn.execute("SELECT co_no FROM fl_export_progress")}
        if not (state == "FL" and fl_resume_skip):
            # Fresh start, same as every other state -- except a resumed FL run,
            # which must keep the rows already captured in an earlier, interrupted
            # run (see fl_export_progress/fl_fallback_batches) rather than wiping
            # them again.
            conn.execute("DELETE FROM leads WHERE state = ?", (state,))
            if state == "FL":
                conn.execute("DELETE FROM fl_export_progress")
                conn.execute("DELETE FROM fl_fallback_batches")
        conn.commit()
        conns[state] = conn
        locks[state] = threading.Lock()

    futures_specs = []  # (state, fn, args) -- submitted to the shared worker pool below
    for state in states:
        if state == "FL":
            if fl_resume_skip:
                log(f"[FL] resuming: {len(fl_resume_skip)} of {len(rlf.FL_COUNTY_NUMBERS)} "
                    f"county(ies) already captured in a prior run, skipping those and fetching the rest.")
            for co_no in rlf.FL_COUNTY_NUMBERS:
                if co_no in fl_resume_skip:
                    continue
                futures_specs.append((state, _fetch_fl_county, (co_no, log, conns["FL"], locks["FL"])))
            continue
        for src in rlf.ARCGIS_PERMIT_SOURCES:
            if src.state == state:
                futures_specs.append((state, _fetch_one_source, (state, src, True, log)))
        for src in rlf.ARCGIS_PARCEL_SOURCES:
            if src.state == state:
                futures_specs.append((state, _fetch_one_source, (state, src, False, log)))
    if not futures_specs:
        for conn in conns.values():
            conn.close()
        if fl_resume_skip:
            log(f"[FL] all {len(rlf.FL_COUNTY_NUMBERS)} counties already captured in a prior "
                f"run -- nothing left to fetch.")
        else:
            log(f"No hand-built ArcGIS source registered for any of {states}.")
        return {s: 0 for s in states}

    log(f"Fetching {len(futures_specs)} source(s)/count(y/ies) across {len(states)} state(s) "
        f"with {MAX_WORKERS} workers...")

    totals = {s: 0 for s in states}
    with ThreadPoolExecutor(max_workers=MAX_WORKERS) as ex:
        futures = {ex.submit(fn, *args): state for state, fn, args in futures_specs}
        for fut in as_completed(futures):
            state, rows, fl_progress = fut.result()
            with locks[state]:
                if rows:
                    conns[state].executemany(
                        "INSERT INTO leads (address, zip_code, latitude, longitude, confidence, "
                        "last_permit_date, year_built, roofing_material, reasoning, source_dataset, state) "
                        "VALUES (?,?,?,?,?,?,?,?,?,?,?)", rows)
                if fl_progress is not None:
                    co_no, success = fl_progress
                    if success:
                        conns[state].execute(
                            "INSERT OR IGNORE INTO fl_export_progress (co_no) VALUES (?)", (co_no,))
                if rows or fl_progress is not None:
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
