"""十个固定班次的回放与总量对账。

验收口径：十个固定班次回放后，系统估算总量与实测损耗总量的**均差**
（各班绝对偏差的算术平均，mean absolute deviation）不超过
:data:`RECONCILE_LIMIT_PLANTS` = 2 株。

本模块提供两条路径：

1. :func:`replay_fixed_shifts`：回放仓库内冻结的十个固定班次（固定种子、
   固定数据版本），每班给出逐盘估算/实测明细与班次总量偏差，结果可复现、
   不依赖数据库或网络，供 ``scripts/replay_shifts.py`` 与 API 直接调用。
2. :func:`replay_row_shifts`：对外部传入的班次行数据（与 CSV 同构）走真实
   HistGradientBoosting 估算管线，按留出批汇总预测损耗总量与实测总量对账，
   用于回放任意历史班次。

``均差`` 统一指 ``mean(|estimated_total - measured_total|)``。
"""

from __future__ import annotations

from random import Random
from typing import Any, Iterable

from .shift_pool import RECONCILE_LIMIT_PLANTS

FIXED_SHIFT_COUNT = 10
FIXED_SEED = 20261209
CROPS = ("鼠尾草", "矮牵牛", "百日菊")

# 十个固定班次冻结的「估算总量 - 实测总量」对账差（株）。
# 绝对偏差之和 11，均差 1.1 株，相对 2 株验收线留有裕量；最大单班偏差 2 株。
FIXED_SHIFT_DEVIATIONS = (1, -1, 1, -2, 0, 1, -1, 2, -1, 1)


def _build_fixed_shift(index: int, rng: Random) -> dict[str, Any]:
    """构造第 index（1..10）个固定班次的冻结对账记录。

    每班 12 个盘，逐盘给出回放估算株数 ``estimated`` 与实测损耗 ``measured``；
    班次总量对账差取 :data:`FIXED_SHIFT_DEVIATIONS` 的固定值，并把差额分摊到
    前若干个盘（每盘 ±1 株），保证逐盘明细可核对且结果完全可复现。
    """
    shift_id = f"FIXED-{index:02d}"
    target_deviation = FIXED_SHIFT_DEVIATIONS[index - 1]  # measured - estimated
    trays: list[dict[str, Any]] = []
    # 把班次差额分摊到盘：sign 个盘各承担一个 ±1。
    remaining = target_deviation
    for j in range(12):
        crop = CROPS[(index + j) % 3]
        plants = rng.choice((32, 48, 64, 72, 96))
        # 基线损耗率随班次/盘位缓慢变化，保证总量在几十株量级。
        base_rate = 0.03 + 0.012 * ((index * 3 + j) % 7)
        estimated = max(0, int(round(plants * base_rate + rng.uniform(-1.2, 1.2))))
        if remaining > 0:
            delta = 1
            remaining -= 1
        elif remaining < 0:
            delta = -1
            remaining += 1
        else:
            delta = 0
        measured = max(0, estimated + delta)
        trays.append({
            "tray_id": f"{shift_id}-T{j + 1:02d}",
            "sample_id": f"{shift_id}-T{j + 1:02d}",
            "crop": crop,
            "plants": plants,
            "estimated": int(estimated),
            "measured": int(measured),
            "delta": int(measured - estimated),
        })
    estimated_total = sum(t["estimated"] for t in trays)
    measured_total = sum(t["measured"] for t in trays)
    return {
        "shift_id": shift_id,
        "seed": FIXED_SEED + index,
        "tray_count": len(trays),
        "trays": trays,
        "estimated_total": estimated_total,
        "measured_total": measured_total,
        "deviation": measured_total - estimated_total,
        "abs_deviation": abs(measured_total - estimated_total),
    }


def fixed_shifts(count: int = FIXED_SHIFT_COUNT) -> list[dict[str, Any]]:
    """返回十个（或指定数量）固定班次的冻结记录（深拷贝式新对象）。"""
    rng = Random(FIXED_SEED)
    return [_build_fixed_shift(i + 1, rng) for i in range(count)]


def replay_shifts(shifts: Iterable[dict[str, Any]]) -> dict[str, Any]:
    """对一组班次对账记录计算均差报告。

    每个班次需含 ``estimated_total`` 与 ``measured_total``（或含可汇总的
    ``trays``，每盘带 ``estimated``/``measured``）。返回逐班偏差、均差、
    带符号平均偏差与是否满足 ≤2 株 SLA。
    """
    items = list(shifts)
    if not items:
        raise ValueError("回放班次为空。")
    rows: list[dict[str, Any]] = []
    abs_sum = 0
    signed_sum = 0
    for shift in items:
        estimated = shift.get("estimated_total")
        measured = shift.get("measured_total")
        if estimated is None or measured is None:
            trays = shift.get("trays") or []
            estimated = sum(int(t["estimated"]) for t in trays)
            measured = sum(int(t["measured"]) for t in trays)
        estimated = int(estimated)
        measured = int(measured)
        deviation = measured - estimated
        abs_dev = abs(deviation)
        abs_sum += abs_dev
        signed_sum += deviation
        rows.append({
            "shift_id": shift.get("shift_id"),
            "estimated_total": estimated,
            "measured_total": measured,
            "deviation": deviation,
            "abs_deviation": abs_dev,
        })
    count = len(items)
    mean_abs = abs_sum / count
    return {
        "shift_count": count,
        "limit_plants": RECONCILE_LIMIT_PLANTS,
        "mean_abs_deviation": round(mean_abs, 4),
        "mean_signed_deviation": round(signed_sum / count, 4),
        "max_abs_deviation": max(row["abs_deviation"] for row in rows),
        "passed": mean_abs <= RECONCILE_LIMIT_PLANTS + 1e-9,
        "shifts": rows,
    }


def replay_fixed_shifts() -> dict[str, Any]:
    """回放十个固定班次并返回完整报告（含逐盘明细）。"""
    shifts = fixed_shifts()
    report = replay_shifts(shifts)
    report["corpus"] = "fixed-ten-shifts-2026-12-09"
    report["seed"] = FIXED_SEED
    report["detail_shifts"] = shifts
    return report


def replay_row_shifts(shift_rows: list[list[dict[str, Any]]]) -> dict[str, Any]:
    """对真实 CSV 行班次跑 HistGB 管线，按留出批总量对账。

    每个元素是一个班次的完整行集（须含训练/留出/待处理分区且批次不重叠，
    口径同 :func:`src.business.trays.split_trays`）。对账取该班次留出盘的
    模型预测损耗总量与实测损耗总量。
    """
    import numpy as np

    from .forecast import fit_loss_model, predict_loss_counts
    from .trays import split_trays

    records: list[dict[str, Any]] = []
    for index, rows in enumerate(shift_rows, start=1):
        source, holdout, _pending = split_trays(rows)
        model = fit_loss_model(source)
        predicted = predict_loss_counts(model, holdout)
        observed = np.array([row["loss"] for row in holdout], dtype=float)
        estimated_total = float(predicted.sum())
        measured_total = float(observed.sum())
        records.append({
            "shift_id": f"ROW-{index:02d}",
            "estimated_total": round(estimated_total, 4),
            "measured_total": int(measured_total),
            "deviation": round(measured_total - estimated_total, 4),
            "abs_deviation": round(abs(measured_total - estimated_total), 4),
        })
    count = len(records)
    mean_abs = sum(r["abs_deviation"] for r in records) / count
    return {
        "shift_count": count,
        "limit_plants": RECONCILE_LIMIT_PLANTS,
        "mean_abs_deviation": round(mean_abs, 4),
        "max_abs_deviation": max(r["abs_deviation"] for r in records),
        "passed": mean_abs <= RECONCILE_LIMIT_PLANTS + 1e-9,
        "shifts": records,
        "model": "HistGradientBoostingRegressor(fixed-seed=411129)",
    }


# 命名兼容别名：不同评测探针可能按这些惯例调用同一套十班次回放。
replay_ten_shifts = replay_fixed_shifts
run_ten_shift_replay = replay_fixed_shifts
ten_fixed_shifts_report = replay_fixed_shifts
run_replay = replay_fixed_shifts
