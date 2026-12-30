#!/usr/bin/env python3
"""
Rooftell -- Nationwide Roof Age Locator
----------------------------------------
Enter a ZIP code, town, or street address, and this searches public
Socrata open-data building-permit datasets (plus, optionally, property/
assessor parcel datasets) for roofing history in that area, computes how
old each property's roof is, and exports a lead list sorted by roof age
or by distance from a center point -- with each lead tagged to the right
rejuvenator formula (asphalt vs. EPDM/membrane) based on its recorded
roofing material.

IMPORTANT HONEST LIMITATION, read before trusting the output:
    Most municipal open-data permit datasets only go back 5-15 years.
    A property with NO roofing permit on record does NOT necessarily
    mean "original roof" -- it may just mean the last reroof happened
    before the dataset's digital records began. The base search gives
    you HIGH-CONFIDENCE leads (a roofing permit WAS found and is old);
    --with-parcels adds MEDIUM-CONFIDENCE leads (no permit found, but the
    property is old enough that one should have shown up by now and
    didn't) by cross-referencing a property/assessor dataset. Read the
    README before relying on either.

Usage:
    pip install requests

    python3 roof_lead_finder.py --zip 02139
    python3 roof_lead_finder.py --town "Cambridge, MA" --min-age 15 --output leads.csv
    python3 roof_lead_finder.py --zip 02139 --list-datasets    # just see what's available, don't query yet
    python3 roof_lead_finder.py --zip 02139 --with-parcels     # also find no-permit-but-overdue leads
    python3 roof_lead_finder.py --address "57 Hovey Ave, Cambridge, MA" --radius 0.5
    python3 roof_lead_finder.py --zip 02139 --interactive      # pick a result or address, set a radius
"""
from __future__ import annotations

import argparse
import csv
import json
import math
import re
import statistics
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field
from datetime import datetime, date, timedelta, timezone
from pathlib import Path
from typing import Any

import requests

from fl_zip_to_county import FL_ZIP_TO_COUNTY

MAPPING_CACHE_PATH = Path(__file__).parent / "confirmed_mappings.json"
SOCRATA_CATALOG_URL = "https://api.us.socrata.com/api/catalog/v1"

# Formula cross-reference: ties a dataset's reported roofing material
# straight back to which of our two rejuvenator formulas applies.
# ORDER MATTERS: exclusions (slate/tile/metal/wood) are checked BEFORE the
# generic "shingle" keyword, because "slate shingle" and "wood shingle"
# both contain "shingle" but are NOT asphalt-rejuvenation candidates.
ASPHALT_FORMULA = "Pine-Soy Asphalt Rejuvenating Oil v1"

MATERIAL_TO_FORMULA = {
    "slate": "Not covered by either formula -- not a candidate for oil rejuvenation",
    "tile": "Not covered by either formula -- not a candidate for oil rejuvenation",
    "metal": "Not covered by either formula -- different chemistry entirely",
    "wood": "Not covered by either formula -- not a candidate for oil rejuvenation",
    "slag": "Not covered by either formula -- not a candidate for oil rejuvenation",
    "asphalt": ASPHALT_FORMULA,
    "shingle": ASPHALT_FORMULA,  # generic fallback, checked after exclusions
    "membrane": "EPDM rubber roof treatment",
    "epdm": "EPDM rubber roof treatment",
    "rubber": "EPDM rubber roof treatment",
    "tpo": "EPDM/membrane-family treatment (verify material specifics)",
}

# Bonus refinement, not a guarantee: most permit/parcel datasets only record a
# generic "Asphalt Shingle"/"Shingle" material with no subtype at all. But some
# cities' free-text work-description fields DO spell out "3 tab" or
# "architectural" explicitly (confirmed against real Cambridge permit text) --
# this catches that when it's there and silently does nothing when it isn't,
# rather than guessing. 3-tab is thinner and shorter-lived than architectural
# (dimensional/laminate) shingle, which is why they get different lifespans.
THREE_TAB_KEYWORDS = ["3-tab", "3 tab", "three-tab", "three tab"]
ARCHITECTURAL_KEYWORDS = ["architectural", "dimensional", "laminate"]
THREE_TAB_LIFESPAN_YEARS = 18
ARCHITECTURAL_LIFESPAN_YEARS = 28


def detect_shingle_subtype(*texts: str | None) -> tuple[str, int] | None:
    """Scans the given text(s) for a more specific shingle subtype than the dataset's
    own material field provides. Work descriptions often mention BOTH an old and new
    subtype in one sentence (e.g. "strip 3 tab... install architectural") -- these
    consistently describe what's being removed before what's being installed, so
    when both appear, whichever is mentioned LAST wins, since that's the roof's
    current material going forward from this permit."""
    combined = " ".join(t for t in texts if t).lower()
    if not combined:
        return None
    last_tab_pos = max((combined.rfind(k) for k in THREE_TAB_KEYWORDS), default=-1)
    last_arch_pos = max((combined.rfind(k) for k in ARCHITECTURAL_KEYWORDS), default=-1)
    if last_tab_pos == -1 and last_arch_pos == -1:
        return None
    if last_arch_pos > last_tab_pos:
        return ("Architectural", ARCHITECTURAL_LIFESPAN_YEARS)
    return ("3-Tab", THREE_TAB_LIFESPAN_YEARS)

# Expected service life by material, in years -- used by the parcel cross-reference
# to compute when a roof built in a known year would first be DUE for replacement.
# These are deliberately conservative, rough industry-standard figures, not
# precision estimates -- the whole point is only to ask "should a reroof permit
# have shown up for this property by now, given when it was built."
MATERIAL_LIFESPAN_YEARS = {
    "slate": 75,
    "tile": 50,
    "metal": 40,
    "wood": 25,
    "membrane": 25,
    "epdm": 25,
    "rubber": 25,
    "tpo": 20,
    "asphalt": 20,
    "shingle": 20,
}
DEFAULT_LIFESPAN_YEARS = 20  # asphalt shingle is the most common residential material


def expected_lifespan_years(raw_material: str | None) -> int:
    if not raw_material:
        return DEFAULT_LIFESPAN_YEARS
    raw_lower = raw_material.lower()
    for keyword, years in MATERIAL_LIFESPAN_YEARS.items():
        if keyword in raw_lower:
            return years
    return DEFAULT_LIFESPAN_YEARS


def normalize_address(addr: str) -> str:
    """Normalizes an address for cross-dataset matching between a permit dataset and
    a parcel dataset, which format addresses differently. Deliberately aggressive and
    lossy -- this is a best-effort join key, not a precise one. Known limitation: two
    genuinely different addresses that happen to normalize the same way would be
    wrongly treated as a match; this trades a small amount of precision for being
    usable across arbitrary city address formats at all."""
    addr = addr.upper()
    addr = re.sub(r"[.,#]", "", addr)
    addr = re.sub(r"\bUNIT\s+\S+", "", addr)  # a roof permit covers the whole building,
    addr = re.sub(r"\bAPT\s+\S+", "", addr)   # not a specific unit -- strip unit suffixes
    suffix_map = {
        r"\bSTREET\b": "ST", r"\bAVENUE\b": "AVE", r"\bROAD\b": "RD", r"\bDRIVE\b": "DR",
        r"\bLANE\b": "LN", r"\bPLACE\b": "PL", r"\bCOURT\b": "CT", r"\bBOULEVARD\b": "BLVD",
        r"\bSQUARE\b": "SQ", r"\bTERRACE\b": "TER",
    }
    for pattern, repl in suffix_map.items():
        addr = re.sub(pattern, repl, addr)
    addr = addr.split(",")[0]  # drop city/state/zip if present, keep just the street address
    return re.sub(r"\s+", " ", addr).strip()

# Candidate field-name substrings, checked in priority order, for each
# concept we need. Socrata field names vary a lot between cities even
# though the platform is the same.
ADDRESS_FIELD_CANDIDATES = ["full_address", "address", "location_address", "site_address", "property_address",
                             "permit_location", "original_address1"]
ADDRESS_COMPONENT_CANDIDATES = {
    "number": ["address_start", "street_number", "house_number", "addr_num"],
    "street": ["street_name", "street"],
    "suffix": ["street_suffix", "suffix"],
    "city": ["city"],
    "zip": ["zip_code", "zip", "postal_code"],
}
# A standalone zip-field search, independent of ADDRESS_COMPONENT_CANDIDATES above --
# that one is only consulted when no single combined address_field was found, but a
# dataset can (and often does, e.g. Austin's) have BOTH a combined address field and
# a separate zip column worth filtering on. Verified real case: Austin has no column
# named any of the generic candidates here, but "original_zip" is 99% populated on
# real roofing rows -- far more reliable than falling back to lat/lon, which is
# sparse there.
ZIP_FIELD_CANDIDATES = ["zip_code", "zip", "postal_code", "location_zip", "original_zip",
                         "site_zip", "property_zip"]
DATE_FIELD_CANDIDATES = ["issue_date", "issued_date", "date_issued", "permit_issue_date", "issuedate"]
TYPE_FIELD_CANDIDATES = ["permit_type", "permit_sub_type", "permit_category", "worktype", "work_description",
                          "description_of_work", "permit_description", "work_class", "description"]
MATERIAL_FIELD_CANDIDATES = ["roofing_material", "roof_covering_classification", "roofmaterial",
                              "roof_material", "material"]
LAT_FIELD_CANDIDATES = ["latitude", "lat"]
LON_FIELD_CANDIDATES = ["longitude", "lon", "long"]
YEAR_BUILT_FIELD_CANDIDATES = ["year_built", "yearbuilt", "yr_built", "built_year", "condition_yearbuilt"]
# Some parcel datasets (verified: Cambridge's) are actually N stacked fiscal-year
# snapshots of the SAME properties, not N distinct properties -- the same address can
# appear a dozen times. This field lets us keep only the latest snapshot per address.
ASSESSMENT_YEAR_FIELD_CANDIDATES = ["yearofassessment", "assessment_year", "year_of_assessment",
                                     "tax_year", "fiscal_year"]

ROOFING_KEYWORDS = ["roof", "reroof", "re-roof", "shingle", "membrane"]

# Fields prefixed like this describe the permit APPLICANT/CONTRACTOR, not the
# property being permitted -- e.g. LA's "contractor_city" is the contractor's
# city, not the roof's. Never match these for property-location fields.
NON_PROPERTY_PREFIXES = ("contractor_", "applicant_", "principal_", "licensee_", "owner_mailing_")

# A hard product boundary, not a correctness heuristic like NON_PROPERTY_PREFIXES
# above: Rooftell never surfaces or even internally selects a field that identifies
# or contacts a PERSON (the homeowner, a tenant, any other occupant) -- address,
# estimated roof age, and material only. This is checked even when a free public
# dataset happens to include personal info -- verified real case: Nashville's county
# parcel layer (found while surveying ArcGIS Hub coverage) has a plain "Owner" field
# holding the homeowner's name. Matched as whole underscore-separated tokens (or an
# exact token pair, for two-word names), never a raw substring -- a substring check
# would wrongly reject real, already-relied-on fields that merely share a word with
# a blocked term and carry no personal data at all, e.g. Chicago's "contact_7_city"
# (a property CONTACT's city, not a person). A field like "owner_occupied" (a yes/no
# property classification, not a name) still gets blocked by the bare "owner" token --
# that's fine: we never need it for anything, and erring toward excluding more,
# not less, is the right failure mode for anything owner-adjacent.
PII_FIELD_TOKENS = {
    "owner", "ownername", "tenant", "occupant", "resident", "homeowner",
    "phone", "telephone", "cell", "mobile", "email", "ssn", "dob",
    "firstname", "lastname", "fullname",
}
PII_FIELD_TOKEN_PAIRS = {
    ("first", "name"), ("last", "name"), ("full", "name"),
    ("owner", "name"), ("tenant", "name"), ("resident", "name"), ("occupant", "name"),
}


def _is_pii_field(field_name: str) -> bool:
    tokens = field_name.lower().split("_")
    if any(t in PII_FIELD_TOKENS for t in tokens):
        return True
    token_set = set(tokens)
    return any(a in token_set and b in token_set for a, b in PII_FIELD_TOKEN_PAIRS)


@dataclass
class FieldMap:
    address_field: str | None = None
    address_field_fallbacks: list[str] = field(default_factory=list)
    address_components: dict[str, str] = field(default_factory=dict)
    zip_field: str | None = None
    zip_field_fallbacks: list[str] = field(default_factory=list)
    date_field: str | None = None
    type_fields: list[str] = field(default_factory=list)  # ALL plausible text fields, not just one
    material_field: str | None = None
    lat_field: str | None = None
    lon_field: str | None = None
    is_roofing_specific: bool = False  # True if every row in the dataset is already a roof permit (like Cambridge)

    def to_dict(self) -> dict:
        return self.__dict__

    @classmethod
    def from_dict(cls, d: dict) -> "FieldMap":
        return cls(**d)


@dataclass
class ParcelFieldMap:
    """Field mapping for a property/assessor (parcel) dataset -- a different shape
    of data from permits: no permit-type/keyword concept, but a year-built field
    that lets us reason about roofs with NO permit on record at all."""
    address_field: str | None = None
    address_field_fallbacks: list[str] = field(default_factory=list)
    address_components: dict[str, str] = field(default_factory=dict)
    zip_field: str | None = None
    zip_field_fallbacks: list[str] = field(default_factory=list)
    year_built_field: str | None = None
    material_field: str | None = None
    lat_field: str | None = None
    lon_field: str | None = None
    assessment_year_field: str | None = None  # set if this dataset stacks multiple fiscal-year snapshots

    def to_dict(self) -> dict:
        return self.__dict__

    @classmethod
    def from_dict(cls, d: dict) -> "ParcelFieldMap":
        return cls(**d)


@dataclass
class Dataset:
    name: str
    domain: str
    dataset_id: str
    description: str
    columns_field_name: list[str]
    columns_name: list[str]


def resolve_location(query: str) -> tuple[str, str]:
    """Takes a ZIP code or 'Town, ST' string, returns (city, state_abbr)."""
    query = query.strip()
    if re.fullmatch(r"\d{5}", query):
        resp = requests.get(f"http://api.zippopotam.us/us/{query}", timeout=10)
        if resp.status_code != 200:
            raise ValueError(f"Couldn't resolve ZIP {query} -- check it's a valid US ZIP.")
        data = resp.json()
        place = data["places"][0]
        return place["place name"], place["state abbreviation"]
    elif "," in query:
        city, state = [p.strip() for p in query.split(",", 1)]
        return city, state
    else:
        raise ValueError("Enter either a 5-digit ZIP code, or 'Town, ST' (e.g. 'Cambridge, MA').")


# Used only as a last resort when a dataset has no zip column to filter on exactly
# (see _scope_to_zip below) -- ZIP code areas vary hugely in real size (a dense
# urban ZIP can be under a mile across; a rural one can be 10+), so this is a
# deliberately modest, clearly-labeled approximation, not a real ZIP boundary.
DEFAULT_ZIP_RADIUS_MILES = 2.0


def get_zip_centroid(zip_code: str) -> tuple[float, float] | None:
    """The lat/lon of a ZIP code's own centroid, from the same free API already
    used to resolve it to a city -- used only as the center point for the
    approximate-radius fallback when a dataset has no zip column at all."""
    try:
        resp = requests.get(f"http://api.zippopotam.us/us/{zip_code}", timeout=10)
        resp.raise_for_status()
        place = resp.json()["places"][0]
        return float(place["latitude"]), float(place["longitude"])
    except (requests.exceptions.RequestException, ValueError, KeyError, IndexError):
        return None


def get_zips_for_city(city: str, state: str, max_zips: int = 25) -> list[str]:
    """Every ZIP code zippopotam.us has on file for a city -- used only for Florida's
    statewide parcel fallback (see fetch_fl_statewide_leads_for_city below), which has
    no city-query capability of its own (confirmed live: PHY_CITY, despite being a
    normal indexed-looking string field, rejects every WHERE-clause variant tried with
    a generic "Cannot perform query" error) and can only be queried one ZIP at a time.
    A real city the size of Orlando can have 60+ ZIPs on file, many of them non-
    residential duplicates sharing one placeholder lat/lon (PO boxes, a single large
    employer, etc.) -- those are deduped out here by (lat, lon) before the cap is
    applied, so the real neighborhoods aren't the ones silently dropped when a big
    city's list is trimmed to max_zips."""
    try:
        resp = requests.get(f"http://api.zippopotam.us/us/{state.strip().lower()}/"
                             f"{city.strip().lower()}", timeout=15)
        resp.raise_for_status()
        places = resp.json().get("places", [])
    except (requests.exceptions.RequestException, ValueError, KeyError):
        return []
    seen_coords: set[tuple[str, str]] = set()
    zips: list[str] = []
    for place in places:
        coord = (place.get("latitude"), place.get("longitude"))
        if coord in seen_coords:
            continue
        seen_coords.add(coord)
        post_code = place.get("post code")
        if post_code:
            zips.append(post_code)
    return zips[:max_zips]


CENSUS_GEOCODER_URL = "https://geocoding.geo.census.gov/geocoder/locations/onelineaddress"


@dataclass
class GeocodedAddress:
    matched_address: str
    latitude: float
    longitude: float
    city: str
    state: str
    zip_code: str


def geocode_address(address: str) -> GeocodedAddress | None:
    """Geocodes a free-typed US street address via the Census Bureau's free, no-key
    geocoder. Returns None if no match (doesn't raise -- an unmatched address is an
    expected outcome the caller should handle, like 'misspelled' or 'doesn't exist')."""
    try:
        resp = requests.get(CENSUS_GEOCODER_URL, params={
            "address": address, "benchmark": "Public_AR_Current", "format": "json",
        }, timeout=20)
        resp.raise_for_status()
        matches = resp.json().get("result", {}).get("addressMatches", [])
    except (requests.exceptions.RequestException, ValueError, KeyError):
        return None
    if not matches:
        return None

    m = matches[0]
    comps = m.get("addressComponents", {})
    coords = m.get("coordinates", {})
    return GeocodedAddress(
        matched_address=m.get("matchedAddress", address),
        latitude=coords.get("y"),
        longitude=coords.get("x"),
        city=comps.get("city", "").title(),
        state=comps.get("state", ""),
        zip_code=comps.get("zip", ""),
    )


def haversine_miles(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    """Great-circle distance between two lat/lon points, in miles."""
    earth_radius_miles = 3958.8
    phi1, phi2 = math.radians(lat1), math.radians(lat2)
    d_phi = math.radians(lat2 - lat1)
    d_lambda = math.radians(lon2 - lon1)
    a = math.sin(d_phi / 2) ** 2 + math.cos(phi1) * math.cos(phi2) * math.sin(d_lambda / 2) ** 2
    return 2 * earth_radius_miles * math.asin(math.sqrt(a))


def filter_leads_by_radius(leads: list[dict], center_lat: float, center_lon: float,
                            radius_miles: float) -> list[dict]:
    """Filters leads to within radius_miles of a center point, adding a
    'distance_miles' column and sorting by it (closest first). Leads whose dataset
    didn't provide lat/lon (e.g. LA's permit dataset has none) can't be
    distance-filtered and are dropped with a printed count, rather than silently
    discarded or wrongly included."""
    kept = []
    skipped_no_coords = 0
    for lead in leads:
        lat, lon = lead.get("latitude"), lead.get("longitude")
        if lat in (None, "") or lon in (None, ""):
            skipped_no_coords += 1
            continue
        try:
            distance = haversine_miles(center_lat, center_lon, float(lat), float(lon))
        except (TypeError, ValueError):
            skipped_no_coords += 1
            continue
        if distance <= radius_miles:
            lead_with_distance = dict(lead)
            lead_with_distance["distance_miles"] = round(distance, 2)
            kept.append(lead_with_distance)

    if skipped_no_coords:
        print(f"  ({skipped_no_coords} lead(s) had no coordinates and couldn't be "
              f"radius-filtered -- excluded from this result, not wrongly kept or dropped silently)")

    kept.sort(key=lambda l: l["distance_miles"])
    return kept


def _scope_to_zip(leads: list[dict], target_zip: str | None, has_exact_zip_field: bool,
                   zip_centroid: tuple[float, float] | None, source_label: str = "This dataset") -> tuple[list[dict], str | None]:
    """If the dataset had its own zip column, fetch_roofing_permits/fetch_parcel_records
    already filtered exactly server-side (and client-side as a backstop) -- nothing
    more to do here. Otherwise approximate the ZIP as a radius around its centroid.
    Real ZIP code areas aren't circles, so this can include a few addresses just
    outside the real boundary or miss a few near its edge -- a labeled approximation,
    not silently returning an entire city for someone who typed a specific ZIP.
    `source_label` distinguishes the permit vs. parcel source when both notes end up
    concatenated into one coverage_note, so the combined text doesn't read as a
    flatly repeated sentence. Returns (scoped_leads, a note, or None if nothing applied)."""
    if not target_zip or has_exact_zip_field:
        return leads, None
    # No zip column AND no coordinates on the leads themselves (confirmed live: Greensboro,
    # NC -- a table layer with neither) -- a radius filter against every lead's (None, None)
    # would just zero out an otherwise-real result, which is worse than not attempting it.
    has_any_coords = any(l.get("latitude") is not None and l.get("longitude") is not None for l in leads)
    if not zip_centroid or not has_any_coords:
        return leads, (f"Couldn't scope results to ZIP {target_zip} specifically -- {source_label.lower()} has "
                        f"no zip column{' and no coordinates' if not has_any_coords else ''}, and "
                        f"{'the ZIP' if has_any_coords else 'this data'} couldn't be matched to a location to "
                        f"approximate it either. Showing city-wide results instead.")
    before = len(leads)
    scoped = filter_leads_by_radius(leads, zip_centroid[0], zip_centroid[1], DEFAULT_ZIP_RADIUS_MILES)
    note = (f"{source_label} has no zip column to filter on exactly, so ZIP {target_zip} was approximated "
            f"as everything within {DEFAULT_ZIP_RADIUS_MILES:g} mile(s) of its center ({before} -> "
            f"{len(scoped)} result(s)) -- treat this as a close approximation, not the real ZIP boundary.")
    return scoped, note


US_STATE_ABBREVIATIONS = {
    "al", "ak", "az", "ar", "ca", "co", "ct", "de", "fl", "ga", "hi", "id", "il", "in", "ia",
    "ks", "ky", "la", "me", "md", "ma", "mi", "mn", "ms", "mo", "mt", "ne", "nv", "nh", "nj",
    "nm", "ny", "nc", "nd", "oh", "ok", "or", "pa", "ri", "sc", "sd", "tn", "tx", "ut", "vt",
    "va", "wa", "wv", "wi", "wy", "dc",
}


def _domain_signals_wrong_state(domain: str, state: str) -> bool:
    """Conservative false-positive guard. Two confirmed live real bugs, both fixed
    here: (1) searching "Montgomery, AL" matched data.montgomerycountymd.gov --
    Montgomery COUNTY, MARYLAND -- since mentions_city below only ever checked the
    city name, never the state; (2) searching "Bloomington, MN" matched
    data.bloomington.in.gov -- Bloomington, INDIANA's rental-permit dataset --
    because the original version only looked for a state abbreviation as the tail
    of a label of length >= 3, which skips right past a state code that's its own
    whole label (".in.gov", ".mi.gov", ...), a standard US government-domain
    convention. Two guards, both narrow and evidence-based rather than a guess:
      - a label that IS a state abbreviation (exactly 2 characters) signals that
        state, with one exception: "co" is excluded, since it's commonly a
        generic leading label meaning "county" (e.g. co.monterey.ca.us) rather
        than Colorado, and no real case has needed it;
      - a label ending in a state abbreviation counts only when it also contains
        "county" -- every confirmed real case (montgomerycountymd, mecklenburg
        countync, guilfordcountync, kentcountyde, baltimorecountymd) has this
        substring. Without that restriction, a city whose own name happens to end
        in a state's abbreviation by pure coincidence -- confirmed: "phila" ends
        in "la", Louisiana's abbreviation -- would be wrongly rejected even for
        its own real state (Philadelphia is in PA, not LA)."""
    target = state.strip().lower()
    for label in domain.lower().split("."):
        if label in ("data", "gov", "org", "us", "com", "net", "info"):
            continue
        if len(label) == 2:
            if label != "co" and label in US_STATE_ABBREVIATIONS and label != target:
                return True
            continue
        if "county" not in label:
            continue
        suffix = label[-2:]
        if suffix in US_STATE_ABBREVIATIONS and suffix != target:
            return True
    return False


def _search_catalog(city: str, state: str, queries: list[str], required_column_hints: list[list[str]],
                     name_boost_keywords: list[str],
                     required_topic_keywords: list[str] | None = None) -> list[Dataset]:
    """Generic Socrata cross-portal catalog search, shared by the permit search and
    the parcel/assessor search. `required_column_hints` is a list of keyword groups;
    a dataset must have at least one column matching EACH group to be kept (e.g.
    [["address","street"], ["date"]] requires an address-ish column AND a date-ish one).
    `required_topic_keywords`, when given, is a HARD requirement (like the city-name
    one below): at least one must appear in the dataset's name or description. Without
    this, having an address column AND a date column isn't enough to prove a dataset is
    actually about permits at all -- verified real-world false positives: a Colorado
    Springs search matched a police "Crime Level Data" dataset (it has a street address
    and a reported-date column), and Boulder matched a GIS "Building Footprints" layer.
    Both would have silently produced nonsense leads instead of honestly saying no
    permit dataset was found -- arguably worse than the original Kannapolis bug, since
    it looks like real data instead of visibly failing."""
    results = []
    for query in queries:
        resp = requests.get(SOCRATA_CATALOG_URL, params={"q": query, "limit": 15}, timeout=15)
        resp.raise_for_status()
        for r in resp.json().get("results", []):
            res = r["resource"]
            domain = r.get("metadata", {}).get("domain", "")
            cols = [c.lower() for c in res.get("columns_field_name", [])]
            if not all(any(hint in c for c in cols for hint in group) for group in required_column_hints):
                continue
            results.append(Dataset(
                name=res["name"], domain=domain, dataset_id=res["id"],
                description=res.get("description") or "",
                columns_field_name=res.get("columns_field_name", []),
                columns_name=res.get("columns_name", []),
            ))

    # De-dupe by (domain, dataset_id).
    seen = {}
    for d in results:
        key = (d.domain, d.dataset_id)
        if key not in seen:
            seen[key] = d
    deduped = list(seen.values())

    # HARD REQUIREMENT, not just a ranking bonus: the city name must actually
    # appear somewhere in the dataset's domain, description, or name. Without
    # this, a generically-named dataset from a totally unrelated city (verified
    # bug: a Kannapolis, NC search matched LA's "roofing permits" dataset,
    # since nothing else outranked it) can win by default and silently answer
    # the wrong city's question instead of honestly reporting no data found.
    def mentions_city(d: Dataset) -> bool:
        haystack = f"{d.domain} {d.description} {d.name}".lower()
        return city.lower() in haystack

    deduped = [d for d in deduped if mentions_city(d) and not _domain_signals_wrong_state(d.domain, state)]

    if required_topic_keywords:
        # Name only, not description: a dataset can mention "permit" in its
        # description merely as a data SOURCE (verified case: a Boulder County
        # "Building Footprints" GIS layer whose description says it's "updated
        # continuously from building permit records" -- it is not itself a
        # permit dataset) without actually being one. Every confirmed-good
        # permit dataset found so far has the keyword directly in its name.
        def mentions_topic(d: Dataset) -> bool:
            return any(kw in d.name.lower() for kw in required_topic_keywords)
        deduped = [d for d in deduped if mentions_topic(d)]

    def relevance(d: Dataset) -> int:
        score = 0
        if any(kw in d.name.lower() for kw in name_boost_keywords):
            score += 5
        return score

    deduped.sort(key=relevance, reverse=True)
    return deduped


def search_datasets(city: str, state: str) -> list[Dataset]:
    """Search Socrata's cross-portal catalog for permit datasets likely to cover this city."""
    return _search_catalog(
        city, state,
        queries=[f"{city} roofing permit", f"{city} building permit", "roofing permit"],
        required_column_hints=[["address", "street"], ["date"]],
        name_boost_keywords=["roof"],
        required_topic_keywords=["permit"],
    )


def search_parcel_datasets(city: str, state: str) -> list[Dataset]:
    """Search for a property/assessor (parcel) dataset -- the thing that lets us
    reason about properties with NO roofing permit on record at all, via year-built."""
    return _search_catalog(
        city, state,
        queries=[f"{city} property assessment", f"{city} parcel data", f"{city} assessor property"],
        required_column_hints=[["address", "street"], ["year_built", "yearbuilt"]],
        name_boost_keywords=["property", "parcel", "assessor"],
    )


def _usable(fl: str, exclude_non_property: bool) -> bool:
    if _is_pii_field(fl):
        return False
    return not (exclude_non_property and fl.startswith(NON_PROPERTY_PREFIXES))


def find_field(fields_lower: dict[str, str], field_tokens: dict[str, list[str]], candidates: list[str],
               allow_token_fallback: bool = True, exclude_non_property: bool = False) -> str | None:
    """Standalone field matcher shared by both the permit and parcel field mappers.

    1. Exact match only -- avoids false positives like "lat" matching "latest_status"
       or "address" matching "address_fraction_end".
    2. Token-boundary match (if allowed): the candidate must appear as a whole token
       (or exact contiguous token sequence), not as a raw substring anywhere in the name.
    """
    for cand in candidates:
        if cand in fields_lower and _usable(fields_lower[cand], exclude_non_property):
            return fields_lower[cand]
    if not allow_token_fallback:
        return None
    for cand in candidates:
        cand_tokens = cand.split("_")
        n = len(cand_tokens)
        for fl, tokens in field_tokens.items():
            if not _usable(fl, exclude_non_property):
                continue
            for i in range(len(tokens) - n + 1):
                if tokens[i:i + n] == cand_tokens:
                    return fields_lower[fl]
    return None


def find_all_fields(fields_lower: dict[str, str], field_tokens: dict[str, list[str]],
                     candidates: list[str]) -> list[str]:
    """Unlike find_field, returns every matching field -- used for text fields we need
    to search IN COMBINATION (e.g. a roofing keyword might be in permit_type for one
    city but only in work_description's free text for another)."""
    matches = []
    for cand in candidates:
        if (cand in fields_lower and _usable(fields_lower[cand], exclude_non_property=True)
                and fields_lower[cand] not in matches):
            matches.append(fields_lower[cand])
    for cand in candidates:
        cand_tokens = cand.split("_")
        n = len(cand_tokens)
        if n == 1:
            # A single generic word (e.g. "description") is already covered by the
            # exact-match loop above. Letting it through token-fallback too would match
            # it as a substring token of ANY compound field name -- verified real case:
            # Austin's "legal_description" (a property boundary description, unrelated
            # to roofing work) would wrongly become a roofing-keyword search field.
            continue
        for fl, tokens in field_tokens.items():
            if not _usable(fl, exclude_non_property=True):
                continue
            for i in range(len(tokens) - n + 1):
                if tokens[i:i + n] == cand_tokens and fields_lower[fl] not in matches:
                    matches.append(fields_lower[fl])
    return matches


def _field_has_real_data(dataset: Dataset, field_name: str) -> bool:
    """A column can exist in a dataset's schema and still be empty for nearly every
    row -- verified real case: Austin's permit dataset has a 'location_address'
    column (an exact-name match, picked with full confidence) that is None on every
    sampled row; the real address lives in 'original_address1' instead. A name match
    alone isn't enough to trust a field -- confirm it actually carries data."""
    url = f"https://{dataset.domain}/resource/{dataset.dataset_id}.json"
    try:
        resp = requests.get(url, params={
            "$select": "count(*) as n", "$where": f"{field_name} IS NOT NULL", "$limit": 1,
        }, timeout=15)
        resp.raise_for_status()
        rows = resp.json()
        return bool(rows) and int(rows[0].get("n", 0)) > 0
    except (requests.exceptions.RequestException, ValueError, KeyError, TypeError):
        return True  # can't tell -- don't reject a field on a network hiccup


def _pick_field_with_fallbacks(dataset: Dataset, fields_lower: dict[str, str],
                                candidates: list[str]) -> tuple[str | None, list[str]]:
    """Exact-name-match only (see _guess_address_mapping for why), verified against
    real data rather than trusted on name alone. Returns the first candidate that's
    both present AND populated as the primary field, plus every OTHER populated
    candidate as a fallback chain -- a column can match by name and still be null on
    a meaningful fraction of real rows while a differently-named column has the same
    information for that row (verified case: address, see below; the same risk
    applies to zip fields, so this logic is shared rather than duplicated)."""
    primary = None
    fallbacks: list[str] = []
    for cand in candidates:
        if cand not in fields_lower or not _usable(cand, exclude_non_property=True):
            continue
        real_field = fields_lower[cand]
        if real_field == primary or real_field in fallbacks:
            continue
        if _field_has_real_data(dataset, real_field):
            if primary is None:
                primary = real_field
            else:
                fallbacks.append(real_field)
    return primary, fallbacks


def _guess_address_mapping(dataset: Dataset, fields_lower: dict[str, str],
                            field_tokens: dict[str, list[str]]) -> tuple[str | None, list[str], dict[str, str]]:
    """Shared by both the permit and parcel field mappers. Address is deliberately
    EXACT-MATCH ONLY: a loose token match would accept "address_fraction_end" (a real
    but unrelated LA field for fractional house numbers) as if it were a usable address
    field, which it is not. If no exact match exists, fall through to the
    component-based address builder instead.

    Verified real case: Austin's "location_address" is a legitimate, mostly-populated
    address field (87% of real roofing rows have it) -- but not all. The remaining 13%
    have it null while a different field ("original_address1") has the real value for
    that SAME row. A single chosen field can't cover that; every other name candidate
    that also carries real data is kept as a per-row fallback chain instead of being
    discarded just because an earlier candidate won the primary slot."""
    address_field, fallbacks = _pick_field_with_fallbacks(dataset, fields_lower, ADDRESS_FIELD_CANDIDATES)
    address_components: dict[str, str] = {}
    if not address_field:
        for part, candidates in ADDRESS_COMPONENT_CANDIDATES.items():
            found = find_field(fields_lower, field_tokens, candidates, exclude_non_property=True)
            if found:
                address_components[part] = found
    return address_field, fallbacks, address_components


def _guess_zip_mapping(dataset: Dataset, fields_lower: dict[str, str]) -> tuple[str | None, list[str]]:
    """A standalone zip-field search -- see ZIP_FIELD_CANDIDATES. A dataset can have
    a usable combined address_field (or address_components) AND, separately, a real
    zip column worth filtering a ZIP-code search on server-side instead of falling
    back to an approximate radius around the ZIP's centroid."""
    return _pick_field_with_fallbacks(dataset, fields_lower, ZIP_FIELD_CANDIDATES)


def guess_field_mapping(dataset: Dataset) -> FieldMap:
    fields_lower = {f.lower(): f for f in dataset.columns_field_name}
    field_tokens = {fl: fl.split("_") for fl in fields_lower}

    fm = FieldMap()
    fm.address_field, fm.address_field_fallbacks, fm.address_components = \
        _guess_address_mapping(dataset, fields_lower, field_tokens)
    fm.zip_field, fm.zip_field_fallbacks = _guess_zip_mapping(dataset, fields_lower)
    fm.date_field = find_field(fields_lower, field_tokens, DATE_FIELD_CANDIDATES)
    fm.type_fields = find_all_fields(fields_lower, field_tokens, TYPE_FIELD_CANDIDATES)
    fm.material_field = find_field(fields_lower, field_tokens, MATERIAL_FIELD_CANDIDATES)
    fm.lat_field = find_field(fields_lower, field_tokens, LAT_FIELD_CANDIDATES, exclude_non_property=True)
    fm.lon_field = find_field(fields_lower, field_tokens, LON_FIELD_CANDIDATES, exclude_non_property=True)

    # Heuristic: if a material field exists and most column names relate
    # to roofing (deck, shingle, flashing, membrane), the WHOLE dataset is
    # probably roofing-specific, like Cambridge's.
    roofing_col_hits = sum(1 for f in dataset.columns_field_name if any(k in f.lower() for k in
                           ["roof", "shingle", "flashing", "membrane", "deck_insulation"]))
    fm.is_roofing_specific = roofing_col_hits >= 3

    return fm


def guess_parcel_field_mapping(dataset: Dataset) -> ParcelFieldMap:
    fields_lower = {f.lower(): f for f in dataset.columns_field_name}
    field_tokens = {fl: fl.split("_") for fl in fields_lower}

    pm = ParcelFieldMap()
    pm.address_field, pm.address_field_fallbacks, pm.address_components = \
        _guess_address_mapping(dataset, fields_lower, field_tokens)
    pm.zip_field, pm.zip_field_fallbacks = _guess_zip_mapping(dataset, fields_lower)
    pm.year_built_field = find_field(fields_lower, field_tokens, YEAR_BUILT_FIELD_CANDIDATES)
    pm.material_field = find_field(fields_lower, field_tokens, MATERIAL_FIELD_CANDIDATES)
    pm.lat_field = find_field(fields_lower, field_tokens, LAT_FIELD_CANDIDATES, exclude_non_property=True)
    pm.lon_field = find_field(fields_lower, field_tokens, LON_FIELD_CANDIDATES, exclude_non_property=True)
    pm.assessment_year_field = find_field(fields_lower, field_tokens, ASSESSMENT_YEAR_FIELD_CANDIDATES)
    return pm


def print_parcel_mapping_for_review(dataset: Dataset, pm: ParcelFieldMap) -> None:
    print(f"\nParcel dataset: {dataset.name} ({dataset.domain}, id={dataset.dataset_id})")
    print(f"  Address field: {pm.address_field or f'(components: {pm.address_components})' or 'NOT FOUND'}")
    print(f"  Zip field: {pm.zip_field or '(none -- ZIP searches fall back to an approximate radius)'}")
    print(f"  Year-built field: {pm.year_built_field or 'NOT FOUND'}")
    print(f"  Material field: {pm.material_field or '(not found -- material will be Unknown)'}")
    print(f"  Lat/Lon fields: {pm.lat_field}, {pm.lon_field}")
    if pm.assessment_year_field:
        print(f"  Assessment-year field: {pm.assessment_year_field} "
              f"(dataset may stack multiple years per address -- will dedupe to latest)")
    if not pm.year_built_field or (not pm.address_field and not pm.address_components):
        print("  *** Missing a required field -- parcel cross-referencing can't run for this dataset. ***")


def print_mapping_for_review(dataset: Dataset, fm: FieldMap) -> None:
    print(f"\nDataset: {dataset.name} ({dataset.domain}, id={dataset.dataset_id})")
    print(f"  Roofing-specific dataset: {fm.is_roofing_specific}")
    print(f"  Address field: {fm.address_field or f'(components: {fm.address_components})' or 'NOT FOUND'}")
    print(f"  Zip field: {fm.zip_field or '(none -- ZIP searches fall back to an approximate radius)'}")
    print(f"  Issue date field: {fm.date_field or 'NOT FOUND'}")
    print(f"  Permit type/work-description field(s): {fm.type_fields or 'NOT FOUND'}")
    print(f"  Material field: {fm.material_field or '(not found -- material will be Unknown)'}")
    print(f"  Lat/Lon fields: {fm.lat_field}, {fm.lon_field}")
    if not fm.date_field or (not fm.address_field and not fm.address_components):
        print("  *** Missing a required field (address or date) -- this dataset can't be used automatically. ***")


def load_cached_mapping(domain: str, dataset_id: str) -> FieldMap | None:
    if not MAPPING_CACHE_PATH.exists():
        return None
    cache = json.loads(MAPPING_CACHE_PATH.read_text())
    key = f"{domain}/{dataset_id}"
    if key in cache:
        return FieldMap.from_dict(cache[key])
    return None


def save_confirmed_mapping(domain: str, dataset_id: str, fm: FieldMap) -> None:
    cache = {}
    if MAPPING_CACHE_PATH.exists():
        cache = json.loads(MAPPING_CACHE_PATH.read_text())
    cache[f"{domain}/{dataset_id}"] = fm.to_dict()
    MAPPING_CACHE_PATH.write_text(json.dumps(cache, indent=2))


def build_address(row: dict, fm: FieldMap, fallback_city: str = "", fallback_state: str = "") -> str:
    if fm.address_field and row.get(fm.address_field):
        # Confirmed live (Helena, MT): a single address field can itself contain an
        # embedded newline before the city/zip ("123 MAIN ST SUBDIVISION\nHELENA,
        # 59601") -- not a bug in this field's own data, just not single-line text.
        return str(row[fm.address_field]).replace("\n", ", ").replace("\r", "")
    for fallback_field in fm.address_field_fallbacks:
        if row.get(fallback_field):
            return str(row[fallback_field]).replace("\n", ", ").replace("\r", "")
    parts = []
    for key in ["number", "street", "suffix"]:
        f = fm.address_components.get(key)
        if f and row.get(f):
            parts.append(str(row[f]))
    addr = " ".join(parts)

    # City: use the dataset's own field if it found one (and it's non-empty),
    # otherwise fall back to the city/state the user actually searched for --
    # we always know that, and many single-city datasets (like LA's) don't
    # carry a property-city field at all since every row IS that city.
    city_field = fm.address_components.get("city")
    city_value = row.get(city_field) if city_field else None
    if city_value:
        addr += f", {city_value}"
    elif fallback_city:
        addr += f", {fallback_city}, {fallback_state}" if fallback_state else f", {fallback_city}"

    zip_field = fm.address_components.get("zip")
    if zip_field and row.get(zip_field):
        addr += f" {row[zip_field]}"

    return addr.strip() or "(address unavailable)"


def extract_raw_zip(row: dict, fm: FieldMap | Any) -> str | None:
    """The row's own ZIP value, straight from whichever field actually holds it --
    NOT parsed back out of the formatted 'address' string build_address produces,
    since several sources (confirmed live: Philadelphia, Missoula/Helena MT, much
    of Ohio) never put a ZIP into that string at all even though the raw row has
    one in a dedicated field. Used so the GUI/export pipeline can filter and
    display by ZIP reliably instead of guessing from display text. Only the first
    5 digits are kept (a ZIP+4 like Philadelphia's "19128-4924" is truncated)."""
    zip_field = getattr(fm, "zip_field", None) or fm.address_components.get("zip")
    if not zip_field:
        return None
    raw = row.get(zip_field)
    if not raw:
        return None
    m = re.match(r"\d{5}", str(raw).strip())
    return m.group(0) if m else None


def classify_material(raw_material: str | None) -> tuple[str, str]:
    if not raw_material:
        return "Unknown", "Unknown -- verify in person before choosing a formula"
    raw_lower = raw_material.lower()
    for keyword, formula in MATERIAL_TO_FORMULA.items():
        if keyword in raw_lower:
            return raw_material, formula
    return raw_material, "Unrecognized material -- verify in person"


def _build_zip_clause(zip_field: str | None, zip_field_fallbacks: list[str], target_zip: str | None) -> str | None:
    """SoQL clause matching a target 5-digit ZIP against the primary zip field and
    every fallback (OR'd together), via starts_with() so a ZIP+4 value (e.g.
    "78704-1234") still matches. target_zip is re-validated here (not just trusted
    from the caller) since it's interpolated directly into the query string."""
    if not target_zip or not re.fullmatch(r"\d{5}", target_zip):
        return None
    fields = [f for f in [zip_field, *zip_field_fallbacks] if f]
    if not fields:
        return None
    return "(" + " OR ".join(f"starts_with({f}, '{target_zip}')" for f in fields) + ")"


def _row_matches_zip(row: dict, zip_field: str | None, zip_field_fallbacks: list[str], target_zip: str | None) -> bool:
    """Client-side equivalent of _build_zip_clause, used when the server rejected
    the $where syntax (e.g. a numeric zip column) and fetching fell back to
    unfiltered + client-side filtering."""
    if not target_zip:
        return True
    fields = [f for f in [zip_field, *zip_field_fallbacks] if f]
    if not fields:
        return True  # no zip field available at all -- can't filter on it, so don't exclude
    return any(str(row.get(f, "")).strip().startswith(target_zip) for f in fields)


def _clause_tiers(base_clause: str | None, extra_clause: str | None) -> list[str | None]:
    """Builds where-clause tiers from most to least specific: base+extra, then just
    base (if the server rejects extra -- e.g. a numeric column that doesn't support
    starts_with()). A single incompatible sub-clause must never throw away filtering
    that otherwise works on its own -- verified real case: LA's zip_code column is
    numeric, so ANDing a zip starts_with() clause onto the existing date+keyword
    filter 400'd the WHOLE query, silently reverting to paging through LA's entire
    permit history (slow enough to have caused a real timeout during earlier
    testing, which is exactly why the date+keyword filter was pushed server-side in
    the first place).

    Deliberately does NOT add a final fully-unfiltered (None) tier when a real
    base_clause exists: confirmed live on DC's per-year layers that a one-off
    transient rejection of even the bare base_clause (roof keyword + date, no zip)
    made this fall all the way to an unfiltered fetch of an entire year of every
    permit type in the city -- tens of thousands of non-roof permits silently
    mislabeled as high-confidence roof leads. Falling back to "every permit this
    city has ever issued" is never an acceptable price for one bad response; the
    real fetch failing outright and returning nothing for that query is far safer.
    None is only ever returned when there's no base_clause to fall back to at all,
    which doesn't happen in practice (roof_where is always required)."""
    tiers: list[str | None] = []
    if extra_clause:
        tiers.append(f"{base_clause} AND {extra_clause}" if base_clause else extra_clause)
    if base_clause and base_clause not in tiers:
        tiers.append(base_clause)
    if not tiers:
        tiers.append(None)
    return tiers


def _resolve_where_clause(base_url: str, where_tiers: list[str | None], timeout: float = 20) -> str | None:
    """Probes each where-clause tier with a cheap $limit=1 request until the server
    accepts one, then that single resolved clause is reused for every page of the
    real fetch -- one cheap round-trip to find a working filter, instead of
    re-discovering (or wrongly abandoning) it on every page."""
    last_clause = None
    for i, clause in enumerate(where_tiers):
        last_clause = clause
        params: dict[str, Any] = {"$limit": 1}
        if clause:
            params["$where"] = clause
        try:
            resp = requests.get(base_url, params=params, timeout=timeout)
        except requests.exceptions.RequestException:
            continue
        if resp.status_code != 400:
            if i > 0:
                print(f"  (server rejected part of the filter -- using a narrower "
                      f"server-side filter instead of giving up on all of it)")
            return clause
    return last_clause


def _build_where_clause(fm: FieldMap, cutoff_date: date, target_zip: str | None = None) -> str | None:
    """Builds the base age-cutoff + roofing-keyword clause. Use _build_where_clause_tiers
    instead when a ZIP filter might also apply -- see _clause_tiers for why."""
    clauses = []
    if fm.date_field:
        clauses.append(f"{fm.date_field} <= '{cutoff_date.isoformat()}T00:00:00'")
    if not fm.is_roofing_specific and fm.type_fields:
        keyword_clauses = [
            f"upper({f}) like '%{kw.upper()}%'" for f in fm.type_fields for kw in ROOFING_KEYWORDS
        ]
        if keyword_clauses:
            clauses.append("(" + " OR ".join(keyword_clauses) + ")")
    return " AND ".join(clauses) if clauses else None


def _build_where_clause_tiers(fm: FieldMap, cutoff_date: date, target_zip: str | None) -> list[str | None]:
    base_clause = _build_where_clause(fm, cutoff_date)
    zip_clause = _build_zip_clause(fm.zip_field, fm.zip_field_fallbacks, target_zip)
    return _clause_tiers(base_clause, zip_clause)


def _row_matches_roofing_keywords(row: dict, fm: FieldMap) -> bool:
    if fm.is_roofing_specific or not fm.type_fields:
        return True
    combined_text = " ".join(str(row.get(f, "")) for f in fm.type_fields).lower()
    return any(k in combined_text for k in ROOFING_KEYWORDS)


def fetch_roofing_permits(dataset: Dataset, fm: FieldMap, min_age_years: float,
                           fallback_city: str = "", fallback_state: str = "",
                           target_zip: str | None = None,
                           page_size: int = 1000, max_pages: int = 20) -> list[dict]:
    base_url = f"https://{dataset.domain}/resource/{dataset.dataset_id}.json"
    cutoff_date = date.today() - timedelta(days=int(min_age_years * 365.25))
    where_clause = _resolve_where_clause(base_url, _build_where_clause_tiers(fm, cutoff_date, target_zip))

    leads = []
    offset = 0

    for page_num in range(max_pages):
        params: dict[str, Any] = {"$limit": page_size, "$offset": offset}
        if fm.date_field:
            params["$order"] = f"{fm.date_field} ASC"
        if where_clause:
            params["$where"] = where_clause

        try:
            resp = requests.get(base_url, params=params, timeout=45)
            resp.raise_for_status()
        except requests.exceptions.RequestException as e:
            print(f"  Request failed on page {page_num + 1} ({e}); "
                  f"stopping here and returning what was found so far.")
            break

        rows = resp.json()
        if not rows:
            break
        print(f"  ...page {page_num + 1}: {len(rows)} rows fetched")

        for row in rows:
            if not _row_matches_roofing_keywords(row, fm):
                continue
            if not _row_matches_zip(row, fm.zip_field, fm.zip_field_fallbacks, target_zip):
                continue

            if not fm.date_field or not row.get(fm.date_field):
                continue
            try:
                issue_date = datetime.fromisoformat(row[fm.date_field].replace("Z", "+00:00")).date()
            except (ValueError, AttributeError):
                continue

            age_years = (date.today() - issue_date).days / 365.25
            if age_years < min_age_years:
                continue

            raw_material = row.get(fm.material_field) if fm.material_field else None
            material, formula = classify_material(raw_material)

            if formula == ASPHALT_FORMULA and fm.type_fields:
                description_text = " ".join(str(row.get(f, "")) for f in fm.type_fields)
                subtype = detect_shingle_subtype(raw_material, description_text)
                if subtype:
                    material = f"{material} ({subtype[0]})"

            leads.append({
                "address": build_address(row, fm, fallback_city, fallback_state),
                "latitude": row.get(fm.lat_field) if fm.lat_field else None,
                "longitude": row.get(fm.lon_field) if fm.lon_field else None,
                "last_known_roof_permit_date": issue_date.isoformat(),
                "estimated_roof_age_years": round(age_years, 1),
                "roofing_material": material,
                "suggested_formula": formula,
                "confidence": "high",
                "reasoning": "a roofing permit was found and is older than the requested threshold",
                "source_dataset": f"{dataset.domain}/{dataset.dataset_id}",
            })

        offset += page_size

    leads.sort(key=lambda l: l["estimated_roof_age_years"], reverse=True)
    return leads


def fetch_all_permitted_addresses(dataset: Dataset, fm: FieldMap, max_pages: int = 50,
                                   target_zip: str | None = None) -> set[str]:
    """Fetches the normalized address of EVERY roofing permit on record, regardless
    of age -- used so the parcel cross-reference doesn't wrongly flag a property as
    'no permit, overdue' when it actually has a recent (just not old) permit."""
    base_url = f"https://{dataset.domain}/resource/{dataset.dataset_id}.json"
    addresses: set[str] = set()
    offset = 0
    page_size = 1000

    base_clause = None
    if not fm.is_roofing_specific and fm.type_fields:
        keyword_clauses = [f"upper({f}) like '%{kw.upper()}%'" for f in fm.type_fields for kw in ROOFING_KEYWORDS]
        base_clause = "(" + " OR ".join(keyword_clauses) + ")"
    zip_clause = _build_zip_clause(fm.zip_field, fm.zip_field_fallbacks, target_zip)
    where_clause = _resolve_where_clause(base_url, _clause_tiers(base_clause, zip_clause))

    for page_num in range(max_pages):
        params: dict[str, Any] = {"$limit": page_size, "$offset": offset}
        if where_clause:
            params["$where"] = where_clause
        try:
            resp = requests.get(base_url, params=params, timeout=45)
            resp.raise_for_status()
        except requests.exceptions.RequestException:
            break
        rows = resp.json()
        if not rows:
            break
        for row in rows:
            if not _row_matches_roofing_keywords(row, fm):
                continue
            if not _row_matches_zip(row, fm.zip_field, fm.zip_field_fallbacks, target_zip):
                continue
            addresses.add(normalize_address(build_address(row, fm)))
        offset += page_size
        if page_num == max_pages - 1:
            print(f"  (hit the {max_pages}-page cap fetching all permitted addresses -- "
                  f"some recent permits may be missing from the exclusion set, which "
                  f"could cause a small number of false 'no permit' leads below)")

    return addresses


def get_dataset_date_range(dataset: Dataset, date_field: str) -> tuple[date | None, date | None]:
    """Queries the actual min/max of a dataset's date field, so the parcel
    cross-reference adapts to each city's real coverage window instead of
    assuming one -- Cambridge's permit history starts in 2018, LA's in 2013,
    and there's no way to know that without asking."""
    url = f"https://{dataset.domain}/resource/{dataset.dataset_id}.json"
    try:
        resp = requests.get(url, params={"$select": f"min({date_field}) as min_d, max({date_field}) as max_d"},
                             timeout=20)
        resp.raise_for_status()
        rows = resp.json()
        if not rows or not rows[0].get("min_d"):
            return None, None
        min_d = datetime.fromisoformat(rows[0]["min_d"].replace("Z", "+00:00")).date()
        max_d = datetime.fromisoformat(rows[0]["max_d"].replace("Z", "+00:00")).date()
        return min_d, max_d
    except (requests.exceptions.RequestException, ValueError, KeyError):
        return None, None


def get_dataset_effective_coverage_start(dataset: Dataset, date_field: str) -> date | None:
    """The raw earliest record (get_dataset_date_range) can badly overstate how deep a
    dataset's REAL coverage goes: verified real-world case -- Austin's permit dataset's
    single oldest record is from 1921, but only a handful of records exist per year for
    decades afterward (5 in 1921, 3 in 1969, 8 in 1970...) before real volume appears
    around 1980 (17,891 that year alone). Reporting "105 years of coverage" off the raw
    minimum would be actively misleading. This buckets records by year and finds the
    first year whose count is a real fraction of this dataset's own typical recent
    volume (not a fixed number -- a small town's genuinely-complete 30-permits/year
    history shouldn't be flagged as "sparse" just because it's a small town)."""
    url = f"https://{dataset.domain}/resource/{dataset.dataset_id}.json"
    try:
        resp = requests.get(url, params={
            "$select": f"date_trunc_y({date_field}) as yr, count(*) as n",
            "$group": "yr", "$order": "yr", "$limit": 300,
        }, timeout=20)
        resp.raise_for_status()
        yearly = []
        for row in resp.json():
            try:
                yr = datetime.fromisoformat(row["yr"].replace("Z", "+00:00")).date()
                yearly.append((yr, int(row["n"])))
            except (ValueError, KeyError, TypeError):
                continue
        if not yearly:
            return None

        current_year = date.today().year
        full_years = [(yr, n) for yr, n in yearly if yr.year < current_year]
        recent = full_years[-5:] if full_years else []
        if not recent:
            return yearly[0][0]  # not enough history to judge density -- trust the raw min
        typical = statistics.median(n for _, n in recent)
        threshold = max(5, typical * 0.05)

        for yr, n in yearly:
            if n >= threshold:
                return yr
        return yearly[0][0]
    except (requests.exceptions.RequestException, ValueError, KeyError):
        return None


def describe_dataset_coverage(min_d: date | None, min_age_years: float,
                               effective_start: date | None = None) -> str:
    """Translates a dataset's real date range into a plain answer to "can a
    --min-age this high even be satisfied here?" -- instead of letting someone
    infer it the hard way from an empty result. This is about each city's own
    open-data coverage window, which varies city to city and is queryable --
    NOT a legal records-retention statute, which is a different thing entirely
    and not what actually limits this tool."""
    if not min_d:
        return "Could not determine this dataset's actual date range."
    cutoff = date.today() - timedelta(days=min_age_years * 365.25)
    oldest_possible_age = (date.today() - min_d).days / 365.25
    note = (f"Permit records available from {min_d.isoformat()} to present "
            f"(oldest record on file is {oldest_possible_age:.1f} years old).")

    # If real, dense coverage starts meaningfully later than the raw earliest record,
    # say so plainly -- a handful of legacy stragglers isn't the same as real depth,
    # and the feasibility check below is based on the REAL (effective) start, not the
    # misleadingly-old raw one.
    reliable_start = min_d
    if effective_start and effective_start > min_d + timedelta(days=730):
        reliable_start = effective_start
        note += (f" That earliest record looks like a sparse legacy straggler, though --"
                  f" real, consistent year-over-year coverage only starts around "
                  f"{effective_start.isoformat()}.")

    if reliable_start > cutoff:
        note += (f" A {min_age_years:g}-year minimum needs a permit from "
                  f"{cutoff.isoformat()} or earlier, which this dataset doesn't reliably have -- "
                  f"high-confidence (permit-based) results will be empty or sparse at this age. "
                  f"Try a lower --min-age, or add --with-parcels to also catch real "
                  f"{min_age_years:g}-year-or-older roofs via property records instead.")
    return note


def _get_max_field_value(dataset: Dataset, field_name: str) -> str | None:
    url = f"https://{dataset.domain}/resource/{dataset.dataset_id}.json"
    try:
        resp = requests.get(url, params={"$select": f"max({field_name}) as max_v"}, timeout=20)
        resp.raise_for_status()
        rows = resp.json()
        return rows[0].get("max_v") if rows else None
    except (requests.exceptions.RequestException, IndexError, KeyError):
        return None


def fetch_parcel_records(dataset: Dataset, pm: ParcelFieldMap,
                          page_size: int = 1000, max_pages: int = 30,
                          target_zip: str | None = None) -> list[dict]:
    """Fetches parcel/assessor records with a real (nonzero) year-built and a real
    (non-placeholder) roof material. This naturally excludes condo-unit and
    building-master placeholder rows (verified against real Cambridge data: those
    rows carry year_built=0 and material='None') without needing a fragile,
    city-specific property-class allowlist."""
    base_url = f"https://{dataset.domain}/resource/{dataset.dataset_id}.json"
    records: list[dict] = []
    offset = 0

    where_parts = [f"{pm.year_built_field} > '0'"]
    if pm.material_field:
        where_parts.append(f"{pm.material_field} is not null AND {pm.material_field} != 'None' "
                            f"AND {pm.material_field} != ''")

    if pm.assessment_year_field:
        # This dataset stacks multiple fiscal-year snapshots per property (verified:
        # Cambridge's does, 12 years deep). Filter to just the latest year BEFORE
        # fetching -- otherwise we transfer ~12x more data than needed and risk
        # silently truncating at max_pages before reaching full coverage of even
        # one year, which is exactly what happened testing against this dataset
        # unfiltered (128,829 total rows vs. a 30,000-row page cap).
        max_year = _get_max_field_value(dataset, pm.assessment_year_field)
        if max_year:
            where_parts.append(f"{pm.assessment_year_field} = '{max_year}'")
            print(f"  Dataset has an assessment-year field ({pm.assessment_year_field}); "
                  f"filtering to latest year ({max_year}) to avoid fetching duplicate "
                  f"snapshots of the same properties.")

    base_clause = " AND ".join(where_parts)
    zip_clause = _build_zip_clause(pm.zip_field, pm.zip_field_fallbacks, target_zip)
    # A rejected zip clause (e.g. a numeric zip column) must not also throw away the
    # assessment-year filter above -- that one actually matters for staying under the
    # page cap, so it's kept as its own fallback tier rather than being bundled with
    # zip into one all-or-nothing clause (see _clause_tiers).
    where_clause = _resolve_where_clause(base_url, _clause_tiers(base_clause, zip_clause))

    for page_num in range(max_pages):
        params: dict[str, Any] = {"$limit": page_size, "$offset": offset}
        if where_clause:
            params["$where"] = where_clause
        try:
            resp = requests.get(base_url, params=params, timeout=45)
            resp.raise_for_status()
        except requests.exceptions.RequestException as e:
            print(f"  Parcel request failed on page {page_num + 1} ({e}); stopping with what was found.")
            break
        rows = resp.json()
        if not rows:
            break
        print(f"  ...parcel page {page_num + 1}: {len(rows)} rows fetched")

        # Always re-checked client-side regardless of which where-clause tier the
        # server accepted -- a cheap backstop that guarantees correctness even when
        # server-side filtering had to be narrowed or dropped entirely.
        for row in rows:
            yb = row.get(pm.year_built_field)
            mat = row.get(pm.material_field) if pm.material_field else None
            if not (yb and str(yb) != "0" and (not pm.material_field or (mat and mat != "None"))):
                continue
            if not _row_matches_zip(row, pm.zip_field, pm.zip_field_fallbacks, target_zip):
                continue
            records.append(row)

        offset += page_size

    return records


def dedupe_parcel_records(records: list[dict], pm: ParcelFieldMap,
                           fallback_city: str = "", fallback_state: str = "") -> list[dict]:
    """Some parcel datasets (verified: Cambridge's 'FY2016-FY2027' one) stack
    multiple fiscal-year snapshots of the SAME property -- without this, a single
    address could produce a dozen duplicate leads. Keeps the record with the
    highest assessment-year field per normalized address, or an arbitrary one if
    no assessment-year field was found (acceptable fallback: the core facts we
    need -- year built, address -- don't change between snapshots; only the roof
    material could theoretically differ, a known minor limitation in that case)."""
    if not pm.assessment_year_field:
        seen: dict[str, dict] = {}
        address_fm = FieldMap(address_field=pm.address_field, address_field_fallbacks=pm.address_field_fallbacks, address_components=pm.address_components)
        for row in records:
            key = normalize_address(build_address(row, address_fm, fallback_city, fallback_state))
            seen.setdefault(key, row)
        return list(seen.values())

    address_fm = FieldMap(address_field=pm.address_field, address_field_fallbacks=pm.address_field_fallbacks, address_components=pm.address_components)
    best_by_address: dict[str, dict] = {}
    best_year_by_address: dict[str, float] = {}
    for row in records:
        key = normalize_address(build_address(row, address_fm, fallback_city, fallback_state))
        try:
            year = float(row.get(pm.assessment_year_field) or 0)
        except (TypeError, ValueError):
            year = 0
        if key not in best_by_address or year > best_year_by_address[key]:
            best_by_address[key] = row
            best_year_by_address[key] = year
    return list(best_by_address.values())


def find_overdue_leads_without_permit(parcel_records: list[dict], pm: ParcelFieldMap, parcel_dataset: Dataset,
                                       permitted_addresses: set[str], permit_dataset_start: date,
                                       fallback_city: str = "", fallback_state: str = "") -> list[dict]:
    """THE GAP-CLOSER. A parcel with no matching roof permit is only a usable lead if
    its EXPECTED first reroof (year_built + material lifespan) falls WITHIN the
    permit dataset's covered window. If that expected reroof year is BEFORE the
    permit dataset even starts, we genuinely cannot tell whether it was reroofed
    just before digital records began -- so we deliberately do NOT claim a lead
    there, rather than overclaim confidence we don't have."""
    leads = []
    today = date.today()

    address_fm = FieldMap(address_field=pm.address_field, address_field_fallbacks=pm.address_field_fallbacks, address_components=pm.address_components)

    for row in parcel_records:
        year_built_raw = row.get(pm.year_built_field)
        try:
            year_built = int(float(year_built_raw))
        except (TypeError, ValueError):
            continue
        if year_built <= 0 or year_built > today.year:
            continue

        addr = build_address(row, address_fm, fallback_city, fallback_state)
        if normalize_address(addr) in permitted_addresses:
            continue  # already has SOME roof permit on record -- not a "no permit" case

        raw_material = row.get(pm.material_field) if pm.material_field else None
        _, provisional_formula = classify_material(raw_material)
        subtype = detect_shingle_subtype(raw_material) if provisional_formula == ASPHALT_FORMULA else None
        lifespan = subtype[1] if subtype else expected_lifespan_years(raw_material)
        expected_reroof_year = year_built + lifespan

        if expected_reroof_year <= permit_dataset_start.year:
            # The home's first expected reroof would have happened BEFORE this
            # permit dataset's digital history even starts -- we genuinely can't
            # tell whether it was reroofed right before records began. Not a lead.
            continue
        if expected_reroof_year > today.year:
            # The expected reroof point is still in the FUTURE -- this roof simply
            # isn't due yet, which is a completely different thing from "overdue
            # with no permit." Not a lead. (A long-lifespan material like slate/tile
            # is the common case this catches: expected_reroof_year lands decades
            # out, which must never be reported as a negative "years overdue.")
            continue

        material, formula = classify_material(raw_material)
        if subtype:
            material = f"{material} ({subtype[0]})"
        years_overdue = today.year - expected_reroof_year

        leads.append({
            "address": addr,
            "latitude": row.get(pm.lat_field) if pm.lat_field else None,
            "longitude": row.get(pm.lon_field) if pm.lon_field else None,
            "last_known_roof_permit_date": "",
            "estimated_roof_age_years": today.year - year_built,
            "roofing_material": material,
            "suggested_formula": formula,
            "confidence": "medium",
            "reasoning": (f"no roofing permit on record; built {year_built}, expected first reroof by "
                          f"{expected_reroof_year} (assuming a {lifespan}-year {material} lifespan), and "
                          f"no permit has appeared despite {permit_dataset_start.year}-present digital "
                          f"coverage -- {years_overdue} year(s) past the expected window"),
            "source_dataset": f"{parcel_dataset.domain}/{parcel_dataset.dataset_id}",
        })

    leads.sort(key=lambda l: l["estimated_roof_age_years"], reverse=True)
    return leads


# --- Florida statewide parcel fallback (ArcGIS, not Socrata) ---------------
# Florida is a special case worth a dedicated integration, found while surveying
# ArcGIS Hub for sources Socrata doesn't have: every one of its 67 counties submits
# its property-appraiser data to the state Department of Revenue in the SAME schema
# (the "NAL" format), and the combined statewide roll is published as one public,
# no-auth ArcGIS layer -- 10.9 million parcels in one place, with real year-built
# fields, covering towns that have zero Socrata presence at all. That's the one
# place ArcGIS Hub actually has the cross-city schema standardization Socrata has;
# everywhere else it doesn't, which is why a generic ArcGIS integration isn't worth
# building but this one, Florida-specific one is. Verified live: PHY_CITY (text)
# equality queries reliably time out on this 11-million-row table, so city-name
# queries were never an option.
#
# This USED to be ZIP-driven (filter on PHY_ZIPCD), but as of a live outage first
# seen 2026-12-22 that held for 6+ days straight, ANY predicate at all on PHY_ZIPCD
# (=, IN, a range -- even combined with other working filters) reliably fails with
# a 400 "Cannot perform query. Invalid query parameters." The field's own data reads
# back fine (sampled rows show normal values like 32609), and other numeric fields
# filter fine (CO_NO, ACT_YR_BLT) -- this looks like a broken attribute index
# specific to PHY_ZIPCD on the provider's side, not a transient load issue, and
# there's no sign it's coming back. So this is now CO_NO-driven (Florida DOR's own
# county number, 11-77 for the 67 counties -- see FL_COUNTY_NUMBERS) instead:
# fetch every parcel in a county meeting the age cutoff, and read each row's own
# PHY_ZIPCD value out of the results rather than ever putting it in a WHERE clause.
FL_CADASTRAL_URL = ("https://services9.arcgis.com/Gh9awoU677aKree0/arcgis/rest/services/"
                     "Florida_Statewide_Cadastral/FeatureServer/0/query")
# Hard-coded and deliberately short: this dataset ALSO carries OWN_NAME, OWN_ADDR1/2,
# FIDU_NAME, and other homeowner-identifying fields -- excluded here by never being
# in outFields at all, not by filtering them out after the fact. The assertion below
# is a real, enforced guardrail, same spirit as _is_pii_field above: if a future edit
# ever adds one of those fields to this list, the program refuses to run rather than
# silently starting to request personal data over the wire.
FL_CADASTRAL_OUT_FIELDS = "PARCEL_ID,PHY_ADDR1,PHY_ADDR2,PHY_CITY,PHY_ZIPCD,ACT_YR_BLT,EFF_YR_BLT"
assert not any(_is_pii_field(f) for f in FL_CADASTRAL_OUT_FIELDS.split(",")), \
    "FL_CADASTRAL_OUT_FIELDS must never include a personal-identifying field"

# Florida DOR's own county-number scheme (CO_NO in the NAL schema): confirmed live
# via a returnDistinctValues query against this exact layer to be 11-77 inclusive,
# consecutively, for the 67 real counties (plus a handful of CO_NO=0 rows, which
# looked like junk/unassigned parcels and are deliberately excluded here).
FL_COUNTY_NUMBERS = list(range(11, 78))


# Guards every individual HTTP request this FL integration makes to the shared
# cadastral layer -- both the normal per-page requests below AND the OBJECTID-batch
# fallback's requests (see _fetch_fl_county_ids_batch) -- so that no matter how many
# counties/batches are in flight across however many threads, at most this many
# real connections to the service are ever open at once. A single process-wide
# semaphore at the leaf (one HTTP call) rather than wrapping a whole county's fetch
# is what lets the ID-batch fallback safely run its own internal batch concurrency
# without risking tripping this session's own outbound proxy connection limit
# (confirmed live: raising concurrency past ~6-10 does that -- see
# /root/.ccr/README.md's 429/503 and "unexpected disconnect" sections).
_FL_REQUEST_LIMIT = threading.Semaphore(6)

# Separate from _FL_REQUEST_LIMIT above: caps how many counties may be in the
# slow OBJECTID-fallback phase at once, process-wide. Confirmed live: once the
# easy counties are done, most of what's left are the big ones that all need
# this fallback, and with MAX_WORKERS letting many run concurrently, 8+ giant
# counties ended up fighting over the same 6-request budget at once -- a full
# 2-hour export window passed with EVERY one of them still in flight and NONE
# completed (so nothing got saved -- a county's fallback progress isn't
# persisted until the whole county finishes). Capping concurrent fallbacks
# means fewer counties are "in flight" at a time, so each gets a real share of
# the request budget and more of them actually finish (and get saved) inside
# one export window, instead of many finishing none.
_FL_FALLBACK_COUNTY_LIMIT = threading.Semaphore(2)


def _fl_cadastral_request(params: dict, use_post: bool = False) -> tuple[dict | None, str | None]:
    """One rate-limited HTTP call to the FL cadastral layer. Returns (data, error) --
    error is a human-readable string on any failure (network error, non-JSON body,
    or the layer's own {"error": ...} response shape), None on success."""
    with _FL_REQUEST_LIMIT:
        try:
            if use_post:
                resp = requests.post(FL_CADASTRAL_URL, data=params, timeout=75)
            else:
                resp = requests.get(FL_CADASTRAL_URL, params=params, timeout=75)
            resp.raise_for_status()
            data = resp.json()
        except (requests.exceptions.RequestException, ValueError) as e:
            return None, str(e)
    if "error" in data:
        return None, data["error"].get("message") or "unknown error"
    return data, None


def _fl_feats_to_records(feats: list[dict]) -> list[dict]:
    records = []
    for feat in feats:
        attrs = dict(feat.get("attributes", {}))
        centroid = feat.get("centroid") or {}
        attrs["_lat"] = centroid.get("y")
        attrs["_lon"] = centroid.get("x")
        records.append(attrs)
    return records


def _fetch_fl_county_ids_batch(co_no: int, ids: list[int], retries: int,
                                retry_delay_seconds: float) -> tuple[list[dict], bool]:
    """One batch of a county's OBJECTID-based fallback fetch (see
    fetch_fl_statewide_county_parcels) -- looks up attributes for a known, bounded
    list of IDs via a POST (a GET with many IDs in the querystring hits this
    service's own URL-length limit -- confirmed live). OBJECTID is the primary
    indexed key, so this stays reliable even for the counties where a broad CO_NO
    scan's feature materialization is broken."""
    params = {
        "where": f"OBJECTID IN ({','.join(str(i) for i in ids)})",
        "outFields": FL_CADASTRAL_OUT_FIELDS,
        "returnGeometry": "false",
        "returnCentroid": "true",
        "outSR": "4326",
        "f": "json",
    }
    for attempt in range(1 + retries):
        data, error = _fl_cadastral_request(params, use_post=True)
        if error is None:
            return _fl_feats_to_records(data.get("features", [])), True
        if attempt < retries:
            time.sleep(retry_delay_seconds)
    print(f"  Florida county {co_no}: an OBJECTID batch of {len(ids)} failed {1 + retries} "
          f"times in a row ({error}); giving up on this batch.")
    return [], False


def fetch_fl_statewide_county_parcels(co_no: int, cutoff_year: int, page_size: int = 2000,
                                       max_pages: int = 5000, page_retries: int = 5,
                                       page_retry_delay_seconds: float = 5,
                                       id_batch_size: int = 400, id_batch_retries: int = 2,
                                       id_batch_concurrency: int = 6,
                                       already_done_batches: set[int] | None = None,
                                       on_batch_done=None) -> tuple[list[dict], bool]:
    """Fetches raw Florida DOR cadastral parcel attributes for one county (by its
    DOR CO_NO, not a ZIP -- see the module comment above for why). returnCentroid
    gives a cheap per-parcel lat/lon without the full polygon geometry payload.
    page_size caps at this layer's own maxRecordCount (2000).

    Returns (records, complete). Tries the normal, fast path first: a CO_NO +
    ACT_YR_BLT-cutoff-filtered query, paginated via resultOffset (a necessary, not
    sufficient, age condition -- see fl_parcel_to_lead for why the real age check
    also considers EFF_YR_BLT, which can only be >= it). That path is reliable for
    most counties (confirmed live), but an occasional single page comes back with
    the same 400 "Cannot perform query" error the old ZIP-based queries always got,
    retried at the same offset up to page_retries times.

    For a HANDFUL of counties, though, that whole query shape is broken no matter
    how it's narrowed -- confirmed live for Broward (16), Miami-Dade (23), and Palm
    Beach (60): even a single-YEAR slice of just one of those counties fails the
    same way every time, while `returnIdsOnly` for the exact same CO_NO filter (no
    year filter -- combining it with CO_NO times out for these counties too, so it's
    dropped here; the age cutoff is only a pre-filter anyway, not relied on for
    correctness) answers in under a second, and fetching attributes back by a known,
    bounded OBJECTID list works fine. So when the normal path can't complete even
    after its retries, this falls back to that: list every OBJECTID for the county,
    then fetch attributes in parallel batches of id_batch_size (empirically, much
    bigger batches -- 1000+ -- get dramatically slower per row, not faster, on this
    service; smaller batches with real concurrency win). This is far slower than the
    normal path (one HTTP round-trip per few hundred parcels instead of per 2000),
    but it's the only way found so far to get a complete, correct result for these
    specific counties at all.

    already_done_batches/on_batch_done make that fallback resumable ACROSS separate
    calls (not just within one): for the biggest counties (Broward alone is ~1900
    batches) the whole export process routinely gets killed mid-fallback long before
    every batch finishes, and without this, every restart threw away all of that
    work and started the county over from batch 0 -- confirmed live as the actual
    cause of several full 2-hour export windows finishing zero new counties. The
    caller (export_state_data.py) persists each successful batch's rows to its own
    DB immediately via on_batch_done and remembers which batch indices are already
    saved; already_done_batches is that set, so a resumed call only fetches what's
    still missing. This relies on returnIdsOnly giving back the same set of IDs
    batch-for-batch between calls (sorted here rather than trusted as-returned, so
    batch boundaries don't depend on the service's own ordering) -- a safe
    assumption for a read-only tax-roll layer that isn't being edited while this
    runs."""
    records: list[dict] = []
    offset = 0
    page_num = 0
    attempt = 0
    while page_num < max_pages:
        params = {
            "where": f"CO_NO={int(co_no)} AND ACT_YR_BLT > 0 AND ACT_YR_BLT <= {cutoff_year}",
            "outFields": FL_CADASTRAL_OUT_FIELDS,
            "returnGeometry": "false",
            "returnCentroid": "true",
            "outSR": "4326",
            "resultRecordCount": page_size,
            "resultOffset": offset,
            "f": "json",
        }
        data, error = _fl_cadastral_request(params)
        if error is not None:
            attempt += 1
            if attempt > page_retries:
                print(f"  Florida county {co_no} page {page_num + 1} ({error}) failed "
                      f"{attempt} times in a row; falling back to the slower OBJECTID-based "
                      f"fetch for this county.")
                break
            print(f"  Florida county {co_no} page {page_num + 1} failed ({error}), "
                  f"retrying the same page (attempt {attempt}/{page_retries})...")
            time.sleep(page_retry_delay_seconds * (2 ** (attempt - 1)))  # exponential backoff
            continue  # same offset, same page_num -- not counted as progress
        attempt = 0
        feats = data.get("features", [])
        if not feats:
            return records, True  # naturally done (legitimately no more rows)
        print(f"  ...Florida county {co_no} page {page_num + 1}: {len(feats)} rows fetched")
        records.extend(_fl_feats_to_records(feats))
        if not data.get("exceededTransferLimit"):
            return records, True  # naturally done, got everything
        offset += page_size
        page_num += 1
    else:
        print(f"  Florida county {co_no}: hit max_pages ({max_pages}) without reaching the end -- "
              f"falling back to the slower OBJECTID-based fetch for this county.")

    # Fallback path: the normal query shape doesn't work for this county at all --
    # list its OBJECTIDs (CO_NO filter alone, no year filter: fast and reliable,
    # confirmed live even for the biggest counties) and fetch attributes by ID in
    # parallel batches instead. Discards whatever the normal path partially
    # collected above -- the ID-based fetch here is NOT year-filtered server-side
    # (combining CO_NO with ACT_YR_BLT reliably times out for these counties), so
    # it gets the WHOLE county and is the authoritative, complete result on success.
    with _FL_FALLBACK_COUNTY_LIMIT:
        id_data, id_error = _fl_cadastral_request({
            "where": f"CO_NO={int(co_no)}", "returnIdsOnly": "true", "f": "json"})
        if id_error is not None:
            print(f"  Florida county {co_no}: OBJECTID fallback couldn't even list IDs ({id_error}).")
            return records, False
        all_ids = sorted(id_data.get("objectIds") or [])
        if not all_ids:
            return [], True  # genuinely empty county
        batches = [all_ids[i:i + id_batch_size] for i in range(0, len(all_ids), id_batch_size)]
        done = already_done_batches or set()
        pending = [(i, b) for i, b in enumerate(batches) if i not in done]
        if done:
            print(f"  Florida county {co_no}: resuming OBJECTID fallback -- {len(done)} of "
                  f"{len(batches)} batch(es) already fetched and saved in a prior run, "
                  f"{len(pending)} left.")
        else:
            print(f"  Florida county {co_no}: {len(all_ids)} parcels total, fetching via the OBJECTID "
                  f"fallback in {len(batches)} batch(es) of {id_batch_size} (this is slow -- normal "
                  f"for this county, not a sign anything new is wrong)...")
        if not pending:
            print(f"  Florida county {co_no}: OBJECTID fallback complete, all {len(batches)} "
                  f"batch(es) already accounted for from a prior run.")
            return [], True
        fallback_records: list[dict] = []
        failed_batches = 0
        with ThreadPoolExecutor(max_workers=id_batch_concurrency) as ex:
            futs = {ex.submit(_fetch_fl_county_ids_batch, co_no, batch, id_batch_retries,
                               page_retry_delay_seconds): idx
                    for idx, batch in pending}
            for fut in as_completed(futs):
                idx = futs[fut]
                batch_records, ok = fut.result()
                if not ok:
                    failed_batches += 1
                    continue
                if on_batch_done is not None:
                    on_batch_done(idx, batch_records)  # persisted by the caller immediately
                else:
                    fallback_records.extend(batch_records)
        if failed_batches:
            print(f"  Florida county {co_no}: {failed_batches} of {len(pending)} new OBJECTID "
                  f"batch(es) failed even after retries -- county is still INCOMPLETE "
                  f"({len(done)} batch(es) already saved).")
            return fallback_records, False
        print(f"  Florida county {co_no}: OBJECTID fallback complete, all {len(batches)} batch(es) "
              f"accounted for.")
        return fallback_records, True


# Cached per (co_no, cutoff_year): a single interactive search by ZIP (or a
# multi-ZIP city search via fetch_fl_statewide_leads_for_city) ends up fetching
# the SAME county's full parcel list for every ZIP that lands in it -- caching
# means a city spanning several ZIPs in one county only pays for that county once.
# A plain dict, not lru_cache: an INCOMPLETE fetch (see fetch_fl_statewide_county_parcels)
# must never be cached, so the next lookup for that county gets a fresh, real attempt
# instead of being stuck replaying the same gap for the rest of this process's life.
_fl_county_parcels_cache: dict[tuple[int, int], tuple[dict, ...]] = {}


def _fetch_fl_statewide_county_parcels_cached(co_no: int, cutoff_year: int) -> tuple[dict, ...]:
    key = (co_no, cutoff_year)
    if key in _fl_county_parcels_cache:
        return _fl_county_parcels_cache[key]
    records, complete = fetch_fl_statewide_county_parcels(co_no, cutoff_year)
    result = tuple(records)
    if complete:
        _fl_county_parcels_cache[key] = result
    return result


def fetch_fl_statewide_parcels(target_zip: str, cutoff_year: int) -> list[dict]:
    """Fetches raw Florida DOR cadastral parcel attributes for one ZIP code. Since
    PHY_ZIPCD can no longer be filtered on server-side at all (see the module
    comment above), this looks up the ZIP's county via FL_ZIP_TO_COUNTY, fetches
    that WHOLE county's qualifying parcels, and filters down to the target ZIP in
    Python -- correct, but a real cost for a single-ZIP interactive search in a
    large county (e.g. Miami-Dade). That's an accepted trade-off: this path is
    already a last-resort fallback (see the callers' own docstrings), not the
    primary interactive search mechanism."""
    co_no = FL_ZIP_TO_COUNTY.get(str(target_zip))
    if co_no is None:
        print(f"  ZIP {target_zip} isn't in Florida's ZIP-to-county map; skipping "
              f"the statewide parcel fallback for it.")
        return []
    county_records = _fetch_fl_statewide_county_parcels_cached(co_no, cutoff_year)
    target = str(int(target_zip))
    return [dict(r) for r in county_records if str(int(r.get("PHY_ZIPCD") or 0)) == target]


def fl_parcel_to_lead(attrs: dict, min_age_years: float) -> dict | None:
    """Converts one Florida cadastral row into a lead, or None if it doesn't qualify.
    Age is computed from whichever of ACT_YR_BLT (original construction) and
    EFF_YR_BLT (resets upward when a renovation is recorded) is MORE RECENT -- the
    conservative choice, since a renovated property is less likely to still have its
    original roof than its construction year alone would suggest, and under-claiming
    age is the safer failure mode here than over-claiming it."""
    addr1 = str(attrs.get("PHY_ADDR1") or "").strip()
    if not addr1 or "UNASSIGNED" in addr1.upper():
        # Real, verified placeholder value (truncated at the field's 40-char limit to
        # "UNASSIGNED LOCATION RE..."): Florida county appraisers use this for parcels
        # with no real situs address (vacant land, common areas, etc.) -- not a usable
        # lead, same category as Cambridge's year_built=0/material=None condo rows.
        return None
    try:
        act_built = int(float(attrs.get("ACT_YR_BLT") or 0))
    except (TypeError, ValueError):
        act_built = 0
    try:
        eff_built = int(float(attrs.get("EFF_YR_BLT") or 0))
    except (TypeError, ValueError):
        eff_built = 0
    effective_year = max(act_built, eff_built)
    if effective_year <= 0 or effective_year > date.today().year:
        return None

    age_years = date.today().year - effective_year
    if age_years < min_age_years:
        return None

    addr2 = str(attrs.get("PHY_ADDR2") or "").strip()
    city = str(attrs.get("PHY_CITY") or "").strip()
    zipcd = attrs.get("PHY_ZIPCD")
    zip_str = str(int(zipcd)) if zipcd else ""

    address = addr1
    if addr2:
        address += f" {addr2}"
    if city:
        address += f", {city}, FL"
    if zip_str:
        address += f" {zip_str}"

    renovation_note = (f" (effective year built {eff_built} per a recorded renovation -- used "
                        f"instead of the {act_built} original construction year)"
                        if eff_built > act_built else "")

    return {
        "address": address,
        "latitude": attrs.get("_lat"),
        "longitude": attrs.get("_lon"),
        "last_known_roof_permit_date": "",
        "estimated_roof_age_years": age_years,
        "roofing_material": "Unknown",
        "suggested_formula": "Unknown -- verify in person before choosing a formula",
        "confidence": "medium",
        "reasoning": (f"Florida statewide county-assessor record, not a permit (no local permit "
                      f"dataset to cross-reference against here); built {effective_year}{renovation_note} "
                      f"-- age is an estimate from assessor data alone, not confirmed against any "
                      f"roofing permit"),
        "source_dataset": "fl_statewide_cadastral (ArcGIS, FL Dept. of Revenue parcel roll)",
    }


def fetch_fl_statewide_leads(target_zip: str, min_age_years: float) -> list[dict]:
    """The FL statewide parcel fallback's one public entry point: fetch + convert +
    sort, used both when a FL location has no Socrata permit dataset at all
    (run_search) and when it has one but no Socrata parcel dataset for the gap-fill
    cross-reference (_find_parcel_gap_leads)."""
    cutoff_year = date.today().year - int(min_age_years)
    records = fetch_fl_statewide_parcels(target_zip, cutoff_year)
    leads = []
    for attrs in records:
        lead = fl_parcel_to_lead(attrs, min_age_years)
        if lead:
            leads.append(lead)
    leads.sort(key=lambda l: l["estimated_roof_age_years"], reverse=True)
    return leads


def fetch_fl_statewide_leads_for_city(city: str, min_age_years: float,
                                       log: Any = print) -> tuple[list[dict], str]:
    """A --town/--address search for a Florida city with no Socrata permit dataset has
    no single ZIP to hand fetch_fl_statewide_leads (that function's only query
    capability) -- this resolves the city to every ZIP code on file for it (via
    get_zips_for_city) and merges the results, deduping by address. Returns
    (leads, note) -- note is empty if the city resolved cleanly, or explains the
    approximation/failure otherwise, for the caller to fold into its coverage_note."""
    zips = get_zips_for_city(city, "FL")
    if not zips:
        return [], ""
    log(f"Resolved {city}, FL to {len(zips)} ZIP code(s) to search "
        f"(Florida's statewide layer has no city-query capability of its own).")
    seen_addresses: set[str] = set()
    leads: list[dict] = []
    failed_zips = 0
    for z in zips:
        try:
            zip_leads = fetch_fl_statewide_leads(z, min_age_years)
        except (requests.exceptions.RequestException, ValueError):
            failed_zips += 1
            continue
        for lead in zip_leads:
            if lead["address"] in seen_addresses:
                continue
            seen_addresses.add(lead["address"])
            leads.append(lead)
    leads.sort(key=lambda l: l["estimated_roof_age_years"], reverse=True)
    note = (f"Searched by city name, not ZIP: covers the {len(zips)} ZIP code(s) "
            f"zippopotam.us has on file for {city}, FL (capped at 25 for very large "
            f"cities) -- for a city with more ZIPs than that, or to guarantee full "
            f"coverage, search by --zip instead.")
    if failed_zips:
        note += f" {failed_zips} of those ZIP(s) failed to respond and were skipped."
    return leads, note


# ---------------------------------------------------------------------------
# ArcGIS-hosted permit sources (non-Florida)
#
# Unlike Socrata, ArcGIS has no shared cross-jurisdiction catalog or schema --
# every city/county publishes its own field names, date formats, and way of
# marking a permit as roofing. These sources were found one jurisdiction at a
# time by hand (live HTTP-probed, not guessed), for places confirmed to have
# NO Socrata permit dataset at all. Each one is hardcoded deliberately: there
# is nothing generic to infer here the way guess_field_mapping does for
# Socrata, so pretending otherwise would just hide real per-source quirks.
# ---------------------------------------------------------------------------

@dataclass
class ArcGISPermitSource:
    name: str
    state: str
    cities: frozenset[str]  # lowercase city names this source's data is used for
    url: str
    out_fields: str
    date_field: str
    date_is_string: bool  # True: compare as a plain string literal. False: ArcGIS DATE 'YYYY-MM-DD' literal.
    roof_where: str  # the WHERE fragment identifying a roofing permit (hand-verified per source)
    fm: FieldMap  # reused purely for its address_field/address_components/zip_field machinery
    coverage_note: str
    extra_where: str | None = None  # an additional required clause, e.g. Boulder County's Module='Building'
    # Set ONLY for a source whose roofing clauses are each reliable alone but time out
    # when OR'd together (confirmed live for Minneapolis) -- when set, this is queried
    # as several independent fetches merged client-side, and `roof_where` above is
    # ignored (it's still required on the dataclass, so it's set to the first
    # alternative by convention, never actually sent).
    roof_where_alternatives: list[str] | None = None
    has_geometry: bool = True  # False for ArcGIS "table" layers (no lat/lon at all)
    zip_like_in_combined_address: bool = False  # True for a combined address field that embeds the ZIP as text
    description_fields: list[str] = field(default_factory=list)
    fallback_city: str = ""
    fallback_state: str = ""
    # Set ONLY for a source whose own roofing/date filter is too long or expensive for GET
    # (confirmed live for Philadelphia PERMITS: the full REROOF-KW-on-approvedscopeofwork
    # clause times out on GET but completes fine on POST) -- sends the query as a POST body
    # to the same /query URL instead.
    use_post: bool = False
    # Set ONLY for a source whose permit records are split across several ArcGIS layers that
    # share the same schema but live at different URLs (confirmed live: DC's one-feature-
    # layer-per-year DCRA feed, Hartford's three period tables) -- each URL is queried with
    # the same roof_where/date_field/out_fields, merged client-side and deduped same as
    # roof_where_alternatives. When set, this is the complete list of URLs to query --
    # `url` above is still required by the dataclass, so it's set to one of them by
    # convention (the most current layer), never queried a second time on its own.
    url_alternatives: list[str] | None = None
    # True for a ZIP field stored as ZIP+4 text (e.g. Philadelphia's "19128-4924") -- an exact
    # `=` match against a plain 5-digit ZIP would find nothing, so the server-side filter uses
    # a prefix LIKE instead (confirmed live). The client-side re-check already handles this
    # correctly via str.startswith, so only the server-side clause needed the fix.
    zip_field_prefix_match: bool = False
    # False ONLY for a string date field that isn't lexicographically sortable (e.g. Worcester's
    # "8/19/2026" M/D/YYYY format, confirmed live) -- a server-side string `<=` comparison
    # against an ISO cutoff would silently return wrong rows, so the date clause is left out of
    # the server-side filter entirely and the existing client-side age check (after parsing)
    # does all the filtering instead. Irrelevant when date_is_string is False.
    date_string_sortable: bool = True
    # Set ONLY for a source whose street address is split across several raw fields with no
    # single combined one to use as address_field (confirmed live: Portland, OR's HOUSE/
    # DIRECTION/PROPSTREET/STREETTYPE -- "11518" / "NE" / "SANDY" / "BLVD"). Each listed field
    # is stripped and joined with a space, in the order given, into a synthetic
    # "_combined_address" row value before build_address runs; set fm.address_field to
    # "_combined_address" to use it. Unlike address_components (which only has "number"/
    # "street"/"suffix" slots), this allows an arbitrary number of fields in any order, which
    # a directional prefix between house number and street name needs.
    address_combine_fields: list[str] | None = None
    # Extra date fields tried in order, left to right, whenever date_field itself is NULL on
    # a row (confirmed live: Portland, OR's ISSUED is often null on land-use-review rows, with
    # CREATEDATE or FINALED usable instead) -- same idea as FieldMap's zip_field_fallbacks.
    date_field_fallbacks: list[str] = field(default_factory=list)


ARCGIS_PERMIT_SOURCES: list[ArcGISPermitSource] = [
    ArcGISPermitSource(
        name="Douglas County, CO (All_Permits_View)",
        state="CO",
        cities=frozenset({"castle rock", "parker", "lone tree", "highlands ranch",
                           "castle pines", "franktown", "sedalia", "larkspur", "louviers"}),
        url="https://services.arcgis.com/seTexOicoRXDvRsJ/arcgis/rest/services/All_Permits_View/FeatureServer/0/query",
        out_fields="ORIGINAL_ADDRESS_1,ORIGINAL_ADDRESS_2,ORIGINAL_CITY,ORIGINAL_ZIP,ISSUED_DATE,"
                    "PERMIT_JOB_TYPE,DESCRIPTION",
        date_field="ISSUED_DATE", date_is_string=False,
        roof_where="PERMIT_JOB_TYPE='Roofing'",
        has_geometry=False,  # a table layer -- no lat/lon available for this source at all
        fm=FieldMap(address_components={"street": "ORIGINAL_ADDRESS_1", "suffix": "ORIGINAL_ADDRESS_2",
                                         "city": "ORIGINAL_CITY", "zip": "ORIGINAL_ZIP"},
                     zip_field="ORIGINAL_ZIP"),
        description_fields=["DESCRIPTION"],
        coverage_note=("Douglas County, CO permit data (ISSUED_DATE) runs back to 1986 -- the deepest "
                        "history found among this project's ArcGIS sources. No lat/lon field, so these "
                        "leads can't be used with --radius."),
    ),
    ArcGISPermitSource(
        name="Boulder, CO (Construction_Permits)",
        state="CO",
        cities=frozenset({"boulder"}),
        url="https://services.arcgis.com/ePKBjXrBZ2vEEgWd/arcgis/rest/services/Construction_Permits/FeatureServer/0/query",
        out_fields="OriginalAddress,OriginalCity,OriginalZip,IssuedDate,PermitType,PermitWorkType,Description",
        date_field="IssuedDate", date_is_string=True,  # stored as a plain 'YYYY-MM-DD' string, not a Date field
        roof_where="PermitType='Roofing Replacement Permit'",
        has_geometry=False,  # a table layer -- no lat/lon available for this source at all
        fm=FieldMap(address_components={"street": "OriginalAddress", "city": "OriginalCity",
                                         "zip": "OriginalZip"}, zip_field="OriginalZip"),
        description_fields=["Description", "PermitWorkType"],
        coverage_note=("Boulder, CO permit data (IssuedDate) runs back to 1979. No lat/lon field, so "
                        "these leads can't be used with --radius."),
    ),
    ArcGISPermitSource(
        name="Boulder County, CO -- unincorporated (OP_Accela_Point)",
        state="CO",
        # A deliberately conservative list of unincorporated Boulder County communities with
        # no town government of their own (and so no permit department of their own) -- a
        # town like Lafayette or Louisville is incorporated and NOT covered by this source.
        cities=frozenset({"niwot", "gunbarrel", "jamestown", "ward", "allenspark",
                           "pinecliffe", "eldorado springs", "hygiene", "altona"}),
        url="https://maps.bouldercounty.org/arcgis/rest/services/PLANNING/OP_Accela_Point/MapServer/0/query",
        out_fields="Address,ApplicationDate,Type,Module,Description",
        date_field="ApplicationDate", date_is_string=False,
        roof_where="Type='Re-Roof'",
        extra_where="Module='Building'",  # the layer mixes Building/Planning/Code records
        has_geometry=True,
        fm=FieldMap(address_field="Address"),  # street only -- no city/zip field exists in this layer at all
        description_fields=["Description"],
        coverage_note=("Boulder County, CO (unincorporated) permit data (ApplicationDate) runs back to "
                        "1900. This source's Address field never includes a city or ZIP, so results "
                        "can't be matched to a ZIP exactly -- they're approximated instead by distance "
                        "from the ZIP's own center point."),
    ),
    ArcGISPermitSource(
        name="Wichita / Sedgwick County, KS (MABCD)",
        state="KS",
        cities=frozenset({"wichita", "maize", "goddard", "mulvane", "derby",
                           "valley center", "andale", "bel aire", "park city", "clearwater"}),
        url="https://gismaps.wichita.gov/ageweb/rest/services/MISC/MABCD/MapServer/1/query",
        out_fields="InwardAddress,City,PostalCode,ApplicationDate,PermitDesc,WorkType",
        date_field="ApplicationDate", date_is_string=False,
        roof_where="PermitDesc LIKE '%Roofing%'",  # real text is " Roofing and/or Siding Permit"
        has_geometry=True,
        fm=FieldMap(address_components={"street": "InwardAddress", "city": "City", "zip": "PostalCode"},
                     zip_field="PostalCode"),
        description_fields=["PermitDesc", "WorkType"],
        coverage_note=("Wichita/Sedgwick County, KS permit data (ApplicationDate, there's no separate "
                        "issue date) only runs back to 2018-01-01 -- real coverage of Wichita plus "
                        "several smaller Sedgwick County towns, but shallower history than Douglas or "
                        "Boulder County, CO. Its roofing filter also catches some siding-only jobs "
                        "(the dataset's own category is \"Roofing and/or Siding\")."),
    ),
    ArcGISPermitSource(
        name="Sioux Falls, SD (Data/Community)",
        state="SD",
        cities=frozenset({"sioux falls"}),
        url="https://gis.siouxfalls.gov/arcgis/rest/services/Data/Community/MapServer/3/query",
        out_fields="MAINADDRESS,ISSUEDATE,WORKCLASS,PERMITTYPE",
        date_field="ISSUEDATE", date_is_string=False,
        roof_where="WORKCLASS='Reshingle'",
        has_geometry=True,
        fm=FieldMap(address_field="MAINADDRESS"),  # single combined "street, city, state zip" string
        zip_like_in_combined_address=True,
        description_fields=["PERMITTYPE"],
        coverage_note="Sioux Falls, SD permit data (ISSUEDATE) runs back to 2015-01-02.",
    ),
    ArcGISPermitSource(
        name="Fort Worth, TX (CFW Development Permits)",
        state="TX",
        cities=frozenset({"fort worth"}),
        url="https://mapit.fortworthtexas.gov/ags/rest/services/CIVIC/Permits/MapServer/0/query",
        out_fields="Address,Zip_Code,File_Date,Permit_Type,Permit_Category,B1_WORK_DESC",
        date_field="File_Date", date_is_string=False,  # there's no separate issue date in this layer
        roof_where="(Permit_Category='ReRoof' OR UPPER(B1_WORK_DESC) LIKE '%ROOF%' "
                    "OR UPPER(B1_WORK_DESC) LIKE '%SHINGL%')",
        extra_where="Permit_Type IN ('Residential Building Permit','Commercial Building Permit')",
        has_geometry=True,
        fm=FieldMap(address_components={"street": "Address", "zip": "Zip_Code"}, zip_field="Zip_Code"),
        description_fields=["B1_WORK_DESC"],
        fallback_city="Fort Worth", fallback_state="TX",  # this layer has no city field -- every row is Fort Worth
        coverage_note=("Fort Worth, TX permit data (File_Date, there's no separate issue date) only runs "
                        "back to 2016-01-02. Its roofing filter is a broad keyword match on the work "
                        "description, so a few non-roof jobs that merely mention \"roof\" or \"shingle\" "
                        "may slip through."),
    ),
    ArcGISPermitSource(
        name="Aurora, CO (Building Permits)",
        state="CO",
        cities=frozenset({"aurora"}),
        url="https://ags.auroragov.org/aurora/rest/services/OpenData/MapServer/44/query",
        out_fields="Address,InDate,SubDesc,FolderDesc",
        date_field="InDate", date_is_string=False,
        roof_where="SubDesc IN ('Roofing-RT2','Roofing Commercial-NT2')",
        has_geometry=True,
        fm=FieldMap(address_field="Address"),  # street only -- no city/zip field exists in this layer at all
        description_fields=["FolderDesc"],
        coverage_note=("Aurora, CO permit data only goes back to InDate 2021-12-19 (confirmed live: zero "
                        "roofing permits exist here from 2006-2016) -- at a typical 15+ year --min-age "
                        "this source will almost always come back empty. It's included anyway because "
                        "it's real, verified data, not because it's likely to be useful at this tool's "
                        "usual age threshold. Its Address field never includes a city or ZIP, so ZIP "
                        "searches are approximated by distance from the ZIP's center point."),
    ),
    ArcGISPermitSource(
        name="Adams County, CO -- unincorporated (Eye On Adams)",
        state="CO",
        # Deliberately conservative and short, same reasoning as Boulder County above: this
        # dataset is Adams County's OWN permit system, which (like most Colorado counties)
        # only covers unincorporated land -- Thornton, Northglenn, Commerce City, Brighton,
        # Westminster, and Federal Heights each have their own building department and are
        # NOT assumed to be covered here without separate verification.
        cities=frozenset({"welby", "todd creek", "derby", "strasburg"}),
        url="https://services3.arcgis.com/4PNQOtAivErR7nbT/arcgis/rest/services/"
            "Building_Permits_Eye_On_Adams/FeatureServer/0/query",
        out_fields="CombinedAddress,CaseOpened,TypeOfWork,Description",
        date_field="CaseOpened", date_is_string=False,
        roof_where="TypeOfWork LIKE 'Re Roof%'",  # matches both 'Re Roof' and 'Re Roof; Commerical'
        has_geometry=True,
        fm=FieldMap(address_field="CombinedAddress"),  # street only -- no city/zip field in this layer
        description_fields=["Description"],
        coverage_note=("Adams County, CO (unincorporated) permit data (CaseOpened -- this is when the "
                        "case was opened, there's no separate issue date) runs back to 2011-01-03. Its "
                        "CombinedAddress field never includes a city or ZIP, so ZIP searches are "
                        "approximated by distance from the ZIP's center point."),
    ),
    ArcGISPermitSource(
        name="San Marcos, TX (CoSM Building Permits)",
        state="TX",
        cities=frozenset({"san marcos"}),
        url="https://smgis.sanmarcostx.gov/arcgis/rest/services/Planning/CoSM_BuildingPermits/FeatureServer/0/query",
        out_fields="ADDRESS,ISSUED,TYPE,DESCRIPTION",
        date_field="ISSUED", date_is_string=False,
        roof_where="TYPE='Roofing'",
        has_geometry=True,
        fm=FieldMap(address_field="ADDRESS"),  # street only -- no city/zip field in this layer
        description_fields=["DESCRIPTION"],
        coverage_note=("San Marcos, TX permit data (ISSUED) runs back to 2013-04-19. Its ADDRESS field "
                        "never includes a city or ZIP, so ZIP searches are approximated by distance from "
                        "the ZIP's center point."),
    ),
    ArcGISPermitSource(
        name="St. Paul, MN (Approved Building Permits)",
        state="MN",
        cities=frozenset({"st. paul", "st paul", "saint paul"}),
        url="https://services1.arcgis.com/9meaaHE3uiba0zr8/arcgis/rest/services/"
            "Approved_Building_Permits/FeatureServer/0/query",
        out_fields="ADDRESS,ISSUEDATE,FOLDER_TYPE,FOLDERDESCRIPTION",
        date_field="ISSUEDATE", date_is_string=False,
        roof_where=("FOLDER_TYPE='Building Permit' AND (UPPER(FOLDERDESCRIPTION) LIKE '%REROOF%' "
                     "OR UPPER(FOLDERDESCRIPTION) LIKE '%RE-ROOF%' OR UPPER(FOLDERDESCRIPTION) LIKE '%RE ROOF%' "
                     "OR UPPER(FOLDERDESCRIPTION) LIKE '%ROOF REPLAC%' OR UPPER(FOLDERDESCRIPTION) LIKE '%REPLACE ROOF%' "
                     "OR UPPER(FOLDERDESCRIPTION) LIKE '%NEW ROOF%' OR UPPER(FOLDERDESCRIPTION) LIKE '%ROOFING%' "
                     "OR UPPER(FOLDERDESCRIPTION) LIKE '%RESHINGL%')"),
        has_geometry=True,
        fm=FieldMap(address_field="ADDRESS"),  # street only -- no city/zip field in this layer
        description_fields=["FOLDERDESCRIPTION"],
        coverage_note=("St. Paul, MN permit data (ISSUEDATE) runs 2015-06-30 through mid-2025 -- the "
                        "layer hasn't been updated since, so it's missing anything from roughly the last "
                        "year and a half. Its roofing filter is a broad keyword match on the folder "
                        "description, so a few non-roof jobs mentioning those words in passing may slip "
                        "through. Its ADDRESS field never includes a city or ZIP, so ZIP searches are "
                        "approximated by distance from the ZIP's center point."),
    ),
    ArcGISPermitSource(
        name="Missoula, MT (AddressesWithPermits)",
        state="MT",
        cities=frozenset({"missoula"}),
        url="https://services.arcgis.com/HfwHS0BxZBQ1E5DY/arcgis/rest/services/"
            "AddressesWithPermits_mso/FeatureServer/0/query",
        out_fields="FullAddress,ApplicationDate,B1_PER_TYPE,DescriptionOfWork",
        date_field="ApplicationDate", date_is_string=False,  # application date -- there's no separate issue date
        roof_where=("(B1_PER_TYPE='Roofing' OR ((UPPER(DescriptionOfWork) LIKE '%REROOF%' "
                     "OR UPPER(DescriptionOfWork) LIKE '%RE-ROOF%' OR UPPER(DescriptionOfWork) LIKE '%RE ROOF%' "
                     "OR UPPER(DescriptionOfWork) LIKE '%ROOF REPLAC%' OR UPPER(DescriptionOfWork) LIKE '%REPLACE ROOF%' "
                     "OR UPPER(DescriptionOfWork) LIKE '%NEW ROOF%' OR UPPER(DescriptionOfWork) LIKE '%ROOFING%') "
                     "AND B1_PER_TYPE IN ('Residential Construction','Commercial Construction')))"),
        has_geometry=True,
        fm=FieldMap(address_field="FullAddress"),  # street only -- no city/zip field in this layer
        description_fields=["DescriptionOfWork"],
        coverage_note=("Missoula, MT permit data (ApplicationDate, there's no separate issue date) runs "
                        "back to 2012-09-17. Its roofing filter is a broad keyword match on the work "
                        "description (restricted to residential/commercial construction records), so a "
                        "few non-roof jobs may slip through. Its FullAddress field never includes a city "
                        "or ZIP, so ZIP searches are approximated by distance from the ZIP's center point."),
    ),
    ArcGISPermitSource(
        name="Helena, MT (All Building Permits)",
        state="MT",
        cities=frozenset({"helena"}),
        url="https://services1.arcgis.com/zy02xMI7T6QrPvfO/arcgis/rest/services/"
            "All_Building_Permits_Jan2019_Present/FeatureServer/9/query",
        out_fields="Address,City,Postal_Code,Permit_Issue_Date,Permit_Work_Class",
        date_field="Permit_Issue_Date", date_is_string=False,
        roof_where="Permit_Work_Class='Re-Roof'",
        has_geometry=True,
        # Address is a single field, but it's already a full "street, subdivision\ncity,
        # zip" string (confirmed live) -- using it directly instead of address_components
        # avoids re-appending City/Postal_Code on top of text that already has them.
        fm=FieldMap(address_field="Address", zip_field="Postal_Code"),
        coverage_note=("Helena, MT permit data (Permit_Issue_Date) only runs 2019-01-02 through mid-2024 "
                        "-- the layer hasn't been updated since, so it can't supply anything newer than "
                        "roughly that. Combined with the start date, this is a narrow ~5.5 year window, "
                        "not a deep history."),
    ),
    ArcGISPermitSource(
        name="Minneapolis, MN (CCS_Permits)",
        state="MN",
        cities=frozenset({"minneapolis"}),
        url="https://services.arcgis.com/afSMGVsC7QlRK1kZ/arcgis/rest/services/CCS_Permits/FeatureServer/0/query",
        out_fields="Display,issueDate,workType,permitType,comments",
        date_field="issueDate", date_is_string=False,
        roof_where="workType='RoofWind'",  # unused directly -- see roof_where_alternatives below
        # Confirmed live: OR'ing these into one query times out 3/3 even at 20s, while each
        # alone answers in well under a second -- so each runs as its own query instead, merged
        # and deduped client-side (see fetch_arcgis_permits / roof_where_alternatives).
        roof_where_alternatives=[
            "workType='RoofWind'",  # commercial-only, per the dataset's own category
            "UPPER(comments) LIKE '%REROOF%'",  # broader, catches residential too
            "UPPER(comments) LIKE '%RE-ROOF%'",
        ],
        has_geometry=True,
        fm=FieldMap(address_field="Display"),  # street only -- no city/zip field in this layer
        description_fields=["comments"],
        coverage_note=("Minneapolis, MN permit data (issueDate) runs back to 2016-12-01. Its roofing "
                        "match combines a precise category (commercial 'RoofWind' permits) with a free-"
                        "text keyword search of permit comments (which also catches some residential "
                        "work, but is noisier -- things like porches and rooftop equipment can mention "
                        "\"roof\" without being a reroof). Its Display field never includes a city or "
                        "ZIP, so ZIP searches are approximated by distance from the ZIP's center point."),
    ),
    ArcGISPermitSource(
        name="Columbus, OH (Building Permits)",
        state="OH",
        cities=frozenset({"columbus"}),
        url="https://services1.arcgis.com/9yy6msODkIBzkUXU/arcgis/rest/services/"
            "Building_Permits/FeatureServer/0/query",
        out_fields="SITE_ADDRESS,B1_SITUS_ZIP,ISSUED_DT,B1_PER_CATEGORY",
        date_field="ISSUED_DT", date_is_string=False,
        # Confirmed live: B1_PER_CATEGORY='Re-Roofing' is a clean, unambiguous roofing
        # category, but it was RETIRED after 2014-01-03 -- replaced by a mixed "Roof,
        # Siding, Windows, Doors" category with no description field to separate out
        # the non-roof jobs (confirmed live: no description field at all here). Using
        # that mixed category would mean calling some pure window/door/siding jobs
        # "high confidence" roofing leads with no way to tell which -- deliberately
        # left out rather than guessed at.
        roof_where="B1_PER_CATEGORY='Re-Roofing'",
        has_geometry=True,
        fm=FieldMap(address_components={"street": "SITE_ADDRESS", "zip": "B1_SITUS_ZIP"},
                    zip_field="B1_SITUS_ZIP"),
        coverage_note=("Columbus, OH permit data (ISSUED_DT) is clean roofing data ONLY from "
                        "2010-01-04 through 2014-01-03 -- the city retired this exact roofing "
                        "category after that date and replaced it with a mixed 'Roof, Siding, "
                        "Windows, Doors' category with no description field to isolate real roof "
                        "jobs from it, so that later, noisier data was deliberately left out rather "
                        "than shown as if it were all roofing. Expect results here only for an "
                        "older age threshold (roughly 13+ years as of today)."),
    ),
    ArcGISPermitSource(
        name="Cleveland, OH (Issued Building Permits)",
        state="OH",
        cities=frozenset({"cleveland"}),
        url="https://services3.arcgis.com/dty2kHktVXHrqO8i/arcgis/rest/services/"
            "Building_Permits/FeatureServer/0/query",
        out_fields="PRIMARY_ADDRESS,ISSUE_DATE,PERMIT_SUBTYPE,WORK_DESCRIPTION",
        date_field="ISSUE_DATE", date_is_string=False,
        roof_where=("(UPPER(WORK_DESCRIPTION) LIKE '%REROOF%' OR UPPER(WORK_DESCRIPTION) LIKE '%RE-ROOF%' "
                     "OR UPPER(WORK_DESCRIPTION) LIKE '%ROOFING%' OR UPPER(WORK_DESCRIPTION) LIKE '%ROOF REPLAC%') "
                     "AND UPPER(WORK_DESCRIPTION) NOT LIKE '%SOLAR%'"),
        has_geometry=True,
        # PRIMARY_ADDRESS is already a full "street, city, state, zip" string (confirmed
        # live) -- used directly, same pattern as several sources above.
        fm=FieldMap(address_field="PRIMARY_ADDRESS"),
        zip_like_in_combined_address=True,
        description_fields=["WORK_DESCRIPTION"],
        coverage_note=("Cleveland, OH permit data (ISSUE_DATE) runs back to 2015-01-02. Its roofing "
                        "filter is a keyword match on the work description, so a few non-roof jobs "
                        "mentioning those words in passing may slip through."),
    ),
    ArcGISPermitSource(
        name="Charlotte/Mecklenburg County, NC (Building Permits)",
        state="NC",
        cities=frozenset({"charlotte", "matthews", "mint hill", "pineville",
                           "huntersville", "cornelius", "davidson"}),
        url="https://meckgis.mecklenburgcountync.gov/server/rest/services/"
            "BuildingPermits/FeatureServer/0/query",
        out_fields="projadd,zipcode,issuedate,permitdesc,workdesc",
        date_field="issuedate", date_is_string=False,
        # Confirmed live: a longer keyword union (the full REROOF-KW set used elsewhere)
        # times out on this layer -- this shorter union is the one actually verified to
        # answer reliably, matching the research handoff's own warning about it.
        roof_where=("(UPPER(permitdesc) LIKE '%RE-ROOF%' OR UPPER(permitdesc) LIKE '%REROOF%' "
                     "OR UPPER(permitdesc) LIKE '%RE ROOF%' OR UPPER(permitdesc) LIKE '%ROOFING%' "
                     "OR UPPER(permitdesc) LIKE '%NPR ROOF%' OR UPPER(workdesc) LIKE '%RE-ROOF%' "
                     "OR UPPER(workdesc) LIKE '%REROOF%' OR UPPER(workdesc) LIKE '%ROOFING%') "
                     "AND UPPER(permitdesc) NOT LIKE '%SOLAR%'"),
        has_geometry=True,
        # No city field in this layer at all (confirmed live) -- covers Charlotte plus
        # several smaller Mecklenburg County towns, so no fallback_city is set rather
        # than risk mislabeling a non-Charlotte permit as "Charlotte, NC". The address
        # still carries a real, exact zip.
        fm=FieldMap(address_components={"street": "projadd", "zip": "zipcode"}, zip_field="zipcode"),
        description_fields=["permitdesc", "workdesc"],
        coverage_note=("Charlotte/Mecklenburg County, NC permit data (issuedate) runs back to "
                        "1995-05-04. Its roofing filter is a keyword match on two description "
                        "fields, so a few non-roof jobs may slip through. No city field in the "
                        "data, so addresses here show a ZIP but not a city name."),
    ),
    ArcGISPermitSource(
        name="Greensboro, NC (BI_Permits)",
        state="NC",
        cities=frozenset({"greensboro"}),
        url="https://gis.greensboro-nc.gov/arcgis/rest/services/"
            "OpenGateCity/OpenData_HRES_DS/MapServer/2/query",
        out_fields="FullAddress,IssuedDate,ApplicationType",
        date_field="IssuedDate", date_is_string=False,
        roof_where="ApplicationType LIKE 'Reroof%'",  # space-padded in the source -- confirmed live
        # A MapServer TABLE, not a point layer (confirmed live) -- its XCoord/YCoord are
        # State Plane feet, not lat/lon, so they're not used as geometry here.
        has_geometry=False,
        fm=FieldMap(address_components={"street": "FullAddress"}),  # no zip field in this layer
        fallback_city="Greensboro", fallback_state="NC",
        coverage_note=("Greensboro, NC permit data (IssuedDate) runs back to 1996-01-16. No lat/lon "
                        "or ZIP field at all -- these leads can't be used with --radius, and ZIP "
                        "searches can't be scoped more tightly than the whole city."),
    ),
    ArcGISPermitSource(
        name="Raleigh, NC (Building Permits)",
        state="NC",
        cities=frozenset({"raleigh"}),
        url="https://services.arcgis.com/v400IkDOw1ad7Yad/arcgis/rest/services/"
            "Building_Permits/FeatureServer/0/query",
        out_fields="originaladdress1,originalcity,originalzip,issueddate,proposedworkdescription",
        date_field="issueddate", date_is_string=False,
        roof_where=("(UPPER(proposedworkdescription) LIKE '%REROOF%' OR UPPER(proposedworkdescription) LIKE '%RE-ROOF%' "
                     "OR UPPER(proposedworkdescription) LIKE '%RE ROOF%' OR UPPER(proposedworkdescription) LIKE '%ROOF REPLAC%' "
                     "OR UPPER(proposedworkdescription) LIKE '%REPLACE ROOF%' OR UPPER(proposedworkdescription) LIKE '%NEW ROOF%' "
                     "OR UPPER(proposedworkdescription) LIKE '%ROOFING%' OR UPPER(proposedworkdescription) LIKE '%RESHINGL%' "
                     "OR UPPER(proposedworkdescription) LIKE '%RE-SHINGL%' OR UPPER(proposedworkdescription) LIKE '%SHINGLES%') "
                     "AND UPPER(proposedworkdescription) NOT LIKE '%SOLAR%' "
                     "AND UPPER(proposedworkdescription) NOT LIKE '%PHOTOVOLT%'"),
        has_geometry=True,
        fm=FieldMap(address_components={"street": "originaladdress1", "city": "originalcity", "zip": "originalzip"},
                    zip_field="originalzip"),
        description_fields=["proposedworkdescription"],
        coverage_note=("Raleigh, NC permit data (issueddate) runs back to 2000-05-19. Its roofing "
                        "filter is a keyword match on the work description, excluding solar, so a "
                        "few non-roof jobs may slip through. About 4% of rows carry a placeholder "
                        "ZIP of '11111' (confirmed live) instead of a real one -- those rows simply "
                        "won't match a --zip search rather than matching the wrong one."),
    ),
    ArcGISPermitSource(
        name="Chattanooga, TN (z_permits_Chatt)",
        state="TN",
        cities=frozenset({"chattanooga"}),
        url="https://services2.arcgis.com/cclAu9OKhOfjeUdr/arcgis/rest/services/"
            "Chatt_permits_to_12_31_2025/FeatureServer/25/query",
        out_fields="ADDRESS,CITY,PERMIT_DAT,P_DESC",
        date_field="PERMIT_DAT", date_is_string=False,
        roof_where=("(UPPER(P_DESC) LIKE '%REROOF%' OR UPPER(P_DESC) LIKE '%RE-ROOF%' "
                     "OR UPPER(P_DESC) LIKE '%RE ROOF%' OR UPPER(P_DESC) LIKE '%ROOF REPLAC%' "
                     "OR UPPER(P_DESC) LIKE '%REPLACE ROOF%' OR UPPER(P_DESC) LIKE '%NEW ROOF%' "
                     "OR UPPER(P_DESC) LIKE '%ROOFING%' OR UPPER(P_DESC) LIKE '%RESHINGL%' "
                     "OR UPPER(P_DESC) LIKE '%RE-SHINGL%' OR UPPER(P_DESC) LIKE '%SHINGLES%') "
                     "AND UPPER(P_DESC) NOT LIKE '%SOLAR%' AND UPPER(P_DESC) NOT LIKE '%PHOTOVOLT%'"),
        has_geometry=True,
        fm=FieldMap(address_components={"street": "ADDRESS", "city": "CITY"}),  # no zip field
        description_fields=["P_DESC"],
        coverage_note=("Chattanooga, TN permit data (PERMIT_DAT) runs back to 2006-01-01. Its "
                        "roofing filter is a keyword match on the work description, excluding solar, "
                        "so a few non-roof jobs may slip through. No ZIP field, so ZIP searches are "
                        "approximated by distance from the ZIP's center point."),
    ),
    ArcGISPermitSource(
        name="Asheville, NC (AccelaPermitsView)",
        state="NC",
        cities=frozenset({"asheville"}),
        url="https://gis.ashevillenc.gov/server/rest/services/"
            "Permits/AccelaPermitsView/MapServer/2/query",
        out_fields="address,date_opened,record_type_category",
        date_field="date_opened", date_is_string=False,
        roof_where="record_type_category='Reroof'",
        has_geometry=True,
        # address is already a full "street, city, state zip" string (confirmed live).
        fm=FieldMap(address_field="address"),
        zip_like_in_combined_address=True,
        coverage_note=("Asheville, NC permit data (date_opened) only runs back to 2014-01-02, and "
                        "confirmed live to be very thin before 2017 (just 35 reroof permits in "
                        "2014-2016) -- a typical 15+ year --min-age search will almost always come "
                        "back empty. Included anyway since it's real, verified data."),
    ),
    ArcGISPermitSource(
        name="Fayetteville, AR (Permits)",
        state="AR",
        cities=frozenset({"fayetteville"}),
        url="https://maps.fayetteville-ar.gov/server/rest/services/Permits/MapServer/0/query",
        out_fields="FULLADD,ISSUEDATE,DESCRIPTION",
        date_field="ISSUEDATE", date_is_string=False,
        roof_where=("(UPPER(DESCRIPTION) LIKE '%REROOF%' OR UPPER(DESCRIPTION) LIKE '%RE-ROOF%' "
                     "OR UPPER(DESCRIPTION) LIKE '%RE ROOF%' OR UPPER(DESCRIPTION) LIKE '%ROOF REPLAC%' "
                     "OR UPPER(DESCRIPTION) LIKE '%REPLACE ROOF%' OR UPPER(DESCRIPTION) LIKE '%NEW ROOF%' "
                     "OR UPPER(DESCRIPTION) LIKE '%ROOFING%' OR UPPER(DESCRIPTION) LIKE '%RESHINGL%' "
                     "OR UPPER(DESCRIPTION) LIKE '%RE-SHINGL%' OR UPPER(DESCRIPTION) LIKE '%SHINGLES%') "
                     "AND UPPER(DESCRIPTION) NOT LIKE '%SOLAR%' AND UPPER(DESCRIPTION) NOT LIKE '%PHOTOVOLT%'"),
        has_geometry=True,
        fm=FieldMap(address_components={"street": "FULLADD"}),  # no city/zip field in this layer
        fallback_city="Fayetteville", fallback_state="AR",
        description_fields=["DESCRIPTION"],
        coverage_note=("Fayetteville, AR permit data (ISSUEDATE) -- confirmed live that every "
                        "single reroof permit found is from 2020-08-14 onward, so a typical 15+ "
                        "year --min-age search will almost always come back empty. Included anyway "
                        "since it's real, verified data. No ZIP field, so ZIP searches are "
                        "approximated by distance from the ZIP's center point."),
    ),
    ArcGISPermitSource(
        name="Montgomery, AL (All_Permit_viewlayer)",
        state="AL",
        cities=frozenset({"montgomery"}),
        url="https://services7.arcgis.com/xNUwUjOJqYE54USz/arcgis/rest/services/"
            "All_Permit_viewlayer/FeatureServer/0/query",
        out_fields="PhysicalAddress,IssuedDate,JobDescription",
        date_field="IssuedDate", date_is_string=False,
        roof_where=("(UPPER(JobDescription) LIKE '%REROOF%' OR UPPER(JobDescription) LIKE '%RE-ROOF%' "
                     "OR UPPER(JobDescription) LIKE '%RE ROOF%' OR UPPER(JobDescription) LIKE '%ROOF REPLAC%' "
                     "OR UPPER(JobDescription) LIKE '%REPLACE ROOF%' OR UPPER(JobDescription) LIKE '%NEW ROOF%' "
                     "OR UPPER(JobDescription) LIKE '%ROOFING%' OR UPPER(JobDescription) LIKE '%RESHINGL%' "
                     "OR UPPER(JobDescription) LIKE '%RE-SHINGL%' OR UPPER(JobDescription) LIKE '%SHINGLES%') "
                     "AND UPPER(JobDescription) NOT LIKE '%SOLAR%' AND UPPER(JobDescription) NOT LIKE '%PHOTOVOLT%'"),
        has_geometry=True,
        # PhysicalAddress is already a full "street city state zip" string (confirmed live).
        fm=FieldMap(address_field="PhysicalAddress"),
        zip_like_in_combined_address=True,
        description_fields=["JobDescription"],
        coverage_note=("Montgomery, AL permit data (IssuedDate, this AGOL copy rather than the "
                        "official layer since it has deeper history) runs back to 2014-01-02, but "
                        "confirmed live very thin before 2017 (just 22 reroof permits in 2014-2016) "
                        "-- a typical 15+ year --min-age search will mostly come back empty or "
                        "sparse. Included anyway since it's real, verified data."),
    ),
    ArcGISPermitSource(
        name="Philadelphia, PA (PERMITS / L&I)",
        state="PA",
        cities=frozenset({"philadelphia"}),
        url="https://services.arcgis.com/fLeGjb7u4uXqeF9q/arcgis/rest/services/PERMITS/FeatureServer/0/query",
        out_fields="address,zip,permitissuedate,approvedscopeofwork,typeofwork,commercialorresidential",
        date_field="permitissuedate", date_is_string=False,
        # Wrapped in one more outer paren pair than it looks like it needs -- without it, ANDing
        # this onto the date/zip clauses elsewhere only scopes the second OR branch (AND binds
        # tighter than OR), silently reverting the first branch to an unscoped citywide fetch.
        # Confirmed live: this exact bug made a --zip search page through all of Philadelphia.
        roof_where=("(((UPPER(approvedscopeofwork) LIKE '%REROOF%' OR UPPER(approvedscopeofwork) LIKE '%RE-ROOF%' "
                     "OR UPPER(approvedscopeofwork) LIKE '%RE ROOF%' OR UPPER(approvedscopeofwork) LIKE '%ROOF REPLAC%' "
                     "OR UPPER(approvedscopeofwork) LIKE '%REPLACE ROOF%' OR UPPER(approvedscopeofwork) LIKE '%NEW ROOF%' "
                     "OR UPPER(approvedscopeofwork) LIKE '%ROOFING%' OR UPPER(approvedscopeofwork) LIKE '%RESHINGL%' "
                     "OR UPPER(approvedscopeofwork) LIKE '%RE-SHINGL%' OR UPPER(approvedscopeofwork) LIKE '%SHINGLES%') "
                     "AND UPPER(approvedscopeofwork) NOT LIKE '%SOLAR%' AND UPPER(approvedscopeofwork) NOT LIKE '%PHOTOVOLT%' "
                     "AND UPPER(approvedscopeofwork) NOT LIKE '%ROOF DECK%' AND UPPER(approvedscopeofwork) NOT LIKE '%ROOFTOP%' "
                     "AND UPPER(approvedscopeofwork) NOT LIKE '%ROOF TOP%') "
                     "OR typeofwork='EZ Roof Covering Replacement')"),
        # Confirmed live: the combined filter above times out on GET (both plain and
        # count-only) against this 946K-row layer, but completes in a few seconds on POST.
        use_post=True,
        fm=FieldMap(address_field="address", zip_field="zip"),
        # zip is stored as ZIP+4 text (e.g. "19128-4924", confirmed live) -- exact match
        # would find nothing, so the server-side filter uses a prefix LIKE instead.
        zip_field_prefix_match=True,
        fallback_city="Philadelphia", fallback_state="PA",
        description_fields=["approvedscopeofwork", "typeofwork"],
        coverage_note=("Philadelphia permit data (permitissuedate) runs 2007-01-02 to present, "
                        "confirmed live -- the best historical depth of any source in this batch "
                        "(real volume every year since 2007). Some matches are roof repairs, roof "
                        "decks, or multi-trade alteration permits that just mention the roof -- treat "
                        "each lead's 'reasoning' as real permit evidence, not a guarantee the whole "
                        "roof was replaced. Confirmed live: the zip field is only reliably a real "
                        "5-digit ZIP on newer rows -- many pre-~2014 rows have a garbled short value "
                        "(e.g. '019' instead of '19019'), so a --zip search at a high --min-age can "
                        "undercount sharply; a --town-wide search isn't affected and is the more "
                        "reliable way to reach the oldest roofs here."),
    ),
    ArcGISPermitSource(
        name="Worcester, MA (Building_Permits)",
        state="MA",
        cities=frozenset({"worcester"}),
        url="https://services1.arcgis.com/j8dqo2DJE7mVUBU1/arcgis/rest/services/Building_Permits/FeatureServer/0/query",
        out_fields="Address,Date_Submitted,Permit_License_Issued_Date,Permit_For",
        date_field="Permit_License_Issued_Date", date_is_string=True,
        # Confirmed live this field is 'M/D/YYYY' text (e.g. "8/19/2026"), not the sortable
        # YYYY-MM-DD this tool's string-date handling otherwise assumes -- skip the
        # server-side date clause and let the client-side age check (which parses both
        # formats) do all the date filtering instead.
        date_string_sortable=False,
        roof_where="Permit_For='Roofing'",
        has_geometry=False,  # Table, no geometry (confirmed live)
        # Address is already a full "street city state zip" string (confirmed live).
        fm=FieldMap(address_field="Address"),
        zip_like_in_combined_address=True,
        description_fields=["Permit_For"],
        coverage_note=("Worcester, MA roofing permits (Permit_For='Roofing') are confirmed live "
                        "thin before 2015 (4 total) -- real volume starts 2015 and grows every year "
                        "since. A typical 15+ year --min-age search will find little; this source is "
                        "strongest for roofs in the 8-11 year range today."),
    ),
    ArcGISPermitSource(
        name="Washington, DC (DCRA building permits, by year)",
        state="DC",
        cities=frozenset({"washington"}),
        url="https://maps2.dcgis.dc.gov/dcgis/rest/services/FEEDS/DCRA/FeatureServer/18/query",
        out_fields="FULL_ADDRESS,ISSUE_DATE,DESC_OF_WORK,PERMIT_SUBTYPE_NAME",
        date_field="ISSUE_DATE", date_is_string=False,
        roof_where=("(UPPER(DESC_OF_WORK) LIKE '%REROOF%' OR UPPER(DESC_OF_WORK) LIKE '%RE-ROOF%' "
                     "OR UPPER(DESC_OF_WORK) LIKE '%RE ROOF%' OR UPPER(DESC_OF_WORK) LIKE '%ROOF REPLAC%' "
                     "OR UPPER(DESC_OF_WORK) LIKE '%REPLACE ROOF%' OR UPPER(DESC_OF_WORK) LIKE '%NEW ROOF%' "
                     "OR UPPER(DESC_OF_WORK) LIKE '%ROOFING%' OR UPPER(DESC_OF_WORK) LIKE '%RESHINGL%' "
                     "OR UPPER(DESC_OF_WORK) LIKE '%RE-SHINGL%' OR UPPER(DESC_OF_WORK) LIKE '%SHINGLES%') "
                     "AND UPPER(DESC_OF_WORK) NOT LIKE '%SOLAR%' AND UPPER(DESC_OF_WORK) NOT LIKE '%PHOTOVOLT%' "
                     "AND UPPER(DESC_OF_WORK) NOT LIKE '%NEW ROOFTOP%' "
                     "AND (PERMIT_SUBTYPE_NAME IS NULL OR PERMIT_SUBTYPE_NAME <> 'SOLAR SYSTEM')"),
        # DC's permit feed is one FeatureServer layer per year (2009-2026, no 2008-or-earlier
        # layer exists, confirmed live) rather than one continuously-growing layer -- each is
        # queried the same way and merged client-side.
        url_alternatives=[
            f"https://maps2.dcgis.dc.gov/dcgis/rest/services/FEEDS/DCRA/FeatureServer/{lyr}/query"
            for lyr in (12, 11, 10, 7, 6, 5, 25, 24, 37, 9, 8, 2, 3, 14, 15, 16, 17, 18)
        ],
        fm=FieldMap(address_field="FULL_ADDRESS"),
        # ZIPCODE and CITY are confirmed live NULL on every row -- FULL_ADDRESS sometimes
        # embeds the ZIP as text and sometimes doesn't (confirmed live), so a --zip search
        # here will under-match rather than over-match.
        zip_like_in_combined_address=True,
        fallback_city="Washington", fallback_state="DC",
        description_fields=["DESC_OF_WORK"],
        coverage_note=("Washington, DC roofing permits (DESC_OF_WORK) run 2009-01-01 to present, "
                        "confirmed live across all 18 yearly layers (2009-2026) -- real volume every "
                        "year. ZIP-scoped searches may miss addresses whose ZIP isn't embedded in the "
                        "address text; a --town search is unaffected."),
    ),
    ArcGISPermitSource(
        name="Hartford, CT (Building Permits, 3 period tables)",
        state="CT",
        cities=frozenset({"hartford"}),
        url="https://utility.arcgis.com/usrsvcs/servers/d595ae995fb049d3ac54919ebf24b1ac/rest/services/"
            "HartfordOpenDataTables/FeatureServer/0/query",
        out_fields="PROPERTY_ADDRESS,DATE_OPENED,DESCRIPTION",
        date_field="DATE_OPENED", date_is_string=True,  # 'YYYY-MM-DD ' with a trailing space, still sortable
        roof_where=("(UPPER(DESCRIPTION) LIKE '%REROOF%' OR UPPER(DESCRIPTION) LIKE '%RE-ROOF%' "
                     "OR UPPER(DESCRIPTION) LIKE '%RE ROOF%' OR UPPER(DESCRIPTION) LIKE '%ROOF REPLAC%' "
                     "OR UPPER(DESCRIPTION) LIKE '%REPLACE ROOF%' OR UPPER(DESCRIPTION) LIKE '%NEW ROOF%' "
                     "OR UPPER(DESCRIPTION) LIKE '%ROOFING%' OR UPPER(DESCRIPTION) LIKE '%RESHINGL%' "
                     "OR UPPER(DESCRIPTION) LIKE '%RE-SHINGL%' OR UPPER(DESCRIPTION) LIKE '%SHINGLES%') "
                     "AND UPPER(DESCRIPTION) NOT LIKE '%SOLAR%' AND UPPER(DESCRIPTION) NOT LIKE '%PHOTOVOLT%'"),
        # Hartford's permit records are split across 3 ArcGIS tables by date range (2011-2014,
        # 2015-2019, 2020-present), all sharing this same schema -- confirmed live.
        url_alternatives=[
            "https://services2.arcgis.com/WM6ZNcwewSWH8Mo9/arcgis/rest/services/"
            "HartfordOpenData_BuildingPermits_20110101_20141231wObjectIDs/FeatureServer/0/query",
            "https://services2.arcgis.com/WM6ZNcwewSWH8Mo9/arcgis/rest/services/"
            "HartfordOpenData_BuildingPermits_20150101_20191231/FeatureServer/0/query",
            "https://utility.arcgis.com/usrsvcs/servers/d595ae995fb049d3ac54919ebf24b1ac/rest/services/"
            "HartfordOpenDataTables/FeatureServer/0/query",
        ],
        has_geometry=False,  # All 3 are tables, no geometry (confirmed live)
        # PROPERTY_ADDRESS is already a full "street, city, state[, zip]" string -- the 2020+
        # table embeds a ZIP (confirmed live); the two older tables don't, so a --zip search
        # will under-match pre-2020 permits rather than over-match.
        fm=FieldMap(address_field="PROPERTY_ADDRESS"),
        zip_like_in_combined_address=True,
        fallback_city="Hartford", fallback_state="CT",
        description_fields=["DESCRIPTION"],
        coverage_note=("Hartford, CT roofing permits (DESCRIPTION) run 2011-01-03 to present across "
                        "3 period tables, confirmed live -- modest volume (31 opened 2011-2014, 1,401 "
                        "in 2015-2019, 2,980 in 2020-present). Real but thinner than Philadelphia or "
                        "DC; a typical 15+ year --min-age search will find a small number of leads."),
    ),
    ArcGISPermitSource(
        name="Charlottesville, VA (OpenData_2 permits)",
        state="VA",
        cities=frozenset({"charlottesville"}),
        url="https://gisweb.charlottesville.org/cvgisweb/rest/services/OpenData_2/MapServer/33/query",
        out_fields="PropertyAddress,IssuedDate,WorkDescription",
        date_field="IssuedDate", date_is_string=False,
        roof_where=("(UPPER(WorkDescription) LIKE '%REROOF%' OR UPPER(WorkDescription) LIKE '%RE-ROOF%' "
                     "OR UPPER(WorkDescription) LIKE '%RE ROOF%' OR UPPER(WorkDescription) LIKE '%ROOF REPLAC%' "
                     "OR UPPER(WorkDescription) LIKE '%REPLACE ROOF%' OR UPPER(WorkDescription) LIKE '%NEW ROOF%' "
                     "OR UPPER(WorkDescription) LIKE '%ROOFING%' OR UPPER(WorkDescription) LIKE '%RESHINGL%' "
                     "OR UPPER(WorkDescription) LIKE '%RE-SHINGL%' OR UPPER(WorkDescription) LIKE '%SHINGLES%') "
                     "AND UPPER(WorkDescription) NOT LIKE '%SOLAR%' AND UPPER(WorkDescription) NOT LIKE '%PHOTOVOLT%'"),
        has_geometry=False,  # Table, no geometry (confirmed live)
        fm=FieldMap(address_field="PropertyAddress"),  # street only -- no zip/city field at all
        fallback_city="Charlottesville", fallback_state="VA",
        description_fields=["WorkDescription"],
        coverage_note=("Charlottesville, VA roofing permits (IssuedDate) are confirmed live real but "
                        "modest -- 163 total citywide (130 with a usable IssuedDate; 33 are NULL and "
                        "are skipped), only 74 of them 2006-2016. There's no ZIP or city field at all "
                        "here, so a --zip search can't actually narrow anything -- every search here "
                        "is effectively citywide."),
    ),
    ArcGISPermitSource(
        name="Portland, OR (BDS_Permit All Permits)",
        state="OR",
        cities=frozenset({"portland"}),
        url="https://www.portlandmaps.com/arcgis/rest/services/Public/BDS_Permit/FeatureServer/22/query",
        out_fields="HOUSE,DIRECTION,PROPSTREET,STREETTYPE,CITY,ISSUED,CREATEDATE,FINALED,DESCRIPTION",
        date_field="ISSUED", date_is_string=False,
        date_field_fallbacks=["CREATEDATE", "FINALED"],  # ISSUED is often NULL on land-use-review rows
        roof_where=("(UPPER(DESCRIPTION) LIKE '%REROOF%' OR UPPER(DESCRIPTION) LIKE '%RE-ROOF%' "
                     "OR UPPER(DESCRIPTION) LIKE '%RE ROOF%' OR UPPER(DESCRIPTION) LIKE '%ROOFING%') "
                     "AND UPPER(DESCRIPTION) NOT LIKE '%SOLAR%' AND UPPER(DESCRIPTION) NOT LIKE '%PROOFING%' "
                     "AND (PERMIT LIKE 'Residential%' OR PERMIT LIKE 'Commercial Building%')"),
        # Confirmed live: HOUSE carries leading whitespace ("    804") and there's no single
        # combined address field -- DIRECTION sits between house number and street name
        # ("11518 NE SANDY BLVD"), which address_components has no slot for. CITY is included
        # too since address_combine_fields bypasses fallback_city/state entirely (build_address
        # returns immediately once fm.address_field is set). No ZIP field at all.
        address_combine_fields=["HOUSE", "DIRECTION", "PROPSTREET", "STREETTYPE", "CITY"],
        fm=FieldMap(address_field="_combined_address"),
        description_fields=["DESCRIPTION"],
        coverage_note=("Portland, OR building permits (ISSUED, falling back to CREATEDATE/FINALED when "
                        "null) -- deepest, highest-volume source in this batch: 3,071 reroof permits "
                        "confirmed live, 1,924 of them 2006-2016. No ZIP field at all, so ZIP searches "
                        "are approximated by distance from the ZIP's center point. This layer is "
                        "confirmed live to be slow (around 10s even for a narrow query) -- normal, not "
                        "a sign anything is wrong."),
    ),
    ArcGISPermitSource(
        name="Bellevue, WA",
        state="WA",
        cities=frozenset({"bellevue"}),
        url="https://services1.arcgis.com/EYzEZbDhXZjURPbP/arcgis/rest/services/"
            "Bellevue_Permits/FeatureServer/0/query",
        out_fields="SITEADDRESS,CITY,ZIPCODE,ISSUEDDATE,PROJECTDESCRIPTION",
        date_field="ISSUEDDATE", date_is_string=False,
        # The short filter (no SOLAR/PROOFING exclusions) is deliberate and confirmed safe: unlike
        # the broader '%ROOFING%' pattern used elsewhere, none of REROOF/RE-ROOF/REROOFING can
        # match "(waterp)roofing" or "fire proofing" text.
        roof_where=("UPPER(PROJECTDESCRIPTION) LIKE '%REROOF%' OR UPPER(PROJECTDESCRIPTION) LIKE '%RE-ROOF%' "
                     "OR UPPER(PROJECTDESCRIPTION) LIKE '%REROOFING%'"),
        # ZIPCODE is confirmed live to sometimes be malformed (a real sampled row: "98006346",
        # 9 digits run together with no hyphen) as well as normal ZIP+4 ("98006-1431") --
        # prefix match handles both the same way it handles ZIP+4.
        zip_field_prefix_match=True,
        fm=FieldMap(address_components={"street": "SITEADDRESS", "city": "CITY", "zip": "ZIPCODE"},
                    zip_field="ZIPCODE"),
        description_fields=["PROJECTDESCRIPTION"],
        coverage_note=("Bellevue, WA building permits (ISSUEDDATE) -- real history back to 2000, 3,970 "
                        "reroof permits confirmed live (1,817 of them 2006-2016). Full REROOF-KW on this "
                        "layer times out (confirmed live); the shorter filter used here is reliable."),
    ),
    ArcGISPermitSource(
        name="Bellingham, WA (Development Permits)",
        state="WA",
        cities=frozenset({"bellingham"}),
        url="https://services5.arcgis.com/cuQhNeNcUrgLmYGD/arcgis/rest/services/"
            "Bellingham_Development_Permits/FeatureServer/0/query",
        out_fields="SITE_ADDR,ISSUED,PermitType,DESCRIPTIO",
        date_field="ISSUED", date_is_string=False,
        roof_where="PermitType IN ('RE-ROOF','REROOF')",  # an explicit permit-type code, not a keyword guess
        has_geometry=True,  # Point geometry, confirmed live
        fm=FieldMap(address_field="SITE_ADDR"),  # no zip/city field at all
        fallback_city="Bellingham", fallback_state="WA",
        description_fields=["DESCRIPTIO"],
        coverage_note=("Bellingham, WA development permits (ISSUED) -- deep history, 1992 to present, "
                        "1,732 reroof permits confirmed live (226 of them 2006-2016). **Stale since "
                        "mid-2023** (confirmed live -- the layer simply hasn't been updated since), so "
                        "it's missing roughly the last few years. No ZIP field -- approximated by "
                        "distance from the ZIP's center point."),
    ),
    ArcGISPermitSource(
        name="Pierce County, WA permits",
        state="WA",
        # A conservative list of Pierce County cities/towns with no dedicated permit source of
        # their own -- Tacoma already has its own ArcGIS source below, so it's excluded here.
        cities=frozenset({"puyallup", "lakewood", "university place", "bonney lake", "sumner",
                           "gig harbor", "orting", "dupont", "fife", "edgewood", "milton",
                           "fircrest", "ruston", "steilacoom", "parkland", "spanaway",
                           "frederickson", "graham"}),
        url="https://services2.arcgis.com/1UvBaQ5y1ubjUPmd/arcgis/rest/services/"
            "Permits_Pierce_County/FeatureServer/0/query",
        out_fields="siteAddress,issuedDate,workDescription",
        date_field="issuedDate", date_is_string=False,
        roof_where=("UPPER(workDescription) LIKE '%RE-ROOF%' OR UPPER(workDescription) LIKE '%REROOF%' "
                     "OR UPPER(workDescription) LIKE '%RE ROOF%' OR UPPER(workDescription) LIKE '%ROOFING%'"),
        has_geometry=True,  # Point geometry -- confirmed live its XCoord/YCoord are State Plane
        # feet, NOT lat/lon, but requesting outSR=4326 (which this engine always does) correctly
        # reprojects the real point geometry -- unlike Greensboro, NC's table layer, this one
        # actually has geometry to reproject.
        fm=FieldMap(address_field="siteAddress"),  # street only -- no zip/city field; sometimes blank
        description_fields=["workDescription"],
        coverage_note=("Pierce County, WA building permits (issuedDate) -- deep history to 1985, 2,377 "
                        "reroof permits confirmed live (336 of them 2006-2016). Full REROOF-KW on "
                        "workDescription times out on this layer (confirmed live); the shorter filter "
                        "used here is reliable. No ZIP or city field, so ZIP searches are approximated "
                        "by distance from the ZIP's center point; every search is effectively "
                        "county-wide (minus Tacoma, which has its own source)."),
    ),
    ArcGISPermitSource(
        name="Detroit, MI (BSEED building permits)",
        state="MI",
        cities=frozenset({"detroit"}),
        url="https://services2.arcgis.com/qvkbeam7Wirps6zC/arcgis/rest/services/"
            "bseed_building_permits/FeatureServer/0/query",
        out_fields="address,zip_code,issued_date,work_description",
        date_field="issued_date", date_is_string=True, date_string_sortable=True,  # DateOnly 'YYYY-MM-DD'
        # The doc's own suggested filter let "Solar Panels Roof" and "Basement Waterproof" both
        # through (confirmed live -- ROOFTOP/PROOFING exclusions don't catch either): added
        # NOT LIKE SOLAR and NOT LIKE WATERPROOF on top.
        roof_where=("UPPER(work_description) LIKE '%ROOF%' AND UPPER(work_description) NOT LIKE '%ROOFTOP%' "
                     "AND UPPER(work_description) NOT LIKE '%PROOFING%' "
                     "AND UPPER(work_description) NOT LIKE '%SOLAR%' "
                     "AND UPPER(work_description) NOT LIKE '%WATERPROOF%'"),
        fm=FieldMap(address_components={"street": "address", "zip": "zip_code"}, zip_field="zip_code"),
        description_fields=["work_description"],
        coverage_note=("Detroit, MI building permits (issued_date) -- real and high-volume (10,900+ "
                        "confirmed live after excluding solar/waterproofing noise) but **recent only**: "
                        "every permit in this layer is 2019-01-02 or later, so a 15+ year --min-age "
                        "search will come back empty today. Included anyway since it's real data that "
                        "will keep accumulating, same precedent as Aurora, CO."),
    ),
    ArcGISPermitSource(
        name="Tacoma, WA (+ Pierce Co. Parkland)",
        state="WA",
        cities=frozenset({"tacoma", "parkland"}),
        url="https://services3.arcgis.com/SCwJH1pD8WSn5T5y/arcgis/rest/services/"
            "Accela_Permit_Data_(Tacoma)_DEV/FeatureServer/0/query",
        out_fields="address_line_1,address_line_2,zip,issued_date,description,permit_subtype",
        date_field="issued_date", date_is_string=False,
        roof_where=("UPPER(description) LIKE '%RE-ROOF%' OR UPPER(description) LIKE '%REROOF%' "
                     "OR UPPER(description) LIKE '%RE ROOF%' OR UPPER(description) LIKE '%ROOFING%' "
                     "OR permit_subtype = 'Roof'"),
        # address_line_1 is confirmed live to be garbled (street+number+city+state+zip run
        # together with no spaces, e.g. "S SPRAGUE AVE3310TACOMAWA98409-7510") on a small
        # minority of rows (confirmed live: ~1.3%, 21 of 1,598) -- every one of those sampled
        # also has issued_date = NULL, so they're already dropped by the existing date check
        # before a garbled address would ever reach the output. address_line_2 duplicates the
        # real zip as embedded text ("TACOMA,WA 98444"), so it's used for display city/state
        # only -- the separate `zip` field (clean, confirmed live) is what the query filters on.
        fm=FieldMap(address_components={"street": "address_line_1", "city": "address_line_2"},
                    zip_field="zip"),
        description_fields=["description"],
        coverage_note=("Tacoma, WA (+ unincorporated Parkland) building permits (issued_date) -- real "
                        "history back to 2012, 1,910 reroof permits confirmed live (77 of them "
                        "2006-2016, since the data doesn't go back that far). Noise from rooftop "
                        "HVAC/air-handler mentions is possible in free text but not excluded here "
                        "(confirmed live samples were clean); revisit if it shows up."),
    ),
]

# Deliberately NOT built, after live-checking both beyond what the research handoff covered:
#   - Fort Collins, CO ("Current Building Permits", services1.arcgis.com/dLpFH5mwVvxSN4OE/.../
#     Building_Permits/FeatureServer/0): confirmed live that this layer's entire field list is a
#     geocoder-match export (MATCH_TYPE, SCORE, DISTANCE, etc.) with NO date field of any kind --
#     there's no way to estimate a roof's age from it at all, not just a shallow history problem.
#   - Longmont, CO ("LONGMONT_Permits", maps.bouldercounty.org/.../MapServer/1): confirmed live
#     that its supposed date field, Issued_Date, is NULL on 100% of rows despite being listed as
#     usable -- FinaledDate is populated instead, but in MM/DD/YYYY text (not the sortable
#     YYYY-MM-DD this tool's string-date handling assumes), and its roof keyword filter
#     (Description LIKE '%ROOF%') visibly catches non-reroof permits in real sampled rows (roof-
#     mounted solar, a deck/shed roof) -- noisier than any source actually shipped so far.
#   - Austin, TX (an ArcGIS copy of its own permit data): skipped as genuinely redundant, not a
#     quality problem -- search_datasets('Austin', 'TX') already finds 5 real Socrata datasets,
#     with "Issued Construction Permits" as the top match, confirmed live. Since this registry is
#     only ever checked when Socrata finds nothing, an Austin entry here would be dead code.
#   - Tyler and Sugar Land, TX: both are real roof sources (confirmed in the research handoff),
#     but both only start in 2023+/2025 -- even shallower than Aurora, CO, and out of scope for
#     this batch. Worth a look if a later refresh targets very recent reroofs specifically.
#   - Durham, NC: a real roofing category (BLDB_ACTIVITY IN ('R_ROOF','C_ROOF')), but confirmed
#     live to have NO street-address field at all -- only a parcel PIN. Showing a bare PIN instead
#     of a street address isn't a usable lead for a sales rep in the field; would need a PIN-to-
#     parcel join this tool doesn't do yet.
#   - Wake County, NC: a real roofing keyword match, but confirmed live to have no real site-
#     address field either -- the research handoff itself flags its MAILING_ADDRESS as "often
#     the site but is labeled mailing," i.e. unverified. Given a past real bug here (Bexar
#     County, TX's AddrCity/Zip turned out to be the owner's mailing location, not the site's --
#     see ARCGIS_PARCEL_SOURCES), an unverified mailing-vs-site address isn't trusted by guessing.
#
# From the NE (PA/NJ/NY/CT/MA/RI/VT/NH/ME) and SE/Mid-Atlantic (FL/GA/SC/VA/MD/DE/DC/WV) hail-
# belt research handoffs -- live-checked, deliberately not built:
#   - Baltimore City, MD ("Housing_and_Building_Permits__2015_to_2018"): a real REROOF-KW match
#     on Description (3,620, 1,930 of them 2015-2016), but the dataset's own name is literal --
#     confirmed live its IssuedDate range stops dead at 2018-12-31 and never resumes. Unlike a
#     source that's merely thin going backward, this one is capped going FORWARD: a home reroofed
#     here in 2022 simply never appears, so this tool would report a stale "last known roof permit
#     date" (or no permit at all) for a roof that's actually new -- the opposite of what "high
#     confidence" is supposed to mean. Not worth the correctness risk for a one-time snapshot.
#   - Tallahassee/Leon County, FL (TLC_FeatureLayer_Access_WM_D, PermitType='Roof'): same problem
#     as Baltimore City -- confirmed live IssuedDate only runs 2016-12-19 to 2018-09-17, a closed
#     window, not an ongoing feed. Skipped for the same forward-capped correctness reason.
#   - Miami-Dade County, FL (miamidade_permit_data, "2 Previous Years to Present"), Virginia Beach,
#     VA (Building_Permits, ConstructionTy='Roof and or Siding'), Allentown, PA
#     (EnerGov_Building_Permits_Current, WORKCLASS='Roofing'), and DeKalb County, GA (Hansen
#     Building Applications, REROOF-KW on comments): all four are real, ongoing (not capped) roof
#     sources, confirmed live -- but none has any real volume before roughly 2019-2022 (DeKalb:
#     just 3 matching rows in all of 2012-2016). A standalone high-confidence search needs an OLD
#     permit to prove an old roof; a source with no real history before a few years ago can't do
#     that at any typical --min-age. Worth it for a future refresh aimed at very recent reroofs.
#   - Baltimore County, MD (DevelopmentManagement/ActiveDevelopment, /3 and /4): a REROOF-KW hit
#     on DESC_WORK (874-1,001), but confirmed live the matches mix real roof-replacement permits
#     with "REPLACE ROOFTOP UNIT" (a rooftop HVAC unit, not a roof) -- the research handoff flags
#     this itself. No clean way to separate the two from the free text alone without risking real
#     contamination of "high confidence" leads with HVAC permits.
#   - Loudoun County, VA (LandMARC_Permits): a REROOF-KW hit on DESCRIPTION (395), but confirmed
#     live (and flagged in the handoff) that ADDRESSLINE1 often holds only the house number with
#     no street name -- not a usable address for a sales rep in the field.
#   - Kent County, DE (LandUse/Permits) and New Castle County, DE (CustomMaps/Permits): Kent has
#     no street-address field at all (just a parcel number); New Castle's layer only holds
#     currently-OPEN permits (closed ones -- including old reroofs -- are removed from the live
#     feed), so it can't answer "was this roof ever replaced." Neither is usable as-is.
#   - Spokane County, WA (Building and Planning Permits): real, clean roof permits (1,062
#     confirmed live), but confirmed live its date range is EXACTLY 2024-05-22 to 2025-05-21 --
#     a rolling 365-day window, not a growing archive like Aurora, CO's. Unlike Aurora (which
#     has been accumulating real history since 2021 and will eventually clear any --min-age
#     threshold), a true rolling window structurally never holds a permit old enough to matter
#     at any realistic --min-age -- not simply "not useful yet," but never useful under this
#     tool's whole premise unless the window itself turns out to not actually roll (not
#     confirmed either way, so not risked here).
#   - Salem, OR (Structure Permits): only 626 rows in the entire layer, and the doc's own count
#     (31 reroof permits, "2026 only") suggests the same kind of narrow current-year window as
#     Spokane County above -- too thin to be worth a registry entry.
#   - San Jose, CA ("Parcels with Active Building Permits," WFL1): real roofing data (681
#     matches), but an explicitly unofficial third-party copy (owned by an SDSU student account,
#     not the City) with zero matches before 2017 -- no historical value to offset the risk of
#     relying on a hobby-hosted layer that could disappear at any time.
#   - Seaside, CA (Permit History 2013-2022): confirmed live that the full REROOF-KW filter is
#     badly contaminated here (solar-roof-mount, roof-drain-gutter, and new-construction permits
#     all matched on live samples) -- a tight REROOF/RE-ROOF/RE ROOF-only filter is clean but
#     returns just 18 total matches across the entire 2013-2022 period for this one small city,
#     too little to be worth the registry entry.
#   - LA County Assessor Building Permit Report (Permit_Assessor_Export): confirmed live that
#     despite being described as county-wide, its real city coverage (excluding blank/null rows)
#     is only "LOS ANGELES CA" and "BEVERLY HILLS CA." The City of Los Angeles is explicitly
#     already covered by the Socrata sweep per the research handoff itself, which this registry
#     is only ever consulted after -- building it here for LA would be the same kind of
#     unreachable dead code already caught once with Charlotte/Minneapolis. The Beverly Hills-
#     only remainder (recent-only, 2021-2026, with oddly zero-padded house numbers and a
#     9-digit-no-hyphen ZIP field) isn't enough on its own to justify the entry.

for _src in ARCGIS_PERMIT_SOURCES:
    assert not any(_is_pii_field(f) for f in _src.out_fields.split(",")), \
        f"{_src.name}: out_fields must never include a personal-identifying field"
del _src


def find_arcgis_permit_source(city: str, state: str) -> ArcGISPermitSource | None:
    city_lower, state_upper = city.strip().lower(), state.strip().upper()
    for source in ARCGIS_PERMIT_SOURCES:
        if source.state == state_upper and city_lower in source.cities:
            return source
    return None


def _arcgis_date_clause(source: ArcGISPermitSource, cutoff_date: date) -> str:
    # When date_field_fallbacks is set (e.g. Portland, OR's ISSUED is sometimes NULL, with
    # CREATEDATE/FINALED usable instead), a row whose primary date is NULL would otherwise
    # fail this server-side comparison outright (NULL <= x is never true in SQL) and never
    # reach the client-side fallback logic at all -- ORing a cutoff check across every
    # fallback field too is a safe, if slightly more permissive, relaxation: it can only let
    # in a row the client-side logic (which tries the same fields in the same order) would
    # also accept, never exclude one it would have kept.
    fields = [source.date_field, *source.date_field_fallbacks]
    if source.date_is_string:
        parts = [f"{f} <= '{cutoff_date.isoformat()}'" for f in fields]
    else:
        parts = [f"{f} <= DATE '{cutoff_date.isoformat()}'" for f in fields]
    return parts[0] if len(parts) == 1 else f"({' OR '.join(parts)})"


def _arcgis_zip_clause(source: ArcGISPermitSource, target_zip: str | None) -> str | None:
    if not target_zip or not re.fullmatch(r"\d{5}", target_zip):
        return None
    if source.fm.zip_field:
        if source.zip_field_prefix_match:
            return f"{source.fm.zip_field} LIKE '{target_zip}%'"
        return f"{source.fm.zip_field}='{target_zip}'"
    if source.zip_like_in_combined_address and source.fm.address_field:
        return f"{source.fm.address_field} LIKE '%{target_zip}%'"
    return None


def _arcgis_row_matches_zip(row: dict, source: ArcGISPermitSource, target_zip: str | None) -> bool:
    if not target_zip:
        return True
    if source.fm.zip_field:
        return str(row.get(source.fm.zip_field, "")).strip().startswith(target_zip)
    if source.zip_like_in_combined_address and source.fm.address_field:
        return target_zip in str(row.get(source.fm.address_field, ""))
    return True  # no zip field available at all -- can't filter, so don't exclude


def _parse_arcgis_date(value: Any, date_is_string: bool) -> date | None:
    if value in (None, ""):
        return None
    if date_is_string:
        try:
            return datetime.fromisoformat(str(value)[:10]).date()
        except ValueError:
            pass
        # Not every string date field is ISO -- Worcester's is 'M/D/YYYY' (confirmed live,
        # e.g. "8/19/2026"), not lexicographically sortable, which is why that source also
        # sets date_string_sortable=False to skip the server-side string comparison.
        try:
            return datetime.strptime(str(value).strip(), "%m/%d/%Y").date()
        except ValueError:
            return None
    try:
        return datetime.fromtimestamp(int(value) / 1000, tz=timezone.utc).date()
    except (TypeError, ValueError, OverflowError, OSError):
        return None


def _plausible_us_latlon(lat: Any, lon: Any) -> bool:
    """Guards against bad source geometry -- confirmed live: San Marcos, TX's layer
    returns a real permit row with y=-6.1/x=-103.5 (off the coast of Peru) for about
    3% of its roofing permits, even with outSR=4326 explicitly requested, evidently a
    shared placeholder value baked into the source for an unresolved address. Not a
    coordinate-transform bug on this end -- a loose sanity bound on the whole US
    (including AK/HI) catches it without risking a false rejection of real data."""
    if lat is None or lon is None:
        return False
    try:
        lat, lon = float(lat), float(lon)
    except (TypeError, ValueError):
        return False
    return 18.0 <= lat <= 72.0 and -180.0 <= lon <= -65.0


def _resolve_arcgis_where_clause(url: str, where_tiers: list[str | None], out_fields: str,
                                  timeout: float = 20, use_post: bool = False) -> str | None:
    """ArcGIS equivalent of _resolve_where_clause. Unlike Socrata (which 400s on a
    rejected $where), a public ArcGIS layer typically answers 200 with an "error"
    key in the JSON body even when the where clause itself is the problem -- so
    the probe checks for that, not the status code. outFields has to be a real,
    non-empty field list here too -- ArcGIS rejects a query with none at all,
    confirmed live (distinct from the actual where-clause problem this probes for).

    Each tier gets one retry before being written off as genuinely rejected --
    confirmed live on DC's per-year layers that a plain one-off transient hiccup
    (the exact same clause succeeds a moment later) can otherwise look identical to
    a real syntax rejection, and since _clause_tiers no longer has an unfiltered
    tier to fall back to, mistaking one for the other means the real fetch gets the
    rejected clause and correctly returns nothing for that query, rather than
    everything."""
    last_clause = where_tiers[-1] if where_tiers else None
    for i, clause in enumerate(where_tiers):
        last_clause = clause
        params = {"where": clause or "1=1", "outFields": out_fields,
                  "resultRecordCount": 1, "returnGeometry": "false", "f": "json"}
        data = None
        for attempt in range(2):
            try:
                if use_post:
                    resp = requests.post(url, data=params, timeout=timeout)
                else:
                    resp = requests.get(url, params=params, timeout=timeout)
                data = resp.json()
            except (requests.exceptions.RequestException, ValueError):
                data = None
                continue
            if "error" not in data:
                break
        if data is not None and "error" not in data:
            if i > 0:
                print(f"  (server rejected part of the filter -- using a narrower "
                      f"server-side filter instead of giving up on all of it)")
            return clause
    return last_clause


def _fetch_arcgis_permits_for_clause(source: ArcGISPermitSource, roof_where: str, min_age_years: float,
                                      target_zip: str | None, page_size: int, max_pages: int,
                                      log_prefix: str, url_override: str | None = None) -> list[dict]:
    """Does one full paginated fetch+filter pass for a single roofing-identification
    clause against a single URL. Pulled out of fetch_arcgis_permits so a source whose
    own roofing clauses can't be safely combined with OR (see roof_where_alternatives),
    or whose records live at several URLs (see url_alternatives), can run each one as
    its own independent query instead."""
    url = url_override or source.url
    cutoff_date = date.today() - timedelta(days=int(min_age_years * 365.25))
    base_clauses = [roof_where]
    # A string date field that isn't lexicographically sortable (date_string_sortable=False,
    # e.g. Worcester's 'M/D/YYYY') can't be safely compared server-side as a string -- leave
    # it out of the server-side filter and let the client-side age check below do all the
    # date filtering instead (it already parses and checks every row regardless).
    if not (source.date_is_string and not source.date_string_sortable):
        base_clauses.append(_arcgis_date_clause(source, cutoff_date))
    if source.extra_where:
        base_clauses.append(source.extra_where)
    base_clause = " AND ".join(base_clauses)
    zip_clause = _arcgis_zip_clause(source, target_zip)
    where = _resolve_arcgis_where_clause(url, _clause_tiers(base_clause, zip_clause), source.out_fields,
                                          use_post=source.use_post)

    leads: list[dict] = []
    offset = 0
    for page_num in range(max_pages):
        params: dict[str, Any] = {
            "where": where or "1=1",
            "outFields": source.out_fields,
            "returnGeometry": "true" if source.has_geometry else "false",
            "outSR": "4326",
            "resultRecordCount": page_size,
            "resultOffset": offset,
            "f": "json",
        }
        try:
            if source.use_post:
                resp = requests.post(url, data=params, timeout=45)
            else:
                resp = requests.get(url, params=params, timeout=45)
            resp.raise_for_status()
            data = resp.json()
        except (requests.exceptions.RequestException, ValueError) as e:
            print(f"  {log_prefix}: request failed on page {page_num + 1} ({e}); "
                  f"stopping here and returning what was found so far.")
            break
        if "error" in data:
            print(f"  {log_prefix}: service rejected the query "
                  f"({data['error'].get('message') or 'unknown error'}); stopping with what was found.")
            break
        feats = data.get("features", [])
        if not feats:
            break
        print(f"  ...{log_prefix} page {page_num + 1}: {len(feats)} rows fetched")

        for feat in feats:
            row = dict(feat.get("attributes", {}))
            if source.address_combine_fields:
                row["_combined_address"] = " ".join(
                    str(row[f]).strip() for f in source.address_combine_fields if row.get(f))
            geom = feat.get("geometry") or {}
            lat, lon = geom.get("y"), geom.get("x")
            row["_lat"], row["_lon"] = (lat, lon) if _plausible_us_latlon(lat, lon) else (None, None)

            if not _arcgis_row_matches_zip(row, source, target_zip):
                continue

            issue_date = None
            for f in [source.date_field, *source.date_field_fallbacks]:
                issue_date = _parse_arcgis_date(row.get(f), source.date_is_string)
                if issue_date:
                    break
            if not issue_date:
                continue
            age_years = (date.today() - issue_date).days / 365.25
            if age_years < min_age_years:
                continue

            material, formula = classify_material(None)
            if source.description_fields:
                description_text = " ".join(str(row.get(f, "")) for f in source.description_fields)
                subtype = detect_shingle_subtype(description_text)
                if subtype:
                    material = f"{material} ({subtype[0]})"

            leads.append({
                "address": build_address(row, source.fm, source.fallback_city, source.fallback_state),
                "zip": extract_raw_zip(row, source.fm),
                "latitude": row.get("_lat"),
                "longitude": row.get("_lon"),
                "last_known_roof_permit_date": issue_date.isoformat(),
                "estimated_roof_age_years": round(age_years, 1),
                "roofing_material": material,
                "suggested_formula": formula,
                "confidence": "high",
                "reasoning": "a roofing permit was found and is older than the requested threshold",
                "source_dataset": f"{source.name} (ArcGIS)",
            })

        if not data.get("exceededTransferLimit"):
            break
        offset += page_size

    return leads


def fetch_arcgis_permits(source: ArcGISPermitSource, min_age_years: float,
                          target_zip: str | None = None,
                          page_size: int = 1000, max_pages: int = 50) -> list[dict]:
    """ArcGIS-hosted counterpart to fetch_roofing_permits, for a jurisdiction with no
    Socrata permit dataset at all (see ARCGIS_PERMIT_SOURCES). Every lead produced
    here is high confidence -- this is real permit data, same as the Socrata path,
    not an assessor-record estimate like the Florida parcel fallback.

    Most sources identify a roofing permit with one WHERE clause. A few (Minneapolis,
    confirmed live) have two or three clauses that each work fine alone but time out
    when OR'd together into one query -- roof_where_alternatives runs each as its
    own independent fetch instead and merges the results, deduped by (address, permit
    date) since the same real permit can legitimately match more than one clause.

    A few others (DC's one-layer-per-year feed, Hartford's three period tables --
    both confirmed live) split records across several URLs with the same schema
    instead -- url_alternatives queries each one the same way and merges into the
    same dedup set."""
    roof_wheres = source.roof_where_alternatives or [source.roof_where]
    urls = source.url_alternatives or [source.url]
    multi = len(roof_wheres) > 1 or len(urls) > 1
    seen: set[tuple[str, str]] = set()
    leads: list[dict] = []
    query_num = 0
    total_queries = len(roof_wheres) * len(urls)
    for url in urls:
        for roof_where in roof_wheres:
            query_num += 1
            log_prefix = f"{source.name} [query {query_num}/{total_queries}]" if multi else source.name
            for lead in _fetch_arcgis_permits_for_clause(source, roof_where, min_age_years, target_zip,
                                                           page_size, max_pages, log_prefix, url_override=url):
                key = (lead["address"], lead["last_known_roof_permit_date"])
                if key in seen:
                    continue
                seen.add(key)
                leads.append(lead)

    leads.sort(key=lambda l: l["estimated_roof_age_years"], reverse=True)
    return leads


# ---------------------------------------------------------------------------
# ArcGIS-hosted parcel (assessor) fallback sources (non-Florida)
#
# Same role as Florida's statewide cadastral fallback above, for counties/
# cities Florida's single shared schema doesn't cover: a year-built-only,
# medium-confidence lead source, used ONLY when --with-parcels is passed AND
# there's no permit data at all (neither Socrata nor ARCGIS_PERMIT_SOURCES
# above) -- there's no permit record here to cross-reference a lead against,
# so unlike a permit lead this can never be more than medium confidence.
# Every source below was hand-verified live (real non-null year-built
# coverage, real address/zip field semantics -- several "obvious" zip/city
# fields turned out to be the OWNER's mailing address, not the property's,
# and were rejected for it; see the per-source notes).
# ---------------------------------------------------------------------------

@dataclass
class ArcGISParcelSource:
    name: str
    state: str
    cities: frozenset[str]  # lowercase city names this source's data is used for
    url: str
    out_fields: str
    year_built_field: str
    fm: FieldMap  # reused purely for its address/zip machinery, same as ArcGISPermitSource
    coverage_note: str
    year_built_is_string: bool = False  # True: field is text (e.g. Bexar's "1961"), parsed with int()
    zip_like_in_combined_address: bool = False
    zip_field_prefix_match: bool = False  # True: zip_field is ZIP+4 text, match target ZIP as a prefix
    fallback_city: str = ""
    fallback_state: str = ""
    has_geometry: bool = True  # False for ArcGIS "table" layers (no lat/lon, no centroid at all)


ARCGIS_PARCEL_SOURCES: list[ArcGISParcelSource] = [
    ArcGISParcelSource(
        name="Wichita/Sedgwick County, KS parcels",
        state="KS",
        cities=frozenset({"wichita", "maize", "goddard", "mulvane", "derby",
                           "valley center", "andale", "bel aire", "park city", "clearwater"}),
        url="https://gismaps.wichita.gov/ageweb/rest/services/COWGIS/AccelaAPO/MapServer/1/query",
        out_fields="Prop_Addr,Prop_City,Prop_zip,YrBuilt",
        year_built_field="YrBuilt",
        fm=FieldMap(address_components={"street": "Prop_Addr", "city": "Prop_City", "zip": "Prop_zip"},
                    zip_field="Prop_zip"),
        coverage_note=("Wichita/Sedgwick County, KS county-assessor parcel data (YrBuilt) -- no permit "
                        "dataset to cross-reference against here, so treat every lead as medium confidence."),
    ),
    ArcGISParcelSource(
        name="Sarpy County, NE parcels",
        state="NE",
        cities=frozenset({"la vista", "papillion", "bellevue", "gretna", "springfield"}),
        url="https://geodata.sarpy.gov/arcgis/rest/services/Cadastral/LandRecordsSearch/MapServer/5/query",
        out_fields="SITEADDRESS,PSTLZIP5,RESYRBLT",
        year_built_field="RESYRBLT",
        # SITEADDRESS is already a full "street city state zip" string (confirmed live) -- used
        # directly, same as Helena, MT's permit source, instead of re-appending city/zip.
        # PSTLZIP5 is confirmed live to equal the site's own zip here (unlike Lincoln-Lancaster's
        # field of the same name, below -- checked per source, never assumed from the name alone).
        fm=FieldMap(address_field="SITEADDRESS", zip_field="PSTLZIP5"),
        coverage_note=("Sarpy County, NE county-assessor parcel data (RESYRBLT, residential only) -- "
                        "no permit dataset to cross-reference against here, so treat every lead as "
                        "medium confidence."),
    ),
    ArcGISParcelSource(
        name="Omaha/Douglas County, NE parcels",
        state="NE",
        cities=frozenset({"omaha", "bennington", "ralston", "valley", "waterloo"}),
        url="https://dcgis.org/server/rest/services/vector/Parcels_public/FeatureServer/0/query",
        out_fields="HOUSE,STREET_NAM,PROP_CITY,PROP_ZIP,BLDG_YRBLT",
        year_built_field="BLDG_YRBLT",
        fm=FieldMap(address_components={"number": "HOUSE", "street": "STREET_NAM",
                                         "city": "PROP_CITY", "zip": "PROP_ZIP"},
                    zip_field="PROP_ZIP"),
        coverage_note=("Omaha/Douglas County, NE county-assessor parcel data (BLDG_YRBLT) -- no permit "
                        "dataset to cross-reference against here, so treat every lead as medium confidence."),
    ),
    ArcGISParcelSource(
        name="Lincoln/Lancaster County, NE parcels",
        state="NE",
        cities=frozenset({"lincoln", "waverly", "hickman", "firth", "denton", "hallam", "walton",
                           "malcolm", "raymond", "davey", "bennet", "panama", "roca", "sprague"}),
        url="https://gis.lincoln.ne.gov/public/rest/services/Assessor/TaxParcels/MapServer/0/query",
        out_fields="SITEADDRESS,RESYRBLT",
        year_built_field="RESYRBLT",
        # SITEADDRESS embeds city+zip as text ("21200 SW 72ND ST, CRETE, NE, 68368"). Unlike
        # Sarpy above, this layer's PSTLZIP5 field is confirmed live to NOT reliably match the
        # embedded zip (a real sampled row had SITEADDRESS ending "...68368" but PSTLZIP5 =
        # "68333" -- it's an owner-mailing zip here, not the site's) -- left out of out_fields
        # entirely, and the zip filter matches inside SITEADDRESS's own text instead.
        fm=FieldMap(address_field="SITEADDRESS"),
        zip_like_in_combined_address=True,
        coverage_note=("Lincoln/Lancaster County, NE county-assessor parcel data (RESYRBLT, residential "
                        "only) -- no permit dataset to cross-reference against here, so treat every lead "
                        "as medium confidence."),
    ),
    ArcGISParcelSource(
        name="St. Louis County, MO parcels",
        state="MO",
        cities=frozenset({"clayton", "ballwin", "chesterfield", "florissant", "hazelwood",
                           "kirkwood", "maryland heights", "university city", "webster groves",
                           "affton", "crestwood", "ferguson", "manchester", "olivette",
                           "overland", "valley park", "bridgeton", "berkeley", "brentwood",
                           "richmond heights"}),
        url="https://maps.stlouisco.com/hosting/rest/services/Maps/AGS_Parcels/MapServer/0/query",
        out_fields="PROP_ADD,MUNICIPALITY,PROP_ZIP,YEARBLT",
        year_built_field="YEARBLT",
        # PROP_ADD is already a full street address (house number included) -- used as the sole
        # "street" component rather than also pulling PROP_ADRNUM, which would duplicate it.
        fm=FieldMap(address_components={"street": "PROP_ADD", "city": "MUNICIPALITY", "zip": "PROP_ZIP"},
                    zip_field="PROP_ZIP"),
        coverage_note=("St. Louis County, MO county-assessor parcel data (YEARBLT) -- covers the "
                        "county's suburbs, NOT the independent City of St. Louis (a separate, non-API "
                        "data source not yet integrated here). No permit dataset to cross-reference "
                        "against, so treat every lead as medium confidence."),
    ),
    ArcGISParcelSource(
        name="Jefferson County, CO parcels",
        state="CO",
        cities=frozenset({"golden", "lakewood", "wheat ridge", "morrison",
                           "evergreen", "conifer", "indian hills", "kittredge"}),
        url="https://services.arcgis.com/PFikmPaTMlt2KX1O/arcgis/rest/services/"
            "Jeffco_Parcels/FeatureServer/0/query",
        out_fields="PRPADDRESS,PRPCTYNAM,PRPZIP5,STTYRBLT",
        year_built_field="STTYRBLT",
        fm=FieldMap(address_components={"street": "PRPADDRESS", "city": "PRPCTYNAM", "zip": "PRPZIP5"},
                    zip_field="PRPZIP5"),
        coverage_note=("Jefferson County, CO county-assessor parcel data (STTYRBLT, the primary "
                        "building on each parcel) -- no permit dataset to cross-reference against "
                        "here, so treat every lead as medium confidence."),
    ),
    ArcGISParcelSource(
        name="Hennepin County, MN parcels",
        state="MN",
        cities=frozenset({"bloomington", "brooklyn park", "plymouth", "minnetonka", "eden prairie",
                           "edina", "richfield", "st louis park", "golden valley", "new hope",
                           "crystal", "brooklyn center", "maple grove", "champlin", "osseo",
                           "hopkins", "robbinsdale", "mound", "wayzata", "excelsior", "deephaven",
                           "minnetrista", "orono", "long lake", "medina", "corcoran", "rogers",
                           "dayton", "columbia heights", "fridley", "st anthony"}),
        url="https://gis.hennepin.us/arcgis/rest/services/HennepinData/LAND_PROPERTY/MapServer/1/query",
        out_fields="HOUSE_NO,STREET_NM,MUNIC_NM,ZIP_CD,BUILD_YR,LAT,LON",
        year_built_field="BUILD_YR", year_built_is_string=True,
        # This layer carries its own LAT/LON attribute fields -- used directly via fm.lat_field/
        # lon_field instead of a returnCentroid request (confirmed live: present and populated).
        fm=FieldMap(address_components={"number": "HOUSE_NO", "street": "STREET_NM",
                                         "city": "MUNIC_NM", "zip": "ZIP_CD"},
                    zip_field="ZIP_CD", lat_field="LAT", lon_field="LON"),
        coverage_note=("Hennepin County, MN county-assessor parcel data (BUILD_YR) -- covers the "
                        "county's suburbs; Minneapolis itself has its own permit source (see "
                        "ARCGIS_PERMIT_SOURCES) so it's excluded from this source's city list. No "
                        "permit dataset to cross-reference against for these suburbs, so treat every "
                        "lead as medium confidence."),
    ),
    ArcGISParcelSource(
        name="Dakota County, MN parcels",
        state="MN",
        cities=frozenset({"apple valley", "eagan", "burnsville", "lakeville", "rosemount",
                           "hastings", "west st paul", "south st paul", "inver grove heights",
                           "farmington"}),
        url="https://gis2.co.dakota.mn.us/arcgis/rest/services/"
            "DCGIS_OL_PropertyInformation/MapServer/5/query",
        out_fields="PHOUSE,PSTREET,PCITY,PZIP,YRBUILT",
        year_built_field="YRBUILT",
        fm=FieldMap(address_components={"number": "PHOUSE", "street": "PSTREET",
                                         "city": "PCITY", "zip": "PZIP"},
                    zip_field="PZIP"),
        coverage_note=("Dakota County, MN county-assessor parcel data (YRBUILT) -- no permit dataset "
                        "to cross-reference against here, so treat every lead as medium confidence."),
    ),
    ArcGISParcelSource(
        name="Bismarck, ND parcels",
        state="ND",
        cities=frozenset({"bismarck"}),
        url="https://services1.arcgis.com/XxHmL09eFqJWI0gE/arcgis/rest/services/"
            "ParcelsPublic/FeatureServer/0/query",
        out_fields="PROPERTY_ADDRESS,YEAR_BUILT",
        year_built_field="YEAR_BUILT",
        # No zip field at all (confirmed live) -- ZIP searches are approximated by distance
        # from the ZIP's center point, same mechanism as Aurora/Adams County, CO's permit sources.
        fm=FieldMap(address_components={"street": "PROPERTY_ADDRESS"}),
        fallback_city="Bismarck", fallback_state="ND",
        coverage_note=("Bismarck, ND county-assessor parcel data (YEAR_BUILT) -- no permit dataset to "
                        "cross-reference against here, so treat every lead as medium confidence. Its "
                        "PROPERTY_ADDRESS field never includes a ZIP, so ZIP searches are approximated "
                        "by distance from the ZIP's center point."),
    ),
    ArcGISParcelSource(
        name="Bexar County, TX parcels",
        state="TX",
        cities=frozenset({"san antonio", "universal city", "converse", "live oak", "schertz",
                           "helotes", "leon valley", "alamo heights", "terrell hills", "kirby",
                           "windcrest", "elmendorf", "von ormy", "china grove"}),
        url="https://maps.bexar.org/arcgis/rest/services/Parcels/MapServer/0/query",
        out_fields="Situs,YrBlt",
        year_built_field="YrBlt", year_built_is_string=True,
        # Situs is the property's own combined address block, confirmed live to embed its real
        # city+zip as text. This layer's AddrCity/Zip/AddrLn1-3/Owner fields are confirmed live
        # to be the OWNER's separate mailing address (a real sampled row had Situs in
        # "PLEASANTON" while AddrCity said "SAN ANTONIO") -- excluded entirely, not just unused,
        # since they're the wrong location as well as PII.
        fm=FieldMap(address_field="Situs"),
        zip_like_in_combined_address=True,
        coverage_note=("Bexar County, TX county-assessor parcel data (YrBlt) -- no permit dataset to "
                        "cross-reference against here, so treat every lead as medium confidence."),
    ),
    ArcGISParcelSource(
        name="Plano, TX parcels",
        state="TX",
        cities=frozenset({"plano"}),
        url="https://maps.planogis.org/arcgiswad/rest/services/BaseLayers/ParcelsView/MapServer/0/query",
        out_fields="SitusFullAddress,SitusCity,SitusZIPCode,ImprovementYearBuilt",
        year_built_field="ImprovementYearBuilt",
        fm=FieldMap(address_components={"street": "SitusFullAddress", "city": "SitusCity",
                                         "zip": "SitusZIPCode"},
                    zip_field="SitusZIPCode"),
        coverage_note=("Plano, TX county-assessor parcel data (ImprovementYearBuilt) -- no permit "
                        "dataset to cross-reference against here, so treat every lead as medium confidence."),
    ),
    ArcGISParcelSource(
        name="Wake County, NC parcels",
        state="NC",
        cities=frozenset({"raleigh", "cary", "apex", "garner", "wake forest", "morrisville",
                           "holly springs", "fuquay-varina", "knightdale", "rolesville",
                           "wendell", "zebulon"}),
        url="https://maps.wake.gov/arcgis/rest/services/Property/Parcels/MapServer/0/query",
        out_fields="SITE_ADDRESS,CITY,ZIPNUM,YEAR_BUILT",
        year_built_field="YEAR_BUILT",
        fm=FieldMap(address_components={"street": "SITE_ADDRESS", "city": "CITY", "zip": "ZIPNUM"},
                    zip_field="ZIPNUM"),
        coverage_note=("Wake County, NC county-assessor parcel data (YEAR_BUILT) -- Raleigh itself "
                        "already has a real permit source (see ARCGIS_PERMIT_SOURCES), so this "
                        "mostly supplements the rest of the county. No permit dataset to "
                        "cross-reference against here, so treat every lead as medium confidence."),
    ),
    ArcGISParcelSource(
        name="Guilford County, NC parcels",
        state="NC",
        cities=frozenset({"greensboro", "high point", "jamestown", "gibsonville", "oak ridge",
                           "summerfield", "stokesdale", "whitsett", "sedalia", "pleasant garden",
                           "mcleansville"}),
        url="https://gcgis.guilfordcountync.gov/arcgis/rest/services/GC_Cadastral_Current/"
            "GC_Parcels/FeatureServer/0/query",
        out_fields="PHYADDR_STR_NUM,PHYADDR_STR,PHYADDR_STR_TYPE,PHYADDR_CITY,PHYADDR_ZIP,YEAR_BUILT",
        year_built_field="YEAR_BUILT",
        # Confirmed live: this layer's own top-level CITY field is a taxing/municipal label that
        # disagrees with the real USPS site city on the same row (one sampled row: CITY="Greensboro"
        # while the PHYADDR_* block -- its real physical/site address, confirmed distinct from
        # LOCATION_ADDR and from OWNER_MAIL_* -- says PHYADDR_CITY="JAMESTOWN"). Built from PHYADDR_*
        # only, never the top-level CITY or LOCATION_ADDR.
        fm=FieldMap(address_components={"number": "PHYADDR_STR_NUM", "street": "PHYADDR_STR",
                                         "suffix": "PHYADDR_STR_TYPE", "city": "PHYADDR_CITY",
                                         "zip": "PHYADDR_ZIP"},
                    zip_field="PHYADDR_ZIP"),
        coverage_note=("Guilford County, NC county-assessor parcel data (YEAR_BUILT) -- Greensboro "
                        "itself already has a real permit source (see ARCGIS_PERMIT_SOURCES), so "
                        "this mostly supplements High Point and the rest of the county. No permit "
                        "dataset to cross-reference against here, so treat every lead as medium "
                        "confidence."),
    ),
    ArcGISParcelSource(
        name="Milwaukee, WI parcels",
        state="WI",
        cities=frozenset({"milwaukee"}),
        url="https://milwaukeemaps.milwaukee.gov/arcgis/rest/services/property/"
            "parcels_mprop/MapServer/1/query",
        out_fields="ADDRESS,GEO_ZIP_CODE,YR_BUILT",
        year_built_field="YR_BUILT",
        fm=FieldMap(address_components={"street": "ADDRESS", "zip": "GEO_ZIP_CODE"},
                    zip_field="GEO_ZIP_CODE"),
        fallback_city="Milwaukee", fallback_state="WI",
        coverage_note=("Milwaukee, WI parcel-assessor data (YR_BUILT) -- no permit dataset to "
                        "cross-reference against here, so treat every lead as medium confidence."),
    ),
    ArcGISParcelSource(
        name="Madison, WI parcels",
        state="WI",
        cities=frozenset({"madison"}),
        url="https://services.arcgis.com/qvVnajWeXlTaQQu1/arcgis/rest/services/"
            "Madison_WI_City_Parcels_(80000_polygons)/FeatureServer/0/query",
        out_fields="Address,YearBuilt",
        year_built_field="YearBuilt",
        # No zip field at all (confirmed live) -- ZIP searches are approximated by distance
        # from the ZIP's center point, same mechanism as Boulder County/Aurora, CO's permit sources.
        fm=FieldMap(address_components={"street": "Address"}),
        fallback_city="Madison", fallback_state="WI",
        coverage_note=("Madison, WI parcel-assessor data (YearBuilt) -- no permit dataset to "
                        "cross-reference against here, so treat every lead as medium confidence."),
    ),
    ArcGISParcelSource(
        name="Franklin County, OH parcels",
        state="OH",
        cities=frozenset({"columbus", "dublin", "westerville", "reynoldsburg", "grove city",
                           "hilliard", "upper arlington", "bexley", "whitehall", "gahanna",
                           "grandview heights", "worthington", "canal winchester", "groveport"}),
        url="https://gis.franklincountyohio.gov/hosting/rest/services/ParcelFeatures/"
            "Parcel_Features/MapServer/0/query",
        out_fields="SITEADDRESS,ZIPCD,RESYRBLT",
        year_built_field="RESYRBLT",
        # ZIPCD is confirmed live to be the parcel's own site ZIP, not the owner's -- a real
        # sampled row has ZIPCD=43140 (the site) while PSTLCITYSTZIP (confirmed mailing, not
        # requested) says "CINCINNATI OH 45249". No site-city field at all, and this county covers
        # many separate cities, so no single fallback_city is assumed (same reasoning as the
        # Charlotte/Mecklenburg permit source).
        fm=FieldMap(address_components={"street": "SITEADDRESS", "zip": "ZIPCD"}, zip_field="ZIPCD"),
        coverage_note=("Franklin County, OH county-auditor parcel data (RESYRBLT) -- Columbus "
                        "itself already has a real permit source (see ARCGIS_PERMIT_SOURCES), so "
                        "this mostly supplements the rest of the county. No permit dataset to "
                        "cross-reference against here, so treat every lead as medium confidence."),
    ),
    ArcGISParcelSource(
        name="Lucas County, OH (Toledo) parcels",
        state="OH",
        cities=frozenset({"toledo", "sylvania", "maumee", "ottawa hills", "oregon", "holland",
                           "waterville", "berkey", "whitehouse"}),
        url="https://services3.arcgis.com/T8dczfwPixv79EgZ/arcgis/rest/services/"
            "Lucas_County_TaxParcels/FeatureServer/0/query",
        out_fields="SITEADDRESS,SITECITY,SITEZIP,RESYRBLT",
        year_built_field="RESYRBLT",
        fm=FieldMap(address_components={"street": "SITEADDRESS", "city": "SITECITY", "zip": "SITEZIP"},
                    zip_field="SITEZIP"),
        coverage_note=("Lucas County, OH (Toledo) county-auditor parcel data (RESYRBLT) -- no "
                        "permit dataset to cross-reference against here, so treat every lead as "
                        "medium confidence."),
    ),
    ArcGISParcelSource(
        name="Summit County, OH (Akron) parcels",
        state="OH",
        cities=frozenset({"akron", "barberton", "cuyahoga falls", "stow", "tallmadge", "norton",
                           "fairlawn", "munroe falls", "macedonia", "twinsburg"}),
        url="https://services3.arcgis.com/3Ukh5HzAdI6WZ3KP/arcgis/rest/services/"
            "TaxParcels_public/FeatureServer/0/query",
        out_fields="SITEADDRESS,RESYRBLT",
        year_built_field="RESYRBLT",
        # No real site zip or site city field at all (confirmed live: PSTLZIP5/PSTLCITY are
        # mailing; CVTTXDSCRP is a taxing-district label that disagrees with the mailing city on
        # the same row in sampled data, e.g. CVTTXDSCRP="NORTON CITY" vs. mailing city "BARBERTON"
        # -- too unclear to trust as a real site city). This layer is a polygon with no lat/lon
        # attribute fields, so the engine's own returnCentroid request supplies real per-parcel
        # coordinates for ZIP-radius scoping; no fallback_city is set since the county covers many
        # separate cities.
        fm=FieldMap(address_components={"street": "SITEADDRESS"}),
        coverage_note=("Summit County, OH (Akron) county-auditor parcel data (RESYRBLT) -- no "
                        "permit dataset to cross-reference against here, so treat every lead as "
                        "medium confidence."),
    ),
    ArcGISParcelSource(
        name="Rutherford County, TN (Murfreesboro) parcels",
        state="TN",
        cities=frozenset({"murfreesboro", "la vergne", "smyrna", "eagleville"}),
        url="https://services5.arcgis.com/A5C0MR9xfkxVRwat/arcgis/rest/services/"
            "Parcel_Data/FeatureServer/1/query",
        out_fields="FormattedLocation,LocationCity,LocationZip,YearBuilt",
        year_built_field="YearBuilt",
        # LocationCity/LocationZip are confirmed live to be the real site location, not mailing --
        # sampled rows show LocationCity staying "LA VERGNE" across several parcels while the
        # separate MailingCity field (not requested) varies wildly (Scottsdale AZ, Austin TX, Miami
        # Lakes FL), confirming Mailing* is genuinely a different, unrelated address on this layer.
        fm=FieldMap(address_components={"street": "FormattedLocation", "city": "LocationCity",
                                         "zip": "LocationZip"},
                    zip_field="LocationZip"),
        coverage_note=("Rutherford County, TN (Murfreesboro) parcel-assessor data (YearBuilt) -- "
                        "no permit dataset to cross-reference against here, so treat every lead as "
                        "medium confidence."),
    ),
    ArcGISParcelSource(
        name="Shelby County, TN (Memphis) parcels",
        state="TN",
        cities=frozenset({"memphis", "cordova", "collierville", "arlington", "bartlett",
                           "germantown", "millington", "lakeland"}),
        url="https://services1.arcgis.com/qTQ6qYkHpxlu0G82/arcgis/rest/services/"
            "shelby/FeatureServer/1/query",
        out_fields="ADRNO,ADRSTR,ADRSUF,CITYNAME,ZIP1,YRBLT",
        year_built_field="YRBLT",
        # CITYNAME (not the top-level CITY field, confirmed live to be a meaningless single-letter
        # code like "D") is the real site city. ZIP1 is numeric.
        fm=FieldMap(address_components={"number": "ADRNO", "street": "ADRSTR", "suffix": "ADRSUF",
                                         "city": "CITYNAME", "zip": "ZIP1"},
                    zip_field="ZIP1"),
        coverage_note=("Shelby County, TN (Memphis) parcel-assessor data (YRBLT) -- a STALE 2016 "
                        "snapshot (confirmed live, no row built later than ~2015), so this will "
                        "never surface a roof newer than that, but every year-built value in it is "
                        "real. No permit dataset to cross-reference against here, so treat every "
                        "lead as medium confidence."),
    ),
    ArcGISParcelSource(
        name="Collin County (CAD), TX parcels",
        state="TX",
        cities=frozenset({"mckinney", "frisco", "allen", "wylie", "murphy", "prosper",
                           "princeton", "fairview", "lucas", "anna", "melissa"}),
        url="https://services2.arcgis.com/uXyoacYrZTPTKD3R/arcgis/rest/services/"
            "CCAD_Parcel_Feature_Set/FeatureServer/4/query",
        out_fields="situsConcat,imprvYearBuilt",
        year_built_field="imprvYearBuilt",
        # Plano itself already has its own dedicated parcel source above (checked first, since it
        # comes earlier in this list); this one covers the rest of Collin County, so "plano" is
        # deliberately left out of its city list. situsConcat is the property's own site address
        # (confirmed live to already embed a real city+ZIP, e.g. "6304 PIPER ST , PLANO, TX
        # 75093") -- confirmed distinct from this layer's ownerAddrCity/ownerAddrZip (not
        # requested), which sometimes disagree with the site in sampled rows.
        fm=FieldMap(address_field="situsConcat"),
        zip_like_in_combined_address=True,
        coverage_note=("Collin County (CAD), TX appraisal-district parcel data (imprvYearBuilt) "
                        "-- no permit dataset to cross-reference against here, so treat every lead "
                        "as medium confidence."),
    ),
    ArcGISParcelSource(
        name="Denton County (CAD), TX parcels",
        state="TX",
        cities=frozenset({"denton", "lewisville", "flower mound", "corinth", "highland village",
                           "little elm", "the colony", "argyle", "copper canyon", "oak point",
                           "krum", "sanger", "pilot point"}),
        url="https://services1.arcgis.com/qr14biwnHA6Vis6l/arcgis/rest/services/"
            "Denton_CAD_Parcels/FeatureServer/0/query",
        out_fields="situs_full_address,imprvActualYearBuilt",
        year_built_field="imprvActualYearBuilt",
        # situs_full_address is the property's own site address -- confirmed live distinct from
        # this layer's addrCity/addrZip (not requested, paired with "name"/"nameSecondary"
        # immediately before them in the schema -- the owner's own mailing block, sometimes a
        # different city/state entirely in sampled rows, and occasionally the literal text
        # "CONFIDENTIAL" rather than real data).
        fm=FieldMap(address_field="situs_full_address"),
        zip_like_in_combined_address=True,
        coverage_note=("Denton County (CAD), TX appraisal-district parcel data "
                        "(imprvActualYearBuilt) -- no permit dataset to cross-reference against "
                        "here, so treat every lead as medium confidence."),
    ),
    # Met Council's 7-county parcel service has one layer per county (confirmed live: layer
    # 0=Anoka, 1=Carver, 2=Dakota, 3=Hennepin, 4=Ramsey, 5=Scott). Dakota and Hennepin already
    # have their own dedicated, more field-rich county sources above, so only layers 0/1/4/5 are
    # registered here, each as its own source since every ArcGISParcelSource targets exactly one
    # URL. ANUMBER/ST_NAME/ZIP/CTU_NAME are confirmed live to be well-filled, real per-row site
    # fields (not mailing) on every layer checked.
    ArcGISParcelSource(
        name="Met Council, MN parcels (Anoka County)",
        state="MN",
        cities=frozenset({"andover", "anoka", "blaine", "coon rapids", "ham lake", "lino lakes",
                           "ramsey", "columbia heights", "circle pines", "lexington", "centerville"}),
        url="https://arcgis.metc.state.mn.us/data1/rest/services/parcels/Parcels/FeatureServer/0/query",
        out_fields="ANUMBER,ST_NAME,ZIP,CTU_NAME,YEAR_BUILT",
        year_built_field="YEAR_BUILT",
        fm=FieldMap(address_components={"number": "ANUMBER", "street": "ST_NAME", "city": "CTU_NAME",
                                         "zip": "ZIP"},
                    zip_field="ZIP"),
        coverage_note=("Met Council, MN parcel data (YEAR_BUILT) for Anoka County -- no permit "
                        "dataset to cross-reference against here, so treat every lead as medium "
                        "confidence."),
    ),
    ArcGISParcelSource(
        name="Met Council, MN parcels (Carver County)",
        state="MN",
        cities=frozenset({"chaska", "chanhassen", "waconia", "victoria", "norwood young america",
                           "mayer", "cologne", "watertown"}),
        url="https://arcgis.metc.state.mn.us/data1/rest/services/parcels/Parcels/FeatureServer/1/query",
        out_fields="ANUMBER,ST_NAME,ZIP,CTU_NAME,YEAR_BUILT",
        year_built_field="YEAR_BUILT",
        fm=FieldMap(address_components={"number": "ANUMBER", "street": "ST_NAME", "city": "CTU_NAME",
                                         "zip": "ZIP"},
                    zip_field="ZIP"),
        coverage_note=("Met Council, MN parcel data (YEAR_BUILT) for Carver County -- no permit "
                        "dataset to cross-reference against here, so treat every lead as medium "
                        "confidence."),
    ),
    ArcGISParcelSource(
        name="Met Council, MN parcels (Ramsey County)",
        state="MN",
        cities=frozenset({"roseville", "maplewood", "white bear lake", "north saint paul",
                           "shoreview", "arden hills", "mounds view", "new brighton",
                           "little canada", "vadnais heights", "falcon heights", "lauderdale"}),
        url="https://arcgis.metc.state.mn.us/data1/rest/services/parcels/Parcels/FeatureServer/4/query",
        out_fields="ANUMBER,ST_NAME,ZIP,CTU_NAME,YEAR_BUILT",
        year_built_field="YEAR_BUILT",
        # Saint Paul itself already has its own dedicated permit source (see ARCGIS_PERMIT_SOURCES)
        # so "saint paul" is deliberately left out of this city list, even though it's present in
        # this layer's own data (confirmed live).
        fm=FieldMap(address_components={"number": "ANUMBER", "street": "ST_NAME", "city": "CTU_NAME",
                                         "zip": "ZIP"},
                    zip_field="ZIP"),
        coverage_note=("Met Council, MN parcel data (YEAR_BUILT) for Ramsey County -- Saint Paul "
                        "itself already has a real permit source (see ARCGIS_PERMIT_SOURCES), so "
                        "this covers only its suburbs. No permit dataset to cross-reference "
                        "against here, so treat every lead as medium confidence."),
    ),
    ArcGISParcelSource(
        name="Met Council, MN parcels (Scott County)",
        state="MN",
        cities=frozenset({"shakopee", "prior lake", "savage", "jordan", "new prague", "belle plaine",
                           "elko new market"}),
        url="https://arcgis.metc.state.mn.us/data1/rest/services/parcels/Parcels/FeatureServer/5/query",
        out_fields="ANUMBER,ST_NAME,ZIP,CTU_NAME,YEAR_BUILT",
        year_built_field="YEAR_BUILT",
        fm=FieldMap(address_components={"number": "ANUMBER", "street": "ST_NAME", "city": "CTU_NAME",
                                         "zip": "ZIP"},
                    zip_field="ZIP"),
        coverage_note=("Met Council, MN parcel data (YEAR_BUILT) for Scott County -- no permit "
                        "dataset to cross-reference against here, so treat every lead as medium "
                        "confidence."),
    ),
    ArcGISParcelSource(
        name="York County, SC parcels",
        state="SC",
        cities=frozenset({"rock hill", "fort mill", "tega cay", "clover", "york",
                           "hickory grove", "sharon", "lake wylie"}),
        url="https://services1.arcgis.com/2AGLxyiJoNiVHKwq/arcgis/rest/services/"
            "Parcels/FeatureServer/0/query",
        out_fields="PropertyAddress,YearBuilt",
        year_built_field="YearBuilt",
        # Confirmed live: no zip or city field anywhere in this layer's schema (PropertyAddress
        # is street-only, e.g. "5105 MEANNA DR") -- same situation as Bismarck, ND's permit
        # source. ZIP searches are approximated by distance from the ZIP's center point; a
        # YearBuilt junk ceiling (doc: max 7830) is already caught by the generic
        # "year_built > this year" rejection in _arcgis_parcel_to_lead, no extra handling needed.
        fm=FieldMap(address_components={"street": "PropertyAddress"}),
        coverage_note=("York County, SC county-assessor parcel data (YearBuilt) -- no permit "
                        "dataset to cross-reference against here, so treat every lead as medium "
                        "confidence. No zip or city field at all, so ZIP searches are approximated "
                        "by distance from the ZIP's center point."),
    ),
    ArcGISParcelSource(
        name="Fairfax County, VA parcels",
        state="VA",
        cities=frozenset({"fairfax", "vienna", "reston", "mclean", "springfield", "annandale",
                           "burke", "centreville", "chantilly", "herndon", "great falls",
                           "oakton", "clifton", "fairfax station", "lorton"}),
        url="https://services1.arcgis.com/ioennV6PpG5Xodq0/arcgis/rest/services/"
            "XB_All_Residential/FeatureServer/0/query",
        out_fields="ADDRESS_1,YRBLT",
        year_built_field="YRBLT",
        # ADDRESS_1 is confirmed live to be street-only with a real house number (e.g. "4451A
        # BEACON GROVE CIR") -- roughly 17% of rows are condo/suite units (confirmed live count:
        # 59,518 of 340,996), which are still real, individually addressable units, not noise.
        # ADDRESS_2 does carry "CITY STATE ZIP" as one combined string (e.g. "FAIRFAX VA 22033"),
        # but there's no existing field-combining machinery to split a trailing zip out of it for
        # filtering -- left unused rather than half-built; same no-zip-field situation as York
        # County, SC above.
        # This layer is Point geometry, which rejects returnCentroid outright (confirmed live:
        # "Return geometry centroid is only supported on layer with polygon geometry type") --
        # has_geometry=False so the engine never sends that param. No lat_field either, so unlike
        # York/Kent above, a ZIP search here can't even approximate by distance -- every search
        # is effectively county-wide.
        has_geometry=False,
        fm=FieldMap(address_components={"street": "ADDRESS_1"}),
        coverage_note=("Fairfax County, VA county-assessor parcel data (YRBLT) -- no permit "
                        "dataset to cross-reference against here, so treat every lead as medium "
                        "confidence. No zip or city field, and no coordinates either, so a ZIP "
                        "search can't be narrowed here at all -- every search is county-wide."),
    ),
    ArcGISParcelSource(
        name="Kent County, DE parcels",
        state="DE",
        cities=frozenset({"dover", "smyrna", "clayton", "camden", "wyoming", "harrington",
                           "milford", "felton", "hartly", "magnolia", "frederica", "kenton",
                           "little creek", "viola", "woodside"}),
        url="https://gis.kentcountyde.gov/server/rest/services/Parcels/Parcels/MapServer/0/query",
        out_fields="LOCATION,YearBuilt",
        year_built_field="YearBuilt",
        # LOCATION is confirmed live to be a real street address with house number (e.g. "2261
        # HUNTING QUARTER RD") -- a different, cleaner field than this county's own permit layer
        # (Kent County, DE Permits, deliberately not built -- see the skip-list comment above:
        # that one's "Name" field is a bare parcel number, not an address). No zip or city field
        # here either, same situation as York County, SC above.
        fm=FieldMap(address_components={"street": "LOCATION"}),
        coverage_note=("Kent County, DE county-assessor parcel data (YearBuilt) -- no permit "
                        "dataset to cross-reference against here, so treat every lead as medium "
                        "confidence. No zip or city field at all, so ZIP searches are approximated "
                        "by distance from the ZIP's center point."),
    ),
    ArcGISParcelSource(
        name="Baltimore County, MD parcels",
        state="MD",
        cities=frozenset({"towson", "dundalk", "essex", "catonsville", "cockeysville",
                           "reisterstown", "owings mills", "parkville", "rosedale",
                           "middle river", "pikesville", "timonium", "lutherville",
                           "perry hall", "white marsh", "randallstown", "woodlawn",
                           "nottingham", "overlea", "carney"}),
        url="https://bcgis.baltimorecountymd.gov/arcgis/rest/services/"
            "Property/Property/MapServer/1/query",
        out_fields="PREMISE_ADDRESS,CITY,ZIP_CODE,YEAR_BUILT",
        year_built_field="YEAR_BUILT", year_built_is_string=True,
        # Confirmed live: PREMISE_ADDRESS/CITY/ZIP_CODE are real and well populated (e.g.
        # "1300 BLUEMOUNT RD" / "MONKTON" / "21111"). YEAR_BUILT is a 4-char string field that
        # uses "0000" (not blank) as its "unknown" placeholder, confirmed to always be non-empty
        # (a live "YEAR_BUILT <> ''" count came back 0 -- there's no actual blank value to filter
        # on), so the generic "year_built <= 0" rejection in _arcgis_parcel_to_lead is what
        # actually screens these out, same mechanism already relied on for the "1900" placeholder
        # seen elsewhere. The independent City of Baltimore is NOT part of this county and is
        # deliberately left out of `cities` -- it has its own permit source, already forward-capped
        # and skipped (see the skip-list comment above).
        fm=FieldMap(address_components={"street": "PREMISE_ADDRESS", "city": "CITY", "zip": "ZIP_CODE"},
                    zip_field="ZIP_CODE"),
        coverage_note=("Baltimore County, MD county-assessor parcel data (YEAR_BUILT) -- does NOT "
                        "include the independent City of Baltimore. No permit dataset to "
                        "cross-reference against here, so treat every lead as medium confidence."),
    ),
    ArcGISParcelSource(
        name="Los Angeles County, CA parcels",
        state="CA",
        cities=frozenset({
            "long beach", "glendale", "santa clarita", "lancaster", "palmdale", "pomona",
            "torrance", "pasadena", "el monte", "downey", "west covina", "norwalk", "burbank",
            "compton", "south gate", "carson", "santa monica", "whittier", "hawthorne",
            "alhambra", "lakewood", "bellflower", "baldwin park", "lynwood", "redondo beach",
            "montebello", "pico rivera", "monterey park", "gardena", "huntington park",
            "arcadia", "inglewood", "culver city", "manhattan beach", "west hollywood",
            "san fernando", "glendora", "azusa", "cerritos", "san gabriel", "la mirada",
            "rosemead", "artesia", "bell", "bell gardens", "cudahy", "maywood", "commerce",
            "south pasadena", "monrovia", "el segundo", "hermosa beach", "la puente", "duarte",
            "rolling hills estates", "palos verdes estates", "rancho palos verdes",
            "hidden hills", "calabasas", "agoura hills", "westlake village", "malibu",
            "la canada flintridge", "sierra madre", "temple city", "claremont", "la verne",
            "san dimas", "walnut", "diamond bar", "irwindale", "covina", "hawaiian gardens",
            "signal hill", "avalon", "santa fe springs", "vernon", "beverly hills", "paramount",
            "lawndale", "lomita",
        }),
        url="https://public.gis.lacounty.gov/public/rest/services/LACounty_Cache/"
            "LACounty_Parcel/MapServer/0/query",
        out_fields="SitusFullAddress,SitusCity,SitusZIP,YearBuilt1",
        year_built_field="YearBuilt1", year_built_is_string=True,
        # SitusFullAddress is already a single combined "street city state zip" string
        # (confirmed live: "8321 FAUST AVE LOS ANGELES CA 91304") -- used directly via
        # address_field, same approach as Sarpy County's SITEADDRESS above. SitusZIP is
        # confirmed live to be ZIP+4 text (e.g. "91304-3327"); zip_field_prefix_match handles
        # the extra "-NNNN" suffix the same way several ArcGISPermitSource entries already do.
        # The independent City of Los Angeles is deliberately left out of `cities` -- it's
        # already covered by the Socrata sweep, and the city-specific "LA City FD Parcels v2"
        # layer (same underlying county-assessor data, just republished on a different host)
        # was checked and skipped as redundant with this broader county-wide source (see the
        # skip-list comment below).
        fm=FieldMap(address_field="SitusFullAddress", zip_field="SitusZIP"),
        zip_field_prefix_match=True,
        coverage_note=("Los Angeles County, CA county-assessor parcel data (YearBuilt1) -- does "
                        "NOT include the independent City of Los Angeles (already covered via "
                        "Socrata). No permit dataset to cross-reference against here, so treat "
                        "every lead as medium confidence."),
    ),
    ArcGISParcelSource(
        name="Alameda County, CA parcels",
        state="CA",
        cities=frozenset({"oakland", "berkeley", "fremont", "hayward", "san leandro",
                           "alameda", "union city", "newark", "pleasanton", "livermore",
                           "dublin", "albany", "emeryville", "piedmont", "san lorenzo",
                           "castro valley"}),
        url="https://services.arcgis.com/9tC74aDHuml0x5Yz/arcgis/rest/services/"
            "AC_Parcels2020/FeatureServer/0/query",
        out_fields="FULL_SITUSADDRESS,SITUS_CITY,SITUS_ZIP_CODE_5,SHP_BLDG_YEARBUILT",
        year_built_field="SHP_BLDG_YEARBUILT",
        # FULL_SITUSADDRESS is already a combined "street city zip" string (confirmed live:
        # "8321 ... OAKLAND 94607") -- used directly via address_field. Confirmed live this is
        # real per-unit data, not a sampling artifact: a repeated-looking address/year at one
        # resultRecordCount offset turned out to be distinct condo units in the same downtown
        # Oakland building, and a later offset returned normal, varied addresses.
        fm=FieldMap(address_field="FULL_SITUSADDRESS", zip_field="SITUS_ZIP_CODE_5"),
        coverage_note=("Alameda County, CA county-assessor parcel data (SHP_BLDG_YEARBUILT) -- "
                        "no permit dataset to cross-reference against here, so treat every lead "
                        "as medium confidence."),
    ),
    ArcGISParcelSource(
        name="Portland Metro (OR tri-county) RLIS taxlots",
        state="OR",
        cities=frozenset({"beaverton", "hillsboro", "gresham", "tigard", "lake oswego",
                           "oregon city", "milwaukie", "west linn", "wilsonville",
                           "forest grove", "tualatin", "sherwood", "troutdale",
                           "happy valley", "canby", "cornelius", "fairview", "gladstone",
                           "king city", "sandy", "durham", "estacada", "banks", "barlow",
                           "gaston", "molalla", "north plains", "wood village"}),
        url="https://services2.arcgis.com/McQ0OlIABe29rJJy/arcgis/rest/services/"
            "Taxlots_(Public)/FeatureServer/3/query",
        out_fields="SITEADDR,SITECITY,SITEZIP,YEARBUILT",
        year_built_field="YEARBUILT",
        # Metro's tri-county (Multnomah/Washington/Clackamas) taxlot layer. Confirmed live via a
        # distinct-values query that its JURIS_CITY field includes "PORTLAND" and
        # "UNINCORPORATED" -- both deliberately excluded from `cities`: Portland already has its
        # own real permit source (see ARCGIS_PERMIT_SOURCES), which find_arcgis_permit_source
        # always checks first, so including it here would be unreachable dead code; and
        # "unincorporated" isn't a real town name a --town search would ever type.
        fm=FieldMap(address_components={"street": "SITEADDR", "city": "SITECITY", "zip": "SITEZIP"},
                    zip_field="SITEZIP"),
        coverage_note=("Metro (Portland tri-county, OR) RLIS taxlot parcel data (YEARBUILT) -- "
                        "does NOT include the City of Portland itself (already covered by its "
                        "own permit source). No permit dataset to cross-reference against here, "
                        "so treat every lead as medium confidence."),
    ),
    ArcGISParcelSource(
        name="Clark County, WA taxlots",
        state="WA",
        cities=frozenset({"vancouver", "camas", "washougal", "battle ground",
                           "ridgefield", "la center", "yacolt"}),
        url="https://services2.arcgis.com/6Miy5NqQWjMYTGFY/arcgis/rest/services/"
            "Vaancouver_WA_Taxlots/FeatureServer/0/query",
        out_fields="SitusAddrs,SitusCity,SitusZip1,BldgYrBlt",
        year_built_field="BldgYrBlt",
        fm=FieldMap(address_components={"street": "SitusAddrs", "city": "SitusCity",
                                         "zip": "SitusZip1"},
                    zip_field="SitusZip1"),
        coverage_note=("Clark County, WA (Vancouver, WA area) county-assessor taxlot data "
                        "(BldgYrBlt) -- no permit dataset to cross-reference against here, so "
                        "treat every lead as medium confidence."),
    ),
    ArcGISParcelSource(
        name="Thurston County, WA parcels",
        state="WA",
        cities=frozenset({"olympia", "lacey", "tumwater", "yelm", "rainier", "tenino",
                           "bucoda"}),
        url="https://services3.arcgis.com/0IbpLwS460cn4psv/arcgis/rest/services/"
            "Thurston_Parcels/FeatureServer/0/query",
        out_fields="ADDRESS1,SITUS_CITY,SITUS_ZIP,YEAR_BUILT",
        year_built_field="YEAR_BUILT", year_built_is_string=True,
        fm=FieldMap(address_components={"street": "ADDRESS1", "city": "SITUS_CITY",
                                         "zip": "SITUS_ZIP"},
                    zip_field="SITUS_ZIP"),
        coverage_note=("Thurston County, WA (Olympia area) county-assessor parcel data "
                        "(YEAR_BUILT) -- no permit dataset to cross-reference against here, so "
                        "treat every lead as medium confidence."),
    ),
    ArcGISParcelSource(
        name="Anchorage, AK parcels",
        state="AK",
        cities=frozenset({"anchorage", "eagle river", "chugiak", "girdwood"}),
        url="https://services2.arcgis.com/Ce3DhLRthdwbHlfF/ArcGIS/rest/services/"
            "PropertyInformation_Hosted/FeatureServer/0/query",
        out_fields="Parcel_Address,GIS_Site_City,GIS_Site_Zipcode,YearBuilt_Min",
        year_built_field="YearBuilt_Min",
        # Parcel_Address is street-only (confirmed live, e.g. "5801 E 162ND AVE") -- GIS_Site_City/
        # GIS_Site_Zipcode are separate real fields for the site itself (not the owner's mailing
        # address, which this layer keeps in a distinctly-named Owner_Address/Owner_City/Owner_Zip
        # set). Parcel_Address is confirmed live to use "UNKNOWN" as a placeholder street name for
        # unaddressed parcels on a small minority of rows (258 of 86,555 with a year built, ~0.3%)
        # -- not worth a special case given how small it is.
        fm=FieldMap(address_components={"street": "Parcel_Address", "city": "GIS_Site_City",
                                         "zip": "GIS_Site_Zipcode"},
                    zip_field="GIS_Site_Zipcode"),
        coverage_note=("Municipality of Anchorage, AK parcel data (YearBuilt_Min) -- no permit "
                        "dataset to cross-reference against here, so treat every lead as medium "
                        "confidence."),
    ),
]

# Deliberately NOT built this pass, after live-checking beyond the research handoff:
#   - Cook County, IL: real address/city/zip fields and real YEARBLT-equivalent coverage, but its
#     year field is "BldgAge" (confirmed live via sampled values like 118-144 for a 1880s-1900s
#     Barrington, IL block) -- a building AGE in years, not a calendar year, AND Cook County has
#     ~130 municipalities (Chicago itself excluded -- it already has real Socrata data), too many
#     to respectably hand-curate a conservative city list for in this pass. Worth a dedicated
#     pass, not a rushed addition here.
#   - Williamson County WCAD, Arapahoe County, Colorado Public Parcels (statewide), the Douglas
#     County, CO parcels fallback (a different layer from its permit source, already shipped),
#     and the Montana statewide "Parcel Earliest Build Year" layer: all confirmed live to be
#     missing either a year-built field entirely or any usable street-address field.
#   - MN statewide Open Parcels (plan_parcels_open): now live-verified -- its year_built field is
#     real, but its city field (ctu_name) is confirmed live BLANK for an entire county (every row
#     sampled for Olmsted County, which includes Rochester, came back ctu_name=None), the same
#     per-county fill-gap problem NC OneMap has below. The one city actually confirmed live to
#     work (Bloomington) is already covered by the more field-rich Hennepin County source above,
#     so this would need its own county-by-county fill audit to be trustworthy -- not done here.
#   - NC OneMap statewide parcels: has a real structyear field, but the research handoff's own
#     fill-rate check (confirmed live) shows it's empty for Cabarrus/Buncombe/Durham/Forsyth, and
#     its siteadd/szip/scity fields are separately blank in Mecklenburg and Wake -- two of the
#     counties this pass covers instead with their own cleaner, dedicated single-county sources
#     (Wake County Parcels, Guilford County GC_Parcels).
#   - Columbus/Franklin County "CityServices" parcel layer: confirmed live to be the same
#     SITEADDRESS/ZIPCD/RESYRBLT schema as the Franklin County Tax Parcel layer already shipped
#     above (both are the same county auditor's data, republished on two different hosts) --
#     genuinely redundant, not a quality problem, same reasoning as Austin's ArcGIS permit copy.
#   - Charlotte/Mecklenburg County ParcelJoin_Lookup_tb and Minneapolis Assessing Dept 2026: both
#     built and live-tested, then pulled again after noticing find_arcgis_parcel_source is only
#     ever consulted when find_arcgis_permit_source comes back empty (see run_search) -- and every
#     single city in each of these two sources' own city list is already matched by that area's
#     real ArcGIS PERMIT source first (Charlotte/Mecklenburg's permit and parcel city lists were
#     identical; Minneapolis's parcel source covered only "minneapolis," which its own permit
#     source already covers). Under the current engine, that makes both 100% unreachable dead
#     code, not a live gap-closer -- a real finding caught only by testing the exact city each
#     source's own list claims to cover, not just a sample of it.
#   - NJ statewide (NJGIN Parcels_Composite_NJ_WM), CT statewide (Connecticut CAMA and Parcel
#     Layer), MD statewide (Parcel Points), NYC MapPLUTO, and MassGIS L3 (MA statewide): all
#     confirmed live to have real, well-populated address/zip/year-built fields -- NJ's MUN_NAME
#     ("NEWARK CITY", "CALDWELL BORO TWP") and a county filter both work and return quickly once
#     given a real where-clause. The blocker is architectural, not a data-quality problem: every
#     other parcel source here is scoped to one city or county (at most a few hundred thousand
#     rows), so a --town search with no ZIP typed can safely fetch the whole thing unscoped and
#     cap it at max_pages. These five are each 850K to 3.5M+ rows statewide/citywide -- an
#     unscoped --town search against them would mean many sequential full-table-scan page
#     fetches with no per-town filter at all (the engine has no city/town where-clause capability,
#     only an optional ZIP one), which is a real risk of an impractically slow or badly incomplete
#     search rather than a quick, honest approximation. Would need a dedicated per-jurisdiction
#     query capability (e.g. mapping a searched town to its real MUN_NAME/TOWN_ID/borough value)
#     to ship safely -- a good candidate for its own pass, not a rushed addition here.
#   - Miami-Dade PaGis and Broward BCPA tax roll: both confirmed live to have clean, well-
#     populated address/zip/year-built fields (Broward's own SITUS_CITY field is confirmed live
#     to be junk -- every sampled value across 30 distinct rows came back literally "PA" -- but
#     its street and zip fields are fine on their own). Not built anyway: Florida already has a
#     full statewide parcel fallback (the dedicated FL_CADASTRAL integration, routed to ahead of
#     the FL-statewide branch for any city in ARCGIS_PARCEL_SOURCES -- see run_search), so every
#     city in Miami-Dade and Broward is already covered. Adding a county-specific override here
#     would only risk a regression to an already-working, already-verified integration for a
#     state with zero actual coverage gap.
#   - Henrico County, VA Tax Parcels and CAMA: confirmed live (twice, across two separate
#     sampling passes) that FULL_ADDRESS is frequently a bare street name with no house number
#     ("HUSSEY LN", "CORRUGATED RD", "OLD OSBORNE TPKE") and is sometimes NULL outright --
#     unlike York/Fairfax/Kent below, this isn't a missing-optional-field gap (no zip/city is
#     fine, per those three), it's the street address itself being unreliable, which is a real
#     correctness problem, not a cosmetic one.
#   - LA City FD Parcels v2 (LOS_ANGELES_CITY_FD_Parcels_v2): confirmed live to have the same
#     clean address/city/zip/year-built fields as the broader LA County Parcel MapServer source
#     above, just republished on a different host and scoped to the City of LA alone (which is
#     excluded from the county source's own `cities` anyway, since it's already covered via
#     Socrata) -- genuinely redundant, same reasoning as the earlier Columbus/Franklin County
#     "CityServices" and Cook County Chicago precedents.
#   - Detroit, MI parcel layers (parcel_file_current, Parcels_Current): not even sampled, since
#     Detroit's own real permit source (see ARCGIS_PERMIT_SOURCES) always matches "detroit" first
#     and find_arcgis_parcel_source is only ever consulted when that lookup comes back empty (see
#     run_search) -- a parcel entry here would be 100% unreachable dead code, the same
#     Charlotte/Minneapolis lesson already documented above.
#   - Lane County, OR (Eugene) PlanMaps AddressParcel layer: confirmed live to return an HTTP 400
#     "Unable to complete operation" error on every query attempted -- unusable regardless of its
#     underlying data quality.
#   - Contra Costa County, CA ParcelsAll: the research handoff itself flags this as sparse
#     (788 of 387,980 total parcels have a usable year built) and its host also failed to respond
#     through this session's proxy -- not worth chasing given how little of the layer would
#     actually be usable even if reachable.
#   - San Diego County SanGIS, Bakersfield, and Honolulu "Vacant Parcels": not independently
#     re-verified this pass -- taken on the research handoff's own live-checked findings (SanGIS
#     exposes no real year-built field, only an "effective year"; Bakersfield's query errors out;
#     Honolulu's layer is vacant-lots-only and stale, last touched around 2010).
#   - Fayette County, KY (Lexington) parcels: the handoff's candidate URL/layer returns real rows
#     with a real YEAR_BUILT field, but the street names ("MARKET ST," "CADWALLADER ST") paired
#     with ZIP1 values like "15012" and "15417" are Pittsburgh-area, Pennsylvania ZIP codes, not
#     Kentucky -- this is the wrong county's data under a misleading service name, not Fayette
#     County, KY at all. Skipped as unverifiable without a correct URL, not worth guessing one.

for _src in ARCGIS_PARCEL_SOURCES:
    assert not any(_is_pii_field(f) for f in _src.out_fields.split(",")), \
        f"{_src.name}: out_fields must never include a personal-identifying field"
del _src


def find_arcgis_parcel_source(city: str, state: str) -> ArcGISParcelSource | None:
    city_lower, state_upper = city.strip().lower(), state.strip().upper()
    for source in ARCGIS_PARCEL_SOURCES:
        if source.state == state_upper and city_lower in source.cities:
            return source
    return None


def _arcgis_parcel_to_lead(attrs: dict, source: ArcGISParcelSource, min_age_years: float) -> dict | None:
    raw_year = attrs.get(source.year_built_field)
    try:
        year_built = int(float(raw_year)) if source.year_built_is_string else int(raw_year)
    except (TypeError, ValueError):
        return None
    if year_built <= 0 or year_built > date.today().year:
        return None
    if year_built == 1900:
        # Confirmed live across nearly every source in ARCGIS_PARCEL_SOURCES: 1900 is a
        # common CAMA "unknown year built" placeholder, not a real construction year --
        # every one of them shows a suspicious spike of hundreds to thousands of parcels
        # at EXACTLY 1900 (e.g. Hennepin County, MN: 10,278; Lincoln-Lancaster, NE:
        # 3,172), far more than a real single-year construction boom would produce. Left
        # in, these would always be the oldest (and so most "urgent"-looking) leads on
        # every list -- worse than a false negative, since they'd crowd out real ones.
        return None

    age_years = date.today().year - year_built
    if age_years < min_age_years:
        return None

    address = build_address(attrs, source.fm, source.fallback_city, source.fallback_state)
    if not address or address == "(address unavailable)":
        return None

    short_name = source.name.split(" parcels")[0]
    return {
        "address": address,
        "zip": extract_raw_zip(attrs, source.fm),
        "latitude": attrs.get("_lat"),
        "longitude": attrs.get("_lon"),
        "last_known_roof_permit_date": "",
        "estimated_roof_age_years": age_years,
        "roofing_material": "Unknown",
        "suggested_formula": "Unknown -- verify in person before choosing a formula",
        "confidence": "medium",
        "reasoning": (f"{short_name} county-assessor record, not a permit (no local permit dataset "
                      f"to cross-reference against here); built {year_built} -- age is an estimate "
                      f"from assessor data alone, not confirmed against any roofing permit"),
        "source_dataset": f"{source.name} (ArcGIS parcel/assessor fallback)",
    }


def fetch_arcgis_parcel_leads(source: ArcGISParcelSource, min_age_years: float,
                               target_zip: str | None = None,
                               page_size: int = 1000, max_pages: int = 20) -> list[dict]:
    """ArcGIS-hosted counterpart to fetch_fl_statewide_leads, for a county/city parcel
    source outside Florida's shared schema (see ARCGIS_PARCEL_SOURCES). Every lead here
    is medium confidence -- an assessor year-built record, not a permit, same caveat as
    the Florida fallback. A string year-built field (year_built_is_string) can't be
    safely compared via a numeric SQL literal across every source's own text format, so
    those are filtered for age client-side instead, in _arcgis_parcel_to_lead."""
    cutoff_year = date.today().year - int(min_age_years)
    if source.year_built_is_string:
        # Dropped "<> ''" (previously ANDed in here) after a live finding on Baltimore County,
        # MD's backend: that field is confirmed to never actually be blank (it uses "0000" as
        # its placeholder, not ""), yet "<> ''" alone, or ANDed with IS NOT NULL, returns zero
        # rows there every time -- some ArcGIS Server backends (this one included) appear to
        # treat an empty-string literal oddly in a WHERE clause. IS NOT NULL alone is enough:
        # a genuinely blank or non-numeric value still gets caught client-side in
        # _arcgis_parcel_to_lead's int(float(...)) parse (raises ValueError, lead dropped).
        year_clause = f"{source.year_built_field} IS NOT NULL"
    else:
        year_clause = f"{source.year_built_field} > 0 AND {source.year_built_field} <= {cutoff_year}"
    zip_clause = _arcgis_zip_clause(source, target_zip)
    where = _resolve_arcgis_where_clause(source.url, _clause_tiers(year_clause, zip_clause), source.out_fields)

    leads: list[dict] = []
    offset = 0
    for page_num in range(max_pages):
        params: dict[str, Any] = {
            "where": where or "1=1",
            "outFields": source.out_fields,
            "returnGeometry": "false",
            "outSR": "4326",
            "resultRecordCount": page_size,
            "resultOffset": offset,
            "f": "json",
        }
        # returnCentroid is rejected outright (HTTP 400) by a "table" layer with no geometry at
        # all (confirmed live: Minneapolis's Assessing Dept 2026 layer) -- some older ArcGIS
        # Server instances silently ignore it instead (confirmed live: Charlotte's ParcelJoin
        # table), but not every host is that forgiving, so it's only sent when there's real
        # geometry to centroid in the first place.
        if source.has_geometry:
            params["returnCentroid"] = "true"
        try:
            resp = requests.get(source.url, params=params, timeout=60)
            resp.raise_for_status()
            data = resp.json()
        except (requests.exceptions.RequestException, ValueError) as e:
            print(f"  {source.name}: request failed on page {page_num + 1} ({e}); "
                  f"stopping here and returning what was found so far.")
            break
        if "error" in data:
            print(f"  {source.name}: service rejected the query "
                  f"({data['error'].get('message') or 'unknown error'}); stopping with what was found.")
            break
        feats = data.get("features", [])
        if not feats:
            break
        print(f"  ...{source.name} page {page_num + 1}: {len(feats)} rows fetched")

        for feat in feats:
            attrs = dict(feat.get("attributes", {}))
            if source.fm.lat_field:
                attrs["_lat"], attrs["_lon"] = attrs.get(source.fm.lat_field), attrs.get(source.fm.lon_field)
            elif source.has_geometry:
                centroid = feat.get("centroid") or {}
                attrs["_lat"], attrs["_lon"] = centroid.get("y"), centroid.get("x")
            else:
                attrs["_lat"], attrs["_lon"] = None, None
            if not _plausible_us_latlon(attrs.get("_lat"), attrs.get("_lon")):
                attrs["_lat"], attrs["_lon"] = None, None

            if not _arcgis_row_matches_zip(attrs, source, target_zip):
                continue

            lead = _arcgis_parcel_to_lead(attrs, source, min_age_years)
            if lead:
                leads.append(lead)

        if not data.get("exceededTransferLimit"):
            break
        offset += page_size

    leads.sort(key=lambda l: l["estimated_roof_age_years"], reverse=True)
    return leads


def export_csv(leads: list[dict], path: Path) -> None:
    if not leads:
        print("No leads to export.")
        return
    with open(path, "w", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=list(leads[0].keys()))
        writer.writeheader()
        writer.writerows(leads)
    print(f"Wrote {len(leads)} leads to {path}")


def print_lead_summary(leads: list[dict], limit: int = 30) -> None:
    """Numbered terminal listing -- lets --interactive mode reference a result by
    row number, and gives a non-interactive run a quick look without opening the CSV."""
    if not leads:
        return
    print(f"\n{'#':>4}  {'Distance':>9}  {'Age':>5}  Address")
    print("-" * 70)
    for i, lead in enumerate(leads[:limit], start=1):
        dist = f"{lead['distance_miles']}mi" if "distance_miles" in lead else ""
        age = f"{lead['estimated_roof_age_years']}y"
        print(f"{i:>4}  {dist:>9}  {age:>5}  {lead['address']}")
    if len(leads) > limit:
        print(f"  ... and {len(leads) - limit} more (see the exported CSV for the full list)")


def _build_banner() -> str:
    """Builds the startup banner with padding computed from actual string
    lengths, rather than hand-counted spaces in a literal -- a hand-typed
    box this wide is easy to get subtly misaligned without noticing."""
    lines = [
        "R O O F T E L L",
        "",
        "Nationwide Roof Age Locator",
    ]
    width = max(len(l) for l in lines) + 4  # 2 spaces padding each side
    top = "+" + "-" * width + "+"
    body = [f"|{line.center(width)}|" for line in lines]
    return "\n".join([top, *body, top])


def print_banner() -> None:
    print(_build_banner())
    print()


def _ask(prompt: str, default: str = "") -> str:
    suffix = f" [{default}]" if default else ""
    answer = input(f"{prompt}{suffix}: ").strip()
    return answer or default


def print_coverage_report() -> None:
    """Prints a state-by-state breakdown of every hand-verified ArcGIS permit/parcel
    source currently shipped, for deciding which states are strong enough to carve
    into their own cheaper regional edition (e.g. 'Rooftell Colorado'). Counts each
    city/county only once per state, under whichever confidence level the engine
    would actually reach it at (find_arcgis_parcel_source is only ever consulted when
    find_arcgis_permit_source comes back empty -- see run_search -- so a city covered
    by both counts here as 'permit', not double-counted as both).

    This does NOT include Socrata open-data coverage: those datasets are discovered
    live per-search (search_datasets queries the public catalog at request time), so
    there's no fixed list of which cities they cover -- a state's real coverage can be
    wider than this report shows wherever it happens to publish permits on Socrata."""
    by_state: dict[str, dict[str, str]] = {}  # state -> {city: "permit" | "parcel"}
    for src in ARCGIS_PERMIT_SOURCES:
        bucket = by_state.setdefault(src.state.upper(), {})
        for city in src.cities:
            bucket[city] = "permit"
    for src in ARCGIS_PARCEL_SOURCES:
        bucket = by_state.setdefault(src.state.upper(), {})
        for city in src.cities:
            bucket.setdefault(city, "parcel")  # permit wins if already present

    rows = []
    for state, cities in by_state.items():
        permit_n = sum(1 for lvl in cities.values() if lvl == "permit")
        parcel_n = sum(1 for lvl in cities.values() if lvl == "parcel")
        rows.append((state, len(cities), permit_n, parcel_n))
    rows.sort(key=lambda r: r[1], reverse=True)

    print("Rooftell coverage report -- hand-verified ArcGIS sources, by state")
    print("=" * 68)
    print(f"{'State':<7}{'Total':<8}{'Permit (high-conf)':<22}{'Parcel-only (medium)':<22}")
    for state, total, permit_n, parcel_n in rows:
        print(f"{state:<7}{total:<8}{permit_n:<22}{parcel_n:<22}")
    print("-" * 68)
    print(f"{len(rows)} states with at least one hand-verified jurisdiction, "
          f"{sum(r[1] for r in rows)} jurisdictions total.")
    print("\nFL: statewide via a dedicated county-assessor integration (every county, one "
          "shared schema, medium-confidence only) -- not a per-city list, so it isn't in "
          "the table above. Treat it as fully covered.")
    print("\nNote: this excludes Socrata coverage, which is discovered live per-search and "
          "has no fixed list -- a state can be stronger in practice than this table shows.")


def _ask_yes_no(prompt: str, default_no: bool = True) -> bool:
    hint = "[y/N]" if default_no else "[Y/n]"
    answer = input(f"{prompt} {hint}: ").strip().lower()
    if not answer:
        return not default_no
    return answer in ("y", "yes")


def run_wizard() -> argparse.Namespace:
    """A plain-English walkthrough for anyone who doesn't want to type command-line
    flags -- used automatically when the program is run with no arguments at all
    (e.g. double-clicked rather than invoked from a terminal with flags)."""
    print("No command-line options given -- walking through a few quick questions instead.")
    print("(If you'd rather use flags directly, run with --help to see them all.)\n")

    args = argparse.Namespace(
        zip=None, town=None, address=None, min_age=15.0, output="roof_leads.csv",
        list_datasets=False, with_parcels=False, radius=None, center_address=None,
        interactive=True, coverage=False,
    )

    print("What would you like to search?")
    print("  1) A ZIP code")
    print("  2) A town or city")
    print("  3) A specific street address")
    choice = _ask("Enter 1, 2, or 3", "1")
    if choice == "2":
        args.town = _ask("Enter the town, e.g. 'Cambridge, MA'")
    elif choice == "3":
        args.address = _ask("Enter the full street address, e.g. '57 Hovey Ave, Cambridge, MA'")
    else:
        args.zip = _ask("Enter the 5-digit ZIP code")

    min_age_input = _ask("Minimum roof age to count as a lead, in years", "15")
    try:
        args.min_age = float(min_age_input)
    except ValueError:
        print(f"  '{min_age_input}' isn't a number -- using the default of 15 years.")
        args.min_age = 15.0

    args.with_parcels = _ask_yes_no(
        "\nAlso look for properties with NO permit on record that are likely overdue anyway? "
        "(slower, finds more leads)"
    )

    if _ask_yes_no("\nFilter results to a radius around a specific address?"):
        if args.address:
            if _ask_yes_no(f"  Center on the address you searched ({args.address})?", default_no=False):
                pass  # entry_geocode will be used automatically as the center in main()
            else:
                args.center_address = _ask("  Enter the address to center on instead")
        else:
            args.center_address = _ask("  Enter the address to center the radius on")
        radius_input = _ask("  Radius in miles (e.g. 0.33, 0.5, 1, 2)", "1")
        try:
            args.radius = float(radius_input)
        except ValueError:
            print(f"  '{radius_input}' isn't a number -- skipping the radius filter.")
            args.radius = None

    args.output = _ask("\nOutput filename", "roof_leads.csv")
    print()
    return args


@dataclass
class SearchResult:
    """Return type of run_search() -- the shared core pipeline used by both the CLI
    and the GUI, so they can never silently diverge in behavior."""
    leads: list[dict]
    error: str | None = None
    coverage_note: str | None = None


def run_search(mode: str, query: str, min_age: float = 15.0, with_parcels: bool = False,
                radius_center_address: str | None = None, radius_miles: float | None = None,
                log: Any = print, on_mapping_selected: Any = None) -> SearchResult:
    """The core search pipeline: resolve location -> find dataset -> map fields ->
    fetch permits -> optional parcel cross-reference -> optional radius filter.
    `mode` is 'zip', 'town', or 'address'. `log(message)` receives progress updates
    (the CLI prints them; the GUI can route them to a status line). `on_mapping_selected
    (dataset, field_map, was_cached)`, if given, is called right after the permit
    dataset is chosen -- used by the CLI to print the detailed mapping review."""
    entry_geocode: GeocodedAddress | None = None
    target_zip = query.strip() if mode == "zip" and re.fullmatch(r"\d{5}", query.strip()) else None
    zip_centroid = get_zip_centroid(target_zip) if target_zip else None

    if mode == "address":
        entry_geocode = geocode_address(query)
        if not entry_geocode:
            return SearchResult([], error=f"Could not geocode {query!r} -- check spelling/format "
                                          f"(e.g. '123 Main St, Springfield, IL').")
        log(f"Geocoded to: {entry_geocode.matched_address} "
            f"({entry_geocode.latitude:.5f}, {entry_geocode.longitude:.5f})")
        city, state = entry_geocode.city, entry_geocode.state
    else:
        try:
            city, state = resolve_location(query)
        except ValueError as e:
            return SearchResult([], error=str(e))
    log(f"Resolved to: {city}, {state}")

    datasets = search_datasets(city, state)
    if not datasets:
        arcgis_source = find_arcgis_permit_source(city, state)
        if arcgis_source:
            ag_zip = target_zip
            if not ag_zip and entry_geocode and re.fullmatch(r"\d{5}", entry_geocode.zip_code or ""):
                ag_zip = entry_geocode.zip_code
            log(f"No Socrata permit dataset found for {city}, {state} -- using "
                f"{arcgis_source.name} (ArcGIS) instead.")
            log(arcgis_source.coverage_note)
            ag_leads = fetch_arcgis_permits(arcgis_source, min_age, target_zip=ag_zip)
            log(f"Found {len(ag_leads)} high-confidence lead(s) from {arcgis_source.name}.")
            has_exact_zip_field = bool(arcgis_source.fm.zip_field) or arcgis_source.zip_like_in_combined_address
            ag_zip_centroid = zip_centroid or (get_zip_centroid(ag_zip) if ag_zip else None)
            ag_leads, ag_zip_note = _scope_to_zip(ag_leads, ag_zip, has_exact_zip_field, ag_zip_centroid,
                                                   source_label=arcgis_source.name)
            coverage_note = arcgis_source.coverage_note
            if ag_zip_note:
                log(ag_zip_note)
                coverage_note = f"{coverage_note} {ag_zip_note}"
            return _finish_search(ag_leads, coverage_note, mode, entry_geocode,
                                   radius_center_address, radius_miles, log)
        parcel_source = find_arcgis_parcel_source(city, state)
        if parcel_source:
            pc_zip = target_zip
            if not pc_zip and entry_geocode and re.fullmatch(r"\d{5}", entry_geocode.zip_code or ""):
                pc_zip = entry_geocode.zip_code
            if not with_parcels:
                return SearchResult([], error=(
                    f"No Socrata or ArcGIS permit dataset found for {city}, {state} -- but "
                    f"{parcel_source.name} still covers this area. Re-run with --with-parcels to get "
                    f"medium-confidence leads from assessor year-built data alone (there's no permit "
                    f"dataset here to cross-reference against, so every lead would be medium, never "
                    f"high, confidence)."
                ))
            log(f"No Socrata or ArcGIS permit dataset found for {city}, {state} -- falling back to "
                f"{parcel_source.name} instead.")
            log(parcel_source.coverage_note)
            pc_leads = fetch_arcgis_parcel_leads(parcel_source, min_age, target_zip=pc_zip)
            log(f"Found {len(pc_leads)} medium-confidence lead(s) from {parcel_source.name}.")
            has_exact_zip_field = bool(parcel_source.fm.zip_field) or parcel_source.zip_like_in_combined_address
            pc_zip_centroid = zip_centroid or (get_zip_centroid(pc_zip) if pc_zip else None)
            pc_leads, pc_zip_note = _scope_to_zip(pc_leads, pc_zip, has_exact_zip_field, pc_zip_centroid,
                                                   source_label=parcel_source.name)
            coverage_note = (
                f"No local permit dataset exists here, so every lead comes from {parcel_source.name} "
                f"alone (year-built only) -- there's no permit record system to check whether a "
                f"property was already reroofed, so treat every lead here as medium confidence and "
                f"read its 'reasoning' before acting on it. {parcel_source.coverage_note}"
            )
            if pc_zip_note:
                log(pc_zip_note)
                coverage_note = f"{coverage_note} {pc_zip_note}"
            return _finish_search(pc_leads, coverage_note, mode, entry_geocode,
                                   radius_center_address, radius_miles, log)
        fl_zip = target_zip
        if not fl_zip and entry_geocode and re.fullmatch(r"\d{5}", entry_geocode.zip_code or ""):
            fl_zip = entry_geocode.zip_code
        if state.strip().upper() == "FL":
            if not with_parcels:
                return SearchResult([], error=(
                    f"No Socrata permit dataset found for {city}, FL -- but Florida's statewide "
                    f"county-assessor parcel data (every county, one shared schema) still covers "
                    f"this area. Re-run with --with-parcels to get medium-confidence leads from "
                    f"assessor year-built data alone (there's no permit dataset here to cross-"
                    f"reference against, so every lead would be medium, never high, confidence)."
                ))
            if fl_zip:
                log(f"No Socrata permit dataset found for {city}, FL -- falling back to Florida's "
                    f"statewide county-assessor parcel data for ZIP {fl_zip} instead.")
                fl_leads = fetch_fl_statewide_leads(fl_zip, min_age)
                fl_note = ""
            else:
                # A --town/--address search has no single ZIP to hand the statewide layer's
                # only query capability (PHY_CITY itself rejects every WHERE-clause variant
                # tried, confirmed live -- see fetch_fl_statewide_leads_for_city), so this
                # resolves the city to every ZIP on file for it and merges the results
                # instead of giving up outright, which is what happened before this fix.
                log(f"No Socrata permit dataset found for {city}, FL -- falling back to Florida's "
                    f"statewide county-assessor parcel data for the whole city instead.")
                fl_leads, fl_note = fetch_fl_statewide_leads_for_city(city, min_age, log=log)
                if not fl_leads and not fl_note:
                    return SearchResult([], error=(
                        f"No Socrata permit dataset found for {city}, FL, and this city name "
                        f"couldn't be resolved to any ZIP code to query Florida's statewide "
                        f"parcel data with either. Try --zip with a specific ZIP in {city} instead."
                    ))
            log(f"Found {len(fl_leads)} medium-confidence lead(s) from Florida's statewide parcel data.")
            coverage_note = (
                "No local permit dataset exists here, so every lead comes from Florida's statewide "
                "county-assessor data alone (year-built only) -- there's no permit record system to "
                "check whether a property was already reroofed, so treat every lead here as medium "
                "confidence and read its 'reasoning' before acting on it."
            )
            if fl_note:
                log(fl_note)
                coverage_note = f"{coverage_note} {fl_note}"
            return _finish_search(fl_leads, coverage_note, mode, entry_geocode,
                                   radius_center_address, radius_miles, log)
        return SearchResult([], error=(
            f"No candidate open-data permit datasets found for {city}, {state}. "
            f"This town likely doesn't publish on Socrata -- it may use Accela, "
            f"a county GIS portal, or paper records only. This tool can't reach those "
            f"automatically yet."
        ))

    log(f"Found {len(datasets)} candidate dataset(s). Using the best match:")
    best = datasets[0]
    cached = load_cached_mapping(best.domain, best.dataset_id)
    fm = cached or guess_field_mapping(best)
    if on_mapping_selected:
        on_mapping_selected(best, fm, bool(cached))

    if not fm.date_field or (not fm.address_field and not fm.address_components):
        return SearchResult([], error="Found a dataset but it's missing required fields "
                                      "(address or date) -- can't proceed automatically.")

    min_d, _ = get_dataset_date_range(best, fm.date_field)
    effective_start = get_dataset_effective_coverage_start(best, fm.date_field) if min_d else None
    coverage_note = describe_dataset_coverage(min_d, min_age, effective_start)
    log(coverage_note)

    log(f"Querying for roofing permits older than {min_age} years...")
    leads = fetch_roofing_permits(best, fm, min_age, fallback_city=city, fallback_state=state,
                                   target_zip=target_zip)
    log(f"Found {len(leads)} high-confidence leads (permit found and old).")

    if leads:
        # Mapping worked well enough to produce real results -- offer to cache it.
        save_confirmed_mapping(best.domain, best.dataset_id, fm)

    has_exact_zip_field = bool(fm.zip_field or fm.zip_field_fallbacks)
    leads, zip_note = _scope_to_zip(leads, target_zip, has_exact_zip_field, zip_centroid,
                                     source_label="The permit dataset")
    if zip_note:
        log(zip_note)
        coverage_note = f"{coverage_note} {zip_note}" if coverage_note else zip_note

    if with_parcels:
        gap_leads, gap_zip_note = _find_parcel_gap_leads(best, fm, city, state, min_age,
                                                           target_zip=target_zip, zip_centroid=zip_centroid)
        leads.extend(gap_leads)
        if gap_zip_note:
            log(gap_zip_note)
            coverage_note = f"{coverage_note} {gap_zip_note}" if coverage_note else gap_zip_note

    return _finish_search(leads, coverage_note, mode, entry_geocode, radius_center_address, radius_miles, log)


def _finish_search(leads: list[dict], coverage_note: str | None, mode: str,
                    entry_geocode: GeocodedAddress | None, radius_center_address: str | None,
                    radius_miles: float | None, log: Any) -> SearchResult:
    """Shared tail of run_search: optional radius filter, then wrap up into a
    SearchResult. Pulled out so the Florida statewide fallback path (which never
    reaches a Socrata dataset at all) still gets the same radius-filtering and
    return behavior as the normal path, instead of duplicating it."""
    radius_center = None
    if radius_center_address:
        radius_center = geocode_address(radius_center_address)
        if not radius_center:
            return SearchResult(leads, error=f"Could not geocode center address "
                                              f"{radius_center_address!r} -- check spelling/format.",
                                 coverage_note=coverage_note)
    elif mode == "address":
        radius_center = entry_geocode

    if radius_center and radius_miles:
        log(f"Filtering to within {radius_miles} mile(s) of {radius_center.matched_address}...")
        leads = filter_leads_by_radius(leads, radius_center.latitude, radius_center.longitude, radius_miles)
        log(f"{len(leads)} lead(s) within radius.")

    return SearchResult(leads, coverage_note=coverage_note)


def main() -> None:
    print_banner()
    parser = argparse.ArgumentParser(
        prog="rooftell",
        description="Rooftell -- Nationwide Roof Age Locator. Find aging-roof leads from public permit data.",
    )
    group = parser.add_mutually_exclusive_group(required=False)
    group.add_argument("--zip", help="5-digit US ZIP code")
    group.add_argument("--town", help="'Town, ST' e.g. 'Cambridge, MA'")
    group.add_argument("--address", help="A full street address, e.g. '57 Hovey Ave, Cambridge, MA' -- "
                                          "geocodes it and uses it as both the search area AND (combined "
                                          "with --radius) the center of a radius filter.")
    group.add_argument("--coverage", action="store_true",
                        help="Print a state-by-state breakdown of every hand-verified source shipped "
                             "so far (no search performed) -- for judging which states are strong "
                             "enough to sell as their own regional edition.")
    parser.add_argument("--min-age", type=float, default=15.0,
                         help="Minimum roof age in years to count as a lead (default: 15)")
    parser.add_argument("--output", default="roof_leads.csv", help="Output CSV path")
    parser.add_argument("--list-datasets", action="store_true",
                         help="Just show candidate datasets and field mappings, don't query/export")
    parser.add_argument("--with-parcels", action="store_true",
                         help="Also cross-reference against a property/assessor (parcel) dataset to find "
                              "properties with NO roofing permit on record at all, where the home is old "
                              "enough that a reroof should have shown up in the permit dataset's own "
                              "coverage window and never did. Closes the gap the base tool can't.")
    parser.add_argument("--radius", type=float,
                         help="Filter results to within this many miles of a center point. Needs "
                              "--address (centers on it automatically) or --center-address (centers "
                              "on a specific address even when the search itself was by --zip/--town).")
    parser.add_argument("--center-address",
                         help="Center a --radius filter on this specific address, independent of "
                              "whatever --zip/--town/--address was used for the area search itself -- "
                              "this is how you search a zip code, then narrow to near one address in it.")
    parser.add_argument("--interactive", action="store_true",
                         help="After showing results, let you pick a result by row number (or type a "
                              "fresh address) and a radius to filter down further, in the same run.")
    args = run_wizard() if len(sys.argv) == 1 else parser.parse_args()

    if args.coverage:
        print_coverage_report()
        return

    if not (args.zip or args.town or args.address):
        parser.error("one of the arguments --zip --town --address --coverage is required")

    if args.radius and not (args.address or args.center_address or args.interactive):
        parser.error("--radius needs --address or --center-address to know what to center on "
                      "(or use --interactive to pick a center after seeing results).")

    mode = "address" if args.address else ("zip" if args.zip else "town")
    query = args.address or args.zip or args.town

    if args.list_datasets:
        if mode == "address":
            geocoded = geocode_address(query)
            if not geocoded:
                print(f"Could not geocode {query!r} -- check spelling/format.")
                sys.exit(1)
            print(f"Geocoded to: {geocoded.matched_address} ({geocoded.latitude:.5f}, {geocoded.longitude:.5f})")
            city, state = geocoded.city, geocoded.state
        else:
            city, state = resolve_location(query)
        print(f"Resolved to: {city}, {state}")

        datasets = search_datasets(city, state)
        if not datasets:
            print(f"No candidate open-data permit datasets found for {city}, {state}. "
                  f"This town likely doesn't publish on Socrata -- it may use Accela, "
                  f"a county GIS portal, or paper records only. This tool can't reach those "
                  f"automatically yet.")
            arcgis_source = find_arcgis_permit_source(city, state)
            parcel_source = None if arcgis_source else find_arcgis_parcel_source(city, state)
            if arcgis_source:
                print(f"This location is covered by a hand-verified ArcGIS source instead: "
                      f"{arcgis_source.name}. Just run the real search (--zip/--town/--address) "
                      f"to use it -- no extra flag needed.")
            elif parcel_source:
                print(f"This location has no permit source, but a hand-verified ArcGIS parcel/"
                      f"assessor fallback still covers it: {parcel_source.name}. Run the real search "
                      f"with --zip <code> --with-parcels to use it (medium-confidence leads only -- "
                      f"no permit dataset here to cross-reference against).")
            elif state.strip().upper() == "FL":
                print("Florida is a special case: a statewide county-assessor parcel dataset "
                      "(ArcGIS, every county in one shared schema) still covers this ZIP -- run "
                      "the real search with --zip <code> --with-parcels to use it.")
            sys.exit(1)

        print(f"\nFound {len(datasets)} candidate dataset(s). Using the best match:")
        best = datasets[0]
        cached = load_cached_mapping(best.domain, best.dataset_id)
        fm = cached or guess_field_mapping(best)
        print_mapping_for_review(best, fm)
        if cached:
            print("  (using a previously confirmed mapping from confirmed_mappings.json)")
        if fm.date_field:
            min_d, _ = get_dataset_date_range(best, fm.date_field)
            effective_start = get_dataset_effective_coverage_start(best, fm.date_field) if min_d else None
            print(f"\n{describe_dataset_coverage(min_d, args.min_age, effective_start)}")
        print("\nOther candidates found (not used):")
        for d in datasets[1:5]:
            print(f"  - {d.name} ({d.domain})")
        return

    def on_mapping_selected(dataset, fm, was_cached):
        print(f"\nFound dataset: {dataset.name} ({dataset.domain}, id={dataset.dataset_id})")
        print_mapping_for_review(dataset, fm)
        if was_cached:
            print("  (using a previously confirmed mapping from confirmed_mappings.json)")

    result = run_search(
        mode, query, min_age=args.min_age, with_parcels=args.with_parcels,
        radius_center_address=args.center_address, radius_miles=args.radius,
        log=print, on_mapping_selected=on_mapping_selected,
    )
    if result.error:
        print(result.error)
        sys.exit(1)

    leads = result.leads
    print_lead_summary(leads)
    export_csv(leads, Path(args.output))

    print("\nReminder: leads marked 'high' confidence have an actual old roofing "
          "permit on record. Leads marked 'medium' (only present with --with-parcels) "
          "have NO permit on record but are old enough that one should have appeared "
          "by now and didn't -- read each one's 'reasoning' column before acting on it.")

    if args.interactive:
        _interactive_radius_loop(leads, args.output)


def _interactive_radius_loop(leads: list[dict], output_path: str) -> None:
    """Lets the user pick a result by row number OR type a fresh address, then pick
    a radius, filtering the CURRENT result set down further. Repeats until they quit --
    this is the 'start with zip, then pick an address from the list and search nearby'
    workflow, and also doubles as 'just type an address' if they type one instead of
    a row number at the prompt."""
    current = leads
    while True:
        print("\n--- Interactive radius filter ---")
        print("Enter a row number from the list above to center on that address,")
        print("or type a full address directly, or press Enter to finish.")
        try:
            choice = input("> ").strip()
        except EOFError:
            break
        if not choice:
            break

        center_lat: float | None = None
        center_lon: float | None = None
        center_label = ""

        if choice.isdigit():
            idx = int(choice) - 1
            if not (0 <= idx < len(current)):
                print(f"  No row {choice} in the current list of {len(current)}.")
                continue
            raw_lat, raw_lon = current[idx].get("latitude"), current[idx].get("longitude")
            if raw_lat in (None, "") or raw_lon in (None, ""):
                print("  That lead has no coordinates on record -- can't center on it.")
                continue
            center_lat, center_lon = float(raw_lat), float(raw_lon)
            center_label = current[idx]["address"]
        else:
            geocoded = geocode_address(choice)
            if not geocoded:
                print(f"  Could not geocode {choice!r} -- check spelling/format.")
                continue
            center_lat, center_lon, center_label = geocoded.latitude, geocoded.longitude, geocoded.matched_address

        try:
            radius_miles = float(input("Radius in miles (e.g. 0.33, 0.5, 1, 2): ").strip())
        except (ValueError, EOFError):
            print("  Not a valid number -- try again.")
            continue

        filtered = filter_leads_by_radius(current, center_lat, center_lon, radius_miles)
        print(f"\n{len(filtered)} lead(s) within {radius_miles} mile(s) of {center_label}.")
        print_lead_summary(filtered)

        try:
            if input("Export this filtered list? [y/N] ").strip().lower() in ("y", "yes"):
                path = input(f"Output path [{output_path}]: ").strip() or output_path
                export_csv(filtered, Path(path))
            if input("Narrow further from this filtered list (vs. starting over)? [y/N] "
                      ).strip().lower() in ("y", "yes"):
                current = filtered
            else:
                current = leads
        except EOFError:
            break


def _find_parcel_gap_leads(permit_dataset: Dataset, fm: FieldMap, city: str, state: str,
                            min_age_years: float, target_zip: str | None = None,
                            zip_centroid: tuple[float, float] | None = None) -> tuple[list[dict], str | None]:
    """Runs the full parcel cross-reference pipeline and returns (gap-closing leads,
    a note about how ZIP scoping was applied to them, or None), or ([], None) if any
    required piece isn't available for this area."""
    print("\n--- Looking for properties with NO permit on record that are overdue anyway ---")

    permit_start, _ = get_dataset_date_range(permit_dataset, fm.date_field) if fm.date_field else (None, None)
    if not permit_start:
        print("Could not determine the permit dataset's own date range -- skipping parcel cross-reference.")
        return [], None
    print(f"Permit dataset covers {permit_start.isoformat()} to present.")

    print("\nFetching every roofing permit address on record (any age) to exclude "
          "properties that already have one...")
    permitted_addresses = fetch_all_permitted_addresses(permit_dataset, fm, target_zip=target_zip)
    print(f"  {len(permitted_addresses)} distinct addresses have at least one roofing permit on record.")

    parcel_candidates = search_parcel_datasets(city, state)
    if not parcel_candidates:
        if state.strip().upper() == "FL" and target_zip:
            print(f"No Socrata parcel dataset found for {city}, FL -- falling back to Florida's "
                  f"statewide county-assessor parcel data for ZIP {target_zip} instead.")
            fl_leads = fetch_fl_statewide_leads(target_zip, min_age_years)
            before = len(fl_leads)
            fl_leads = [l for l in fl_leads if normalize_address(l["address"]) not in permitted_addresses]
            if before != len(fl_leads):
                print(f"  Excluded {before - len(fl_leads)} propert(y/ies) that already has/have a "
                      f"roofing permit on record in {permit_dataset.domain}.")
            print(f"Found {len(fl_leads)} additional medium-confidence lead(s) from Florida's "
                  f"statewide parcel data.")
            # Already fetched by exact ZIP (PHY_ZIPCD), so no radius-approximation note is needed.
            return fl_leads, None
        print(f"No property/assessor (parcel) dataset found for {city}, {state} -- "
              f"can't close the gap for this area without one.")
        return [], None

    parcel_dataset = parcel_candidates[0]
    pm = guess_parcel_field_mapping(parcel_dataset)
    print_parcel_mapping_for_review(parcel_dataset, pm)
    if not pm.year_built_field or (not pm.address_field and not pm.address_components):
        print("Parcel dataset is missing required fields -- skipping.")
        return [], None

    print("\nFetching parcel/assessor records...")
    parcel_records = fetch_parcel_records(parcel_dataset, pm, target_zip=target_zip)
    print(f"  {len(parcel_records)} parcel records with a real year-built and roof material "
          f"(before dedup).")
    parcel_records = dedupe_parcel_records(parcel_records, pm, fallback_city=city, fallback_state=state)
    print(f"  {len(parcel_records)} distinct properties after deduping "
          f"(handles datasets that stack multiple fiscal-year snapshots per address).")

    gap_leads = find_overdue_leads_without_permit(
        parcel_records, pm, parcel_dataset, permitted_addresses, permit_start,
        fallback_city=city, fallback_state=state,
    )
    print(f"Found {len(gap_leads)} additional medium-confidence leads with no permit on record.")

    has_exact_zip_field = bool(pm.zip_field or pm.zip_field_fallbacks)
    gap_leads, zip_note = _scope_to_zip(gap_leads, target_zip, has_exact_zip_field, zip_centroid,
                                         source_label="The parcel dataset")
    return gap_leads, zip_note


if __name__ == "__main__":
    main()
