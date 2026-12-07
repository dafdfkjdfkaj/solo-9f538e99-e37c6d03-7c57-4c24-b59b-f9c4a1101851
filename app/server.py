"""Flask 本地 CI 回归控制台。

路由：
  GET  /                     单页控制台
  GET  /api/health           健康检查
  GET  /api/catalog          用例目录 + 三个样例库元数据
  GET  /api/state            当前批次快照（无批次时返回 idle）
  POST /api/batches          启动一批用例 {case_ids, faults}
  GET  /api/batches          历史批次摘要
  GET  /api/batches/<bid>    批次完整快照（前端轮询）
  POST /api/batches/<bid>/cancel  取消排队用例
"""
from __future__ import annotations

import os
from pathlib import Path
from typing import Any

from flask import Flask, jsonify, render_template, request

from . import config
from .catalog import CATALOG, DEFAULT_SELECTED_IDS
from .db_manager import DatabaseManager
from .orchestrator import BATCH_RUNNING, Orchestrator
from .runner import PytestRunner


def create_app(orchestrator: Orchestrator | None = None) -> Flask:
    base_dir = Path(__file__).resolve().parent
    app = Flask(
        __name__,
        template_folder=str(base_dir / "templates"),
        static_folder=str(base_dir / "static"),
        static_url_path="/static",
    )
    app.config["JSON_AS_ASCII"] = False

    if orchestrator is None:
        orchestrator = Orchestrator(DatabaseManager(), PytestRunner())
    app.extensions["orchestrator"] = orchestrator

    def orch() -> Orchestrator:
        return app.extensions["orchestrator"]

    @app.get("/")
    def index() -> str:
        return render_template(
            "index.html",
            catalog=[c.to_dict() for c in CATALOG],
            default_selected=list(DEFAULT_SELECTED_IDS),
            db_meta=[config.DB_META[n] for n in config.DB_NAMES],
            slot_count=config.SLOT_COUNT,
        )

    @app.get("/api/health")
    def health() -> Any:
        return jsonify({"ok": True, "service": "db-upgrade-regression-ci",
                        "slot_count": config.SLOT_COUNT, "data_dir": str(config.DATA_DIR)})

    @app.get("/api/catalog")
    def api_catalog() -> Any:
        return jsonify({
            "cases": [c.to_dict() for c in CATALOG],
            "default_selected": list(DEFAULT_SELECTED_IDS),
            "dbs": [config.DB_META[n] for n in config.DB_NAMES],
            "fault_modes": {
                "case": [config.CASE_FAULT_COMMIT_THEN_FAIL],
                "restore": list(config.RESTORE_FAULT_MODES),
            },
        })

    def wants_observe() -> bool:
        """详情是否做尽力观测（默认 1）；?observe=0 时只返回已知状态/结案快照。"""
        return request.args.get("observe", "1") not in ("0", "false", "no")

    @app.get("/api/state")
    def api_state() -> Any:
        current = orch().current_batch()
        if current is None:
            return jsonify({"active": False, "batch": None})
        return jsonify({"active": current.status == BATCH_RUNNING,
                        "batch": orch().snapshot(current.id, observe_db=wants_observe())})

    @app.post("/api/batches")
    def api_start_batch() -> Any:
        payload = request.get_json(silent=True) or {}
        case_ids = payload.get("case_ids")
        faults = payload.get("faults") or {}
        if not isinstance(case_ids, list) or not case_ids:
            return jsonify({"error": "case_ids 必须是非空数组"}), 400
        if len(case_ids) != len(set(case_ids)):
            return jsonify({"error": "case_ids 存在重复"}), 400
        try:
            batch = orch().start_batch(case_ids, faults)
        except KeyError as exc:
            return jsonify({"error": str(exc)}), 400
        except RuntimeError as exc:
            return jsonify({"error": str(exc)}), 409
        except Exception as exc:  # noqa: BLE001
            return jsonify({"error": f"启动批次失败：{exc!r}"}), 500
        # 启动响应不做详情观测：避免一次慢的库读取拖住“已受理”的返回
        return jsonify({"batch_id": batch.id,
                        "batch": orch().snapshot(batch.id, observe_db=False)}), 201

    @app.get("/api/batches")
    def api_list_batches() -> Any:
        return jsonify({"batches": orch().list_batches()})

    @app.get("/api/batches/<batch_id>")
    def api_get_batch(batch_id: str) -> Any:
        snap = orch().snapshot(batch_id, observe_db=wants_observe())
        if snap is None:
            return jsonify({"error": f"批次不存在：{batch_id}"}), 404
        return jsonify({"batch": snap})

    @app.post("/api/batches/<batch_id>/cancel")
    def api_cancel_batch(batch_id: str) -> Any:
        try:
            batch = orch().cancel_batch(batch_id)
        except KeyError as exc:
            return jsonify({"error": str(exc)}), 404
        # 取消必须立刻生效，不等详情观测
        return jsonify({"batch": orch().snapshot(batch.id, observe_db=False)})

    return app


#: gunicorn / flask 入口：app.server:app
app = create_app()


def main() -> None:
    host = os.environ.get("REGRESSION_HOST", config.SERVER_HOST)
    port = int(os.environ.get("REGRESSION_PORT", config.SERVER_PORT))
    app.run(host=host, port=port, threaded=True, debug=False)


if __name__ == "__main__":
    main()
