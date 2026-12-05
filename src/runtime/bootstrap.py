"""运行时装配：把注册表、账本、状态机、会话拼成一个可用实例。

Web 层和命令行都从这里拿同一份装配结果，避免两处各写一遍装配逻辑。
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from drivers.fake import FakeApiDriver, FakeWebDriver
from registry.ledger import QuotaLedger
from registry.registry import ProviderRegistry
from runtime.session import SessionRuntime
from runtime.state_machine import StateMachine

PROJECT_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_DATA_DIR = PROJECT_ROOT / "data"


@dataclass
class Runtime:
    registry: ProviderRegistry
    states: StateMachine
    ledger: QuotaLedger
    session: SessionRuntime

    def capabilities(self) -> set[str]:
        """当前注册表能接的能力名，控制层用它校验计划。"""
        return {c.name for d in self.registry.all() for c in d.describe().capabilities}

    def catalog(self) -> list[dict]:
        """给控制 agent 看的清单：谁能做什么、还剩多少。"""
        rows = []
        for driver in self.registry.all():
            spec = driver.describe()
            snap = self.ledger.snapshot(spec.provider_id)
            rows.append(
                {
                    "provider_id": spec.provider_id,
                    "display_name": spec.display_name,
                    "kind": spec.kind.value,
                    "state": self.states.record(spec.provider_id).state.value,
                    "requires_human": spec.requires_human,
                    "quota": None
                    if snap is None
                    else {"unit": snap.unit.value, "remaining": snap.remaining, "limit": snap.limit},
                    "capabilities": [
                        {"name": c.name, "quality": c.quality, "unit_cost": c.unit_cost}
                        for c in spec.capabilities
                    ],
                }
            )
        return rows


def build_runtime(data_dir: str | Path | None = None, session_id: str = "local") -> Runtime:
    """默认装配两个 fake driver；接真实 provider 时只替换这一段。"""
    data = Path(data_dir or DEFAULT_DATA_DIR)
    states = StateMachine()
    ledger = QuotaLedger(data / "ledger.db")
    registry = ProviderRegistry(states)

    for driver in (FakeApiDriver(), FakeWebDriver()):
        registry.register(driver)
        spec = driver.describe()
        if spec.quota_spec:
            ledger.register(driver.provider_id, spec.quota_spec)

    session = SessionRuntime(session_id, registry, states, ledger, trace_dir=data / "traces")
    return Runtime(registry, states, ledger, session)


__all__ = ["Runtime", "build_runtime", "PROJECT_ROOT", "DEFAULT_DATA_DIR"]
