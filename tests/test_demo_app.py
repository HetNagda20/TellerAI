"""The hosted demo's front door: what it refuses and what it keeps private. Replay itself is covered elsewhere."""

from __future__ import annotations

from fastapi.testclient import TestClient

from demo_app import runner
from demo_app.server import app

client = TestClient(app)


def test_the_demo_lists_the_saved_capabilities_with_scenarios_only_where_they_apply():
    caps = {c["id"]: c for c in client.get("/demo/api/capabilities").json()}
    assert "transfer-funds" in caps and "fetch-account-balance" in caps
    transfer = {s["id"] for s in caps["transfer-funds"]["scenarios"]}
    assert "session_expires_after_confirm" in transfer
    assert {s["id"] for s in caps["fetch-account-balance"]["scenarios"]} == {"none", "slow_backend"}


def test_bad_requests_are_refused_before_a_browser_opens():
    bad_number = client.post("/demo/api/runs", json={"capability": "transfer-funds", "params": {"amount": "abc"}})
    assert bad_number.status_code == 400 and any("amount" in p for p in bad_number.json()["problems"])
    assert client.post("/demo/api/runs", json={"capability": "no-such-thing"}).status_code == 404
    wrong_scenario = client.post(
        "/demo/api/runs", json={"capability": "fetch-account-balance", "params": {"member_id": "10001"}, "scenario": "session_expires_at_confirm"}
    )
    assert wrong_scenario.status_code == 400
    bad_speed = client.post("/demo/api/runs", json={"capability": "fetch-account-balance", "params": {"member_id": "10001"}, "pace": "warp"})
    assert bad_speed.status_code == 400
    assert client.get("/demo/api/runs/nope").status_code == 404


def test_the_bank_test_hooks_are_not_reachable_from_outside():
    # TestClient's caller is not a loopback address, like a visitor on the internet.
    for path, data in (("/__test__/expire_sessions", None), ("/__test__/set_delay", {"ms": "5000"}), ("/__test__/arm_failure", {"scenario": "x"})):
        assert client.post(path, data=data).status_code == 404


def test_one_visitor_is_limited_and_one_run_at_a_time(monkeypatch):
    monkeypatch.setattr(runner, "RUNS_PER_VISITOR", 2)
    runner._RECENT.clear()
    runner.check_visitor("1.2.3.4")
    runner.check_visitor("1.2.3.4")
    try:
        runner.check_visitor("1.2.3.4")
        raised = False
    except runner.TooMany:
        raised = True
    assert raised
    runner.check_visitor("5.6.7.8")  # another visitor is unaffected
    runner._RECENT.clear()


def test_replay_hands_its_page_to_a_watcher_and_a_broken_watcher_cannot_fail_the_run(base_url):
    from replay.executor import replay_artifact
    from tests.conftest import load_capability

    artifact = load_capability("fetch-account-balance", "1.0.0", base_url)
    seen = []
    watched = replay_artifact(artifact, {"member_id": "10001"}, on_page=lambda page: seen.append(page.url))
    assert watched.kind == "success" and len(seen) == 1

    def broken(page):
        raise RuntimeError("viewer crashed")

    assert replay_artifact(artifact, {"member_id": "10001"}, on_page=broken).kind == "success"


def test_the_stream_of_an_unknown_run_is_404():
    assert client.get("/demo/api/runs/nope/stream").status_code == 404


def test_plain_english_is_read_by_the_router_and_never_starts_a_run(monkeypatch):
    import demo_app.server as server
    from router.proposer import ProposerUnavailable

    goal = "Transfer $75 from member 12345 savings to member 20001 checking."
    answer = {
        "needed_capabilities": ["transfer-funds"], "capability_id": "transfer-funds", "covers_whole_request": True,
        "args": {"from_member_id": "12345", "from_account_type": "savings", "to_member_id": "20001", "to_account_type": "checking", "amount": "75"},
    }

    class Model:
        def propose(self, goal, entries):
            return answer

    class Down:
        def propose(self, goal, entries):
            raise ProposerUnavailable("no model")

    monkeypatch.setattr(server, "router_status", lambda: {"available": True, "model": "x", "reason": ""})
    monkeypatch.setattr(server, "_proposer", lambda: Model())
    runner._RECENT.clear()
    seen = len(runner._RUNS)
    chosen = client.post("/demo/api/route", json={"goal": goal}).json()
    assert chosen["action"] == "replay" and chosen["capability"] == "transfer-funds"
    assert chosen["params"]["amount"] == "75" and chosen["params"]["from_account_type"] == "Savings"  # the page's own spelling
    assert len(runner._RUNS) == seen  # interpreting starts nothing

    # a value the request never states is refused by the validator, whatever the model says
    answer["args"]["amount"] = "9999"
    assert client.post("/demo/api/route", json={"goal": goal}).json()["action"] == "discover"

    monkeypatch.setattr(server, "_proposer", lambda: Down())
    assert client.post("/demo/api/route", json={"goal": goal}).json()["action"] == "discover"

    monkeypatch.setattr(server, "router_status", lambda: {"available": False, "model": "x", "reason": "no Ollama here"})
    refused = client.post("/demo/api/route", json={"goal": goal})
    assert refused.status_code == 503 and "no Ollama here" in refused.json()["problems"][0]
    assert client.post("/demo/api/route", json={"goal": "  "}).status_code == 400
    runner._RECENT.clear()


def test_the_demo_page_links_home_when_told_where_home_is(monkeypatch):
    monkeypatch.setenv("HOME_URL", "https://example.com/TellerAI/")
    page = client.get("/demo").text
    assert 'const HOME_URL = "https://example.com/TellerAI/";' in page and "__HOME_URL__" not in page
    monkeypatch.delenv("HOME_URL")
    assert 'const HOME_URL = "/";' in client.get("/demo").text  # no setting: the home page this server serves at /


def test_container_chromium_flags_come_from_the_environment(monkeypatch):
    import replay.executor as replay_executor

    monkeypatch.delenv("CHROMIUM_EXTRA_ARGS", raising=False)
    assert replay_executor._extra_launch_args() == []
    monkeypatch.setenv("CHROMIUM_EXTRA_ARGS", "--disable-dev-shm-usage --foo")
    assert replay_executor._extra_launch_args() == ["--disable-dev-shm-usage", "--foo"]


def test_the_site_root_is_the_home_page_for_visitors_and_the_bank_for_automation():
    visitor = client.get("/", follow_redirects=False)
    assert visitor.status_code == 200 and "Teach an agent a legacy bank screen" in visitor.text
    assert 'const WITH_DEMO = "yes" === "yes"' in visitor.text  # served with the demo, so "Live demo" points at /demo
    assert client.get("/img/replay-success.png").status_code == 200  # the picture the page shows
    replay = client.get("/", headers={"X-Automation-Source": "replay"}, follow_redirects=False)
    assert replay.status_code == 200 and "Servicing Console" in replay.text  # the page replay was recorded against
    assert "Servicing Console" in client.get("/?bank=1").text  # a person can still open the bank
    assert client.get("/demo").status_code == 200



def test_a_hung_run_cannot_lock_everyone_out(monkeypatch):
    import time

    from router.catalog import build_catalog

    entry = next(e for e in build_catalog("http://127.0.0.1:8000/") if e.capability_id == "fetch-account-balance")
    monkeypatch.setattr(runner, "_work", lambda run, entry: None)  # no browser: only the lock logic is under test
    runner._RECENT.clear()
    assert runner._LOCK.acquire(blocking=False)  # a run that holds the lock
    stale = runner.Run(id="stale", capability_id="x", params={}, scenario="none", started=time.time() - runner.RUN_TIMEOUT_S - 1)
    runner._active = stale
    try:
        new = runner.start(entry, {"member_id": "10001"}, "none", "9.9.9.9", "fast")
        assert stale.status == "done" and stale.result["kind"] == "hard_failure" and stale.owns_lock is False
        assert new.owns_lock and runner._LOCK.locked()
        # a run that is still young is not taken over
        runner._active = runner.Run(id="young", capability_id="x", params={}, scenario="none")
        try:
            runner.start(entry, {"member_id": "10001"}, "none", "9.9.9.9", "fast")
            blocked = False
        except runner.Busy:
            blocked = True
        assert blocked
    finally:
        runner._LOCK.release()
        runner._active = None
        runner._RECENT.clear()


def test_a_run_points_at_the_bank_pages_it_changed_and_never_at_a_made_up_path():
    transfer = {"from_member_id": "12345", "to_member_id": "20001"}
    urls = [l["url"] for l in runner.bank_links("transfer-funds", transfer)]
    assert urls == ["/member/12345/transactions", "/member/20001/transactions", "/member/12345"]
    assert [l["url"] for l in runner.bank_links("create-auto-loan-for", {"member_id": "20001"})] == ["/member/20001/loans"]
    assert [l["url"] for l in runner.bank_links("open-member-subaccount", {"member_id": "10001"})] == ["/member/10001"]
    # a value that is not a plain member number never becomes part of a link
    assert runner.bank_links("fetch-account-balance", {"member_id": "../../etc"}) == []
    assert runner.bank_links("something-else", {}) == []


def test_the_bank_resets_on_request_and_a_run_can_keep_earlier_data(monkeypatch):
    import mock_app.data as mock_data

    seed_balance = mock_data.MEMBERS["10001"]["checking_balance"]
    mock_data.MEMBERS["10001"]["checking_balance"] = 1.23
    runner._RECENT.clear()
    assert client.post("/demo/api/reset").json() == {"ok": True}
    assert mock_data.MEMBERS["10001"]["checking_balance"] == seed_balance

    from router.catalog import build_catalog

    entry = next(e for e in build_catalog("http://127.0.0.1:8000/") if e.capability_id == "fetch-account-balance")
    monkeypatch.setattr(runner, "_work", lambda run, entry: None)
    kept = runner.start(entry, {"member_id": "10001"}, "none", "7.7.7.7", "fast", fresh=False)
    assert kept.fresh is False
    runner._LOCK.release()
    assert client.post("/demo/api/reset").status_code == 200  # free again once no run holds the bank
    runner._active = None
    runner._RECENT.clear()


def test_the_window_switch_is_off_by_default_and_maximizes_when_asked(monkeypatch):
    from handoff import window

    class Browser:
        def new_page(self, **kwargs):
            return kwargs

    monkeypatch.delenv("BROWSER_WINDOW", raising=False)
    monkeypatch.delenv("RECORD_VIDEO_DIR", raising=False)
    assert window.window_args() == [] and window.new_page(Browser()) == {"service_workers": "block"}  # the usual fixed-size page
    monkeypatch.setenv("BROWSER_WINDOW", "maximized")
    assert window.window_args() == ["--start-maximized"] and window.new_page(Browser()) == {"no_viewport": True, "service_workers": "block"}
    monkeypatch.setenv("RECORD_VIDEO_DIR", "/tmp/videos")  # recording is opt-in too
    assert window.new_page(Browser())["record_video_dir"] == "/tmp/videos"


def test_the_visitor_limit_trusts_only_the_proxies_it_is_told_about(monkeypatch):
    """A client can put anything in X-Forwarded-For. With no trusted proxy it is ignored; behind one, only the entry
    that proxy appended (the last) is used, so a spoofed first entry cannot dodge the per-visitor limit."""
    import pytest
    from starlette.requests import Request

    import demo_app.server as server

    def visitor(forwarded: str) -> str:
        headers = [(b"x-forwarded-for", forwarded.encode())] if forwarded else []
        return server._visitor(Request({"type": "http", "headers": headers, "client": ("10.0.0.9", 1234)}))

    monkeypatch.setattr(server, "TRUSTED_PROXY_HOPS", 0)
    assert visitor("6.6.6.6") == "10.0.0.9"
    monkeypatch.setattr(server, "TRUSTED_PROXY_HOPS", 1)
    assert visitor("6.6.6.6, 203.0.113.7") == "203.0.113.7"  # the spoofed first entry is never the key
    assert visitor("") == "10.0.0.9" and visitor("not-an-ip") == "10.0.0.9"
    monkeypatch.setattr(server, "TRUSTED_PROXY_HOPS", 2)
    assert visitor("203.0.113.7") == "10.0.0.9"  # fewer entries than proxies: not trusted

    monkeypatch.setenv("TRUSTED_PROXY_HOPS", "one")
    with pytest.raises(ValueError):
        server._trusted_proxy_hops()
