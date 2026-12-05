"""控制层：把我（外置强 agent）作为总控接入编排。

层次约定：控制层只做决策与编排，不直接执行能力；执行仍是 L4 会话运行时的活。
"""

from __future__ import annotations

__all__ = ["models", "planner", "orchestrator", "cli"]
