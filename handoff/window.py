"""Opt-in window size for visible runs, so a recording can fill the screen. Off unless BROWSER_WINDOW=maximized.

Maximized, not fullscreen: Chromium on macOS ignores --start-fullscreen from the command line but honours
--start-maximized, and the page must then follow the window instead of keeping its default 1280x720 viewport.
"""

from __future__ import annotations

import os


def maximized() -> bool:
    return os.environ.get("BROWSER_WINDOW", "").strip().lower() == "maximized"


def window_args() -> list[str]:
    """Chromium flags that open the window as large as the screen allows."""
    return ["--start-maximized"] if maximized() else []


def video_args() -> dict:
    """Opt-in screen recording: RECORD_VIDEO_DIR=<folder> makes Playwright record every page to a .webm file there,
    written when the browser closes. Off unless set. A recording shows whatever the page shows, unredacted."""
    folder = os.environ.get("RECORD_VIDEO_DIR", "").strip()
    return {"record_video_dir": folder, "record_video_size": {"width": 1280, "height": 720}} if folder else {}


def new_page(browser):
    """A page that fills a maximized window, or the usual fixed-size page when the switch is off. Service workers
    are blocked: a worker can answer requests that the allowlist's route handler never sees."""
    if maximized():
        return browser.new_page(no_viewport=True, service_workers="block", **video_args())
    return browser.new_page(service_workers="block", **video_args())
