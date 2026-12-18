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

import roof_lead_finder as engine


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
    Every method must return a JSON-serializable value (plain dict/list/str/number)."""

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
        # and the search itself was by address, run_search already falls back to
        # centering on the searched address -- matches the CLI's own behavior.
        if use_radius and not center_address and mode != "address":
            return {"error": "Radius filtering needs a center address when searching by "
                              "ZIP or town (searching by address directly uses that as the center)."}

        try:
            result = engine.run_search(
                mode, query, min_age=min_age, with_parcels=with_parcels,
                radius_center_address=center_address, radius_miles=radius,
                log=lambda msg: None,  # GUI shows only the final status, not step-by-step logs
            )
        except Exception as e:
            return {"error": f"Search failed: {type(e).__name__}: {e}"}

        if result.error:
            return {"error": result.error, "coverage_note": result.coverage_note}

        status = f"Found {len(result.leads)} result(s)."
        return {"leads": result.leads, "status_message": status, "coverage_note": result.coverage_note}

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
