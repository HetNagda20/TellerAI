"""The failed-request queue: every request that ended in a hard failure stays here until a person deals with it.

A replay that ends in `hard_failure`, and a discovery run that does not succeed, are added by `cli.py` (and by
`scripts/demo_failed_queue.py`). A business outcome ("member not found") is a legitimate answer, not a failure,
so it is never queued. Nothing here retries on its own: a person lists the queue, looks at an entry, records what
they found (`verify`), and then retries, resolves, dismisses or removes it.

Retry safety follows replay's own rule: a failed attempt that may already have taken effect
(`FailureDetail.may_have_taken_effect`) is not run again until a person has recorded that it did not.

Storage is one JSON file, `queue/failed_requests.json` (git-ignored, or FAILED_QUEUE_PATH), rewritten atomically.
It assumes one writer at a time (the CLI); the hosted demo does not use it. Params are stored redacted by field
name, like replay evidence, so a retry asks again for any value that was redacted.
"""

from __future__ import annotations

import json
import os
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Literal, Optional

from pydantic import BaseModel, Field

from guardrails.redact import redact_text, redact_value
from replay.outcomes import ReplayResult

DEFAULT_PATH = Path(__file__).resolve().parent / "queue" / "failed_requests.json"
REDACTED = "[REDACTED]"
Status = Literal["pending", "verified", "resolved", "dismissed"]
OPEN: tuple[str, ...] = ("pending", "verified")


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


class Event(BaseModel):
    at: str = Field(default_factory=_now)
    action: str  # queued, verified, retried, resolved, dismissed
    note: str = ""
    run_id: str = ""
    outcome: str = ""


class Entry(BaseModel):
    id: str
    created_at: str = Field(default_factory=_now)
    status: Status = "pending"
    kind: Literal["replay", "discovery"]
    # replay
    capability_id: str = ""
    version: str = ""
    artifact_path: str = ""
    params: dict[str, str] = {}
    # discovery
    goal: str = ""
    target_url: str = ""
    # the latest failure
    run_id: str = ""
    failed_step: Optional[int] = None
    failed_action: str = ""
    message: str = ""
    observed_page: str = ""
    evidence_dir: str = ""
    may_have_taken_effect: bool = False
    confirmed_not_committed: bool = False  # set by a person through verify(), never by the code
    history: list[Event] = []


def _path() -> Path:
    return Path(os.environ.get("FAILED_QUEUE_PATH") or DEFAULT_PATH)


def load() -> list[Entry]:
    path = _path()
    if not path.exists():
        return []
    return [Entry.model_validate(e) for e in json.loads(path.read_text())]


def _save(entries: list[Entry]) -> None:
    path = _path()
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text("[\n" + ",\n".join(e.model_dump_json(indent=2) for e in entries) + "\n]\n")
    os.replace(tmp, path)  # a reader never sees half a file


def get(entry_id: str) -> Entry:
    matches = [e for e in load() if e.id.startswith(entry_id)] if entry_id else []
    if len(matches) != 1:
        raise KeyError(f"no queue entry {entry_id!r}" if not matches else f"{entry_id!r} matches {len(matches)} entries")
    return matches[0]


def _update(entry: Entry) -> Entry:
    entries = load()
    _save([entry if e.id == entry.id else e for e in entries])
    return entry


def _failure_fields(result: ReplayResult) -> dict:
    f = result.failure
    return {
        "run_id": result.run_id, "failed_step": f.step_index if f else None, "failed_action": f.action if f else "",
        "message": redact_text(f.message) if f else "", "observed_page": f.observed_page if f else "",
        "evidence_dir": result.evidence_dir, "may_have_taken_effect": bool(f and f.may_have_taken_effect),
    }


def add_replay_failure(result: ReplayResult, artifact_path: str, params: dict[str, str]) -> Optional[Entry]:
    """Queues a hard failure; anything else is not a failed request and returns None."""
    if result.kind != "hard_failure":
        return None
    entry = Entry(
        id=uuid.uuid4().hex[:8], kind="replay", capability_id=result.capability_id, version=result.version,
        artifact_path=str(artifact_path), params={k: redact_value(k, str(v)) for k, v in params.items()},
        **_failure_fields(result),
    )
    entry.history.append(Event(action="queued", run_id=result.run_id, outcome=result.kind))
    _save(load() + [entry])
    return entry


def add_discovery_failure(goal: str, target_url: str, run_id: str, outcome: str, summary: str, evidence_dir: str) -> Entry:
    entry = Entry(
        id=uuid.uuid4().hex[:8], kind="discovery", goal=redact_text(goal), target_url=target_url, run_id=run_id,
        failed_action=outcome, message=redact_text(summary), evidence_dir=evidence_dir,
    )
    entry.history.append(Event(action="queued", run_id=run_id, outcome=outcome))
    _save(load() + [entry])
    return entry


def verify(entry_id: str, note: str, did_not_commit: bool = False) -> Entry:
    """A person records what they checked. `did_not_commit` is their statement that the failed attempt changed
    nothing in the app; only that unlocks a retry of an entry that may have taken effect."""
    entry = _open(entry_id)
    entry.status = "verified"
    entry.confirmed_not_committed = entry.confirmed_not_committed or did_not_commit
    entry.history.append(Event(action="verified", note=note + (" [confirmed it did not commit]" if did_not_commit else "")))
    return _update(entry)


def close(entry_id: str, status: Literal["resolved", "dismissed"], note: str) -> Entry:
    entry = _open(entry_id)
    entry.status = status
    entry.history.append(Event(action=status, note=note))
    return _update(entry)


def remove(entry_id: str) -> Entry:
    entry = get(entry_id)
    _save([e for e in load() if e.id != entry.id])
    return entry


def _open(entry_id: str) -> Entry:
    entry = get(entry_id)
    if entry.status not in OPEN:
        raise ValueError(f"entry {entry.id} is already {entry.status}")
    return entry


def retry_problems(entry: Entry, overrides: dict[str, str]) -> list[str]:
    """Why this entry cannot be retried now; empty when it can."""
    problems = []
    if entry.status not in OPEN:
        problems.append(f"it is already {entry.status}")
    if entry.kind != "replay":
        problems.append("only a replay can be retried from the queue; run the goal again with `cli.py task`")
    if entry.may_have_taken_effect and not entry.confirmed_not_committed:
        problems.append(
            "the failed attempt may already have taken effect; check the application, then record it with "
            "`queue verify --did-not-commit` if it did not"
        )
    redacted = [k for k, v in entry.params.items() if v == REDACTED and k not in overrides]
    if redacted:
        problems.append(f"these values were redacted when queued, pass them again with --param: {redacted}")
    return problems


def record_retry(entry: Entry, result: ReplayResult) -> Entry:
    """Logs a retry. Success resolves the entry; a new hard failure replaces the failure details (and its
    may-have-taken-effect flag, so a person checks again); a business outcome is logged for the person to decide."""
    entry.history.append(Event(action="retried", run_id=result.run_id, outcome=result.business_outcome_name or result.kind))
    if result.kind == "success":
        entry.status = "resolved"
        entry.history.append(Event(action="resolved", note="retry succeeded", run_id=result.run_id))
    elif result.kind == "hard_failure":
        for name, value in _failure_fields(result).items():
            setattr(entry, name, value)
        entry.confirmed_not_committed = False
        entry.status = "pending"
    return _update(entry)
