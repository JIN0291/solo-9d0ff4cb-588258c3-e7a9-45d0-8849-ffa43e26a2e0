"""Flask 入口：UDP 出口试跑页与 JSON API。

运行（本地自测，需要 Flask）::

    python -m app.server
    # 或 flask --app app.server:app run --host 0.0.0.0 --port 8000

页面包含两组样例：
- 单流 ECN 标记/回告闭环（samples/profiles.json，端口 9101-9103）；
- 双流公平争用：告警短报文 × 备份长报文（samples/dual_profiles.json，端口 9201-9202）。

Docker Compose 中由 Dockerfile 的 CMD 启动。
"""

from __future__ import annotations

import logging
import os

from flask import Flask, jsonify, render_template, request

from .config import DEFAULT_DUAL_PARAMS, DEFAULT_PARAMS, load_dual_profiles, load_profiles
from .manager import TrialManager

logging.basicConfig(
    level=os.environ.get("ECN_LOG_LEVEL", "INFO"),
    format="%(asctime)s %(levelname)s %(name)s | %(message)s",
)

logger = logging.getLogger("ecn-server")


def create_app() -> Flask:
    app = Flask(
        __name__,
        template_folder="templates",
        static_folder="static",
    )
    app.config["JSON_AS_ASCII"] = False
    manager = TrialManager()
    app.extensions["trial_manager"] = manager
    # 兼容可能直接读取 ecn_runner 的脚本/扩展
    app.extensions["ecn_runner"] = manager.ecn

    def page_context() -> dict:
        return {
            "defaults": DEFAULT_PARAMS,
            "profiles": load_profiles(),
            "dual_defaults": DEFAULT_DUAL_PARAMS,
            "dual_profiles": load_dual_profiles(),
        }

    # ------------------------------------------------------------------
    # 页面
    # ------------------------------------------------------------------
    @app.get("/")
    def index():
        return render_template("index.html", **page_context())

    # ------------------------------------------------------------------
    # API
    # ------------------------------------------------------------------
    @app.get("/api/health")
    def health():
        return jsonify({"ok": True, "service": "ecn-udp-trial", "version": "1.1.0"})

    @app.get("/api/profiles")
    def api_profiles():
        return jsonify({
            "profiles": load_profiles(),
            "dual_profiles": load_dual_profiles(),
            "defaults": DEFAULT_PARAMS,
            "dual_defaults": DEFAULT_DUAL_PARAMS,
        })

    @app.get("/api/params/defaults")
    def api_defaults():
        return jsonify({"defaults": DEFAULT_PARAMS, "dual_defaults": DEFAULT_DUAL_PARAMS})

    @app.post("/api/runs")
    def api_start_run():
        body = request.get_json(silent=True) or {}
        params = body.get("params", body)  # 兼容 {params:{...}} 或直接参数
        try:
            status = manager.start(params)
        except ValueError as exc:
            return jsonify({"error": str(exc)}), 400
        except RuntimeError as exc:
            return jsonify({"error": str(exc)}), 409
        logger.info("started %s run %s params=%s",
                    status.get("mode", "ecn"), status["run_id"], params)
        return jsonify(status), 201

    @app.post("/api/runs/stop")
    def api_stop_run():
        try:
            return jsonify(manager.request_stop())
        except RuntimeError as exc:
            return jsonify({"error": str(exc)}), 409

    @app.post("/api/runs/gate")
    def api_gate():
        """运行中屏蔽/恢复 ECN 回告：{"blocked": true|false}。"""
        body = request.get_json(silent=True) or {}
        blocked = bool(body.get("blocked", False))
        try:
            return jsonify(manager.set_feedback_blocked(blocked))
        except RuntimeError as exc:
            return jsonify({"error": str(exc)}), 409

    @app.get("/api/runs/current")
    def api_current():
        status = manager.get_current()
        if status is None:
            return jsonify({"run": None})
        return jsonify({"run": status})

    @app.get("/api/runs/history")
    def api_history():
        return jsonify({"history": manager.get_history()})

    @app.get("/api/runs/<run_id>")
    def api_get_run(run_id: str):
        status = manager.get_run(run_id)
        if status is None:
            return jsonify({"error": "run not found"}), 404
        return jsonify({"run": status})

    @app.errorhandler(404)
    def not_found(_err):
        if request.path.startswith("/api/"):
            return jsonify({"error": "not found"}), 404
        return render_template("index.html", **page_context())

    return app


app = create_app()


if __name__ == "__main__":
    host = os.environ.get("WEB_HOST", "0.0.0.0")
    port = int(os.environ.get("WEB_PORT", "8000"))
    logger.info("ECN UDP trial page (ECN + dual-flow) listening on http://%s:%s", host, port)
    # threaded=True：后台试跑线程 + 轮询请求并发
    app.run(host=host, port=port, threaded=True, use_reloader=False)
