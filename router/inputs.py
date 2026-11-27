"""Checks typed inputs against a catalog entry before a browser opens. Shared by `cli.py invoke` and the web demo."""

from __future__ import annotations

import re

from artifact.grounding import match_option
from router.catalog import CatalogEntry

_NUMBER = re.compile(r"-?[\d,]*\.?\d+")


def check_inputs(entry: CatalogEntry, params: dict[str, str]) -> tuple[dict[str, str], list[str], list[str]]:
    """Returns (params with dropdown values in the page's spelling, problems, notes). Any problem means do not run."""
    declared = {i.name: i for i in entry.inputs}
    problems = [f"missing --param {n}=..." for n in declared if n not in params]
    problems += [f"unknown input {n!r}" for n in params if n not in declared]
    problems += [
        f"{n} must be a number, got {v!r}"
        for n, v in params.items()
        if n in declared and declared[n].type == "number" and not _NUMBER.fullmatch(v.replace("$", "").replace("%", "").strip())
    ]
    notes: list[str] = []
    fixed = dict(params)
    for n, v in params.items():
        choices = declared[n].allowed_values if n in declared else None
        if not choices:
            continue
        option, kind = match_option(v, choices)
        if option is None:
            problems.append(f"{n} = {v!r} is not one of {choices}")
        else:
            if kind == "near":
                notes.append(f"Reading {n} = {v!r} as {option!r}.")
            fixed[n] = option
    return fixed, problems, notes
