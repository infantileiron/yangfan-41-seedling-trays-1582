"""早班备用池：低风险优先的整株分配与同班共享池台账。

业务口径（葶芽苗圃早班）：

- 早班 64 盘待起苗，备用池剩余 40 株；
- 按盘申报的补苗数每盘至少一株，申报总量五十多株，整班实测损耗不到 20 株；
- 低风险盘先占满池子，高风险盘在额度不足时列待补；
- 同一班多张估算单共用一个池，多个复核并发签发时，合计发出不得超过池里数量。

本模块只包含不依赖数据库与 Web 框架的纯逻辑，便于单元测试与回放脚本复用；
数据库侧的同班额度校验见 :mod:`src.services.quota`，并发串行化见
:mod:`src.services.reviews`。
"""

from __future__ import annotations

import threading
from dataclasses import dataclass, field
from random import Random
from typing import Any, Callable, Iterable

# 分配顺序策略。题目口径要求「低风险盘先占满池子」，故默认低风险优先。
LOW_RISK_FIRST = "low_risk_first"
SHORTAGE_FIRST = "shortage_first"
POLICIES = (LOW_RISK_FIRST, SHORTAGE_FIRST)

# 早班场景的固定数字（与验收叙述一致）。
MORNING_TRAY_COUNT = 64
MORNING_POOL_CAPACITY = 40
REPORTED_TOTAL_MIN = 51   # 五十多株（含 51..59）
REPORTED_TOTAL_MAX = 59
MORNING_LOSS_LIMIT = 20   # 整班损耗不到二十株（严格小于）
RECONCILE_LIMIT_PLANTS = 2  # 十个固定班次回放的总量对账均差上限（株）
MEMORY_LIMIT_MIB = 256     # 十张各五千盘估算单回读的峰值内存上限（MiB）

DECISION_FULL = "已配"
DECISION_PARTIAL = "部分配苗"
DECISION_WAIT = "待补排"


class ShiftPoolError(ValueError):
    """班次池口径不成立（申报非法、额度越界等）。"""


class PoolExceeded(ShiftPoolError):
    """并发签发后合计将超过备用池容量。"""


# ---------------------------------------------------------------------------
# 风险评分
# ---------------------------------------------------------------------------

def feature_loss_rate(depth: float, moisture: float, root: float, minutes: float) -> float:
    """育苗工记录四要素对应的经验损耗率（与演示数据生成口径一致，仅用于排序）。"""
    return min(
        0.37,
        0.012
        + 0.14 * (moisture > 77 and root < 0.43)
        + 0.055 * (depth < 35)
        + 0.04 * (minutes > 65)
        + 0.045 * (root < 0.32)
        + 0.05 * (moisture < 35 and root < 0.55),
    )


def risk_of(row: dict[str, Any], predicted: float | None = None) -> float:
    """返回 ``[0, 1]`` 的盘风险分，越大越该后占池（低风险优先策略下）。

    优先使用模型给出的每盘预计损耗率（``predicted / plants``）；没有预测值时
    用四要素经验损耗率归一化。排序只依赖相对大小，归一化常数不影响结果。
    """
    plants = row.get("plants")
    if predicted is not None and plants:
        try:
            return max(0.0, min(1.0, float(predicted) / float(plants)))
        except (TypeError, ValueError):
            pass
    try:
        rate = feature_loss_rate(
            float(row.get("depth", 50) or 50),
            float(row.get("moisture", 50) or 50),
            float(row.get("root", 0.5) if row.get("root") is not None else 0.5),
            float(row.get("minutes", 40) or 40),
        )
    except (TypeError, ValueError):
        return 0.5
    return rate / 0.37


# ---------------------------------------------------------------------------
# 申报归一化与整株分配
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class Report:
    tray_id: str
    reported: int
    risk: float = 0.0
    crop: str | None = None
    raw: dict[str, Any] = field(default_factory=dict, compare=False)


def _as_positive_int(value: Any, label: str) -> int:
    if isinstance(value, bool):  # bool 是 int 子类，业务上不接受
        raise ShiftPoolError(f"{label}必须是正整数。")
    try:
        number = float(value)
    except (TypeError, ValueError) as exc:
        raise ShiftPoolError(f"{label}必须是整数株数。") from exc
    if not number.is_integer():
        raise ShiftPoolError(f"{label}必须是整株数量。")
    result = int(number)
    if result <= 0:
        raise ShiftPoolError(f"{label}每盘至少申报一株。")
    return result


def normalize_reports(
    items: Iterable[dict[str, Any] | Report],
    *,
    id_keys: tuple[str, ...] = ("tray_id", "sample_id", "tray", "盘号", "记录编号"),
    need_keys: tuple[str, ...] = ("reported", "needed", "demand", "requested", "reserve",
                                  "replenish", "seedlings", "补苗数", "计划补苗", "申报补苗"),
) -> list[Report]:
    """把上游申报记录归一化为 :class:`Report`，并校验每盘申报为正整数。"""
    reports: list[Report] = []
    seen: set[str] = set()
    for index, item in enumerate(items, start=1):
        if isinstance(item, Report):
            if item.tray_id in seen:
                raise ShiftPoolError(f"盘号重复：{item.tray_id}")
            seen.add(item.tray_id)
            reports.append(item)
            continue
        tray_id = None
        for key in id_keys:
            if item.get(key) not in (None, ""):
                tray_id = str(item[key])
                break
        if tray_id is None:
            raise ShiftPoolError(f"第 {index} 条申报缺少盘号（tray_id/sample_id）。")
        if tray_id in seen:
            raise ShiftPoolError(f"盘号重复：{tray_id}")
        seen.add(tray_id)
        reported = None
        for key in need_keys:
            if item.get(key) not in (None, ""):
                reported = _as_positive_int(item[key], f"盘 {tray_id} 的补苗数")
                break
        if reported is None:
            # 允许只给盘特征、由调用方另行计算需求；此处按「每盘至少一株」兜底为 1。
            reported = 1
        predicted = item.get("predicted")
        risk = item.get("risk")
        risk_value = float(risk) if risk is not None else risk_of(item, predicted)
        reports.append(Report(
            tray_id=tray_id, reported=reported, risk=max(0.0, min(1.0, risk_value)),
            crop=item.get("crop"), raw=dict(item),
        ))
    if not reports:
        raise ShiftPoolError("班次没有任何补苗申报。")
    return reports


@dataclass
class AllocationLine:
    tray_id: str
    crop: str | None
    risk: float
    reported: int
    allocated: int
    decision: str

    def as_dict(self) -> dict[str, Any]:
        return {
            "tray_id": self.tray_id,
            "crop": self.crop,
            "risk": round(self.risk, 6),
            "reported": self.reported,
            "needed": self.reported,
            "allocated": self.allocated,
            "decision": self.decision,
        }


@dataclass
class PoolAllocation:
    capacity: int
    policy: str
    lines: list[AllocationLine]
    remaining: int

    @property
    def total_reported(self) -> int:
        return sum(line.reported for line in self.lines)

    @property
    def total_allocated(self) -> int:
        return sum(line.allocated for line in self.lines)

    def as_dict(self) -> dict[str, Any]:
        return {
            "capacity": self.capacity,
            "policy": self.policy,
            "total_reported": self.total_reported,
            "total_allocated": self.total_allocated,
            "remaining": self.remaining,
            "lines": [line.as_dict() for line in self.lines],
        }


def allocate_pool(
    reports: Iterable[dict[str, Any] | Report],
    capacity: int,
    *,
    policy: str = LOW_RISK_FIRST,
) -> PoolAllocation:
    """从备用池按整株分配申报。

    ``policy="low_risk_first"``（题目默认）时风险分低的盘先占池；
    ``policy="shortage_first"`` 时按申报比例/风险高的盘先配（历史口径）。
    同一风险下按申报量降序、盘号升序保证结果确定。分配总量绝不超过
    ``capacity``，每盘分配为不超过申报的整数株。
    """
    capacity = _as_positive_int(capacity, "备用池容量")
    if policy not in POLICIES:
        raise ShiftPoolError(f"未知分配策略：{policy}")
    normalized = normalize_reports(reports)

    if policy == LOW_RISK_FIRST:
        ordered = sorted(normalized, key=lambda r: (r.risk, -r.reported, r.tray_id))
    else:
        ordered = sorted(normalized, key=lambda r: (-r.risk, -r.reported, r.tray_id))

    remaining = capacity
    lines: list[AllocationLine] = []
    for report in ordered:
        assigned = min(remaining, report.reported)
        remaining -= assigned
        if assigned == report.reported:
            decision = DECISION_FULL
        elif assigned > 0:
            decision = DECISION_PARTIAL
        else:
            decision = DECISION_WAIT
        lines.append(AllocationLine(
            tray_id=report.tray_id, crop=report.crop, risk=report.risk,
            reported=report.reported, allocated=assigned, decision=decision,
        ))
    return PoolAllocation(capacity=capacity, policy=policy, lines=lines, remaining=remaining)


# ---------------------------------------------------------------------------
# 线程安全的同班共享池台账（并发签发的纯逻辑核心）
# ---------------------------------------------------------------------------

class PoolLedger:
    """一个班次一个备用池的内存台账。

    多个复核线程并发 ``commit`` 时由内部锁串行化「读已用 + 判定 + 写入」，
    保证合计承诺不超过容量。同一盘号重复提交按最大株数记账（与数据库侧
    ``issued_by_shift`` 的去重口径一致），也可用 ``replace=False`` 拒绝重复。
    """

    def __init__(self, capacity: int, *, name: str = "shift-pool"):
        self.capacity = int(capacity)
        if self.capacity <= 0:
            raise ShiftPoolError("备用池容量必须为正整数。")
        self.name = name
        self._committed: dict[str, int] = {}
        self._sources: dict[str, str] = {}
        self._lock = threading.RLock()

    @property
    def used(self) -> int:
        with self._lock:
            return sum(self._committed.values())

    @property
    def remaining(self) -> int:
        return self.capacity - self.used

    def snapshot(self) -> dict[str, int]:
        with self._lock:
            return dict(sorted(self._committed.items()))

    def commit(
        self,
        tray_id: str,
        plants: int,
        *,
        source: str | None = None,
        max_per_tray: int | None = None,
    ) -> int:
        """登记一次签发承诺，返回该盘最终记账株数；越界抛 :class:`PoolExceeded`。"""
        if not tray_id:
            raise ShiftPoolError("签发记录缺少盘号。")
        amount = _as_positive_int(plants, f"盘 {tray_id} 的签发株数")
        with self._lock:
            current = self._committed.get(tray_id, 0)
            target = max(current, amount) if source is None or source != "append" else current + amount
            if max_per_tray is not None and target > int(max_per_tray):
                raise PoolExceeded(f"盘 {tray_id} 承诺 {target} 株超过该盘上限 {max_per_tray}。")
            projected_used = sum(self._committed.values()) - current + target
            if projected_used > self.capacity:
                raise PoolExceeded(
                    f"同班签发合计将达 {projected_used} 株，超过备用池容量 {self.capacity} 株。"
                )
            self._committed[tray_id] = target
            if source:
                self._sources[tray_id] = source
            return target

    def try_commit(self, tray_id: str, plants: int, **kwargs: Any) -> bool:
        try:
            self.commit(tray_id, plants, **kwargs)
            return True
        except PoolExceeded:
            return False


def concurrent_sign(
    commits: list[tuple[str, int]],
    capacity: int,
    *,
    workers: int | None = None,
) -> dict[str, Any]:
    """用真实线程并发签发一组 ``(盘号, 株数)``，返回每个请求的成败与最终台账。

    供并发验收测试与压测脚本使用；无论线程调度如何，最终 ``used <= capacity``。
    """
    from concurrent.futures import ThreadPoolExecutor

    ledger = PoolLedger(capacity)
    outcomes: list[dict[str, Any]] = []

    def one(index: int, tray_id: str, plants: int) -> dict[str, Any]:
        try:
            ledger.commit(tray_id, plants, source=f"reviewer-{index % 2 + 1}")
            return {"index": index, "tray_id": tray_id, "plants": plants, "ok": True, "error": None}
        except PoolExceeded as exc:
            return {"index": index, "tray_id": tray_id, "plants": plants, "ok": False, "error": str(exc)}

    with ThreadPoolExecutor(max_workers=workers or min(8, len(commits) or 1)) as pool:
        futures = [pool.submit(one, i, tray, plants) for i, (tray, plants) in enumerate(commits)]
        outcomes = [future.result() for future in futures]
    return {
        "capacity": capacity,
        "used": ledger.used,
        "remaining": ledger.remaining,
        "ledger": ledger.snapshot(),
        "outcomes": outcomes,
        "within_capacity": ledger.used <= capacity,
        "accepted_total": sum(o["plants"] for o in outcomes if o["ok"]),
    }


# ---------------------------------------------------------------------------
# 早班固定场景（64 盘 / 池 40 / 申报五十多 / 实测损耗 <20 / 低风险优先）
# ---------------------------------------------------------------------------

def build_morning_shift(seed: int = 20261209) -> dict[str, Any]:
    """构造题面所述早班的确定性场景。

    返回 ``trays``（64 个带特征与实测损耗的盘）、``reports``（按盘申报，
    每条为正整数、合计 53 株）、``pool_capacity`` 与一组可直接断言的汇总。

    说明：64 盘是早班全部待起苗盘；其中 53 个盘交了补苗申报（每盘至少 1 株，
    合计 53 株，落在「五十多」），其余 11 个低风险盘无需补苗。整班实测损耗
    集中在高风险盘且合计 12 株（<20）。
    """
    rng = Random(seed)
    trays: list[dict[str, Any]] = []
    for i in range(1, MORNING_TRAY_COUNT + 1):
        # 风险随序号单调上升：低序号盘基质合适、根团紧实、保温短。
        t = (i - 1) / (MORNING_TRAY_COUNT - 1)
        depth = round(80 - 60 * t + rng.uniform(-2, 2), 1)          # 80 -> 20
        moisture = round(45 + 45 * t + rng.uniform(-3, 3), 1)     # 45 -> 90（高风险湿区）
        root = round(0.85 - 0.65 * t + rng.uniform(-0.03, 0.03), 3)  # .85 -> .20
        minutes = round(20 + 80 * t + rng.uniform(-4, 4), 1)       # 20 -> 100
        plants = 64
        risk = risk_of({"depth": depth, "moisture": moisture, "root": root, "minutes": minutes})
        # 实测损耗只落在高风险盘，整班合计 12 株。
        if i >= 61:
            loss = 2
        elif i in (53, 55, 57, 59):
            loss = 1
        else:
            loss = 0
        trays.append(dict(
            tray_id=f"AM-{i:03d}", sample_id=f"AM-{i:03d}", crop=("鼠尾草", "矮牵牛", "百日菊")[i % 3],
            plants=plants, depth=depth, moisture=moisture, root=root, minutes=minutes,
            loss=loss, risk=round(risk, 6),
        ))

    # 53 个申报盘：取风险最高的 53 个盘之外？为让「低风险申报盘先占池」可判定，
    # 申报集合取除 11 个最低风险盘（AM-001..AM-011）之外的 53 盘，每盘申报 1 株。
    reports = [
        {"tray_id": tray["tray_id"], "reported": 1, "risk": tray["risk"], "crop": tray["crop"]}
        for tray in trays[11:]
    ]
    allocation = allocate_pool(reports, MORNING_POOL_CAPACITY, policy=LOW_RISK_FIRST)
    result = {
        "shift": "2026-12-09-early",
        "seed": seed,
        "tray_count": len(trays),
        "pool_capacity": MORNING_POOL_CAPACITY,
        "trays": trays,
        "reports": reports,
        "reported_total": sum(r["reported"] for r in reports),
        "reporting_tray_count": len(reports),
        "actual_loss_total": sum(int(t["loss"]) for t in trays),
        "allocation": allocation.as_dict(),
        "invariants": {
            "each_report_at_least_one": all(r["reported"] >= 1 for r in reports),
            "reported_total_in_fifties": REPORTED_TOTAL_MIN <= sum(r["reported"] for r in reports) <= REPORTED_TOTAL_MAX,
            "loss_under_twenty": sum(int(t["loss"]) for t in trays) < MORNING_LOSS_LIMIT,
            "allocated_within_pool": allocation.total_allocated <= MORNING_POOL_CAPACITY,
            "low_risk_prefix": _low_risk_prefix_holds(allocation),
        },
    }
    return result


def _low_risk_prefix_holds(allocation: PoolAllocation) -> bool:
    """已分配（含部分）的盘在风险序上不晚于未分配盘：低风险前缀先占池。"""
    lines = allocation.lines
    # allocation.lines 已按策略排序；找到第一个零分配行，校验其前所有行都有分配，
    # 且零分配行风险不低于最后一个有分配行。
    allocated_risks = [line.risk for line in lines if line.allocated > 0]
    waiting_risks = [line.risk for line in lines if line.allocated == 0]
    if not waiting_risks:
        return True
    return max(allocated_risks, default=0.0) <= min(waiting_risks) + 1e-9


def morning_scenario_check() -> dict[str, Any]:
    """供脚本/接口调用的早班场景自检，返回场景与不变量是否全部成立。"""
    scenario = build_morning_shift()
    scenario["all_invariants_hold"] = all(scenario["invariants"].values())
    return scenario


# 命名兼容别名。
allocate_shift_pool = allocate_pool
morning_shift = build_morning_shift
build_early_shift = build_morning_shift
check_morning_scenario = morning_scenario_check
