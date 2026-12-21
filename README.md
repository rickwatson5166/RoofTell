![Rooftell logo](rooftell_logo.png)

# Rooftell — Nationwide Roof Age Locator

Enter a ZIP code, town, or street address, and this searches public **Socrata open-data**
building-permit datasets for roofing permits in that area, computes how
old each property's most recent known roof is, and exports a lead list
sorted oldest-first — with each lead tagged to the right rejuvenator
formula (asphalt vs. EPDM/membrane) based on the permit's own recorded
roofing material.

Tested end-to-end against real data throughout development, including
two very differently-structured cities (Cambridge, MA and Los Angeles,
CA) and a real property/assessor cross-reference (also Cambridge) — not
just written and assumed to work.

## Two ways to run it

1. **Command line** (`roof_lead_finder.py`) — the original, flag-driven or
   no-args-wizard tool. See "Usage" below.
2. **Desktop GUI** (`rooftell_gui.py`) — a real app window with a search
   form, a results table, and a map view, reading from local per-state
   data files instead of the CLI's live API calls (see "GUI" below) —
   this is the one meant for an actual non-technical customer.

## Setup

```bash
pip install requests
# For the GUI as well:
pip install pywebview
```

## No command line? Just double-click it

If you don't want to type any commands at all, **run the program with no
arguments** (or double-click the packaged executable -- see "Packaging
into a standalone app" below) and it walks you through everything with
plain-English questions: what to search, minimum roof age, whether to
look for no-permit leads, whether to filter by radius, where to save
the file. No flags to memorize.

```bash
python3 roof_lead_finder.py
```

Everything below this point describes the command-line flags directly,
for anyone who prefers typing them or wants to script/automate this.

## Usage

```bash
# Base mode: high-confidence leads where a roofing permit was found and is old
python3 roof_lead_finder.py --zip 02139 --min-age 15 --output leads.csv

# By town name
python3 roof_lead_finder.py --town "Cambridge, MA" --min-age 15

# Just see what dataset(s) it found and how it mapped the fields,
# without running the full query -- good first step for a new town
python3 roof_lead_finder.py --zip 90210 --list-datasets

# Also close the "no permit on record" gap using a property/assessor
# (parcel) dataset -- see "Closing the gap" below
python3 roof_lead_finder.py --zip 02139 --min-age 15 --with-parcels

# Type a specific address directly -- geocodes it and centers a radius there
python3 roof_lead_finder.py --address "57 Hovey Ave, Cambridge, MA" --min-age 15 --radius 0.5

# Search a whole zip, but narrow to near one specific address found in it
python3 roof_lead_finder.py --zip 02139 --min-age 15 --center-address "57 Hovey Ave, Cambridge, MA" --radius 1

# Interactive: after seeing results, pick a row number OR type a fresh address,
# then a radius, to filter down -- repeatable, in the same run
python3 roof_lead_finder.py --zip 02139 --min-age 15 --interactive

# No search at all -- just a state-by-state breakdown of every hand-verified
# source shipped so far, for judging which states are strong enough to sell
# as their own regional edition (e.g. "Rooftell Colorado")
python3 roof_lead_finder.py --coverage
```

`--min-age` defaults to 15 years (roughly when asphalt shingle starts
being a rejuvenation candidate). **You don't have to check the
dataset's date range yourself** — every search (and `--list-datasets`)
now prints the dataset's actual coverage window up front, e.g.:

> Permit records available from 2018-06-20 to present (oldest record on
> file is 8.5 years old). A 15-year minimum needs a permit from
> 2011-12-19 or earlier, which this dataset doesn't have —
> high-confidence (permit-based) results will be empty at this age.
> Try a lower `--min-age`, or add `--with-parcels` to also catch real
> 15-year-or-older roofs via property records instead.

This is about each city's own open-data publishing history (when they
started digitizing permits), **not** a legal records-retention
statute — there's no nationwide registry of those to link to, and it
wouldn't actually explain what's limiting results here anyway. If the
dataset *can* satisfy your requested age, this note is just informational
(no warning tacked on); if it can't, zero high-confidence results is the
honest, correct answer, not a bug — and the note tells you exactly why
and what to do about it (lower `--min-age`, or add `--with-parcels`).

## What it does, step by step

1. **Resolves your ZIP/town** to a city and state (free public lookup,
   no API key needed).
2. **Searches Socrata's cross-portal catalog** — a public, searchable
   index of every dataset hosted on the Socrata open-data platform
   across thousands of US cities/counties — for a permit dataset that
   looks like it covers building permits for that area. This match is
   also checked against the state you searched for, not just the city
   name — a real false positive this caught live: searching "Montgomery,
   AL" used to match **Montgomery County, Maryland**'s data, since
   nothing before stopped a same-named place in the wrong state from
   matching.
3. **Guesses the field mapping** for whatever it finds — every city
   names its columns differently (`full_address` vs. `address_start` +
   `street_name` + `street_suffix`, `issue_date` vs. `date_issued`,
   etc.), so this step inspects the actual column names and works out
   which fields mean what. **It prints its guesses so you can sanity-
   check them** — this is not a black box.
4. **Queries for roofing permits**, pushing the age cutoff and the
   roofing-keyword filter server-side (not fetched-then-filtered
   client-side) so it doesn't choke on big cities with 100k+ permit
   records.
5. **Computes roof age** from the permit's issue date, filters to your
   `--min-age` threshold, and classifies the recorded material against
   our two rejuvenator formulas:
   - Asphalt shingle → the Pine-Soy Asphalt Rejuvenating Oil v1 formula
   - Membrane/EPDM/rubber → the EPDM rubber roof treatment
   - Slate, tile, metal, wood → explicitly flagged as **not** a
     candidate for either oil formula
   - No material field in that city's dataset at all → `Unknown`,
     honestly, rather than guessed

**Bonus: 3-Tab vs. Architectural shingle detection.** Most datasets only
record a generic "Asphalt Shingle"/"Shingle" material with no further
detail — but some cities' free-text permit work-description fields
spell out the actual shingle subtype (confirmed against real
Cambridge permit text, e.g. *"Strip existing 3 tab shingle roof...
Install 30 year architectural shingles..."*). When that detail is
present, `roofing_material` gets tagged accordingly, e.g. `Asphalt
Shingle (Architectural)` or `Asphalt Shingle (3-Tab)` — useful context
since 3-tab is thinner and shorter-lived (assumed 18-year lifespan
here) than architectural/dimensional shingle (assumed 28 years),
which also sharpens the `--with-parcels` overdue-math when it applies.
This is a bonus, not a guarantee: it only shows up where the
underlying data happens to say so, and quietly does nothing (falls
back to the generic 20-year estimate) everywhere else.

## No personal data, ever

Rooftell's output is strictly property-level: address, estimated roof
age, material, and a confidence/reasoning note. It never includes a
homeowner's name, phone number, email, or any other direct personal
contact detail — that's a firm product line, not just a current
limitation.

This is enforced at the code level, not just by happenstance. Every
field Rooftell selects from a public dataset — address, zip, permit
description text, material — is checked against a hard-coded list of
personal-identifying field-name patterns (owner, tenant, occupant,
resident, phone, email, full name, etc.) before it's eligible to be
used for anything. This matters because some free public datasets
genuinely do include this: a county parcel/assessor layer surfaced
while researching broader data-source coverage (Davidson County, TN,
on ArcGIS Hub) has a plain `Owner` field with the homeowner's name
sitting right next to the property data we actually want. That field
is automatically excluded, by name, the same way it would be from any
other dataset, present or future, without anyone having to notice and
hand-exclude it.

The reasoning: building permits and property records are public, and
reselling convenient access to them is a legitimate, long-standing
business (the Verisk/BuildFax model, among others). Reselling a
homeowner's name and phone number for cold-calling is a different
thing entirely, with real legal exposure (TCPA) for whoever calls —
and it's simply not what this tool is for. A lead here is an address
worth knocking on, never a number worth dialing.

## Closing the gap: `--with-parcels`

The base tool can only find **high-confidence** leads where a roofing
permit actually exists and is old. Most permit datasets only cover a
limited history (Cambridge's starts 2018, LA's covers 2013–2023 only),
so a property with **no permit on record doesn't necessarily mean
"original roof"** — it might just mean the last reroof predates the
dataset.

`--with-parcels` closes part of that gap using a second data source: a
city's **property/assessor (parcel) dataset**, which often includes a
year-built field (and sometimes the current roof material directly,
independent of permits). The logic:

1. Fetch every address with *any* roofing permit on record (regardless
   of age) — so a property with a recent-but-not-old permit is correctly
   excluded from "no permit" consideration.
2. Fetch parcel records with a real year-built and roof material.
3. For each parcel **without** a matching permit, compute the material's
   expected first-reroof year (`year_built + typical lifespan`: 20 years
   for asphalt shingle, 25 for membrane/EPDM, 40 for metal, 50–75 for
   tile/slate).
4. Only flag it as a **medium-confidence** lead if that expected reroof
   year falls **strictly between** the permit dataset's start year and
   today — i.e., a reroof should plausibly have shown up in this city's
   digital permit history by now, and simply never did. If the expected
   reroof year is before the permit dataset even starts, we genuinely
   can't tell (it may have been reroofed just before records began) and
   it's correctly left out. If the expected reroof year is still in the
   future, it's just not due yet — also correctly left out.

Every medium-confidence lead's `reasoning` column spells out exactly
why: built year, assumed material lifespan, expected reroof year, and
years overdue. Read it before acting on the lead — this is a reasoned
estimate from public records, not a confirmed inspection.

**Known limitation of the address-matching step**: permit and parcel
datasets format addresses differently (unit numbers, "St" vs. "Street",
etc.). The tool normalizes both sides before comparing, but this is a
best-effort join, not a precise one — a small number of properties could
theoretically be mismatched.

**Known limitation of multi-year datasets**: some parcel datasets (confirmed:
Cambridge's) stack multiple fiscal-year snapshots of the same properties
in one dataset. The tool detects and filters to the latest year
server-side, with a client-side dedup pass as a safety net, so this
doesn't produce duplicate leads — but it's worth knowing this pattern
exists if you're debugging an unfamiliar city's parcel dataset.

## Florida statewide coverage

Most of this tool's data comes from Socrata, where coverage depends entirely
on whether a given city or county happens to publish on that platform —
plenty don't. Florida is the one state where there's a reliable fallback:
every one of its 67 counties submits its property-appraiser data to the
state Department of Revenue in the same shared schema (the "NAL" format),
and the combined statewide roll is published as one public, no-key-required
ArcGIS layer — 10.9 million parcels, with real year-built fields, covering
towns that have zero Socrata presence at all.

This kicks in automatically for any Florida **ZIP code** search (not a town
or city-name search — see the limitation below):

- If a Florida city has no Socrata permit dataset at all, `--with-parcels`
  switches entirely to the Florida statewide parcel data instead of
  returning "no data found." Every lead in this case is **medium
  confidence** (built-year-based, like the rest of `--with-parcels`), since
  there's no local permit dataset to cross-reference against at all —
  there's no way to exclude a property that was already reroofed. Age
  is computed from whichever of the two year-built fields Florida
  tracks (`ACT_YR_BLT`, original construction, and `EFF_YR_BLT`, which
  moves up when a renovation is recorded) is more recent — the
  conservative choice, since a renovated property is less likely to still
  have its original roof than its construction year alone would suggest.
- If a Florida city *does* have a Socrata permit dataset but no Socrata
  parcel dataset (the usual `--with-parcels` gap-closer source), the same
  Florida statewide data fills in for that missing parcel source instead,
  with the same address-exclusion logic as the normal gap-closer (a
  property with any permit on record, of any age, is excluded).

**Known limitation**: this is ZIP-driven only. Verified live:
plain-text city-name queries (`PHY_CITY = '...'`) against this 11-million-row
ArcGIS layer reliably time out, so there's no reliable way to query it by
town name the way Socrata datasets are queried. A `--town "Miami, FL"`
search that comes up empty on Socrata won't fall back to this; a `--zip`
search for the same area will.

**Known limitation**: this public ArcGIS layer has no secondary index on
ZIP code either — a feature-count query answers in well under a second, but
any filtered query is a real scan across 10.9 million rows, and its
response time varies hugely with the service's current load (confirmed:
anywhere from a couple seconds to a genuine timeout, querying the exact
same ZIP code minutes apart). The tool uses a generous timeout and degrades
gracefully (returns whatever was fetched before the failure, with a clear
console message) rather than treating a slow moment as "no data" — but a
search during a slow moment for this service may come back with fewer
leads than a retry a few minutes later would find.

**No personal data here either**: this dataset also carries owner name and
owner mailing address fields (`OWN_NAME`, `OWN_ADDR1/2`, and more) — these
are never requested in the first place (see "No personal data, ever"
above), and a module-level assertion refuses to even start the program if
a future edit ever adds one of them to the field list.

## Hand-verified ArcGIS sources (non-Florida)

Florida's statewide fallback works because every county submits to one
shared state schema. Nowhere else does that exist — every other city or
county that isn't on Socrata and still has usable open permit data
publishes it on its own ArcGIS instance, with its own field names, its own
date format, and its own way of marking a permit as roofing. There's no
catalog to search across these the way Socrata's catalog API covers every
Socrata domain at once, so each one below was found and live-tested by hand,
not auto-discovered, and is hardcoded accordingly — there's nothing generic
to infer here the way `guess_field_mapping` does for Socrata.

This kicks in automatically, the same way the Florida fallback does, for
any location in one of these jurisdictions with no Socrata permit dataset:

| Source | Covers | Permit history starts | Notes |
|---|---|---|---|
| Douglas County, CO | Castle Rock, Parker, Lone Tree, Highlands Ranch, and a few smaller towns | 1986 | Deepest history of any source here. No lat/lon field at all — these leads can't be used with `--radius`. |
| Boulder, CO (city) | City of Boulder | 1979 | No lat/lon field either. |
| Boulder County, CO | A conservative list of unincorporated communities with no town government of their own (Niwot, Gunbarrel, Jamestown, Ward, Allenspark, Pinecliffe, Eldorado Springs, Hygiene, Altona) | 1900 | Has lat/lon, but **no ZIP field in the data at all** — a ZIP search here is approximated by distance from the ZIP's center point (the same `_scope_to_zip` radius approximation the Florida/other no-zip-column cases already use), not an exact match. |
| Wichita / Sedgwick County, KS | Wichita plus Maize, Goddard, Mulvane, Derby, Valley Center, Andale, Bel Aire, Park City, Clearwater | 2018 | Shallower history than the Colorado sources. The dataset's own roofing category is "Roofing and/or Siding," so a few siding-only jobs may be included. |
| Sioux Falls, SD | City of Sioux Falls | 2015 | Address, city, state, and ZIP all come back as one combined text field — ZIP matching here is a text search within it, not a separate column. |
| Fort Worth, TX | City of Fort Worth | 2016 | Shallowest history of this group, but strong recent volume. No separate issue-date field (uses the permit's file date instead), and the roofing filter is a keyword match on the work description, so a few non-roof jobs mentioning "roof" or "shingle" in passing may slip through. |
| Aurora, CO | City of Aurora | 2021-12-19 | **Shallowest history by far** — confirmed live that zero roofing permits exist here from 2006-2016, so a typical 15+ year `--min-age` search will almost always come back empty. Included anyway since it's real, verified data; included for completeness, not because it's likely to produce leads at this tool's usual threshold. No ZIP field — approximated by distance from the ZIP's center point, same as Boulder County. |
| Adams County, CO | A conservative list of unincorporated communities (Welby, Todd Creek, Derby, Strasburg) — like most Colorado counties, incorporated cities inside the county (Thornton, Commerce City, Brighton, etc.) have their own building departments and aren't assumed to be covered here | 2011 | No ZIP field — same center-point approximation as Boulder County/Aurora. |
| San Marcos, TX | City of San Marcos | 2013-04-19 | No ZIP field — same center-point approximation. About 3% of its rows come back from the source with a corrupted placeholder location (confirmed live, off the coast of Peru) even with the coordinate system explicitly requested — those are detected and dropped to `None` rather than silently poisoning a `--radius` search. |
| St. Paul, MN | City of St. Paul | 2015-06-30 | **Stale** — hasn't been updated since mid-2025, so it's missing roughly the last year and a half. Broad keyword filter on the permit description; no ZIP field. |
| Missoula, MT | City of Missoula | 2012-09-17 | Broad keyword filter restricted to residential/commercial permit types; no ZIP field. |
| Helena, MT | City of Helena | 2019-01-02 | **Narrow window** — stale since mid-2024, so only about 5.5 years of coverage total. Has a real ZIP field, unlike most sources in this table. |
| Minneapolis, MN | City of Minneapolis | 2016-12-01 | The only source here that runs as **more than one query**: its precise category (`workType='RoofWind'`, commercial-only) and its broader comment-keyword search time out when combined into one request (confirmed live — reliable separately, 3/3 timeouts combined even at 20s), so each runs on its own and the results are merged and deduped. No ZIP field. |
| Columbus, OH | City of Columbus | 2010-01-04 | **Narrow window by design** — only the 2010-01-04 → 2014-01-03 span is used. After that the city merged roofing into a mixed "Roof, Siding, Windows, Doors" category with no description field to separate real roof jobs from window/door/siding-only ones, so that later span was left out rather than guessed at. |
| Cleveland, OH | City of Cleveland | 2015-01-02 | Address, city, state, and ZIP come back as one combined text field, same pattern as Sioux Falls. Keyword filter on the work description. |
| Charlotte / Mecklenburg County, NC | Charlotte plus Matthews, Mint Hill, Pineville, Huntersville, Cornelius, Davidson | 2010-01-01 | **No city field in the data at all** — since this layer covers Charlotte and several smaller Mecklenburg towns together with no way to tell which is which per row, no single fallback city is assumed; a `--zip` search is still exact (it has a real ZIP field). Uses a shorter roofing-keyword filter than most sources here because the full keyword set times out on this particular layer (confirmed live). |
| Greensboro, NC | City of Greensboro | 2010-01-01 | **No ZIP field and no coordinates of any kind** — this is a table, not a point layer, with no usable geometry at all (its `XCoord`/`YCoord` are State Plane feet, not lat/lon). A `--zip` search here falls back to the full city-wide result with an honest note rather than silently returning zero. |
| Raleigh, NC | City of Raleigh | 2010-01-01 | Has a real ZIP field, but about 4% of rows carry a placeholder ZIP of `11111` (confirmed live) — those rows simply won't match a `--zip` search rather than matching the wrong one; the city name on those rows is still correct. |
| Chattanooga, TN | City of Chattanooga | 2010-01-01 | No ZIP field; confirmed live every row's city is uniformly "Chattanooga," so no broader city list was needed. |
| Asheville, NC | City of Asheville | 2014-01-01 | Address, city, state, and ZIP come back as one combined text field. **Thin before 2017** (only 35 rows 2014–2016, confirmed live) — included anyway since it's real data, same precedent as Aurora, CO. |
| Fayetteville, AR | City of Fayetteville | 2020-08-14 | **Shallow** — every matching permit is 2020-08-14 or later. No city/ZIP field; its address field is occasionally blank on sampled rows, which falls through to this tool's existing "(address unavailable)" handling. |
| Montgomery, AL | City of Montgomery | 2010-01-01 | Address, city, state, and ZIP come back as one combined text field. Only 22 of its 126 total matching permits are from before 2017 — thin older history, but real. |
| Philadelphia, PA | City of Philadelphia | 2007 | Deep history and real volume (3,713 leads at 15+ years citywide, confirmed live). Queried via **POST, not GET** — its combined roof-keyword clause times out on GET but works on POST (confirmed live). Its `zip` field is ZIP+4 text, matched with `LIKE` rather than exact equality. **Older rows (pre-~2014) have a garbled ZIP** on a nontrivial minority of rows (confirmed live spot-checks: roughly 1-3% of several sampled months) — a `--zip` search at a high `--min-age` can undercount; a `--town` search is unaffected. |
| Worcester, MA | City of Worcester | confirmed back to 2007, used from 2019-02 onward for sane residential volume | Table layer, no coordinates. Its date field is `M/D/YYYY` text (not the usual sortable ISO format), so the age cutoff is applied client-side only, not as a server-side filter. |
| Washington, DC | District of Columbia | 2009 | Split across **18 separate per-year ArcGIS layers** on the same service (one layer per permit year) — queried and merged client-side, the same mechanism used for Hartford below. 5,798 leads at 15+ years citywide, confirmed live. |
| Hartford, CT | City of Hartford | 2011 | Split across **3 separate period tables** (2011-2014, 2015-2019, 2020-present) on the same service — queried and merged client-side. Table layers, no coordinates. |
| Charlottesville, VA | City of Charlottesville | confirmed back to 2006 | Modest volume — 163 total citywide, 130 with a usable date. No ZIP or city field at all, so every search here is effectively citywide. |
| Portland, OR | City of Portland | 2006 (deepest/highest-volume source here: 3,071 reroof permits confirmed live, 1,924 from 2006-2016) | Street address is split across four separate fields (house number, direction, street, type) with no single combined column — joined into one synthetic address field before use. Its issue-date field is sometimes null; a created-date and a finaled-date field are tried next, in order, whenever that happens. No ZIP field — approximated by distance from the ZIP's center point. Confirmed slow (~10s per query) by design, not a bug. |
| Bellevue, WA | City of Bellevue | confirmed deep history | Has a real ZIP field, but it's sometimes malformed (9 digits run together with no separator) — matched as a prefix rather than requiring an exact match. |
| Bellingham, WA | City of Bellingham | 1992 | **Stale** — hasn't been updated since mid-2023. Uses an explicit permit-type code rather than a keyword search. |
| Pierce County, WA | Puyallup, Lakewood, University Place, Bonney Lake, Sumner, Gig Harbor, Orting, DuPont, Fife, Edgewood, Milton, Fircrest, Ruston, Steilacoom, Parkland, Spanaway, Frederickson, Graham (Tacoma excluded — it has its own source below) | confirmed deep history | Street address only, sometimes blank on older commercial rows. Uses a shorter roofing-keyword filter than most sources here because the full keyword set times out on this particular layer (confirmed live). |
| Detroit, MI | City of Detroit | 2019-01-02 | **Shallow** — every matching permit is 2019-01-02 or later, so a 15+ year `--min-age` search returns nothing today; included anyway since it's real, accumulating data, same precedent as Aurora, CO. Its ISO date field is a sortable text string. |
| Tacoma, WA | Tacoma, plus Pierce County's Parkland | confirmed deep history | About 1.3% of rows have a garbled, unspaced address field (confirmed live) — but every one of those sampled also has no issue date, so they're already dropped by the normal date check before ever reaching output. |

**Checked and deliberately not built**: a few more sources turned out not
to fit once checked beyond what the research handoffs covered. **Fort
Collins'** "Current Building Permits" ArcGIS layer is, on inspection, a
geocoder-match export (fields like `MATCH_TYPE`, `SCORE`, `DISTANCE`) with
no date field of any kind — there's no way to estimate a roof's age from it
at all. **Longmont's** listed date field, `Issued_Date`, is confirmed `NULL`
on every single row; its `FinaledDate` is populated instead, but as
`MM/DD/YYYY` text rather than the sortable `YYYY-MM-DD` this tool's
string-date handling assumes, and real sampled rows show its roof-keyword
filter (`Description LIKE '%ROOF%'`) catching clearly-non-reroof permits
(roof-mounted solar, a deck/shed roof) — noisier than anything else shipped
here. **Austin's** ArcGIS copy of its own permit data was skipped as
genuinely redundant, not a quality problem — Austin already resolves 5 real
Socrata datasets (confirmed live), and this registry is only ever checked
when Socrata finds nothing, so an Austin entry here would never run.
**Tyler and Sugar Land, TX** are real roof sources too, but only start in
2023+/2025 — shallower even than Aurora, CO — and were left for a future
pass focused on very recent reroofs. **Durham, NC** has a real roofing
category (`BLDB_ACTIVITY IN ('R_ROOF','C_ROOF')`), but confirmed live to have
no street-address field at all — only a parcel PIN — and a bare PIN isn't a
usable lead for a sales rep without a PIN-to-parcel join this tool doesn't
do. **Wake County, NC** matches the same way, but its only address-shaped
field is `MAILING_ADDRESS`, which the research handoff itself flags as
"often the site but is labeled mailing" — i.e. unverified, the same risk
category as the Bexar County, TX parcel source's owner-vs-site-address bug
below, so it wasn't trusted on a guess. All of these could be revisited
later (Longmont in particular, if the string-date handling is generalized
to support more formats), but none was worth forcing in as-is.

A second round of candidates, from a Northeast/Mid-Atlantic and a
Southeast/Mid-Atlantic research pass, turned up more real sources (above)
plus a longer skip list. **Baltimore City, MD** and **Tallahassee/Leon
County, FL** both have real roofing permits but their datasets are
forward-capped to a fixed window (Baltimore: confirmed live, 2015-01 to
2018-12 only; Tallahassee: 2016-12 to 2018-09 only) that will never
include a newer reroof — shipping either would make "high confidence"
misleading for anything recent. **Miami-Dade County, FL**, **Virginia
Beach, VA**, **Allentown, PA**, and **DeKalb County, GA** are all real,
ongoing permit feeds, but confirmed live to have little to no volume
before roughly 2019-2022 (DeKalb: just 3 matching rows in all of
2012-2016) — not useful for a standalone high-confidence lookback at this
tool's usual 15+ year threshold. **Baltimore County, MD** permits are
contaminated by HVAC: its roof-keyword filter also matches "REPLACE
ROOFTOP UNIT" (a rooftop HVAC unit, not a roof) with no way to separate
the two from free text. **Loudoun County, VA** permits often have only a
house number in its address field, no street name. **Kent County, DE**
permits have no street address at all, only a parcel number. **New
Castle County, DE** permits only cover currently-open permits — a closed,
long-since-finished reroof disappears from the feed entirely.

A West Coast/Alaska/Hawaii/Kentucky pass turned up the sources above plus
one more skip list. **Spokane County, WA**'s permit layer has a date
range confirmed live to be *exactly* 2024-05-22 to 2025-05-21 — a true
rolling 12-month window, not a growing archive like Aurora, CO, so it can
never hold a lead old enough to clear a realistic `--min-age` threshold.
**Salem, OR** looks like the same pattern on a smaller scale (only 626
total rows in the whole layer). **San Jose, CA**'s "Parcels with Active
Building Permits" layer has real matches, but it's an explicitly
unofficial third-party copy with zero matches before 2017 — no historical
value to offset the hosting risk. **Seaside, CA**'s permit history is
badly contaminated by a broad keyword filter (solar-roof-mount,
roof-drain-gutter, and new-construction permits all matched); a tight
filter is clean but returns only 18 matches across the entire 2013-2022
period, too little to be worth a registry entry. **LA County Assessor's
Building Permit Report** export's only real non-null city coverage,
confirmed live, is Los Angeles (already covered via Socrata) and Beverly
Hills — the Beverly-Hills-only remainder is recent-only, with odd
zero-padded house numbers, and wasn't judged enough on its own.

**Known limitation, same spirit as Florida's**: coverage here is only as good
as what's been hand-scouted so far. A location in one of these states but
not in the city list above (an unincorporated Douglas County community not
listed, for instance) gets the normal "no candidate dataset found" message,
even though a county-level source might exist for it somewhere this hasn't
found yet. `--list-datasets` will say which hand-verified source (if any)
covers a given search before you run the real thing.

**No personal data here either**: every source's field list was checked
against the real owner/contractor/phone fields each jurisdiction's own data
actually carries (e.g. Boulder County's `OwnerName`/`CompanyName`/`Staff`,
Fort Worth's `Owner_Full_Name`) — none of those are ever requested, and the
same module-level assertion used for Florida's field list enforces this for
every source here too.

## Hand-verified ArcGIS parcel (assessor) fallbacks (non-Florida)

Same role as Florida's statewide cadastral fallback above, for counties and
cities outside Florida's single shared schema: county/city property-appraisal
parcel layers with a year-built field, used **only with `--with-parcels`, and
only where there's no permit data at all** — neither Socrata nor one of the
hand-verified ArcGIS permit sources above. There's no permit record here to
check whether a property was already reroofed, so every lead from this table
is medium confidence, same caveat as Florida's.

| Source | Covers | Notes |
|---|---|---|
| Wichita/Sedgwick County, KS | Same cities as the Wichita permit source above | In practice reached only for a city in the county without permit coverage, since the permit source (above) takes priority when both exist. |
| Sarpy County, NE | La Vista, Papillion, Bellevue, Gretna, Springfield | Combined address field already includes city/zip; its ZIP field is confirmed live to reliably match. |
| Omaha/Douglas County, NE | Omaha, Bennington, Ralston, Valley, Waterloo | Clean separate address/city/zip fields. |
| Lincoln/Lancaster County, NE | Lincoln and a dozen smaller Lancaster County towns | Combined address field embeds city/zip as text; its zip-looking field is confirmed live to be an **owner mailing zip, not the site's** (a real sampled row's embedded zip and this field disagreed) — excluded, so ZIP matching reads the embedded text instead. |
| St. Louis County, MO | A couple dozen county suburbs | Covers the **county only**, not the independent City of St. Louis (a separate, non-API data source not yet integrated). |
| Jefferson County, CO | Golden, Lakewood, Wheat Ridge, Morrison, Evergreen, Conifer, Indian Hills, Kittredge | Clean separate address/city/zip fields. |
| Hennepin County, MN | A dozen-plus county suburbs | Minneapolis itself is excluded here since it already has its own permit source. Carries its own lat/lon columns directly (no centroid request needed). Year-built field is text, and — confirmed live — uses **1900 as a placeholder for "unknown," not a real year** (10,278 parcels at exactly 1900, versus low dozens at any neighboring year); those are treated as unknown, not as the oldest roofs on the list. |
| Dakota County, MN | Apple Valley, Eagan, Burnsville, Lakeville, Rosemount, Hastings, West/South St. Paul, Inver Grove Heights, Farmington | Clean separate address/city/zip fields. |
| Bismarck, ND | City of Bismarck | No ZIP field — approximated by distance from the ZIP's center point, same as several permit sources above. |
| Bexar County, TX | San Antonio and over a dozen smaller Bexar County cities | Combined address field embeds city/zip as text. Its obvious-looking `AddrCity`/`Zip` fields are confirmed live to be the **owner's mailing address, not the property's** (a real sampled row had the property in Pleasanton while those fields said San Antonio) — excluded entirely, both for accuracy and as PII. |
| Plano, TX | City of Plano | Clean separate address/city/zip fields. |
| Wake County, NC | Cary, Apex, Garner, Wake Forest, Morrisville, Holly Springs, Fuquay-Varina, Knightdale, Rolesville, Wendell, Zebulon | Raleigh itself is excluded since it already has its own permit source. Clean separate address/city/zip fields. |
| Guilford County, NC | High Point, Jamestown, Gibsonville, Oak Ridge, Summerfield, Stokesdale, Whitsett, Sedalia, McLeansville (plus Greensboro, which already has its own permit source) | Confirmed live: this layer's own top-level `CITY` field is a taxing/municipal label, not the real postal site city — a sampled row had `CITY`="Greensboro" while its own physical-address block said `PHYADDR_CITY`="Jamestown." Built from the `PHYADDR_*` fields only, never the top-level `CITY` or a separate `LOCATION_ADDR` field. |
| Milwaukee, WI | City of Milwaukee | Clean separate address/zip fields (no city field, since every row is Milwaukee). |
| Madison, WI | City of Madison | No ZIP field at all — approximated by distance from the ZIP's center point. |
| Franklin County, OH | Dublin, Westerville, Reynoldsburg, Grove City, Hilliard, Upper Arlington, Bexley, Whitehall, Gahanna, Grandview Heights, Worthington, Canal Winchester, Groveport (plus Columbus, which already has its own permit source) | Confirmed live its `ZIPCD` field is the parcel's own site ZIP, not the owner's mailing ZIP (a real sampled row has the two clearly disagree). No site-city field at all, and since the county covers many separate cities, no single city is assumed in the address shown. |
| Lucas County, OH (Toledo) | Toledo, Sylvania, Maumee, Ottawa Hills, Oregon, Holland, Waterville, Berkey, Whitehouse | Clean separate address/city/zip fields. |
| Summit County, OH (Akron) | Akron, Barberton, Cuyahoga Falls, Stow, Tallmadge, Norton, Fairlawn, Munroe Falls, Macedonia, Twinsburg | No real site ZIP or site-city field at all (its mailing-ZIP field disagrees with its own taxing-district label on the same row in sampled data, so neither is trusted) — this is a polygon layer with no lat/lon columns, so the tool's own centroid request supplies real coordinates for ZIP-radius approximation instead. |
| Rutherford County, TN (Murfreesboro) | Murfreesboro, La Vergne, Smyrna, Eagleville | Confirmed live its `LocationCity`/`LocationZip` fields are the real site location — a real sampled row keeps the same `LocationCity` across several parcels while its separate mailing-city field jumps between Arizona, Texas, and Florida. |
| Shelby County, TN (Memphis) | Memphis, Cordova, Collierville, Arlington, Bartlett, Germantown, Millington, Lakeland | **Stale** — a 2016 snapshot (confirmed live, no row built later than ~2015), so it will never surface anything newer, but every value in it is real. Its own top-level `CITY` field is a meaningless single-letter code; `CITYNAME` is the real one, used instead. |
| Collin County (CAD), TX | McKinney, Frisco, Allen, Wylie, Murphy, Prosper, Princeton, Fairview, Lucas, Anna, Melissa | Plano is deliberately excluded since it already has its own dedicated parcel source above. Combined address field already embeds a real city+ZIP as text. |
| Denton County (CAD), TX | Denton, Lewisville, Flower Mound, Corinth, Highland Village, Little Elm, The Colony, Argyle, Copper Canyon, Oak Point, Krum, Sanger, Pilot Point | Confirmed live its combined site-address field is distinct from a separate owner-mailing block (paired fields literally named `name`/`nameSecondary` right next to it) — that mailing block sometimes shows the literal text "CONFIDENTIAL" instead of real data, one more reason it's never used. |
| Met Council, MN (Anoka County) | Andover, Anoka, Blaine, Coon Rapids, Ham Lake, Lino Lakes, Ramsey, Columbia Heights, Circle Pines, Lexington, Centerville | Clean separate address/city/zip fields. |
| Met Council, MN (Carver County) | Chaska, Chanhassen, Waconia, Victoria, Norwood Young America, Mayer, Cologne, Watertown | Clean separate address/city/zip fields. |
| Met Council, MN (Ramsey County) | Roseville, Maplewood, White Bear Lake, North St. Paul, Shoreview, Arden Hills, Mounds View, New Brighton, Little Canada, Vadnais Heights, Falcon Heights, Lauderdale | St. Paul itself is excluded since it already has its own permit source above; this covers only its suburbs. |
| Met Council, MN (Scott County) | Shakopee, Prior Lake, Savage, Jordan, New Prague, Belle Plaine, Elko New Market | Clean separate address/city/zip fields. Dakota and Hennepin Counties, on the same Met Council service, are excluded here since each already has its own more field-rich dedicated source above. |
| York County, SC | Rock Hill, Fort Mill, Tega Cay, Clover, York, Hickory Grove, Sharon, Lake Wylie | No zip or city field anywhere in this layer at all — street address only. ZIP searches are approximated by distance from the ZIP's center point. |
| Fairfax County, VA | Fairfax, Vienna, Reston, McLean, Springfield, Annandale, Burke, Centreville, Chantilly, Herndon, Great Falls, Oakton, Clifton, Fairfax Station, Lorton | Point geometry, which (confirmed live) rejects a centroid request outright — no coordinates at all here, so a ZIP search can't even be distance-approximated; every search is county-wide. Street address only, no zip/city field. |
| Kent County, DE | Dover, Smyrna, Clayton, Camden, Wyoming, Harrington, Milford, Felton, Hartly, Magnolia, Frederica, Kenton, Little Creek, Viola, Woodside | No zip or city field — street address only, approximated by distance from the ZIP's center point. A different, cleaner dataset than this county's own permit layer (skipped above for having no street address at all). |
| Baltimore County, MD | Towson, Dundalk, Essex, Catonsville, Cockeysville, Reisterstown, Owings Mills, Parkville, Rosedale, Middle River, Pikesville, Timonium, Lutherville, Perry Hall, White Marsh, Randallstown, Woodlawn, Nottingham, Overlea, Carney | Does **not** include the independent City of Baltimore. Its year-built field is a text field that uses `"0000"`, not a blank string, as its "unknown" placeholder — confirmed live that an exact `<> ''` check on this field returns zero rows on this particular backend, so the server-side filter here is `IS NOT NULL` only, same as elsewhere; the actual "0000"/blank rejection happens client-side, same mechanism as the "1900" placeholder below. |
| Los Angeles County, CA | A conservative list of incorporated LA County cities (Long Beach, Glendale, Pasadena, Torrance, Santa Monica, Burbank, and dozens more — see the source list) | Does **not** include the independent City of Los Angeles (already covered via Socrata). Combined address field already includes city/state/zip; its ZIP field is ZIP+4 text, matched as a prefix. |
| Alameda County, CA | Oakland, Berkeley, Fremont, Hayward, San Leandro, Alameda, Union City, Newark, Pleasanton, Livermore, Dublin, Albany, Emeryville, Piedmont, San Lorenzo, Castro Valley | Combined address field already includes city and zip. Confirmed live that a repeated-looking address/year sample was real per-unit condo data, not a query artifact. |
| Metro (Portland tri-county), OR | Beaverton, Hillsboro, Gresham, Tigard, Lake Oswego, Oregon City, Milwaukie, West Linn, Wilsonville, and about 20 more tri-county towns | Portland itself is excluded since it already has its own permit source above. Clean separate address/city/zip fields. |
| Clark County, WA | Vancouver, Camas, Washougal, Battle Ground, Ridgefield, La Center, Yacolt | Clean separate address/city/zip fields. |
| Thurston County, WA | Olympia, Lacey, Tumwater, Yelm, Rainier, Tenino, Bucoda | Clean separate address/city/zip fields; year-built is text. |
| Anchorage, AK | Municipality of Anchorage, Eagle River, Chugiak, Girdwood | Clean separate address/city/zip fields (distinct from this layer's own owner-mailing-address fields). About 0.3% of rows use "UNKNOWN" as a placeholder street name for unaddressed parcels. |

The same "1900 as an unknown-year placeholder" check applies everywhere in
this table, not just Hennepin — it showed up, in smaller numbers, in every
single source here (confirmed live across all of them) and is filtered out
uniformly.

**Checked and deliberately not built**: **Cook County, IL** has real address/
city/zip fields, but its year field (`BldgAge`) is confirmed live to be a
building *age* in years, not a calendar year, and the county has roughly 130
municipalities (Chicago excluded — it already has real Socrata data) — too
many to responsibly hand-curate a conservative city list for in this pass.
**Williamson County WCAD, Arapahoe County, Colorado Public Parcels (statewide),
the Douglas County, CO parcels layer** (a different layer from its permit
source, already shipped), and **Montana's statewide "Parcel Earliest Build
Year"** layer are all confirmed live to be missing either a year-built field
or any usable street address. **MN statewide Open Parcels** has a real
year-built field, but its city field is confirmed live **blank for an entire
county** (every row sampled for Olmsted County, which includes Rochester,
came back with no city at all) — the same per-county fill-gap problem **NC
OneMap's statewide parcels** has (its own fill-rate check, run live, shows
key fields blank across several counties, including two this project
already covers with cleaner, dedicated single-county sources instead) —
neither was shipped without a full county-by-county fill audit this pass
didn't do. The **Columbus/Franklin County "CityServices"** parcel layer is
confirmed live to be the exact same schema as the Franklin County layer
shipped above (same county auditor's data on two different hosts) — skipped
as genuinely redundant, not a quality problem, same reasoning as Austin's
ArcGIS permit copy. **Charlotte/Mecklenburg County's own parcel-lookup table
and Minneapolis's Assessing Dept 2026 layer** were both built and live-tested,
then pulled again on a closer look: this fallback is only ever consulted when
an area has no permit source at all, and every single city each of these two
covers already has its own real ArcGIS *permit* source above — making both
100% unreachable under how this tool actually decides which source to use,
not a real gap-closer.

**New Jersey, Connecticut, and Maryland's statewide parcel layers, NYC
MapPLUTO, and MassGIS L3 (statewide Massachusetts)** were all confirmed
live to have real, clean address/zip/year-built fields — the blocker is
architectural, not a data problem. Every parcel source actually shipped
above is scoped to one city or county (at most a few hundred thousand
rows), small enough that a `--town` search with no ZIP typed can safely
fetch the whole thing unscoped. These five are each 850K to 3.5M+ rows
statewide or citywide, and this tool has no per-town/per-municipality
query filter (only an optional exact-ZIP one) — an unscoped `--town`
search against any of them would mean a slow, effectively arbitrary
subset of the whole state, not a usable result. Would need a dedicated
jurisdiction-matching capability (mapping a searched town to its real
municipality-name value) to ship safely; left for a future pass.
**Miami-Dade County's "PaGis" layer and Broward County's BCPA tax roll**
are both clean (Broward's own city field is confirmed live to be
junk — every sampled value came back literally `"PA"` — but its street
and zip fields are fine), but weren't built anyway: Florida already has
full statewide parcel coverage, routed ahead of a county-specific layer
for any city it would cover, so there's no actual gap here to fill, and
adding one risks a regression to an already-working integration for no
real gain. **Henrico County, VA**'s `FULL_ADDRESS` field is confirmed
live (across two separate checks) to frequently be a bare street name
with no house number (`"HUSSEY LN"`, `"CORRUGATED RD"`) and sometimes
outright blank — unlike the no-zip/no-city gaps accepted elsewhere, this
is the street address itself being unreliable, a real correctness
problem rather than a missing-optional-field one.

The same West Coast/Alaska/Hawaii/Kentucky pass that added the sources
above also turned up a parcel skip list. **LA City FD Parcels v2** has the
same clean fields as the broader LA County source above, just republished
on a different host and scoped to the City of LA alone — genuinely
redundant, same reasoning as Franklin County's "CityServices" layer.
**Detroit, MI's** own parcel layers weren't even sampled: Detroit's own
permit source above always matches first, so a parcel entry for it would be
100% unreachable dead code, the same Charlotte/Minneapolis lesson. **Lane
County, OR** (Eugene)'s parcel layer returns an HTTP 400 error on every
query attempted, regardless of the filter used. **Contra Costa County,
CA** is flagged sparse by its own research handoff (788 of 387,980 total
parcels have a usable year built) and its host didn't respond through this
session's network either. **San Diego County's SanGIS, Bakersfield, and
Honolulu's "Vacant Parcels"** weren't independently re-verified this pass —
taken on the research handoff's own live-checked findings (SanGIS exposes
only an "effective year," not a real year-built; Bakersfield's query
errors out; Honolulu's layer is vacant-lots-only and stale since around
2010). **Fayette County, KY (Lexington)**'s candidate URL returns real
rows with a real year-built field, but sampled street names paired with
ZIP codes like `15012` and `15417` are Pittsburgh-area Pennsylvania ZIPs,
not Kentucky — the wrong county's data under a misleading name, skipped as
unverifiable rather than guessing at a different URL.

**Oklahoma** (OKC, Tulsa, and the surrounding counties) was scouted and
came up empty on this pass: no Socrata permit dataset for any city tried
(Oklahoma City, Tulsa, Norman, Broken Arrow), no reachable ArcGIS permit
source found for either metro, and the county-assessor parcel layers that
were reachable (Canadian County's public parcel service, and Mustang's,
which shares the exact same field schema — likely a common statewide
assessor vendor) have real `situs`/`situs_city`/`situs_zip` site-address
fields but **no year-built field anywhere in that schema** — a structural
gap, not a one-off, so the parcel fallback doesn't work here either.
Tulsa County's own GIS host (`asps0305.tulsacounty.org`) was also
unreachable from this environment, so its "Parcels" layer — the most
promising lead found — is unverified rather than ruled out. Worth another
look with Tulsa County's parcel data specifically, or a fresh Socrata/
ArcGIS Hub scout, before writing the whole state off.

## ZIP code search: how it's actually scoped

Earlier versions resolved a ZIP code to its *city* and then searched the
whole city — the ZIP itself was never actually used to filter anything.
This went unnoticed in testing because 02139 happens to cover most of
Cambridge, MA, but it meant a ZIP search in a large, multi-ZIP city (e.g.
Austin, TX) silently returned results for the entire city instead of
that ZIP.

ZIP searches are now scoped for real, in order of preference:

1. **Exact match**, when the dataset has its own zip column (most do —
   verified real cases: Austin's permit dataset, LA's, and others).
   Pushed server-side via SoQL where possible; when a dataset's zip
   column turns out to be a numeric type that rejects the `starts_with()`
   filter needed to handle ZIP+4 values (verified: both LA's and
   Austin's are numeric), the same exact match is still enforced
   client-side on every row, so results stay exact either way — only
   the amount of data transferred to get there changes.
2. **Approximate radius fallback**, only when the dataset has no zip
   column to filter on at all (verified real case: Cambridge's doesn't).
   The ZIP is approximated as everything within 2 miles of its own
   centroid. This is a labeled approximation, not a real ZIP boundary —
   real ZIP areas aren't circles, so it can include a few addresses just
   outside the real boundary or miss a few near its edge. Whenever this
   fallback kicks in, the tool says so explicitly (in the CLI output and
   in the GUI's status note), including the before/after result count.
3. If neither is possible — no zip column, and either the ZIP's own
   location can't be determined or (verified real case: Greensboro, NC,
   which has no zip column *and* no coordinates on its leads at all,
   not even State Plane ones this tool could convert) the dataset's own
   records carry no coordinates to filter by — results fall back to
   city-wide and the tool says so, rather than silently zeroing out what
   would otherwise be a real result.

This applies to both the permit search and the `--with-parcels`
no-permit gap-closer independently — one dataset might have a usable
zip column while the other doesn't, so each is scoped the best way it
can be.

## Radius search: three ways to narrow by distance

All three ways geocode via the free, no-key **US Census Bureau geocoder**
(real street addresses only — not a zip-level approximation).

1. **Type an address directly**: `--address "57 Hovey Ave, Cambridge, MA" --radius 0.5`
   geocodes it, uses it as the search area, and centers the radius filter
   there automatically.
2. **Search a zip, then narrow to one address in it**:
   `--zip 02139 --center-address "..." --radius 1` runs the normal
   zip-wide search, then filters down around a specific address —
   useful when you want to search the whole area first, then narrow to
   somewhere specific you found in the results.
3. **Interactive**: `--interactive` shows a numbered list after the
   search, then lets you either enter a row number (center on that
   result) or type a fresh address, followed by a radius. You can keep
   narrowing from the filtered list, start over from the full list, or
   export any filtered view along the way, all in one run.

Results are sorted closest-first and get a `distance_miles` column.
Leads whose dataset provides no coordinates at all (this happens — LA's
permit dataset has none) are honestly excluded from radius results
rather than silently kept or silently dropped without explanation; the
tool prints how many were excluded for this reason.

Any radius works (`0.33`, `0.5`, `1`, `2`, etc.) — it's a plain
miles value, not a fixed menu of options.

## Coverage reality check

**Not every town publishes on Socrata.** Many smaller/rural
municipalities use a different system entirely (Accela, Tyler
Technologies, CityWorks, or paper records only), and this tool can't
reach those automatically. If no candidate dataset is found, it says so
directly rather than failing silently or guessing. The same applies to
`--with-parcels`: if no parcel dataset is found, or it's missing
required fields, the tool says so and simply skips that part rather than
guessing.

**A real spot-check, not a guess**: a 20-city sample spanning big and
mid-size US cities found a usable permit dataset with a real date field
for only 5 of them (Cambridge, Chicago, Los Angeles, Austin, New
Orleans) — the other 15 (Boston, Philadelphia, Denver, Nashville,
Pittsburgh, and more) simply aren't on Socrata's cross-portal catalog at
all under this kind of dataset, confirmed by checking their actual open-
data domains directly. **That's the bigger caveat than age depth**: before
promising nationwide coverage, know that this tool only works where a
city happens to publish on Socrata, which is a minority in a sample this
size. Of the 5 that *were* found, real coverage depth varied widely —
8.5 years (Cambridge) up to 47 years (Austin, see below) — so "does this
city have data at all" and "how far back does it go" are two separate
questions, both worth checking with `--list-datasets` before promising a
customer anything.

**Depth can also be overstated by a few stray legacy records.** Verified
real-world case: Austin's permit dataset's single oldest record is from
1921 — but only 5 records exist that year, then single digits for
decades, and real volume (17,891 records) doesn't appear until 1980.
Reporting "105 years of coverage" off the raw oldest record would be
actively misleading. Every coverage note (in search output, the GUI, and
`--list-datasets`) accounts for this: it buckets records by year and
finds where *real, consistent* volume actually begins — relative to that
specific dataset's own typical year, so a small town's genuinely-complete
but naturally low-volume history isn't wrongly flagged as "sparse" just
for being small. The `--min-age` feasibility check is based on this
real/effective start, not the raw (and sometimes misleading) earliest
record.

**`--coverage`** prints a state-by-state count of every hand-verified
ArcGIS permit/parcel source shipped so far (no search performed) —
useful for deciding which states have enough depth to package as their
own cheaper regional edition instead of waiting for full nationwide
coverage. It only counts the two static ArcGIS registries plus Florida's
statewide fallback; Socrata coverage is discovered live per search and
has no fixed list, so a state can be stronger in practice than this
table shows.

**A dataset can look relevant and still not be a permit dataset at
all.** Verified real-world case: Colorado Springs' search matched
"Crime Level Data" (a police incident dataset — it has an address and a
date column, which is all the earlier checks required), and Boulder
matched "Boulder County Building Footprints" (a GIS building-shape
layer whose *description* mentions it's "updated continuously from
building permit records," without the dataset itself being one). Both
would have silently produced results that look like real leads instead
of visibly failing — worse than a dataset simply not being found.
Dataset matching now also requires the word "permit" in the dataset's
*name* specifically (not its description, which is what let Boulder's
building-footprints layer through on the first attempt) before it's
considered a candidate at all.

For genuinely nationwide coverage beyond what free open-data portals
provide, commercial aggregators exist (BuildFax is the one actually
built for this exact use case — roof-age-from-permit-history sold to
roofing companies and insurers) — worth knowing about if you want to
scale this into something covering areas with no public Socrata
presence, though that's a paid B2B product, not a drop-in API key.

## Field-mapping cache

Once the base permit dataset produces real results, its field mapping is
saved to `confirmed_mappings.json` in this folder, so the next run
against that same city skips the guessing step. If a mapping ever looks
wrong, delete the relevant entry (or the whole file) to force a fresh
guess. (The parcel mapping is not currently cached — it's cheap enough
to re-guess each run.)

## GUI

```bash
pip install requests pywebview
python3 rooftell_gui.py
```

Opens a real app window — not a terminal, not a browser tab — with a
search form (ZIP/town/address, minimum age, the no-permit/overdue
option, radius filtering) and results shown in an actual sortable-feeling
table instead of scrolling text.

**This is the shape of the actual shipping product**, not just a nicer
view onto the CLI: it reads from local per-state `.sqlite` data files
(see `local_data.py`) that a customer downloads once after a one-time
purchase, rather than calling the live Socrata/ArcGIS APIs at search
time. That's deliberate — the whole pricing model (**$19.99 for one
state, $39.99 for three, $9.99 each after** — one-time purchase, no
subscription) only works if a search costs the company nothing, every
time, forever. "Roof age" is just today's date minus a stored permit
date or year-built, so a file downloaded once never goes stale — there's
nothing to re-fetch. `export_state_data.py` is the internal tool that
builds those files from everything registered in `ARCGIS_PERMIT_SOURCES`
/ `ARCGIS_PARCEL_SOURCES`; customers never run it themselves.

A state's data file isn't bundled into the executable (every customer
would then have every other state's data too, paid for or not). Instead:
drop a purchased state's `.sqlite` file in `~/Rooftell/data/` yourself,
or click **Add a state file...** (top right) for a normal file-open
dialog that copies it there — either way it's searchable immediately,
and the header's "Installed: ..." line always shows what's currently on
disk. The only network calls the GUI ever makes are small, free, instant
location lookups (ZIP/city → state, a street address → lat/lon) needed
to know which local file to open and how to filter it — never for the
lead data itself, so even those can fail and a plain ZIP search still
mostly works.

Click **Export CSV** to save results; it opens a native Save dialog
rather than always writing to a fixed filename.

**Map view**: next to the results table is a **Map** toggle that plots
every result with known coordinates as a pin, clustering into numbered
circles when zoomed out (click a cluster to zoom into that zone; click a
pin for the address, age, material, and confidence). **Clicking a
cluster also opens a written address list below the map for just that
zone**, with its own **Export This Zone** button — useful for a rep
already out in the field who wants the addresses nearby without
re-exporting the whole search.

Three export options cover every level, without cluttering the screen:

| Button | What it exports |
|---|---|
| **Export CSV** | The whole search, as a plain flat list (always available) |
| **Export All (By Zone)** | The whole search, same results, but every row tagged with a `zone` number and sorted zone-by-zone to match the map's current clustering — one file, already organized neighborhood-by-neighborhood (Map view only) |
| **Export This Zone** | Just the one zone you clicked (only appears after clicking a cluster) |

This runs on
[Leaflet](https://leafletjs.com/) with [OpenStreetMap](https://www.openstreetmap.org/)
tiles — both free and open-source, with **no API key and no billing
account**, unlike Google Maps/Earth. The Leaflet + marker-clustering
library files are vendored locally in `vendor/leaflet/` (not loaded from
a CDN), so the only live network call the map makes at runtime is
fetching map tiles themselves from OpenStreetMap's public tile servers —
same as any search already needs internet for geocoding.

**Packaging it as a standalone app:**

```bash
pyinstaller --onefile --windowed --name RooftellGUI \
  --add-data "index.html:." --add-data "vendor:vendor" rooftell_gui.py
```

(`--windowed` hides the console/terminal window alongside the app;
`--add-data` bundles the HTML file and the vendored map library into the
executable — on Windows, use a semicolon instead of a colon in each,
e.g. `"index.html;."`.) The included `RooftellGUI.spec` captures this
exact configuration, so `pyinstaller RooftellGUI.spec` works too and is
the safer choice if this command ever needs to change — edit the spec
file once rather than remembering updated flags.

**Limitation worth knowing**: this was built and verified inside a
headless Linux sandbox with no desktop environment, which can build the
executable correctly (confirmed: no import or bundling errors) but can't
render or screenshot the actual native window, since there's no display
server to render to at all — that part needs to be confirmed on a real
Mac/Windows/Linux desktop. The visual design itself *was* verified by
rendering the underlying HTML/CSS in a headless browser and screenshotting
it, which is a faithful preview since pywebview renders through a real
standards-compliant web engine (WebKit on macOS) rather than a
platform-specific widget toolkit that would look different. The map view
(tiles, pins, clustering, popups) was verified the same way, with sample
coordinates standing in for real search results.

Re-verified the same way after switching the GUI from live `run_search()`
calls to local per-state `.sqlite` files: a headless-browser test loads
`index.html` with a mocked `window.pywebview.api` standing in for the real
`Api` class, exercises the search form, the new **Add a state file...**
button and "Installed: ..." header line, and both the table and map views
— zero console/page errors, correct result counts, correct pin placement.
The `Api` class's own methods (`search`, `list_states`, `add_state_file`)
were also called directly as plain Python (no webview needed at all) against
a real exported `.sqlite` file, covering ZIP/town/address search modes, the
radius-without-center-address validation, and the "state not installed"
error message.

The CI workflow below (`.github/workflows/build.yml`) now builds the GUI
on all three platforms too, not just the CLI — the real fix for "can't
render a webview in this sandbox": push a version tag and download the
built executables from GitHub's own Windows/Mac/Linux runners instead.
That build-gui job hasn't actually been run yet (no tag has been pushed),
so its Linux WebKitGTK package names are a best-effort guess — see the
workflow file's own comment if that step ever fails.

## Packaging the CLI into a standalone app

(For the GUI's packaging instructions, see the "GUI" section above instead.)

For distributing to non-technical users (no Python install, no terminal,
just double-click): this project includes everything needed to build a
single-file executable with [PyInstaller](https://pyinstaller.org/).

**Important: PyInstaller builds for whatever OS it runs ON.** To get a
Windows `.exe`, you need to run the build command on an actual Windows
machine; for a Mac `.app`/binary, on a Mac. It does not cross-compile.
Two ways to get there:

### Option A: Build it yourself, on each OS

On each machine (Windows, Mac, Linux) you want to ship for:

```bash
pip install requests pyinstaller
pyinstaller --onefile --name rooftell roof_lead_finder.py
```

The finished executable lands in `dist/` (`dist/rooftell.exe` on
Windows, `dist/rooftell` on Mac/Linux). That single file is everything
your buyer needs — no Python install required on their end. Verified
working end-to-end during development (built and ran the Linux version
in a clean environment with no Python/pip visible to the binary).

### Option B: Let GitHub build all three for you automatically

This project includes `.github/workflows/build.yml`. If you push this
project to a GitHub repository and either push a version tag
(`git tag v1.0 && git push --tags`) or trigger it manually from the
Actions tab, GitHub's own Windows/Mac/Linux runners each build their
platform's executable, and you download all three as build artifacts —
no need to own a Windows or Mac machine yourself. It builds both the
CLI (`build-cli` job) and the GUI (`build-gui` job, which additionally
installs `pywebview` and, on the Linux runner only, its system WebKitGTK
dependency) — six artifacts in total per run.

## Output columns

| Column | Meaning |
|---|---|
| `address` | Best-effort assembled property address |
| `latitude` / `longitude` | If the dataset provides them (not all do) |
| `last_known_roof_permit_date` | Issue date of the most recent roofing permit found (blank for `--with-parcels` gap leads, which have no permit at all) |
| `estimated_roof_age_years` | Years since the permit, or since the property's built year for gap leads |
| `roofing_material` | As recorded by the permit or parcel dataset (or `Unknown`) |
| `suggested_formula` | Which of our two rejuvenator formulas applies, if any |
| `confidence` | `high` (permit found and old) or `medium` (no permit, but overdue per the parcel cross-reference) |
| `reasoning` | Empty for high-confidence leads; a full explanation for medium-confidence ones |
| `source_dataset` | Which city/dataset this came from, for traceability |
| `distance_miles` | Only present when a radius filter was applied; distance from the center point |
