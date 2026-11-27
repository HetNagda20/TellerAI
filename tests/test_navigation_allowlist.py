"""The navigation allowlist, enforced on the browser context in both phases. Origin A is allowed, origin B is not;
every test counts the requests B actually received, not just what replay or discovery reports."""

from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest
from playwright.sync_api import sync_playwright

import guardrails.allowlist
import replay.executor as replay_executor
from agent.executor import Executor
from artifact.schema import (
    ActionType, Artifact, Checkpoint, CheckpointKind, CommitVerification, LocatorCandidate, LocatorStrategy, Step, Target, TargetApp,
)
from guardrails.allowlist import Allowlist, guard_navigation
from handoff.session import HandoffSession
from replay.executor import replay_artifact


@pytest.fixture
def origins(monkeypatch, tmp_path):
    hits: list[str] = []

    def handler(name: str):
        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_GET(self):
                hits.append(f"{name}{self.path}")
                if self.path == "/redirect":
                    self.send_response(302)
                    self.send_header("Location", f"{servers['B']}/landed")
                    self.end_headers()
                    return
                body = {
                    "/link": f'<a id="out" href="{servers["B"]}/clicked">out</a>',
                    "/frame": f'<iframe src="{servers["B"]}/framed"></iframe>',
                    "/redirect-link": '<a id="out" href="/redirect">out</a>',
                    "/landed": "run-a1 is listed here",
                }.get(self.path, "ok")
                self.send_response(200)
                self.send_header("Content-Type", "text/html")
                self.end_headers()
                self.wfile.write(body.encode())

        return H

    servers: dict[str, str] = {}
    running = []
    for name in ("A", "B"):
        srv = ThreadingHTTPServer(("127.0.0.1", 0), handler(name))
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        servers[name] = f"http://127.0.0.1:{srv.server_port}"
        running.append(srv)
    config = json.loads(guardrails.allowlist.CONFIG_PATH.read_text())
    config["allowed_origins"].append(servers["A"])
    (tmp_path / "allow.json").write_text(json.dumps(config))
    monkeypatch.setattr(guardrails.allowlist, "CONFIG_PATH", tmp_path / "allow.json")
    yield servers, hits
    for srv in running:
        srv.shutdown()


def _b_hits(hits):
    return [h for h in hits if h.startswith("B")]


def test_the_guard_blocks_links_frames_and_gotos_and_records_redirects_it_cannot_stop(origins):
    servers, hits = origins
    with sync_playwright() as pw:
        browser = pw.chromium.launch(headless=True)
        context = browser.new_context()
        page = context.new_page()
        disallowed = guard_navigation(context, Allowlist.load())

        throwaway = context.new_page()  # Chromium then shows its own error page there, which would race the next goto
        with pytest.raises(Exception):
            throwaway.goto(servers["B"] + "/direct")
        page.goto(servers["A"] + "/link")
        page.click("#out")
        page.goto(servers["A"] + "/frame")
        page.wait_for_timeout(300)
        assert _b_hits(hits) == []  # nothing reached B
        assert [u.replace(servers["B"], "B") for u in disallowed] == ["B/direct", "B/clicked", "B/framed"]

        # An HTTP redirect's second hop is not routed by Playwright: it reaches B, and is recorded.
        page.goto(servers["A"] + "/redirect")
        browser.close()
    assert _b_hits(hits) == ["B/landed"]
    assert disallowed[-1] == servers["B"] + "/landed"


def _artifact(servers, steps, commit_verification=None) -> Artifact:
    return Artifact(
        capability_id="nav-test", description="Navigation test.", goal_template="n/a", created_from_run_id="t",
        target_app=TargetApp(app_id="nav-test", base_url=servers["A"], entry_path="/"), inputs=[], outputs=[], steps=steps,
        final_checkpoint=Checkpoint(kind=CheckpointKind.TEXT_CONTAINS, value="never"), commit_verification=commit_verification,
    )


def _click_out(index: int) -> Step:
    return Step(index=index, action=ActionType.CLICK, description="out",
                target=Target(candidates=[LocatorCandidate(strategy=LocatorStrategy.CSS_PATH, value={"css": "#out"})]))


@pytest.mark.parametrize("page_path", ["/link", "/redirect-link"])
def test_a_replayed_click_that_leaves_the_allowlist_fails_the_step(origins, page_path):
    servers, hits = origins
    steps = [Step(index=0, action=ActionType.NAVIGATE, description="open", value_template=servers["A"] + page_path), _click_out(1)]
    result = replay_artifact(_artifact(servers, steps), {}, headless=True)
    assert result.kind == "hard_failure" and result.failure.step_index == 1
    assert "allowlist" in result.failure.message
    assert _b_hits(hits) == ([] if page_path == "/link" else ["B/landed"])  # a redirect hop is detected, not prevented


def test_a_commit_check_never_reads_evidence_from_outside_the_allowlist(origins):
    """Off-allowlist URL: never visited. Allowed URL that redirects off it: whatever that page says is not evidence."""
    servers, hits = origins
    detect = Checkpoint(kind=CheckpointKind.TEXT_CONTAINS, value="run-a1")
    with sync_playwright() as pw:
        browser = pw.chromium.launch(headless=True)
        page = browser.new_page()
        for template in (servers["B"] + "/landed", servers["A"] + "/redirect"):
            verification = CommitVerification(navigate_template=template, detect=detect, description="t", absence_is_authoritative=True)
            assert replay_executor._verify_commit(page, _artifact(servers, [], verification), {}) is None
        browser.close()
    assert _b_hits(hits) == ["B/landed"]  # only the redirect hop, and its page was not trusted


def test_a_discovery_click_that_leaves_the_allowlist_is_reported_as_blocked(origins, tmp_path):
    servers, hits = origins
    with sync_playwright() as pw:
        browser = pw.chromium.launch(headless=True)
        page = browser.new_page()
        handoff = HandoffSession(page=page, run_id="nav", evidence_dir=Path(tmp_path), operator=None)
        ex = Executor(page=page, allowlist=Allowlist.load(), handoff=handoff, goal="n/a", evidence_dir=Path(tmp_path))
        assert ex.navigate(servers["A"] + "/link", rationale="start")["ok"] is True
        ref = next(e.ref for e in ex.current_snapshot.elements if e.role == "link")
        result = ex.click(ref, rationale="leave")
        browser.close()
    assert result["ok"] is False and "allowlist" in result["error"]
    assert _b_hits(hits) == []
