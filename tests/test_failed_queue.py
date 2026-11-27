"""The failed-request queue, through the real CLI and the mock bank: a hard failure is kept until a person deals with
it, a retry never repeats something that may already have happened, and business outcomes are not failures."""

from __future__ import annotations

import urllib.request

from typer.testing import CliRunner

import cli
import failed_queue
from tests.conftest import ledger, load_capability, mock_data

SUBACCOUNT = ["--param", "member_id=20001", "--param", "account_type=Savings", "--param", "initial_deposit=50"]
TRANSFER = ["--param", "from_member_id=10001", "--param", "from_account_type=checking", "--param", "to_member_id=20001",
            "--param", "to_account_type=checking", "--param", "amount=5"]


def _cli(*args):
    return CliRunner().invoke(cli.app, list(args))


def _subaccounts(member_id: str) -> list:
    return [s for s in mock_data.SUBACCOUNTS.get(member_id, []) if s.get("source") != "seed"]


def test_a_failure_before_anything_changed_is_queued_retried_once_and_resolved(base_url, tmp_path):
    """The session-renewal page is undeclared, so step 5 fails before the risky step: queued, safe to retry. The
    reviewer then restores the declared recovery, and a retry from the queue succeeds and closes the entry."""
    good = load_capability("open-member-subaccount", "1.0.0", base_url)
    path = tmp_path / "open-member-subaccount@1.0.0.json"
    path.write_text(good.model_copy(update={"recoverable_conditions": []}).model_dump_json())

    failed = _cli("replay", "--artifact-path", str(path), *SUBACCOUNT)
    assert failed.exit_code == 1 and "Queued as failed request" in failed.output
    [entry] = failed_queue.load()
    assert entry.status == "pending" and entry.kind == "replay" and entry.failed_step == 5
    assert entry.may_have_taken_effect is False and entry.params["member_id"] == "20001"
    assert entry.id in _cli("queue", "list").output

    path.write_text(good.model_dump_json())  # the fix: the declared recovery is back
    retried = _cli("queue", "retry", entry.id)
    assert retried.exit_code == 0 and "now resolved" in retried.output
    entry = failed_queue.get(entry.id)
    assert [e.action for e in entry.history] == ["queued", "retried", "resolved"]
    assert len(_subaccounts("20001")) == 1  # the failed attempt wrote nothing, the retry wrote one
    assert _cli("queue", "retry", entry.id).exit_code == 2  # a closed entry is never run again
    assert "No open entries." in _cli("queue", "list").output


def test_a_failure_that_may_have_taken_effect_is_never_retried_until_a_person_says_it_did_not(base_url, tmp_path):
    """The confirm click is sent and the write commits, but the page loads late, and this copy has no commit check.
    The queue refuses a retry; a note alone is not enough; the person checks the ledger and resolves it instead."""
    artifact = load_capability("transfer-funds", "1.0.0", base_url).model_copy(update={"commit_verification": None})
    path = tmp_path / "transfer-funds@1.0.0.json"
    path.write_text(artifact.model_dump_json())
    urllib.request.urlopen(urllib.request.Request(
        f"{base_url}/__test__/arm_failure", data=b"scenario=slow_page_after_commit", method="POST"), timeout=2)

    failed = _cli("replay", "--artifact-path", str(path), *TRANSFER)
    assert failed.exit_code == 1
    [entry] = failed_queue.load()
    assert entry.may_have_taken_effect is True and "MAY HAVE TAKEN EFFECT" in _cli("queue", "list").output

    refused = _cli("queue", "retry", entry.id)
    assert refused.exit_code == 2 and "may already have taken effect" in refused.output
    _cli("queue", "verify", entry.id, "--note", "looked at it")
    assert _cli("queue", "retry", entry.id).exit_code == 2  # verified, but nobody said it did not commit

    assert _cli("queue", "resolve", entry.id, "--note", "ledger shows TXF row with this run id; it went through").exit_code == 0
    assert failed_queue.get(entry.id).status == "resolved"
    assert len(ledger("10001") + ledger("20001")) == 2  # one transfer: the queue never sent it again


def test_a_business_outcome_is_an_answer_not_a_failed_request(base_url, tmp_path):
    path = tmp_path / "transfer-funds@1.0.0.json"
    path.write_text(load_capability("transfer-funds", "1.0.0", base_url).model_dump_json())
    result = _cli("replay", "--artifact-path", str(path), *[a.replace("from_member_id=10001", "from_member_id=99999") for a in TRANSFER])
    assert result.exit_code == 0 and '"business_outcome"' in result.output
    assert failed_queue.load() == []


def test_redacted_values_discovery_entries_dismiss_and_remove(monkeypatch):
    """Unit-level: what the queue stores and refuses, without a browser."""
    from replay.outcomes import FailureDetail, ReplayResult

    result = ReplayResult(
        kind="hard_failure", capability_id="c", version="1.0.0", run_id="r1", evidence_dir="e",
        failure=FailureDetail(step_index=2, action="fill", expected="x", observed="y", message="no field"),
    )
    entry = failed_queue.add_replay_failure(result, "a.json", {"password": "hunter2", "member_id": "10001"})
    assert entry.params == {"password": "[REDACTED]", "member_id": "10001"}  # never stored in the clear
    assert any("redacted" in p for p in failed_queue.retry_problems(entry, {}))
    assert failed_queue.retry_problems(entry, {"password": "x"}) == []

    discovery = failed_queue.add_discovery_failure("Book a flight", "https://example.com", "d1", "give_up", "blocked", "ev")
    assert any("only a replay" in p for p in failed_queue.retry_problems(discovery, {}))
    failed_queue.close(discovery.id, "dismissed", "out of scope")
    assert failed_queue.get(discovery.id).status == "dismissed"

    assert _cli("queue", "remove", entry.id, "--yes").exit_code == 0
    assert [e.id for e in failed_queue.load()] == [discovery.id]
