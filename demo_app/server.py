"""The hosted demo: the mock bank at "/" and a replay-only runner at "/demo", in one process on port 8000.

This module builds its own app and mounts the bank under it, so importing it never changes the bank's app (which
the tests and `uvicorn mock_app.app:app` use on their own).

Port 8000 on purpose: the saved capabilities were recorded against http://127.0.0.1:8000, so the runner's own
browser reaches the bank through that address inside the container. Replay only: no model, no API key.
"""

from __future__ import annotations

import asyncio
import ipaddress
import json
import os
import time
import urllib.request
from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, PlainTextResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel
from starlette.concurrency import run_in_threadpool

from demo_app import runner
from mock_app.app import app as bank_app
from router.catalog import build_catalog
from router.inputs import check_inputs
from router.proposer import DEFAULT_MODEL, DEFAULT_URL, OllamaProposer
from router.router import route

TARGET = "http://127.0.0.1:8000/"
PAGE = Path(__file__).parent / "templates" / "demo.html"
HOME_PAGE = Path(__file__).resolve().parent.parent / "docs" / "index.html"

app = FastAPI(title="Teller AI demo")


@app.middleware("http")
async def keep_test_hooks_private(request: Request, call_next):
    """The bank's fault-injection endpoints are for the runner on this machine only, never for the internet."""
    if request.url.path.startswith("/__test__"):
        host = request.client.host if request.client else ""
        try:
            local = ipaddress.ip_address(host).is_loopback
        except ValueError:
            local = False
        if not local:
            return PlainTextResponse("Not found", status_code=404)
    return await call_next(request)


@app.middleware("http")
async def demo_is_the_front_door(request: Request, call_next):
    """A visitor who opens the site root sees the Teller AI home page, not the mock bank. The bank stays at "/" because
    replay's own browser must find it there; replay and discovery mark every request with X-Automation-Source and still
    get it. A person can reach the bank on purpose at /?bank=1."""
    if (
        request.method == "GET" and request.url.path == "/"
        and "x-automation-source" not in request.headers and "bank" not in request.query_params
        and HOME_PAGE.exists()
    ):
        # "Live demo" on that page points at /demo on this same server.
        return HTMLResponse(HOME_PAGE.read_text().replace("__SERVED_WITH_DEMO__", "yes"))
    return await call_next(request)


def _trusted_proxy_hops() -> int:
    """How many proxies in front of this server append to X-Forwarded-For (TRUSTED_PROXY_HOPS, default 0). A bad
    value stops the server from starting rather than silently trusting or ignoring the header."""
    raw = os.environ.get("TRUSTED_PROXY_HOPS", "0").strip()
    if not raw.isdigit():
        raise ValueError(f"TRUSTED_PROXY_HOPS must be a whole number of proxies, got {raw!r}")
    return int(raw)


TRUSTED_PROXY_HOPS = _trusted_proxy_hops()


def _visitor(request: Request) -> str:
    """The caller's address, which keys the per-visitor limits. With no trusted proxy it is the connection's peer.
    Behind N trusted proxies it is the Nth X-Forwarded-For entry from the right: the entry the outermost trusted
    proxy wrote. Entries to its left come from the client and can say anything, so they are never used."""
    peer = request.client.host if request.client else "unknown"
    if TRUSTED_PROXY_HOPS == 0:
        return peer
    entries = [e.strip() for e in request.headers.get("x-forwarded-for", "").split(",") if e.strip()]
    if len(entries) < TRUSTED_PROXY_HOPS:
        return peer  # fewer entries than trusted proxies: the header did not come through them
    candidate = entries[-TRUSTED_PROXY_HOPS]
    try:
        return str(ipaddress.ip_address(candidate))
    except ValueError:
        return peer


def _proposer():
    return OllamaProposer()


_router_busy = asyncio.Lock()
_ROUTER_CHECK: dict = {"at": 0.0, "value": None}


def router_status() -> dict:
    """Is the local Llama router reachable, and does it have the model? Checked at most every 10 s."""
    now = time.monotonic()
    if _ROUTER_CHECK["value"] is not None and now - _ROUTER_CHECK["at"] < 10:
        return _ROUTER_CHECK["value"]
    try:
        with urllib.request.urlopen(f"{DEFAULT_URL.rstrip('/')}/api/tags", timeout=1.5) as response:
            names = [m.get("name", "") for m in json.loads(response.read()).get("models", [])]
        have = DEFAULT_MODEL in names or f"{DEFAULT_MODEL}:latest" in names
        value = {"available": have, "model": DEFAULT_MODEL,
                 "reason": "" if have else f"Ollama is running but the model {DEFAULT_MODEL} is not pulled."}
    except Exception:
        value = {"available": False, "model": DEFAULT_MODEL,
                 "reason": "This deployment has no Ollama, so there is no local Llama to read plain English. Run the demo on your own machine with Ollama to try it."}
    _ROUTER_CHECK.update(at=now, value=value)
    return value


@app.get("/demo/api/router")
def router_state():
    return router_status()


class RouteRequest(BaseModel):
    goal: str


@app.post("/demo/api/route")
async def route_goal(body: RouteRequest, request: Request):
    """Reads a plain-English goal with the router (Llama proposes, the validator decides). Starts nothing: the caller
    gets the capability and arguments it would run, and a person presses Run."""
    goal = " ".join(body.goal.split())[:300]
    if not goal:
        return JSONResponse({"problems": ["Type what you want done."]}, status_code=400)
    status = router_status()
    if not status["available"]:
        return JSONResponse({"problems": [status["reason"]]}, status_code=503)
    if _router_busy.locked():
        return JSONResponse({"problems": ["The router is busy with another request. Try again in a few seconds."]}, status_code=409)
    try:
        runner.check_visitor("route:" + _visitor(request))
    except runner.TooMany as e:
        return JSONResponse({"problems": [str(e)]}, status_code=429)
    async with _router_busy:
        decision = await run_in_threadpool(route, goal, TARGET, _proposer())
    return {
        "action": decision.action, "capability": decision.capability_id, "params": decision.params,
        "reason": decision.reason, "risky": decision.risky, "status": decision.status,
    }


@app.get("/healthz")
@app.get("/health")  # Cloud Run answers /healthz itself, so the public check is /health
def healthz():
    return {"ok": True}


def home_url(request: Request) -> str:
    """Where the demo's Home link goes: HOME_URL if set (for example the portfolio on GitHub Pages), otherwise this
    server's own home page at "/"."""
    return os.environ.get("HOME_URL", "").strip() or "/"


@app.get("/demo", response_class=HTMLResponse)
def demo_page(request: Request):
    return HTMLResponse(PAGE.read_text().replace("__HOME_URL__", json.dumps(home_url(request))[1:-1]))


@app.get("/demo/api/capabilities")
def capabilities():
    return [
        {
            "id": e.capability_id, "version": e.version, "description": e.description, "risky": e.risky,
            "scenarios": runner.scenarios_for(e.capability_id),
            "inputs": [
                {"name": i.name, "type": i.type, "description": i.description, "example": i.example, "choices": i.allowed_values}
                for i in e.inputs
            ],
        }
        for e in build_catalog(TARGET)
    ]


class RunRequest(BaseModel):
    capability: str
    params: dict[str, str] = {}
    scenario: str = "none"
    pace: str = "watch"
    fresh: bool = True


@app.post("/demo/api/runs")
def start_run(body: RunRequest, request: Request):
    entry = next((e for e in build_catalog(TARGET) if e.capability_id == body.capability), None)
    if entry is None:
        return JSONResponse({"problems": [f"No saved capability {body.capability!r}."]}, status_code=404)
    params, problems, notes = check_inputs(entry, {k: v.strip() for k, v in body.params.items()})
    if problems:
        return JSONResponse({"problems": problems}, status_code=400)
    try:
        run = runner.start(entry, params, body.scenario, _visitor(request), body.pace, body.fresh)
    except runner.Busy as e:
        return JSONResponse({"problems": [str(e)]}, status_code=409)
    except runner.TooMany as e:
        return JSONResponse({"problems": [str(e)]}, status_code=429)
    except ValueError as e:
        return JSONResponse({"problems": [str(e)]}, status_code=400)
    for note in notes:
        run.say(note)
    return {"id": run.id}


LONG_POLL_S = 15


@app.get("/demo/api/runs/{run_id}")
async def run_state(run_id: str, seen: int = 0):
    """Holds the request open until the run has news (or 15 s), so a request is always in flight while a replay runs.
    Cloud Run slows the CPU between requests, which would stall a run polled in short bursts."""
    run = runner.get_run(run_id)
    if run is None:
        return JSONResponse({"problems": ["Unknown run."]}, status_code=404)
    deadline = time.monotonic() + LONG_POLL_S
    while run.status != "done" and len(run.events) <= seen and time.monotonic() < deadline:
        await asyncio.sleep(0.25)
    return run.snapshot()


@app.post("/demo/api/reset")
def reset_bank_now(request: Request):
    """Puts the mock bank back to its seed data (the Reset button). Refused while a run is using it."""
    try:
        runner.reset_bank(_visitor(request))
    except runner.Busy as e:
        return JSONResponse({"problems": [str(e)]}, status_code=409)
    except runner.TooMany as e:
        return JSONResponse({"problems": [str(e)]}, status_code=429)
    return {"ok": True}


@app.get("/demo/api/runs/{run_id}/screenshot")
def run_screenshot(run_id: str):
    run = runner.get_run(run_id)
    if run is None or run.screenshot is None or not run.screenshot.exists():
        return PlainTextResponse("No screenshot", status_code=404)
    return FileResponse(run.screenshot, media_type="image/png")


@app.get("/demo/api/runs/{run_id}/stream")
async def run_stream(run_id: str):
    """The run's browser screen as motion JPEG: the page shows it in a plain <img>. Ends shortly after the run does,
    leaving the last frame on screen. The open request also keeps Cloud Run's CPU awake, like the status long-poll."""
    run = runner.get_run(run_id)
    if run is None:
        return PlainTextResponse("Unknown run", status_code=404)

    async def frames():
        sent, deadline = -1, time.monotonic() + 300
        while time.monotonic() < deadline:
            if run.frame is not None and run.frame_n != sent:
                sent = run.frame_n
                jpeg = run.frame
                yield b"--frame\r\nContent-Type: image/jpeg\r\nContent-Length: " + str(len(jpeg)).encode() + b"\r\n\r\n" + jpeg + b"\r\n"
            elif run.status == "done":
                return
            await asyncio.sleep(0.1)

    return StreamingResponse(frames(), media_type="multipart/x-mixed-replace; boundary=frame", headers={"Cache-Control": "no-store"})


if HOME_PAGE.parent.joinpath("img").is_dir():
    app.mount("/img", StaticFiles(directory=str(HOME_PAGE.parent / "img")), name="home-images")  # pictures the home page uses

# Last, so every route above wins; everything else is the bank. This app's middleware still wraps the bank's pages.
app.mount("/", bank_app)
