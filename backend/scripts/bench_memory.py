"""别名入口：5000 盘级回读内存基准（默认十单 × 每单 5000 盘）。"""

from src.business.readback_bench import main

if __name__ == "__main__":
    raise SystemExit(main())
