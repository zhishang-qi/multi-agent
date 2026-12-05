"""配额账本测试：预扣不透支、结算退差、回滚全额退。"""

from __future__ import annotations

import pytest

from models import QuotaSpec, QuotaUnit, QuotaWindow
from registry.ledger import InsufficientQuota, QuotaLedger


@pytest.fixture()
def ledger(tmp_path):
    QuotaLedger.reset_instance()
    lg = QuotaLedger(tmp_path / "ledger.db")
    lg.register("p1", QuotaSpec(QuotaUnit.CREDIT, QuotaWindow.DAILY, limit=10))
    return lg


def test_reserve_and_settle(ledger):
    assert ledger.available("p1") == 10
    rid = ledger.reserve("p1", 4)
    assert ledger.available("p1") == 6  # 预扣后不可再分配
    ledger.settle(rid, 3)  # 实际只用了 3
    assert ledger.available("p1") == 7  # 多扣的 1 退回


def test_reserve_rejects_overdraft(ledger):
    ledger.reserve("p1", 8)
    with pytest.raises(InsufficientQuota) as e:
        ledger.reserve("p1", 5)
    assert e.value.available == 2


def test_rollback_restores_all(ledger):
    rid = ledger.reserve("p1", 10)
    assert ledger.available("p1") == 0
    ledger.rollback(rid)
    assert ledger.available("p1") == 10


def test_concurrent_reserve_never_oversells(ledger):
    """并发预扣是免费额度系统的核心风险点，必须不透支。"""
    import threading

    ok, failed = [], []

    def worker():
        try:
            ok.append(ledger.reserve("p1", 3))
        except InsufficientQuota:
            failed.append(1)

    threads = [threading.Thread(target=worker) for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert len(ok) == 3  # 10 / 3 -> 最多 3 个成功
    assert ledger.available("p1") == 1


def test_window_reset(ledger):
    ledger.reserve("p1", 10)
    assert ledger.available("p1") == 0
    ledger.reset_window("p1")
    assert ledger.available("p1") == 10
