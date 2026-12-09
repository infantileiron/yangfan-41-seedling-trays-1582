"""同班备用池额度与并发签发校验。

同一 ``shift_id`` 下的多张估算单共用一个备用池：所有已复核签发的盘按
``sample_id`` 取最大已配株数组成台账（重算保留盘按同一盘去重，不重复计数）；
一次签发的投影合计不得超过该班池额度（取班次登记容量或计算单 ``parameter``）。

并发安全分两层：

- 进程内（TestClient 多线程 / 单进程 uvicorn）：:func:`shift_transaction_lock`
  以班次为键的 ``threading.Lock`` 把「读台账 + 校验 + 写复核」串行化；
- 跨进程（Compose 多副本/API+worker）：:mod:`src.services.reviews` 在
  PostgreSQL 上另取事务级咨询锁 ``pg_advisory_xact_lock``；SQLite 依靠
  写事务与忙等超时串行化。
"""

from __future__ import annotations

import threading
from contextlib import contextmanager

from fastapi import HTTPException
from sqlalchemy import select

from src.constants.workflow import Decision
from src.models.run import Run
from src.models.shift import ShiftPool

_locks_guard = threading.Lock()
_shift_locks: dict[str, threading.Lock] = {}


def shift_lock_key(shift_id: str | None) -> str:
    return f"shift:{shift_id or 'default'}"


@contextmanager
def shift_transaction_lock(shift_id: str | None):
    """获取班次级进程锁，保证同一班次的并发签发在进程内串行完成。"""
    key = shift_lock_key(shift_id)
    with _locks_guard:
        lock = _shift_locks.get(key)
        if lock is None:
            lock = threading.Lock()
            _shift_locks[key] = lock
    with lock:
        yield


def _review_of(db, run_id: str):
    # 延迟导入，避免 reviews <-> quota 循环依赖。
    from src.services import reviews

    return reviews.lookup(db, run_id)


def get_shift_pool(db, shift_id: str | None) -> ShiftPool | None:
    if not shift_id or shift_id == "default":
        return None
    return db.scalar(select(ShiftPool).where(ShiftPool.shift_id == shift_id))


def shift_quota_value(db, run: Run) -> int:
    """班次池额度：优先取班次池登记容量，否则取计算单参数（reserve）。"""
    pool = get_shift_pool(db, getattr(run, "shift_id", None))
    if pool is not None:
        return int(pool.capacity)
    return int(float(run.parameter))


def issued_by_shift(db, shift_id: str | None) -> dict[str, int]:
    """同班所有已签发计算单的发出株数台账。

    按盘号（sample_id）保留最大株数：同一盘在重算单中延续签发时不重复计数。
    """
    if not shift_id or shift_id == "default":
        # 未显式归班的计算单各自隔离：只统计它自己的已签发复核。
        return {}
    runs = db.scalars(select(Run).where(Run.shift_id == shift_id)).all()
    ledger: dict[str, int] = {}
    for run in runs:
        review = _review_of(db, run.id)
        if review is None or review.decision != Decision.APPROVE.value or not run.result:
            continue
        approved = set(review.samples or [])
        for row in run.result.get("rows", []):
            sample = row.get("sample_id")
            if sample in approved and int(row.get("allocated", 0)) > 0:
                ledger[sample] = max(ledger.get(sample, 0), int(row["allocated"]))
    return ledger


def check_shift_quota(db, run: Run, requested_samples: list[str]) -> tuple[int, int]:
    """校验一次复核签发是否仍在同班备用池额度内。

    返回 ``(本次签发后同班合计株数, 池额度)``；不合法时抛
    :class:`fastapi.HTTPException`（422 额度/口径问题，409 跨单重复盘）。
    """
    requested = list(dict.fromkeys(requested_samples or []))
    if not requested:
        raise HTTPException(422, "签发至少需要勾选一条结果。")
    rows_by_id = {row["sample_id"]: row for row in (run.result or {}).get("rows", [])}
    allocations = {
        sample: int(rows_by_id[sample]["allocated"])
        for sample in requested
        if sample in rows_by_id
    }
    missing = sorted(set(requested) - set(allocations))
    if missing:
        raise HTTPException(422, f"勾选的盘不属于本次计算结果：{', '.join(missing[:5])}")
    zero = [sample for sample, plants in allocations.items() if plants <= 0]
    if zero:
        raise HTTPException(422, "待补排或零株数的盘不能签发，请先补排或改选已配盘。")

    shift_id = getattr(run, "shift_id", None)
    # 额度以计算单参数 reserve 为准（提交时已校验同班 parameter 与班次池容量一致）；
    # 直接用 run.parameter 也保证纯服务/假对象测试无需数据库池表。
    quota = int(float(run.parameter))

    prior_approved: set[str] = set()
    prior_run_id = getattr(run, "prior_run_id", None)
    if prior_run_id:
        prior_review = _review_of(db, prior_run_id)
        if prior_review and prior_review.decision == Decision.APPROVE.value:
            prior_approved = set(prior_review.samples or [])

    ledger = issued_by_shift(db, shift_id)

    # 来源单已签发过的盘在重算单里属于同一盘延续，按最大株数去重，不算重复签发。
    duplicate = (set(ledger) & set(allocations)) - prior_approved
    if duplicate:
        raise HTTPException(
            409,
            f"盘号已在本班其他计算单签发：{', '.join(sorted(duplicate)[:5])}",
        )

    projected = {
        **ledger,
        **{sample: max(ledger.get(sample, 0), plants) for sample, plants in allocations.items()},
    }
    total = sum(projected.values())
    if total > quota:
        raise HTTPException(
            422,
            f"本次签发后本班将发出 {total} 株，超过备用池额度 {quota} 株。",
        )
    return total, quota


def shift_summary(db, shift_id: str) -> dict:
    """组装班次池回读所需的额度/台账汇总。"""
    pool = get_shift_pool(db, shift_id)
    ledger = issued_by_shift(db, shift_id)
    issued_total = sum(ledger.values())
    quota = int(pool.capacity) if pool is not None else _quota_from_runs(db, shift_id)
    return {
        "shift_id": shift_id,
        "name": pool.name if pool is not None else shift_id,
        "capacity": quota,
        "quota": quota,
        "issued_total": issued_total,
        "issued": dict(sorted(ledger.items())),
        "remaining": max(0, quota - issued_total),
        "pool_id": pool.id if pool is not None else None,
    }


def _quota_from_runs(db, shift_id: str) -> int:
    run = db.scalar(select(Run).where(Run.shift_id == shift_id).order_by(Run.created_at, Run.id).limit(1))
    return int(float(run.parameter)) if run is not None else 0
