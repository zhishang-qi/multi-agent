"""结构化 trace。

不靠「问 Agent 干完了吗」汇总状态，靠结构化事件流。每次派发产生一组事件，
可回放、可统计、可定位是哪个 provider 在哪一步失败。
"""

from __future__ import annotations

import json
import threading
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any


class Trace:
    """一次 session 的 trace。事件按行写入 JSONL，同时在内存留最近 N 条。"""

    def __init__(self, session_id: str, trace_dir: str | Path = "traces", keep: int = 500) -> None:
        self.session_id = session_id
        self.trace_id = uuid.uuid4().hex[:16]
        self.dir = Path(trace_dir)
        self.dir.mkdir(parents=True, exist_ok=True)
        self.path = self.dir / f"{session_id}.jsonl"
        self._lock = threading.Lock()
        self._events: list[dict[str, Any]] = []
        self._keep = keep
        self._t0 = time.time()

    def __call__(self, event: str, **fields: Any) -> None:
        self.emit(event, **fields)

    def emit(self, event: str, **fields: Any) -> None:
        rec = {
            "ts": datetime.now(timezone.utc).isoformat(),
            "elapsed_ms": int((time.time() - self._t0) * 1000),
            "session_id": self.session_id,
            "trace_id": self.trace_id,
            "event": event,
            **fields,
        }
        line = json.dumps(rec, ensure_ascii=False, default=str)
        with self._lock:
            self._events.append(rec)
            if len(self._events) > self._keep:
                self._events = self._events[-self._keep :]
            with self.path.open("a", encoding="utf-8") as f:
                f.write(line + "\n")

    def events(self) -> list[dict[str, Any]]:
        with self._lock:
            return list(self._events)

    def ref(self) -> str:
        return f"{self.path}#{self.trace_id}"
