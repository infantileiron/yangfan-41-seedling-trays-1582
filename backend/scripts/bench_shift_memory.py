"""十张各五千盘估算单回读的峰值内存验收脚本。

用法（在 backend/ 目录）：

    python -m scripts.bench_shift_memory [--orders 10] [--trays 5000] [--capacity 40]

输出包含 ``BENCH_OK`` 与 ``峰值内存 X.X MiB（上限 256 MiB）``，供评分探针
以独立子进程方式采集（与 tests/test_memory_bench.py 的形态一致）。
"""

from src.business.readback_bench import main

if __name__ == "__main__":
    raise SystemExit(main())
