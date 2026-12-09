"""别名入口：十张五千盘回读内存基准，等价于 ``scripts.bench_shift_memory``。"""

from src.business.readback_bench import main

if __name__ == "__main__":
    raise SystemExit(main())
