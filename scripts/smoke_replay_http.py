#!/usr/bin/env python3
"""HTTP smoke trial for the post-mortem replay ("复盘") workflow.

Start the server first, for example:
    SCHEDULER_BACKGROUND=0 SAVE_DELAY_TICKS=2 STEPS_PER_TICK=1 \
    PORT=5000 python app.py

Then run:
    python scripts/smoke_replay_http.py
"""

from __future__ import annotations

import json
import os
import time
import urllib.error
import urllib.request

BASE = os.environ.get("TRIAL_BASE", "http://127.0.0.1:5000")


def request(method: str, path: str, payload=None, allow_error: bool = False):
    data = None
    headers = {}
    if payload is not None:
        data = json.dumps(payload).encode()
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(BASE + path, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=5) as resp:
            return resp.status, json.loads(resp.read().decode())
    except urllib.error.HTTPError as exc:
        if not allow_error:
            raise
        body = exc.read().decode()
        try:
            return exc.code, json.loads(body)
        except json.JSONDecodeError:
            return exc.code, {"html": body}


def wait_ready() -> None:
    last = None
    for _ in range(50):
        try:
            request("GET", "/healthz")
            return
        except Exception as exc:  # noqa: BLE001 - retry until server starts
            last = exc
            time.sleep(0.1)
    raise RuntimeError(f"server not ready at {BASE}: {last}")


def job(state, job_id):
    return next(j for j in state["jobs"] if j["id"] == job_id)


def main() -> None:
    wait_ready()
    request("POST", "/api/reset", {})

    # ---- Scenario A: pending saves at the scene -------------------------
    # Both nodes checkpointing for a dual, node-1 receipts withheld. With
    # SAVE_DELAY_TICKS=2 the saves are still pending inside the scene.
    a = request("POST", "/api/jobs", {"kind": "single", "pausable": True, "target_steps": 0})[1]["job"]["id"]
    b = request("POST", "/api/jobs", {"kind": "single", "pausable": True, "target_steps": 0})[1]["job"]["id"]
    request("POST", "/api/tick", {"count": 2})
    request("POST", "/api/nodes/node-1/hold", {"hold": True})
    dual = request("POST", "/api/jobs", {"kind": "dual", "target_steps": 0})[1]["job"]["id"]
    request("POST", "/api/tick", {"count": 1})
    state = request("GET", "/api/state")[1]["state"]
    scene_tick = state["tick"]
    round_id = state["round_id"]
    assert [s["tick"] for s in state["scenes"]][0] == scene_tick
    assert all(n["pending"] is not None for n in state["nodes"])
    print("[scene]", "tick", scene_tick, "both saves pending, no receipts yet")

    status, body = request("POST", "/api/replays", {"round_id": round_id, "tick": scene_tick})
    assert status == 200 and body["ok"], body
    replay_id = body["replay_id"]
    print("[replay-open]", replay_id, body["meta"]["source_label"])

    # Pending saves fire on replay ticks according to the remaining ticks.
    request("POST", f"/api/replays/{replay_id}/tick", {"count": 2})
    rep_state = request("GET", f"/api/replays/{replay_id}")[1]["state"]
    receipts = sorted(
        (r["status"], r["node_id"]) for r in rep_state["receipts"]
    )
    assert receipts == [("applied", "node-2"), ("held", "node-1")], receipts
    held_id = next(r["id"] for r in rep_state["receipts"] if r["status"] == "held")
    print("[replay-tick] receipts materialized:", receipts)

    # Releasing the held receipt inside the replay starts the dual there.
    rel = request("POST", f"/api/replays/{replay_id}/receipts/{held_id}/release", {})[1]
    assert rel["receipt"]["status"] == "applied"
    rep_state = request("GET", f"/api/replays/{replay_id}")[1]["state"]
    assert job(rep_state, dual)["status"] == "running"
    print("[replay-release] dual now:", job(rep_state, dual)["status"])

    # Live scheduler is completely untouched: saves still pending, no receipts.
    live = request("GET", "/api/state")[1]["state"]
    assert job(live, dual)["status"] == "preparing"
    assert all(n["pending"] is not None for n in live["nodes"])
    assert live["tick"] == scene_tick
    print("[live-untouched] dual still preparing at tick", live["tick"])

    # ---- Scenario B: restart, then simulate a save failure --------------
    request("POST", f"/api/replays/{replay_id}/restart", {})
    rep_state = request("GET", f"/api/replays/{replay_id}")[1]["state"]
    assert rep_state["tick"] == scene_tick
    assert all(n["pending"] is not None for n in rep_state["nodes"])
    print("[replay-restart] back to source tick", scene_tick)

    request("POST", f"/api/replays/{replay_id}/nodes/node-2/fail-save", {"enabled": True})
    request("POST", f"/api/replays/{replay_id}/tick", {"count": 2})
    rep_state = request("GET", f"/api/replays/{replay_id}")[1]["state"]
    assert job(rep_state, dual)["status"] == "start_failed"
    print("[replay-fail-save] dual:", job(rep_state, dual)["status"], "|", job(rep_state, dual)["error"])
    assert job(rep_state, a)["status"] == "running"
    assert job(rep_state, b)["status"] == "running"

    # ---- Scenario C: held receipt survives even after live catches up ----
    request("POST", f"/api/replays/{replay_id}/restart", {})
    request("POST", "/api/tick", {"count": 2})  # live saves now complete
    live = request("GET", "/api/state")[1]["state"]
    live_held = next(r for r in live["receipts"] if r["status"] == "held")
    request("POST", f"/api/receipts/{live_held['id']}/release", {})
    live = request("GET", "/api/state")[1]["state"]
    assert job(live, dual)["status"] == "running"
    print("[live-caught-up] live dual running after its own release")

    # The replay still owns its independent held receipt and can release it.
    request("POST", f"/api/replays/{replay_id}/tick", {"count": 2})
    rep_state = request("GET", f"/api/replays/{replay_id}")[1]["state"]
    replay_held = [r for r in rep_state["receipts"] if r["status"] == "held"]
    assert len(replay_held) == 1
    request("POST", f"/api/replays/{replay_id}/receipts/{replay_held[0]['id']}/release", {})
    rep_state = request("GET", f"/api/replays/{replay_id}")[1]["state"]
    assert job(rep_state, dual)["status"] == "running"
    print("[replay-still-held] independent receipt released despite live processing")

    # ---- Scenario D: reset expires old entries, replay survives ---------
    request("POST", "/api/reset", {})
    request("POST", "/api/tick", {"count": scene_tick})
    status, body = request(
        "POST", "/api/replays", {"round_id": round_id, "tick": scene_tick}, allow_error=True
    )
    assert status == 410 and body["expired"] is True
    print("[expired-old-round] 410:", body["error"][:30], "...")

    still = request("GET", f"/api/replays/{replay_id}")[1]
    assert still["meta"]["source_tick"] == scene_tick
    print("[replay-survives-reset]", replay_id, "still usable at tick", still["state"]["tick"])

    # An evicted tick of the current round also expires (only newest 20 kept).
    new_round = request("GET", "/api/state")[1]["state"]["round_id"]
    request("POST", "/api/tick", {"count": 21})
    status, body = request(
        "POST", "/api/replays", {"round_id": new_round, "tick": 1}, allow_error=True
    )
    assert status == 410 and body["expired"] is True
    print("[expired-evicted] 410:", body["error"][:24], "...")

    status, body = request("GET", "/api/replays/RP-9999", allow_error=True)
    assert status == 410
    print("[unknown-replay] 410")

    print("SMOKE_REPLAY_HTTP_OK")


if __name__ == "__main__":
    main()
