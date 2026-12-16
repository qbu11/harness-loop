#!/usr/bin/env python3
"""Zero-dependency interactive Web Workbench SPA loader for harness-loop.

Pure Python 3.9+ stdlib. Static SPA markup/styles/JS live in assets/workbench.html
with zero external npm/pip/CDN URLs.
"""

from __future__ import annotations

import json
from pathlib import Path

WORKBENCH_TITLE = "harness-loop 实时控制台"
WORKBENCH_ASSET_PATH = Path(__file__).resolve().parent.parent / "assets" / "workbench.html"
_WORKBENCH_HTML_CACHE: tuple[Path, str] | None = None


def _load_workbench_html() -> str:
    global _WORKBENCH_HTML_CACHE
    asset = WORKBENCH_ASSET_PATH
    if _WORKBENCH_HTML_CACHE is None or _WORKBENCH_HTML_CACHE[0] != asset:
        _WORKBENCH_HTML_CACHE = (asset, asset.read_text(encoding="utf-8"))
    return _WORKBENCH_HTML_CACHE[1]


def __getattr__(name: str) -> str:
    if name == "WORKBENCH_HTML":
        return _load_workbench_html()
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def render_workbench_html(ui_token: str) -> str:
    """Safely inject the per-process UI token into WORKBENCH_HTML."""
    safe_token = (
        json.dumps(str(ui_token))
        .replace("<", "\\u003c")
        .replace(">", "\\u003e")
        .replace("&", "\\u0026")
    )
    return _load_workbench_html().replace("__HL_UI_TOKEN__", safe_token)
