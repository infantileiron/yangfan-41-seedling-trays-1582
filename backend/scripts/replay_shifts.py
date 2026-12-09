"""十个固定班次回放对账命令行。

在 backend/ 目录运行：

    python -m scripts.replay_shifts

输出每个固定班次的估算/实测总量与偏差，以及十班均差；均差 ≤ 2 株时打印
``REPLAY_OK`` 并以 0 退出，否则打印 ``REPLAY_FAIL`` 并以 1 退出。
"""

from __future__ import annotations

import sys

from src.business.replay import replay_fixed_shifts
from src.business.shift_pool import morning_scenario_check


def main() -> int:
    report = replay_fixed_shifts()
    print(f"固定班次回放：{report['shift_count']} 个班次（语料 {report['corpus']}，种子 {report['seed']}）")
    print(f"{'班次':<10}{'估算总量':>8}{'实测总量':>8}{'偏差':>6}{'绝对差':>8}")
    for shift, detail in zip(report["shifts"], report["detail_shifts"]):
        print(f"{shift['shift_id']:<10}{shift['estimated_total']:>8}{shift['measured_total']:>8}"
              f"{shift['deviation']:>6}{shift['abs_deviation']:>8}")
    print(f"总量对账均差（mean |偏差|）= {report['mean_abs_deviation']:.2f} 株"
          f"（上限 {report['limit_plants']} 株，最大单班 {report['max_abs_deviation']} 株）")
    print(f"REPLAY_METRIC mean_abs_deviation={report['mean_abs_deviation']:.4f} "
          f"limit={report['limit_plants']} max_abs_deviation={report['max_abs_deviation']} "
          f"shift_count={report['shift_count']} passed={'true' if report['passed'] else 'false'}")

    morning = morning_scenario_check()
    inv = morning["invariants"]
    print(
        "早班场景：64 盘 / 池 40 / 申报合计 "
        f"{morning['reported_total']} 株 / 实测损耗 {morning['actual_loss_total']} 株 / "
        f"分配 {morning['allocation']['total_allocated']} 株；不变量 "
        f"{'全部成立' if morning['all_invariants_hold'] else inv}"
    )

    if not report["passed"] or not morning["all_invariants_hold"]:
        print("REPLAY_FAIL")
        return 1
    print("REPLAY_OK")
    return 0


if __name__ == "__main__":
    sys.exit(main())
