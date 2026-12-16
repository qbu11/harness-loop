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
WORKBENCH_HTML = WORKBENCH_ASSET_PATH.read_text(encoding="utf-8")


def render_workbench_html(ui_token: str) -> str:
    """Safely inject the per-process UI token into WORKBENCH_HTML."""
    safe_token = (
        json.dumps(str(ui_token))
        .replace("<", "\\u003c")
        .replace(">", "\\u003e")
        .replace("&", "\\u0026")
    )
    return WORKBENCH_HTML.replace("__HL_UI_TOKEN__", safe_token)
