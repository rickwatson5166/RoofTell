"""
Rooftell -- local data layer for the desktop GUI (rooftell_gui.py).

Every search here runs against the per-state SQLite snapshot files produced
by export_state_data.py, already sitting on the user's disk after a
one-time purchase/download -- never a live government-data API call, so a
search costs nothing and needs no internet beyond the small lookup below.
This is what makes the one-time-purchase (no subscription) pricing work:
the company never pays per search, and neither does the user after buying
a state once.

The only network calls this module makes are the free, instant location
lookups rooftell_gui.py's PREVIOUS live-search version already used (ZIP ->
city/state, "City, ST" -> its ZIP list, a street address -> lat/lon/ZIP) --
turning what the user typed into (a) which state's local file to open and
(b) a ZIP list / center point to filter it by. The lead DATA itself always
comes from the local file, never a live permit/parcel API call.
"""
from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from datetime import date
from pathlib import Path

import roof_lead_finder as rlf

DEFAULT_DATA_DIR = Path.home() / "Rooftell" / "data"

# Display/export safety cap, not a data limit -- a whole-state browse with no
# zip/radius scoping at all could otherwise hand back well over a million
# rows (confirmed: Texas alone exports 1.3M+). Narrow the search to see more.
MAX_RESULTS = 5000


class LocalDataError(Exception):
    """A problem with the request itself (not a bug) -- shown to the user as-is."""


def installed_states(data_dir: Path = DEFAULT_DATA_DIR) -> list[str]:
    """Every state whose .sqlite file is present in the data directory. This
    file's presence IS the entitlement check for now -- there's no license-
    key gating yet (see INSTALLER.md's open-items list)."""
    if not data_dir.exists():
        return []
    return sorted(p.stem.upper() for p in data_dir.glob("*.sqlite"))


def install_state_file(src_path: Path, data_dir: Path = DEFAULT_DATA_DIR) -> str:
    """Copies a downloaded state .sqlite file into the app's data directory.
    Validates it's a real Rooftell export (has the expected table/columns)
    before accepting it, so a wrong file fails loudly here instead of
    quietly breaking a later search."""
    import shutil

    state = src_path.stem.upper()
    if not (len(state) == 2 and state.isalpha()):
        raise LocalDataError(
            f"{src_path.name!r} doesn't look like a Rooftell state data file "
            f"(expected a name like 'CO.sqlite')."
        )
    conn = sqlite3.connect(src_path)
    try:
        conn.execute("SELECT address, zip_code, confidence, roofing_material FROM leads LIMIT 1")
    except sqlite3.Error as e:
        raise LocalDataError(f"{src_path.name!r} doesn't look like a valid Rooftell data file ({e}).")
    finally:
        conn.close()

    data_dir.mkdir(parents=True, exist_ok=True)
    dest = data_dir / f"{state}.sqlite"
    if src_path.resolve() != dest.resolve():
        shutil.copy2(src_path, dest)
    return state


def _age_years(row: sqlite3.Row, today: date) -> int:
    """The whole point of storing a raw date/year instead of a baked-in age:
    this is correct for TODAY no matter how long ago the file was generated
    or downloaded."""
    if row["last_permit_date"]:
        try:
            permit_date = date.fromisoformat(row["last_permit_date"][:10])
            return int((today - permit_date).days / 365.25)
        except ValueError:
            pass
    if row["year_built"] is not None:
        return today.year - row["year_built"]
    return 0


def _row_to_lead(row: sqlite3.Row, today: date) -> dict:
    """Matches the exact shape index.html's JS already expects from a lead --
    the same keys the old live engine.run_search() used to hand it, so the
    front-end needed zero changes for this local-data rewrite."""
    return {
        "address": row["address"],
        "zip_code": row["zip_code"],
        "latitude": row["latitude"],
        "longitude": row["longitude"],
        "confidence": row["confidence"],
        "estimated_roof_age_years": _age_years(row, today),
        "roofing_material": row["roofing_material"] or "Unknown",
        "reasoning": row["reasoning"],
        "source_dataset": row["source_dataset"],
        "state": row["state"],
    }


@dataclass
class _Resolved:
    state: str
    zips: list[str] | None
    label: str


def _resolve(mode: str, query: str) -> tuple[_Resolved, "rlf.GeocodedAddress | None"]:
    """Turns what the user typed into (state, zip list to match) -- the same
    free lookups the CLI's run_search() already uses for the live path,
    just stopping short of ever fetching live lead data. Returns the
    geocoded address too (address mode only) since _finish_search-equivalent
    radius logic below needs its lat/lon."""
    query = query.strip()
    if mode == "zip":
        if not (query.isdigit() and len(query) == 5):
            raise LocalDataError(f"{query!r} isn't a 5-digit ZIP code.")
        try:
            city, state = rlf.resolve_location(query)
        except ValueError as e:
            raise LocalDataError(str(e))
        return _Resolved(state=state, zips=[query], label=f"ZIP {query}"), None
    elif mode == "town":
        try:
            city, state = rlf.resolve_location(query)
        except ValueError as e:
            raise LocalDataError(str(e))
        zips = rlf.get_zips_for_city(city, state)
        return _Resolved(state=state, zips=zips or None, label=f"{city}, {state}"), None
    elif mode == "address":
        geocoded = rlf.geocode_address(query)
        if not geocoded:
            raise LocalDataError(f"Couldn't geocode {query!r} -- check the spelling/format "
                                  f"(e.g. '123 Main St, Springfield, IL').")
        zips = [geocoded.zip_code] if geocoded.zip_code else None
        return _Resolved(state=geocoded.state, zips=zips, label=geocoded.matched_address), geocoded
    else:
        raise LocalDataError(f"Unknown search mode {mode!r}.")


@dataclass
class SearchOutcome:
    leads: list[dict]
    total_before_cap: int
    state: str
    coverage_note: str | None = None


def search(mode: str, query: str, min_age_years: float, include_medium: bool = False,
           radius_center_address: str | None = None, radius_miles: float | None = None,
           data_dir: Path = DEFAULT_DATA_DIR) -> SearchOutcome:
    """The one entry point rooftell_gui.py's Api.search() calls. Mirrors
    run_search()'s/`_finish_search`'s radius semantics exactly: a radius
    filter only ever applies when an explicit `radius_center_address` is
    given, OR `mode == "address"` (then the searched address is its own
    center) -- a ZIP/town search with no separate center address given
    simply isn't radius-filtered, same as the live CLI/GUI always worked
    (the front-end's own JS already blocks that combination before it gets
    here, but this mirrors the rule rather than assuming the caller did)."""
    location, entry_geocode = _resolve(mode, query)
    state = location.state.strip().upper()
    path = data_dir / f"{state}.sqlite"
    if not path.exists():
        installed = installed_states(data_dir)
        raise LocalDataError(
            f"{location.label} is in {state}, but no local data file for {state} is installed yet."
            + (f" Installed: {', '.join(installed)}." if installed else " No states installed yet.")
        )

    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    try:
        clauses = ["state = ?"]
        params: list = [state]
        if not include_medium:
            clauses.append("confidence = 'high'")
        if location.zips:
            placeholders = ",".join("?" for _ in location.zips)
            clauses.append(f"zip_code IN ({placeholders})")
            params.extend(location.zips)
        where = " AND ".join(clauses)
        rows = conn.execute(f"SELECT * FROM leads WHERE {where}", params).fetchall()
    finally:
        conn.close()

    today = date.today()
    leads = [_row_to_lead(r, today) for r in rows]
    leads = [l for l in leads if l["estimated_roof_age_years"] >= min_age_years]

    radius_center = None
    if radius_center_address:
        radius_center = rlf.geocode_address(radius_center_address)
        if not radius_center:
            raise LocalDataError(f"Could not geocode center address {radius_center_address!r} "
                                  f"-- check spelling/format.")
    elif mode == "address":
        radius_center = entry_geocode

    coverage_note = None
    if radius_center and radius_miles:
        with_coords = [l for l in leads if l["latitude"] is not None and l["longitude"] is not None]
        skipped = len(leads) - len(with_coords)
        kept = []
        for l in with_coords:
            dist = rlf.haversine_miles(radius_center.latitude, radius_center.longitude,
                                        l["latitude"], l["longitude"])
            if dist <= radius_miles:
                l["distance_miles"] = round(dist, 2)
                kept.append(l)
        leads = kept
        leads.sort(key=lambda l: l["distance_miles"])
        if skipped:
            coverage_note = (
                f"{skipped} nearby lead(s) had no coordinates on file and couldn't be checked "
                f"against the {radius_miles:g}-mile radius -- excluded here, not silently kept."
            )
    else:
        leads.sort(key=lambda l: l["estimated_roof_age_years"], reverse=True)

    total = len(leads)
    return SearchOutcome(leads=leads[:MAX_RESULTS], total_before_cap=total, state=state,
                          coverage_note=coverage_note)


def export_csv(leads: list[dict], path: Path) -> None:
    import csv

    if not leads:
        return
    with open(path, "w", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=list(leads[0].keys()))
        writer.writeheader()
        writer.writerows(leads)
