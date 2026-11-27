"""Interactive demo: a replay asks YOU for help, and what you decide either finishes it or puts it in the
failed-request queue, where it is verified and retried. No API key needed.

The saved sub-account capability is replayed for member 20001, whose form first shows a "session is being renewed"
page. The capability's declared recovery for that page is taken away, so replay meets a page it was never told
about, fails step 5 (before anything is written), pauses, and asks a person.

  Part 1. You fix it: click Continue on the page, then Resume Automation. Replay retries that step once and finishes.
  Part 2. Same surprise, and you end the run instead: click End Run. It becomes a hard failure in the queue.
  Part 3. The reviewer's fix (the declared recovery is put back), then `queue retry`: the entry is resolved.

Needs the mock bank running (uvicorn mock_app.app:app --port 8000). Set RECORD_VIDEO_DIR to record each browser.
Evidence goes to a temp folder; the queue entry goes to the real queue (queue/failed_requests.json, git-ignored).
"""
import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import failed_queue  # noqa: E402
import replay.executor as replay_executor  # noqa: E402
from artifact.schema import ArtifactStatus  # noqa: E402
from artifact.store import load_path  # noqa: E402

SLOW_MO_MS = int(os.environ.get("DEMO_SLOW_MO_MS", "600"))
PARAMS = {"member_id": "20001", "account_type": "Savings", "initial_deposit": "50"}


def say(text: str) -> None:
    print(f"\n>>> {text}", flush=True)


def show(result) -> None:
    print(f"    kind:        {result.kind}", flush=True)
    print(f"    outputs:     {result.outputs}", flush=True)
    print(f"    escalations: {[(e.reason, e.outcome, e.resume) for e in result.escalations]}", flush=True)
    if result.failure:
        print(f"    failure:     step {result.failure.step_index}: {result.failure.message}", flush=True)


def main() -> None:
    work = Path(tempfile.mkdtemp(prefix="failed_queue_demo_"))
    replay_executor.EVIDENCE_ROOT = work
    saved = load_path(ROOT / "artifacts" / "open-member-subaccount@1.0.0.json")
    approved = saved.model_copy(update={"status": ArtifactStatus.APPROVED, "step_timeout_ms": 3000})
    staged = approved.model_copy(update={"recoverable_conditions": []})  # the page becomes a surprise
    path = work / "open-member-subaccount@1.0.0.json"
    path.write_text(staged.model_dump_json(indent=2))

    say("PART 1. Replay meets a page it was never told about, and asks you.")
    print("    In the browser window: 1) click 'Continue' on the page and WAIT until the account form appears,\n"
          "    2) then click 'Resume Automation' on the banner. (Resume first, and the one retry meets the same page.)", flush=True)
    show(replay_executor.replay_artifact(load_path(path), PARAMS, headless=False, escalate_on_failure=True, slow_mo_ms=SLOW_MO_MS))

    say("PART 2. The same surprise. This time, end the run: click 'End Run' on the banner (not Restart).")
    result = replay_executor.replay_artifact(load_path(path), PARAMS, headless=False, escalate_on_failure=True, slow_mo_ms=SLOW_MO_MS)
    show(result)
    entry = failed_queue.add_replay_failure(result, str(path), PARAMS)
    if entry is None:
        print("    It did not fail (you resumed), so nothing was queued. Run the demo again to see the queue.", flush=True)
        return
    print(f"    Queued as {entry.id}: step {entry.failed_step}, may have taken effect: {entry.may_have_taken_effect}", flush=True)
    print(f"    equivalent: python cli.py queue show {entry.id}", flush=True)

    say("PART 3. The reviewer puts the declared recovery back, and retries the queued request once.")
    path.write_text(approved.model_dump_json(indent=2))
    problems = failed_queue.retry_problems(entry, {})
    print(f"    retry allowed: {not problems} {problems or ''}", flush=True)
    retried = replay_executor.replay_artifact(load_path(path), {**entry.params}, headless=False, slow_mo_ms=SLOW_MO_MS)
    entry = failed_queue.record_retry(entry, retried)
    show(retried)
    print(f"    queue entry {entry.id}: {entry.status}; history: {[e.action for e in entry.history]}", flush=True)
    print("    Your clicks were never recorded as steps: replay never learns from a human.", flush=True)


if __name__ == "__main__":
    main()
