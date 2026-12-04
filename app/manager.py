"""统一试跑管理器：在同一 Flask 进程内编排两类试跑。

- :class:`app.runner.TestRunner`：单流 ECN 标记/回告闭环试跑（端口 9101-9103）；
- :class:`app.dual.DualRunner`：双流字节公平争用试跑（端口 9201-9202）。

两类试跑共享同一个网页/API 入口与“同一时刻至多一轮”的约束；
历史合并返回并按时间倒序，``/api/runs/<id>`` 同时在两类历史中查找。
"""

from __future__ import annotations

import threading
from typing import Any, Optional

from .config import DATA_DIR
from .dual import DualRunner
from .runner import TestRunner

_ACTIVE_STATUSES = ("starting", "running", "stopping")


class TrialManager:
    def __init__(self, data_dir: str = str(DATA_DIR)) -> None:
        self.ecn = TestRunner(data_dir=data_dir)
        self.dual = DualRunner(data_dir=data_dir)
        self._lock = threading.RLock()
        # 最近一次启动的类型，用于页面刷新后恢复对应面板
        self._last_kind: Optional[str] = None

    def _ecn_active(self) -> bool:
        run = self.ecn.current
        return run is not None and run.status in _ACTIVE_STATUSES

    def _dual_active(self) -> bool:
        run = self.dual.current
        return run is not None and run.status in _ACTIVE_STATUSES

    def start(self, raw_params: dict | None) -> dict[str, Any]:
        raw_params = raw_params or {}
        kind = "dual" if raw_params.get("mode") == "dual" else "ecn"
        with self._lock:
            if self._ecn_active() or self._dual_active():
                raise RuntimeError("已有试跑正在进行，请等待结束或先停止")
            if kind == "dual":
                status = self.dual.start(raw_params)
            else:
                status = self.ecn.start(raw_params)
            self._last_kind = kind
            return status

    def request_stop(self) -> dict[str, Any]:
        with self._lock:
            if self._dual_active():
                return self.dual.request_stop()
            if self._ecn_active():
                return self.ecn.request_stop()
            # 没有进行中的轮次时，允许停止最近一轮（与旧行为一致，返回其状态）
            if self._last_kind == "dual" and self.dual.current is not None:
                return self.dual.request_stop()
            if self.ecn.current is not None:
                return self.ecn.request_stop()
            raise RuntimeError("当前没有试跑")

    def set_feedback_blocked(self, blocked: bool) -> dict[str, Any]:
        """ECN 回告闸门；双流试跑没有回告路径，返回 no-op 状态。"""
        if self._dual_active():
            return {"blocked": False, "mode": "dual", "noop": True}
        return self.ecn.set_feedback_blocked(blocked)

    def get_current(self) -> Optional[dict[str, Any]]:
        with self._lock:
            if self._dual_active():
                return self.dual.get_current()
            if self._ecn_active():
                return self.ecn.get_current()
            if self._last_kind == "dual":
                return self.dual.get_current()
            if self._last_kind == "ecn":
                return self.ecn.get_current()
            # 进程刚启动、尚未跑过任何轮次
            return self.ecn.get_current()

    def get_history(self) -> list[dict[str, Any]]:
        with self._lock:
            rows: list[dict[str, Any]] = []
            for h in self.ecn.get_history():
                rows.append({"mode": "ecn", **h})
            for h in self.dual.get_history():
                rows.append(dict(h))  # dual summary 已带 mode="dual"
            rows.sort(key=lambda h: h.get("started_at", 0), reverse=True)
            return rows[:30]

    def get_run(self, run_id: str) -> Optional[dict[str, Any]]:
        with self._lock:
            found = self.dual.get_run(run_id)
            if found is not None:
                return found
            return self.ecn.get_run(run_id)
