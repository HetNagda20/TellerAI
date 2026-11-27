"""The allowlist: which origins (scheme, host and port) and paths the browser may navigate to, and which action
types may run. Loaded from config/allowlist.json so it can be reviewed without reading code.

`guard_navigation` enforces it on a browser context for discovery and replay alike. What it covers was checked
experimentally (Playwright 1.63, Chromium): an explicit goto, a link click, a script or meta-refresh navigation,
an iframe and a popup are all blocked before any request leaves. An HTTP redirect is not: Playwright's route
handler sees only the first request of a redirect chain, so a redirect to an origin outside the list is sent,
then recorded here, and the caller fails the step. Service workers are blocked by the context
(`handoff/window.py`), since a worker can answer requests the route handler never sees.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Optional
from urllib.parse import urlparse

CONFIG_PATH = Path(__file__).resolve().parent.parent / "config" / "allowlist.json"
_DEFAULT_PORTS = {"http": 80, "https": 443}


def _origin(url: str) -> Optional[str]:
    """scheme://host:port with the default port filled in, or None for anything that is not plain http(s)."""
    try:
        parsed = urlparse(url)
        port = parsed.port or _DEFAULT_PORTS.get(parsed.scheme)
    except ValueError:  # a malformed port
        return None
    if parsed.scheme not in _DEFAULT_PORTS or not parsed.hostname or parsed.username or parsed.password:
        return None
    return f"{parsed.scheme}://{parsed.hostname}:{port}"


class Allowlist:
    def __init__(self, allowed_origins: list[str], allowed_path_prefixes: list[str], allowed_actions: list[str]):
        self.allowed_origins = {o for o in map(_origin, allowed_origins) if o}
        self.allowed_path_prefixes = allowed_path_prefixes
        self.allowed_actions = set(allowed_actions)

    @classmethod
    def load(cls, path: Optional[Path] = None) -> "Allowlist":
        data = json.loads((path or CONFIG_PATH).read_text())
        return cls(
            allowed_origins=data["allowed_origins"],
            allowed_path_prefixes=data["allowed_path_prefixes"],
            allowed_actions=data["allowed_actions"],
        )

    def url_allowed(self, url: str) -> bool:
        if _origin(url) not in self.allowed_origins:
            return False
        path = urlparse(url).path or "/"
        # A prefix matches whole path segments: "/member" allows "/member" and "/member/1", not "/members".
        return any(p == "/" or path == p.rstrip("/") or path.startswith(p.rstrip("/") + "/") for p in self.allowed_path_prefixes)

    def action_allowed(self, action: str) -> bool:
        return action in self.allowed_actions


def guard_navigation(context, allowlist: Allowlist) -> list[str]:
    """Aborts every navigation (any frame, any page of the context) outside the allowlist, and records a
    redirect hop outside it, which cannot be stopped (see the module docstring). Returns the list it appends
    each disallowed URL to; a caller compares its length before and after an action."""
    disallowed: list[str] = []

    def on_route(route, request):
        if request.is_navigation_request() and not allowlist.url_allowed(request.url):
            disallowed.append(request.url)
            route.abort("blockedbyclient")
        else:
            route.fallback()

    def on_request(request):
        if request.redirected_from is not None and request.is_navigation_request() and not allowlist.url_allowed(request.url):
            disallowed.append(request.url)

    context.route("**/*", on_route)
    context.on("request", on_request)
    return disallowed
