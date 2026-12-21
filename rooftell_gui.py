#!/usr/bin/env python3
"""
Rooftell GUI
------------
A real desktop window (not a terminal) wrapping the same search engine as
roof_lead_finder.py's CLI. Built with pywebview: the interface is plain
HTML/CSS/JS (index.html), rendered through the OS's native web engine
(WebKit on macOS, WebView2 on Windows), with Python exposed to it via a
small API class.

Setup:
    pip install requests pywebview

Run:
    python3 rooftell_gui.py
"""
from __future__ import annotations

import csv
import sys
from pathlib import Path

import webview

import local_data


def _resource_path(name: str) -> Path:
    """Finds a bundled resource whether running from source or as a PyInstaller
    --onefile executable. PyInstaller extracts bundled data files to a temporary
    directory at runtime (sys._MEIPASS) rather than leaving them next to the
    script, so looking relative to __file__ alone would break in the packaged app."""
    base = Path(getattr(sys, "_MEIPASS", Path(__file__).parent))
    return base / name


INDEX_HTML_PATH = _resource_path("index.html")


class Api:
    """Methods here are called from JavaScript as window.pywebview.api.<method>(...).
    Every method must return a JSON-serializable value (plain dict/list/str/number).

    Every search below runs entirely against the local per-state .sqlite file
    the user already has on disk (see local_data.py) -- never a live
    government-data API call. The only network calls anywhere in this class
    are the small, free, instant location lookups (ZIP/town -> state, an
    address -> lat/lon) needed to know WHICH local file to open and how to
    filter it; if those are briefly unavailable, a plain ZIP search still
    needs only one of them (resolving the ZIP to a state abbreviation)."""

    def list_states(self) -> dict:
        return {"installed": local_data.installed_states()}

    def add_state_file(self) -> dict:
        """Lets a non-technical user add a purchased state's downloaded
        .sqlite file via a normal file-open dialog -- no terminal, no having
        to find or create the data folder themselves."""
        result = webview.windows[0].create_file_dialog(
            webview.OPEN_DIALOG, file_types=("Rooftell state data (*.sqlite)", "All files (*.*)"),
        )
        if not result:
            return {"message": "Cancelled."}
        path = result if isinstance(result, str) else result[0]
        try:
            state = local_data.install_state_file(Path(path))
        except local_data.LocalDataError as e:
            return {"error": str(e)}
        return {"message": f"{state} added -- you can search it now.", "state": state,
                "installed": local_data.installed_states()}

    def search(self, params: dict) -> dict:
        mode = params.get("mode", "zip")
        query = (params.get("query") or "").strip()
        if not query:
            return {"error": "Enter a ZIP code, town, or address first."}

        min_age = float(params.get("min_age") or 15.0)
        with_parcels = bool(params.get("with_parcels"))
        use_radius = bool(params.get("use_radius"))
        center_address = (params.get("center_address") or "").strip() if use_radius else None
        radius = float(params.get("radius") or 1.0) if use_radius else None

        # If radius filtering is requested but no separate center address was given,
        # and the search itself was by address, local_data.search already falls back
        # to centering on the searched address -- matches the CLI's own behavior.
        if use_radius and not center_address and mode != "address":
            return {"error": "Radius filtering needs a center address when searching by "
                              "ZIP or town (searching by address directly uses that as the center)."}

        try:
            outcome = local_data.search(
                mode, query, min_age_years=min_age, include_medium=with_parcels,
                radius_center_address=center_address, radius_miles=radius,
            )
        except local_data.LocalDataError as e:
            return {"error": str(e)}
        except Exception as e:
            return {"error": f"Search failed: {type(e).__name__}: {e}"}

        status = f"Found {len(outcome.leads)} result(s)."
        if outcome.total_before_cap > len(outcome.leads):
            status += (f" ({outcome.total_before_cap} matched -- showing the first "
                       f"{len(outcome.leads)}; narrow your search to see the rest.)")
        return {"leads": outcome.leads, "status_message": status, "coverage_note": outcome.coverage_note}

    def export_csv(self, leads: list) -> dict:
        if not leads:
            return {"message": "No results to export."}
        result = webview.windows[0].create_file_dialog(
            webview.SAVE_DIALOG, save_filename="roof_results.csv",
        )
        if not result:
            return {"message": "Export cancelled."}
        path = result if isinstance(result, str) else result[0]
        with open(path, "w", newline="") as f:
            writer = csv.DictWriter(f, fieldnames=list(leads[0].keys()))
            writer.writeheader()
            writer.writerows(leads)
        return {"message": f"Exported {len(leads)} result(s) to {path}"}


def main() -> None:
    api = Api()
    webview.create_window(
        "Rooftell -- Nationwide Roof Age Locator",
        url=INDEX_HTML_PATH.as_uri(),
        js_api=api,
        width=1180,
        height=820,
        min_size=(900, 650),
        background_color="#070b14",
    )
    webview.start()


if __name__ == "__main__":
    main()
