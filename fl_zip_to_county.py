"""
Florida ZIP code -> DOR county number (CO_NO) crosswalk.

PLACEHOLDER -- not yet populated. Meant to be built from the completed FL
statewide export itself (every row in exports/FL.sqlite already carries both
its real zip_code and the CO_NO its county task fetched it under, so this is
just a group-by over that data), not a live ArcGIS crawl: a returnDistinctValues
query per county was tried first and confirmed to fail with the exact same
"Cannot perform query" error as any other feature-materializing query against a
structurally broken county (Broward, Miami-Dade, Palm Beach confirmed -- see the
big comment above fetch_fl_statewide_county_parcels in roof_lead_finder.py), so
it can't be trusted to produce a complete crosswalk either.

Used only by fetch_fl_statewide_parcels for a single-ZIP interactive lookup --
one live-search code path in run_search, not the bundled per-state database the
GUI actually ships and queries locally (the bulk per-state export in
export_state_data.py iterates every county directly via FL_COUNTY_NUMBERS and
never needs this). Until this is populated, that one interactive path returns no
results for any FL ZIP; it doesn't affect the bundled FL.sqlite data at all.
"""

FL_ZIP_TO_COUNTY: dict[str, int] = {}
