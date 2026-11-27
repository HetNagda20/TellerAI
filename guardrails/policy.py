"""Risk classification, by keyword. A click whose control name matches one of the patterns below is `confirm`,
navigation off the allowlist is `blocked`, everything else is `safe`.

This is a heuristic and it can miss a write (a commit button named "Proceed" or "OK" is `safe`). It is not the
safety boundary: the reviewer who approves an artifact is responsible for reading every step's risk, which
`cli.py approve` lists, and correcting a step the heuristic missed before approving."""

from __future__ import annotations

import re

_RISKY_CLICK_PATTERNS = [
    r"\bconfirm\b",           # covers every actual commit button in this app:
                               # "Confirm & Open Account", "Confirm Transfer"
    r"\bdelete\b",
    r"\bclose account\b",
    r"\bwithdraw funds\b",
    r"\bsave\b",              # "Save Changes" writes the member's address
]
_RISKY_RE = re.compile("|".join(_RISKY_CLICK_PATTERNS), re.IGNORECASE)


def classify_click(element_name: str) -> str:
    """Returns 'confirm' for clicks that look irreversible/state-changing, else 'safe'."""
    if _RISKY_RE.search(element_name or ""):
        return "confirm"
    return "safe"


def classify_action(action: str, element_name: str | None, url_allowed: bool) -> str:
    """Top-level policy decision for one proposed action.

    Returns one of "safe", "confirm", "blocked".
    """
    if action == "navigate" and not url_allowed:
        return "blocked"
    if action == "click":
        return classify_click(element_name or "")
    return "safe"
