"""Flask entry point for the two-node training scheduler demo."""

from __future__ import annotations

import logging
import os
import threading
from typing import Any

from flask import Flask, jsonify, redirect, render_template, request, url_for

from scheduler_core import ReplayExpired, ReplayManager, Scheduler


def _as_bool(source: Any, key: str, default: bool = False) -> bool:
    if key not in source:
        return default
    value = source.get(key)
    if isinstance(value, bool):
        return value
    return str(value).strip().lower() in {"1", "true", "on", "yes", "y"}


def _parse_submission(data: Any) -> dict[str, Any]:
    kind = str(data.get("kind", "single")).strip().lower()
    if kind in {"dual", "double", "2", "two"}:
        kind = "dual"
    else:
        kind = "single"

    if "non_pausable" in data:
        pausable = not _as_bool(data, "non_pausable", False)
    elif "pausable" in data:
        pausable = _as_bool(data, "pausable", True)
    else:
        pausable = True

    try:
        target_steps = int(data.get("target_steps", 60))
    except (TypeError, ValueError):
        target_steps = 60

    return {"kind": kind, "pausable": pausable, "target_steps": target_steps}


def create_app(start_background: bool | None = None) -> Flask:
    app = Flask(__name__)
    app.config["JSON_AS_ASCII"] = False

    tick_seconds = float(os.environ.get("TICK_SECONDS", "1.5"))
    scheduler = Scheduler(
        steps_per_tick=int(os.environ.get("STEPS_PER_TICK", "3")),
        save_delay_ticks=int(os.environ.get("SAVE_DELAY_TICKS", "2")),
    )
    app.extensions["scheduler"] = scheduler
    replay_manager = ReplayManager()
    app.extensions["replay_manager"] = replay_manager

    if start_background is None:
        start_background = os.environ.get("SCHEDULER_BACKGROUND", "1") != "0"

    stop_event: threading.Event | None = None
    if start_background:
        stop_event = threading.Event()

        def worker() -> None:
            assert stop_event is not None
            while not stop_event.wait(tick_seconds):
                try:
                    scheduler.tick()
                except Exception:  # pragma: no cover - demo resilience
                    logging.exception("scheduler tick failed")

        thread = threading.Thread(target=worker, name="scheduler-worker", daemon=True)
        thread.start()

    def is_api_request() -> bool:
        return request.path.startswith("/api/") or request.is_json

    def respond(action: str, payload: Any = None, status: int = 200):
        if is_api_request():
            body: dict[str, Any] = {"ok": status < 400, "action": action}
            if isinstance(payload, dict):
                body.update(payload)
            elif payload is not None:
                body["result"] = payload
            return jsonify(body), status
        return redirect(url_for("index"))

    def error_response(message: str, status: int = 400):
        app.logger.warning(message)
        if is_api_request():
            return jsonify({"ok": False, "error": message}), status
        return redirect(url_for("index", error=message))

    @app.get("/")
    def index():
        snapshot = scheduler.snapshot()
        return render_template(
            "index.html",
            state=snapshot,
            tick_seconds=tick_seconds,
            error=request.args.get("error"),
            open_replays=replay_manager.list_meta(),
        )

    @app.get("/healthz")
    def healthz():
        return jsonify({"ok": True, "tick": scheduler.tick_count})

    @app.get("/api/state")
    def api_state():
        return jsonify({"ok": True, "state": scheduler.snapshot()})

    @app.post("/api/tick")
    def api_tick():
        data = request.get_json(silent=True) or request.form
        try:
            count = int(data.get("count", request.args.get("count", 1)))
        except (TypeError, ValueError):
            count = 1
        scheduler.tick(count)
        return jsonify({"ok": True, "state": scheduler.snapshot()})

    @app.post("/api/jobs")
    @app.post("/jobs")
    def submit_job():
        data = request.get_json(silent=True) or request.form
        try:
            parsed = _parse_submission(data)
            job = scheduler.submit_job(**parsed)
        except (ValueError, TypeError) as exc:
            return error_response(str(exc))
        return respond("submit_job", {"job": job})

    @app.post("/api/jobs/<job_id>/end")
    @app.post("/jobs/<job_id>/end")
    def end_job(job_id: str):
        try:
            job = scheduler.end_job(job_id)
        except KeyError as exc:
            return error_response(str(exc), 404)
        return respond("end_job", {"job": job})

    @app.post("/api/nodes/<node_id>/hold")
    @app.post("/nodes/<node_id>/hold")
    def hold_node(node_id: str):
        data = request.get_json(silent=True) or request.form
        hold = _as_bool(data, "hold", not _as_bool(data, "release", False))
        try:
            node = scheduler.set_hold_receipts(node_id, hold)
        except KeyError as exc:
            return error_response(str(exc), 404)
        return respond("hold_node", {"node": node})

    @app.post("/api/nodes/<node_id>/fail-save")
    @app.post("/nodes/<node_id>/fail-save")
    def fail_save(node_id: str):
        data = request.get_json(silent=True) or request.form
        enabled = _as_bool(data, "enabled", True)
        try:
            node = scheduler.simulate_save_failure(node_id, enabled)
        except KeyError as exc:
            return error_response(str(exc), 404)
        return respond("fail_save", {"node": node})

    @app.post("/api/nodes/<node_id>/release-receipts")
    @app.post("/nodes/<node_id>/release-receipts")
    def release_node_receipts(node_id: str):
        data = request.get_json(silent=True) or request.form
        unhold = _as_bool(data, "unhold", False)
        try:
            receipts = scheduler.release_node_receipts(node_id, unhold=unhold)
        except KeyError as exc:
            return error_response(str(exc), 404)
        return respond("release_receipts", {"receipts": receipts})

    @app.post("/api/receipts/<receipt_id>/release")
    @app.post("/receipts/<receipt_id>/release")
    def release_receipt(receipt_id: str):
        try:
            receipt = scheduler.release_receipt(receipt_id)
        except KeyError as exc:
            return error_response(str(exc), 404)
        return respond("release_receipt", {"receipt": receipt})

    @app.post("/api/reset")
    @app.post("/reset")
    def reset():
        scheduler.reset()
        return respond("reset")

    # ------------------------------------------------------------------
    # Post-mortem replay ("复盘") — every action runs on an independent
    # Scheduler copy; the live scheduler is never touched by these routes.
    # ------------------------------------------------------------------
    def replay_expired(exc: ReplayExpired):
        if is_api_request():
            return jsonify({"ok": False, "error": str(exc), "expired": True}), 410
        return (
            render_template("replay_expired.html", message=str(exc)),
            410,
        )

    @app.post("/api/replays")
    @app.post("/replays")
    def start_replay():
        data = request.get_json(silent=True) or request.form
        round_id = str(data.get("round_id", "")).strip()
        try:
            tick = int(data.get("tick", 0))
        except (TypeError, ValueError):
            return error_response("复盘入口缺少有效的拍号")
        try:
            scene = scheduler.find_scene(round_id, tick)
            session = replay_manager.start(scene)
        except ReplayExpired as exc:
            return replay_expired(exc)
        if is_api_request():
            return jsonify(
                {
                    "ok": True,
                    "action": "start_replay",
                    "replay_id": session.id,
                    "meta": session.meta(),
                }
            )
        return redirect(url_for("replay_page", replay_id=session.id))

    @app.get("/api/replays")
    def list_replays():
        return jsonify({"ok": True, "replays": replay_manager.list_meta()})

    @app.get("/api/replays/<replay_id>")
    def api_replay_state(replay_id: str):
        try:
            session = replay_manager.get(replay_id)
        except ReplayExpired as exc:
            return replay_expired(exc)
        return jsonify(
            {
                "ok": True,
                "meta": session.meta(),
                "state": session.replay.snapshot(),
            }
        )

    @app.get("/replays/<replay_id>")
    def replay_page(replay_id: str):
        try:
            session = replay_manager.get(replay_id)
        except ReplayExpired as exc:
            return render_template("replay_expired.html", message=str(exc)), 410
        return render_template(
            "replay.html",
            replay_id=replay_id,
            meta=session.meta(),
            state=session.replay.snapshot(),
        )

    def _replay_session_or_response(replay_id: str):
        try:
            return replay_manager.get(replay_id), None
        except ReplayExpired as exc:
            return None, replay_expired(exc)

    def _replay_error(replay_id: str, message: str, status: int = 400):
        if is_api_request():
            return jsonify({"ok": False, "error": message}), status
        return redirect(url_for("replay_page", replay_id=replay_id, error=message))

    @app.post("/api/replays/<replay_id>/restart")
    @app.post("/replays/<replay_id>/restart")
    def restart_replay(replay_id: str):
        session, response = _replay_session_or_response(replay_id)
        if response is not None:
            return response
        replay_manager.restart(replay_id)
        if is_api_request():
            return jsonify({"ok": True, "action": "restart_replay", "meta": session.meta()})
        return redirect(url_for("replay_page", replay_id=replay_id))

    @app.post("/api/replays/<replay_id>/tick")
    @app.post("/replays/<replay_id>/tick")
    def replay_tick(replay_id: str):
        session, response = _replay_session_or_response(replay_id)
        if response is not None:
            return response
        data = request.get_json(silent=True) or request.form
        try:
            count = int(data.get("count", request.args.get("count", 1)))
        except (TypeError, ValueError):
            count = 1
        session.replay.tick(count)
        if is_api_request():
            return jsonify({"ok": True, "state": session.replay.snapshot()})
        return redirect(url_for("replay_page", replay_id=replay_id))

    @app.post("/api/replays/<replay_id>/nodes/<node_id>/hold")
    @app.post("/replays/<replay_id>/nodes/<node_id>/hold")
    def replay_hold(replay_id: str, node_id: str):
        session, response = _replay_session_or_response(replay_id)
        if response is not None:
            return response
        data = request.get_json(silent=True) or request.form
        hold = _as_bool(data, "hold", not _as_bool(data, "release", False))
        try:
            session.replay.set_hold_receipts(node_id, hold)
        except KeyError as exc:
            return _replay_error(replay_id, str(exc), 404)
        if is_api_request():
            return jsonify({"ok": True, "state": session.replay.snapshot()})
        return redirect(url_for("replay_page", replay_id=replay_id))

    @app.post("/api/replays/<replay_id>/nodes/<node_id>/release-receipts")
    @app.post("/replays/<replay_id>/nodes/<node_id>/release-receipts")
    def replay_release_node_receipts(replay_id: str, node_id: str):
        session, response = _replay_session_or_response(replay_id)
        if response is not None:
            return response
        data = request.get_json(silent=True) or request.form
        unhold = _as_bool(data, "unhold", False)
        try:
            receipts = session.replay.release_node_receipts(node_id, unhold=unhold)
        except KeyError as exc:
            return _replay_error(replay_id, str(exc), 404)
        if is_api_request():
            return jsonify({"ok": True, "receipts": receipts})
        return redirect(url_for("replay_page", replay_id=replay_id))

    @app.post("/api/replays/<replay_id>/nodes/<node_id>/fail-save")
    @app.post("/replays/<replay_id>/nodes/<node_id>/fail-save")
    def replay_fail_save(replay_id: str, node_id: str):
        session, response = _replay_session_or_response(replay_id)
        if response is not None:
            return response
        data = request.get_json(silent=True) or request.form
        enabled = _as_bool(data, "enabled", True)
        try:
            session.replay.simulate_save_failure(node_id, enabled)
        except KeyError as exc:
            return _replay_error(replay_id, str(exc), 404)
        if is_api_request():
            return jsonify({"ok": True, "state": session.replay.snapshot()})
        return redirect(url_for("replay_page", replay_id=replay_id))

    @app.post("/api/replays/<replay_id>/receipts/<receipt_id>/release")
    @app.post("/replays/<replay_id>/receipts/<receipt_id>/release")
    def replay_release_receipt(replay_id: str, receipt_id: str):
        session, response = _replay_session_or_response(replay_id)
        if response is not None:
            return response
        try:
            receipt = session.replay.release_receipt(receipt_id)
        except KeyError as exc:
            return _replay_error(replay_id, str(exc), 404)
        if is_api_request():
            return jsonify({"ok": True, "receipt": receipt})
        return redirect(url_for("replay_page", replay_id=replay_id))

    return app


app = create_app()


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    port = int(os.environ.get("PORT", "5000"))
    app.run(host="0.0.0.0", port=port, debug=False, use_reloader=False)
