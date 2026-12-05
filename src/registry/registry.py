"""L2 能力注册表。

调度器不关心 provider 是谁，只问「谁能做这个 capability，且现在可用、额度够」。
能力等价组保证单一 provider 额度耗尽时系统仍能降级运行。
"""

from __future__ import annotations

from dataclasses import dataclass

from drivers.base import Driver
from models import ProviderKind, QuotaUnit
from runtime.state_machine import StateMachine


@dataclass
class Candidate:
    driver: Driver
    quality: float
    unit_cost: float
    provider_id: str


class ProviderRegistry:
    def __init__(self, states: StateMachine) -> None:
        self._drivers: dict[str, Driver] = {}
        self.states = states

    def register(self, driver: Driver) -> None:
        self._drivers[driver.provider_id] = driver

    def get(self, provider_id: str) -> Driver | None:
        return self._drivers.get(provider_id)

    def all(self) -> list[Driver]:
        return list(self._drivers.values())

    def candidates(
        self,
        capability: str,
        *,
        kind: ProviderKind | None = None,
        exclude: set[str] | None = None,
    ) -> list[Candidate]:
        """返回能做该能力、当前状态可用、并且不在排除列表里的候选，按质量降序。"""
        exclude = exclude or set()
        out: list[Candidate] = []
        for pid, drv in self._drivers.items():
            if pid in exclude:
                continue
            if not self.states.record(pid).available():
                continue
            spec = drv.describe()
            if kind and spec.kind != kind:
                continue
            if not spec.supports(capability):
                continue
            cap = next(c for c in spec.capabilities if c.name == capability)
            out.append(
                Candidate(
                    driver=drv,
                    quality=cap.quality,
                    unit_cost=cap.unit_cost,
                    provider_id=pid,
                )
            )
        out.sort(key=lambda c: (-c.quality, c.unit_cost))
        return out

    def pick(self, capability: str, *, kind: ProviderKind | None = None,
             exclude: set[str] | None = None) -> Candidate | None:
        cands = self.candidates(capability, kind=kind, exclude=exclude)
        return cands[0] if cands else None

    def equivalence_group(self, capability: str) -> list[str]:
        """同一能力的等价 provider 列表。降级链就是它。"""
        return [
            pid for pid, d in self._drivers.items() if d.describe().supports(capability)
        ]


def unit_of(driver: Driver) -> QuotaUnit | None:
    spec = driver.describe()
    return spec.quota_spec.unit if spec.quota_spec else None
