"""核心数据结构：Task / Result / ProviderSpec / Quota。

总控与适配层之间只通过这里的结构体通信，禁止用自然语言喊话。
"""

from __future__ import annotations

import hashlib
import json
import time
import uuid
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from enum import Enum
from typing import Any, Literal


# ---------------------------------------------------------------- 枚举


class ProviderKind(str, Enum):
    """三类 agent 的物理交互范式完全不同，driver 分开实现。"""

    API = "api"  # HTTP 同步，token 计费，可精确预测
    WEB = "web"  # 浏览器自动化，分钟级，积分计费
    APP = "app"  # UI 自动化，最脆弱，签到/实名须人工


class ProviderState(str, Enum):
    """六态。两态（空闲/使用中）不足以描述真实世界。"""

    IDLE = "IDLE"  # 空闲可用
    RESERVED = "RESERVED"  # 已分配待执行
    RUNNING = "RUNNING"  # 执行中
    COOLDOWN = "COOLDOWN"  # 限流冷却，带指数退避
    EXHAUSTED = "EXHAUSTED"  # 额度耗尽，等 reset
    NEEDS_HUMAN = "NEEDS_HUMAN"  # 须人工介入（实名/验证码/签到）
    DEGRADED = "DEGRADED"  # 健康度下降，降权但仍可用


class TaskStatus(str, Enum):
    OK = "ok"
    FAILED = "failed"
    NEEDS_HUMAN = "needs_human"
    PARTIAL = "partial"
    TIMEOUT = "timeout"


class QuotaUnit(str, Enum):
    TOKEN = "token"
    CREDIT = "credit"  # 扣子积分 / 即梦积分 / Genspark credits
    SPARK = "spark"  # Fellou
    REQUEST = "request"  # 按次计费
    USD = "usd"  # 赠金 / 美元额度


class QuotaWindow(str, Enum):
    DAILY = "daily"  # 每天重置
    HOURLY = "hourly"  # Gemini 5 小时刷新可近似为 hour 窗口
    MONTHLY = "monthly"
    LIFETIME = "lifetime"  # 永久免费 / 一次性赠金，用完不续
    NONE = "none"  # 不限量


class ErrorCode(str, Enum):
    RATE_LIMITED = "rate_limited"  # 429
    QUOTA_EXHAUSTED = "quota_exhausted"
    NEEDS_HUMAN = "needs_human"
    TIMEOUT = "timeout"
    PROVIDER_ERROR = "provider_error"
    BAD_OUTPUT = "bad_output"


# ---------------------------------------------------------------- 额度


@dataclass(frozen=True)
class QuotaSpec:
    """静态额度规格，写在 Registry 里，代表「理论上限」。"""

    unit: QuotaUnit
    window: QuotaWindow = QuotaWindow.LIFETIME
    limit: float | None = None  # None 表示不限量

    def is_unlimited(self) -> bool:
        return self.limit is None or self.window == QuotaWindow.NONE


@dataclass
class QuotaSnapshot:
    """动态额度快照，来自 Ledger 或 driver 的 quota()。

    confidence < 1.0 表示这是估算值 —— 很多平台不提供额度查询 API，
    只能靠登录后网页解析，必须容忍不精确并做保守策略。
    """

    unit: QuotaUnit
    remaining: float | None
    limit: float | None = None
    reset_at: datetime | None = None
    confidence: float = 1.0
    measured_at: datetime = field(default_factory=lambda: datetime.now(timezone.utc))

    def is_exhausted(self) -> bool:
        return self.limit is not None and self.remaining is not None and self.remaining <= 0


# ---------------------------------------------------------------- 能力


@dataclass(frozen=True)
class CapabilitySpec:
    """声明一个 provider 能做什么，以及做得怎么样。

    capability 命名建议用点号分层：text.generate / image.generate / web.research
    """

    name: str
    quality: float = 0.5  # 0-1，主观评分，用于调度择优
    unit_cost: float = 0.0  # 单次预估消耗，单位为 QuotaUnit 对应的量


@dataclass
class ProviderSpec:
    """Registry 中的静态注册项。"""

    provider_id: str
    display_name: str
    kind: ProviderKind
    capabilities: list[CapabilitySpec] = field(default_factory=list)
    quota_spec: QuotaSpec | None = None
    requires_human: bool = False  # 是否可能出现 NEEDS_HUMAN 挂起
    default_timeout_s: int = 600
    notes: str = ""

    def supports(self, capability: str) -> bool:
        return any(c.name == capability for c in self.capabilities)

    def quality_of(self, capability: str) -> float:
        for c in self.capabilities:
            if c.name == capability:
                return c.quality
        return 0.0


# ---------------------------------------------------------------- 任务


def make_idempotency_key(session_id: str, capability: str, payload: Any) -> str:
    """幂等键：防总控重复派发时重复烧额度。"""
    blob = json.dumps(
        {"s": session_id, "c": capability, "p": payload},
        sort_keys=True,
        ensure_ascii=False,
        default=str,
    )
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()[:32]


@dataclass
class Budget:
    max_credits: float | None = None
    max_tokens: int | None = None
    max_cost_usd: float | None = None

    def allows(self, amount: float, unit: QuotaUnit) -> bool:
        cap = {
            QuotaUnit.CREDIT: self.max_credits,
            QuotaUnit.SPARK: self.max_credits,
            QuotaUnit.TOKEN: self.max_tokens,
            QuotaUnit.USD: self.max_cost_usd,
            QuotaUnit.REQUEST: self.max_credits,
        }.get(unit)
        return cap is None or amount <= cap


@dataclass
class Task:
    """总控 → 适配层的契约。"""

    capability: str
    input: dict[str, Any] = field(default_factory=dict)
    session_id: str = ""
    id: str = field(default_factory=lambda: uuid.uuid4().hex)
    idempotency_key: str = ""
    output_schema: dict[str, Any] | None = None
    budget: Budget = field(default_factory=Budget)
    timeout_s: int = 600
    priority: int = 5
    deadline: datetime | None = None
    created_at: datetime = field(default_factory=lambda: datetime.now(timezone.utc))

    def __post_init__(self) -> None:
        if not self.idempotency_key:
            self.idempotency_key = make_idempotency_key(
                self.session_id, self.capability, self.input
            )


@dataclass
class Result:
    task_id: str
    status: TaskStatus
    provider_id: str = ""
    output: dict[str, Any] | None = None
    consumed: float = 0.0
    unit: QuotaUnit | None = None
    latency_ms: int = 0
    trace_ref: str = ""
    error_code: ErrorCode | None = None
    error_message: str = ""

    def ok(self) -> bool:
        return self.status in (TaskStatus.OK, TaskStatus.PARTIAL)

    def to_dict(self) -> dict[str, Any]:
        d = asdict(self)
        d["status"] = self.status.value
        d["unit"] = self.unit.value if self.unit else None
        d["error_code"] = self.error_code.value if self.error_code else None
        return d


# ---------------------------------------------------------------- 健康度


@dataclass
class HealthStatus:
    consecutive_failures: int = 0
    success_rate: float = 1.0
    avg_latency_ms: int = 0
    last_error: str = ""
    checked_at: datetime = field(default_factory=lambda: datetime.now(timezone.utc))

    def is_degraded(self, threshold: int = 3) -> bool:
        return self.consecutive_failures >= threshold
