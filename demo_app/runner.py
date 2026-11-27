"""Runs one saved capability for the web demo: one run at a time, a per-visitor limit, and the live events of the run.

Replay only. No model and no API key are involved, and nothing here changes how replay works.
"""

from __future__ import annotations

import base64
import logging
import re
import tempfile
import threading
import time
import uuid
from urllib.parse import quote
from collections import OrderedDict, deque
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional

import mock_app.app as bank
import replay.executor as replay_executor
from artifact.schema import ArtifactStatus
from artifact.store import load_path
from demo_app.state import reset_to_seed
from guardrails.redact import redact_text
from router.catalog import CatalogEntry

logger = logging.getLogger(__name__)

EVIDENCE_DIR = Path(tempfile.gettempdir()) / "tellerai-demo"
KEEP_RUNS = 20
RUNS_PER_VISITOR = 8
RUN_TIMEOUT_S = 240  # a run older than this is treated as dead, so one stuck run can never lock everyone out
WINDOW_S = 600
SLOW_BACKEND_MS = 2500
# Browser slow motion per operation, so a person can follow the run. "fast" is replay at full speed.
PACES = {"watch": 1500, "fast": 0}

# What can go wrong during a run. Each is armed on the mock bank for that run only. The first is for every capability;
# the rest are written for the transfer, whose confirm step they hit.
SCENARIOS = {
    "none": ("Nothing goes wrong", None, None),
    "slow_backend": ("The bank answers slowly (2.5 s per page)", None, "slow"),
    "session_expires_at_review": ("The session expires before the confirm click", "transfer-funds", "session_expires_at_review"),
    "session_expires_at_confirm": ("The session expires on the confirm click", "transfer-funds", "session_expires_at_confirm"),
    "session_expires_after_confirm": ("The session expires after the money moved", "transfer-funds", "session_expires_after_confirm"),
    "pre_commit_response_failure": ("The bank errors before it writes", "transfer-funds", "pre_commit_response_failure"),
    "post_commit_response_failure": ("The bank errors after it wrote", "transfer-funds", "post_commit_response_failure"),
}


def bank_links(capability_id: str, params: dict) -> list[dict]:
    """The mock bank pages where a run's effect can be seen, so a visitor can open them and look."""
    def member(name: str):
        value = str(params.get(name, "")).strip()
        return quote(value) if re.fullmatch(r"\d+", value) else None

    if capability_id == "transfer-funds":
        sender, recipient = member("from_member_id"), member("to_member_id")
        pages = [("Sender's transaction history", sender and f"/member/{sender}/transactions"),
                 ("Recipient's transaction history", recipient and f"/member/{recipient}/transactions"),
                 ("Sender's balances", sender and f"/member/{sender}")]
    elif capability_id == "create-auto-loan-for":
        m = member("member_id")
        pages = [("The member's loans", m and f"/member/{m}/loans")]
    elif capability_id in ("open-member-subaccount", "update-member-address", "fetch-account-balance"):
        m = member("member_id")
        pages = [("The member's page", m and f"/member/{m}")]
    else:
        pages = []
    return [{"label": label, "url": url} for label, url in pages if url]


def reset_bank(visitor: str) -> None:
    """Puts the bank back to its seed data, unless a run is using it right now."""
    if _LOCK.locked():
        raise Busy("A run is in progress. Reset the bank once it finishes.")
    check_visitor("reset:" + visitor)
    reset_to_seed()


def scenarios_for(capability_id: str) -> list[dict]:
    return [{"id": k, "label": label} for k, (label, only, _) in SCENARIOS.items() if only in (None, capability_id)]


class Busy(Exception):
    pass


class TooMany(Exception):
    pass


@dataclass
class Run:
    id: str
    capability_id: str
    params: dict
    scenario: str
    pace: str = "watch"
    status: str = "running"  # running | done
    events: list[dict] = field(default_factory=list)
    result: Optional[dict] = None
    screenshot: Optional[Path] = None
    frame: Optional[bytes] = None  # the latest live-view image (JPEG)
    frame_n: int = 0
    owns_lock: bool = True  # False once a newer run took over because this one timed out
    fresh: bool = True  # the bank was reset to the seed data before this run
    links: list[dict] = field(default_factory=list)  # bank pages that show what this run did
    started: float = field(default_factory=time.time)

    def say(self, text: str) -> None:
        self.events.append({"t": round(time.time() - self.started, 1), "text": redact_text(text)})

    def snapshot(self) -> dict:
        return {
            "id": self.id, "capability": self.capability_id, "scenario": self.scenario, "status": self.status,
            "events": list(self.events), "result": self.result, "has_screenshot": self.screenshot is not None,
            "frames": self.frame_n, "fresh": self.fresh, "links": self.links,
        }


_RUNS: "OrderedDict[str, Run]" = OrderedDict()
_LOCK = threading.Lock()
_active: Optional[Run] = None
_RECENT: dict[str, deque] = {}


def get_run(run_id: str) -> Optional[Run]:
    return _RUNS.get(run_id)


def check_visitor(visitor: str) -> None:
    now = time.time()
    recent = _RECENT.setdefault(visitor, deque())
    while recent and now - recent[0] > WINDOW_S:
        recent.popleft()
    if len(recent) >= RUNS_PER_VISITOR:
        raise TooMany(f"At most {RUNS_PER_VISITOR} runs per {WINDOW_S // 60} minutes. Try again shortly.")
    recent.append(now)


class _ThreadLog(logging.Handler):
    """Copies the log lines written by the run's own thread into the run's event list."""

    def __init__(self, run: Run, thread_id: int):
        super().__init__(level=logging.INFO)
        self.run, self.thread_id = run, thread_id

    def emit(self, record: logging.LogRecord) -> None:
        if record.thread == self.thread_id and record.name.startswith("replay"):
            self.run.say(record.getMessage())


def _watcher(run: Run):
    """Streams the browser's screen into run.frame: Chromium's own screencast, one JPEG per visual change."""

    def watch(page) -> None:
        cdp = page.context.new_cdp_session(page)

        def on_frame(params) -> None:
            run.frame = base64.b64decode(params["data"])
            run.frame_n += 1
            try:
                cdp.send("Page.screencastFrameAck", {"sessionId": params["sessionId"]})
            except Exception:
                pass  # the page is closing

        cdp.on("Page.screencastFrame", on_frame)
        cdp.send("Page.startScreencast", {"format": "jpeg", "quality": 70, "maxWidth": 1280, "maxHeight": 800, "everyNthFrame": 1})

    return watch


def start(entry: CatalogEntry, params: dict, scenario: str, visitor: str, pace: str = "watch", fresh: bool = True) -> Run:
    if pace not in PACES:
        raise ValueError(f"Unknown speed {pace!r}.")
    if scenario not in SCENARIOS or SCENARIOS[scenario][1] not in (None, entry.capability_id):
        raise ValueError(f"Unknown scenario {scenario!r} for {entry.capability_id}.")
    global _active
    took_over = False
    if not _LOCK.acquire(blocking=False):
        stale = _active
        if stale is None or time.time() - stale.started < RUN_TIMEOUT_S:
            raise Busy("Another run is in progress. Try again in a few seconds.")
        # The previous run is hung or frozen. Give up on it and take its place; it must not release the lock later.
        stale.owns_lock = False
        stale.result = {"kind": "hard_failure", "failure": {"message": f"The run did not finish within {RUN_TIMEOUT_S} s and was abandoned."}}
        stale.say("Abandoned: it did not finish in time.")
        stale.status = "done"
        took_over = True
    try:
        check_visitor(visitor)
    except TooMany:
        if not took_over:
            _LOCK.release()
        raise
    run = Run(id=uuid.uuid4().hex[:12], capability_id=entry.capability_id, params=params, scenario=scenario, pace=pace, fresh=fresh)
    _RUNS[run.id] = run
    _active = run
    while len(_RUNS) > KEEP_RUNS:
        _RUNS.popitem(last=False)
    threading.Thread(target=_work, args=(run, entry), daemon=True).start()
    return run


def _arm(scenario: str) -> None:
    _, _, how = SCENARIOS[scenario]
    if how == "slow":
        bank._response_delay_ms = SLOW_BACKEND_MS
    elif how:
        bank._armed_test_failure = how


def _disarm() -> None:
    bank._armed_test_failure = None
    bank._response_delay_ms = 0


def _work(run: Run, entry: CatalogEntry) -> None:
    handler = _ThreadLog(run, threading.get_ident())
    logging.getLogger().addHandler(handler)
    try:
        if run.fresh:
            reset_to_seed()
            run.say("Bank data reset to the seed values.")
        else:
            run.say("Kept the bank's current data, so earlier runs are still in it.")
        _arm(run.scenario)
        if run.scenario != "none":
            run.say(f"Scenario armed: {SCENARIOS[run.scenario][0]}.")
        replay_executor.EVIDENCE_ROOT = EVIDENCE_DIR
        # An approved copy, so the risky step runs unattended; the result lists it under unattended_risky_steps.
        artifact = load_path(entry.path).model_copy(update={"status": ArtifactStatus.APPROVED})
        run.say(f"Replaying {entry.capability_id} (version {entry.version}) in a headless browser. No model is involved.")
        result = replay_executor.replay_artifact(artifact, run.params, headless=True, slow_mo_ms=PACES[run.pace], on_page=_watcher(run))
        run.result = result.model_dump(mode="json")
        shots = sorted(Path(result.evidence_dir).glob("*.png")) if result.evidence_dir else []
        run.screenshot = shots[0] if shots else None
        run.links = bank_links(run.capability_id, run.params)
        run.say(f"Finished: {result.kind}.")
    except Exception as e:  # the demo page should show a failure, not hang on "running"
        logger.exception("demo run failed run_id=%s", run.id)
        run.result = {"kind": "hard_failure", "failure": {"message": f"{type(e).__name__}: {e}"}}
        run.say(f"The run could not complete: {type(e).__name__}.")
    finally:
        if _active is run:  # a run that was taken over must not clear the newer run's scenario
            _disarm()
        logging.getLogger().removeHandler(handler)
        if run.owns_lock:
            run.status = "done"
            _LOCK.release()
