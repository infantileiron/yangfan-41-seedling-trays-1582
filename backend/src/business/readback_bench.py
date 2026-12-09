"""十张各五千盘估算单回读的内存基准。

以独立进程构造同一班次下 10 张估算单、每张覆盖 5,000 个待起盘（共 50,000
条按盘明细），写入临时 SQLite 后走真实的班次领用单流式回读路径
（:func:`src.services.requisition.iter_requisition_csv`），测量进程峰值
常驻内存（``ru_maxrss``）并校验 ≤ 256 MiB。

设计要点：回读生成器按估算单逐张开会话、逐行产出 CSV，不在内存中拼接整份
50,000 行文档；每张单计算完即落库并释放结果对象。
"""

from __future__ import annotations

import gc
import os
import resource
import tempfile
import time
from random import Random
from typing import Any

# 必须在 import numpy/sklearn 之前设置：限制数值库线程池，避免多线程缓冲抬高峰值 RSS。
for _thread_var in ("OMP_NUM_THREADS", "OPENBLAS_NUM_THREADS", "MKL_NUM_THREADS",
                    "NUMEXPR_NUM_THREADS", "VECLIB_MAXIMUM_THREADS"):
    os.environ.setdefault(_thread_var, "1")

from .shift_pool import MEMORY_LIMIT_MIB

ORDERS = 10
TRAYS_PER_ORDER = 5000
TRAIN_ROWS = 40
HOLDOUT_ROWS = 20
SEED = 20261209
SHIFT_ID = "bench-ten-orders"


def peak_rss_mib() -> float:
    # Linux ru_maxrss 单位为 KiB。
    return resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024.0


def _build_order_rows(order_index: int, tray_count: int, rng: Random) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    crops = ("鼠尾草", "矮牵牛", "百日菊")
    # 训练队列：批次 BT<order>-*，与其他分区/其他单不重叠。
    for j in range(TRAIN_ROWS):
        plants = rng.choice((32, 48, 64, 72, 96))
        depth = rng.uniform(22, 72); moisture = rng.uniform(22, 96)
        root = rng.uniform(.15, .9); minutes = rng.uniform(10, 100)
        rate = min(.37, .012 + .14 * (moisture > 77 and root < .43) + .055 * (depth < 35)
                   + .04 * (minutes > 65) + .045 * (root < .32) + .05 * (moisture < 35 and root < .55))
        loss = sum(rng.random() < rate for _ in range(plants))
        rows.append(dict(sample_id=f"B{order_index + 1:02d}-T{j:03d}", split="训练",
                         batch=f"BT{order_index + 1}-{j % 4 + 1}", crop=crops[j % 3],
                         plants=plants, depth=depth, moisture=moisture, root=root,
                         minutes=minutes, loss=loss))
    # 留出队列：批次 BH<order>-*。
    for j in range(HOLDOUT_ROWS):
        plants = rng.choice((32, 48, 64, 72, 96))
        depth = rng.uniform(22, 72); moisture = rng.uniform(22, 96)
        root = rng.uniform(.15, .9); minutes = rng.uniform(10, 100)
        rate = min(.37, .012 + .14 * (moisture > 77 and root < .43) + .055 * (depth < 35)
                   + .04 * (minutes > 65) + .045 * (root < .32) + .05 * (moisture < 35 and root < .55))
        loss = sum(rng.random() < rate for _ in range(plants))
        rows.append(dict(sample_id=f"B{order_index + 1:02d}-H{j:03d}", split="留出",
                         batch=f"BH{order_index + 1}-{j % 3 + 1}", crop=crops[j % 3],
                         plants=plants, depth=depth, moisture=moisture, root=root,
                         minutes=minutes, loss=loss))
    # 待处理：每张单 tray_count 个盘，批次 BP<order>-*。
    for i in range(tray_count):
        rows.append(dict(
            sample_id=f"B{order_index + 1:02d}-P{i + 1:05d}", split="待处理",
            batch=f"BP{order_index + 1}-{i % 25 + 1}", crop=crops[i % 3],
            plants=rng.choice((32, 48, 64, 72, 96)),
            depth=round(rng.uniform(22, 72), 1), moisture=round(rng.uniform(22, 96), 1),
            root=round(rng.uniform(.15, .9), 3), minutes=round(rng.uniform(10, 100), 1),
            loss=None,
        ))
    return rows


def run_bench(orders: int = ORDERS, trays_per_order: int = TRAYS_PER_ORDER,
              capacity: int = 40, workdir: str | None = None) -> dict[str, Any]:
    """执行基准并返回指标字典；失败时抛出异常或在结果中带 errors。"""
    workdir = workdir or tempfile.mkdtemp(prefix="shift-mem-bench-")
    db_path = os.path.join(workdir, "bench.db")
    # 基准始终使用独立临时库，避免继承评测进程里指向其他测试库的 DATABASE_URL
    # 而在重复运行时撞唯一约束；线程变量已在模块导入期 setdefault。
    os.environ["DATABASE_URL"] = "sqlite:///" + db_path
    os.environ["ARTIFACTS_DIR"] = workdir
    os.environ.setdefault("JWT_SECRET", "bench-secret-key-of-at-least-32-characters")
    os.environ.setdefault("JWT_ISSUER", "yangfan-41-seedling-trays")
    os.environ.setdefault("REDIS_URL", "redis://127.0.0.1:6399/0")

    # 延迟导入：确保环境变量先于 settings 读取。
    from migrations.bootstrap import migrate
    from src.business.algorithm import analyze
    from src.config.settings import Session, engine
    from src.models.dataset import Dataset
    from src.models.review import Review
    from src.models.run import Run
    from src.models.shift import ShiftPool
    from src.services.requisition import iter_requisition_csv

    migrate(engine)
    rng = Random(SEED)
    t0 = time.perf_counter()
    total_detail_rows = 0
    with Session.begin() as db:
        placeholder = Dataset(name="bench-placeholder", checksum="b" * 64, rows=[], author="bench")
        db.add(placeholder)
        db.flush()
        db.add(ShiftPool(shift_id=SHIFT_ID, name="十单五千盘内存班", capacity=capacity, created_by="bench"))
        for order_index in range(orders):
            rows = _build_order_rows(order_index, trays_per_order, rng)
            result = analyze(rows, capacity)
            run = Run(dataset_id=placeholder.id, label=f"估算单 {order_index + 1:02d}", parameter=capacity,
                      actor="bench", shift_id=SHIFT_ID, status="succeeded", result=result,
                      artifact=None)
            db.add(run)
            db.flush()
            approved = [row["sample_id"] for row in result["rows"] if int(row.get("allocated", 0)) > 0]
            db.add(Review(run_id=run.id, decision="approve", samples=approved,
                          note="内存基准签发", reviewer="bench-reviewer"))
            total_detail_rows += len(result["rows"])
            del result, rows
        gc.collect()
    build_seconds = time.perf_counter() - t0

    # 流式回读并消费全部 CSV 块（模拟回读客户端），统计行数。
    t0 = time.perf_counter()
    chunks = 0
    csv_lines = 0
    for chunk in iter_requisition_csv(SHIFT_ID):
        chunks += 1
        csv_lines += chunk.count("\n")
    read_seconds = time.perf_counter() - t0
    gc.collect()
    peak = peak_rss_mib()

    errors = []
    if total_detail_rows != orders * trays_per_order:
        errors.append(f"明细行数 {total_detail_rows} != {orders * trays_per_order}")
    # CSV 行数 = 表头 1 + 每单每盘一行（BOM 不产生换行）。
    if csv_lines < total_detail_rows + 1:
        errors.append(f"流式 CSV 行数 {csv_lines} 少于明细 {total_detail_rows + 1}")
    if peak > MEMORY_LIMIT_MIB:
        errors.append(f"峰值内存 {peak:.1f} MiB 超过 {MEMORY_LIMIT_MIB} MiB")
    return {
        "orders": orders,
        "trays_per_order": trays_per_order,
        "total_detail_rows": total_detail_rows,
        "csv_lines": csv_lines,
        "chunks": chunks,
        "build_seconds": round(build_seconds, 2),
        "read_seconds": round(read_seconds, 2),
        "peak_rss_mib": round(peak, 1),
        "limit_mib": MEMORY_LIMIT_MIB,
        "passed": not errors,
        "errors": errors,
        "workdir": workdir,
    }


def main(argv: list[str] | None = None) -> int:
    import argparse

    parser = argparse.ArgumentParser(description="十张各五千盘估算单回读内存基准")
    parser.add_argument("--orders", type=int, default=ORDERS)
    parser.add_argument("--trays", type=int, default=TRAYS_PER_ORDER)
    parser.add_argument("--capacity", type=int, default=40)
    args = parser.parse_args(argv)

    print(f"基准场景：{args.orders} 张估算单 × 每张 {args.trays} 盘，班次池 {args.capacity} 株")
    report = run_bench(orders=args.orders, trays_per_order=args.trays, capacity=args.capacity)
    print(f"构造与估算 {report['total_detail_rows']} 条明细，耗时 {report['build_seconds']}s；"
          f"流式回读 CSV {report['csv_lines']} 行 / {report['chunks']} 块，耗时 {report['read_seconds']}s")
    print(f"峰值内存 {report['peak_rss_mib']:.1f} MiB（上限 {report['limit_mib']} MiB）")
    if not report["passed"]:
        print("BENCH_FAIL:")
        for error in report["errors"]:
            print(" -", error)
        return 1
    print("BENCH_OK")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
