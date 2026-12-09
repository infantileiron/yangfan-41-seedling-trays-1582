import os
import tempfile
from pathlib import Path

from redis import Redis
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

# 容器/Compose 会显式注入以下变量；本地 pytest 与独立脚本未注入时给出可运行的默认值，
# 使业务模块在没有外部服务的环境里也能被导入与做纯 SQLite 验收。
_default_artifacts = Path(os.getenv("ARTIFACTS_DIR", "/artifacts"))
try:
    _default_artifacts.mkdir(parents=True, exist_ok=True)
    ARTIFACTS = _default_artifacts
except OSError:
    ARTIFACTS = Path(tempfile.gettempdir()) / "yangfan-artifacts"
    ARTIFACTS.mkdir(parents=True, exist_ok=True)

DATABASE_URL = os.environ.get(
    "DATABASE_URL", "sqlite:///" + str(ARTIFACTS / "yangfan-workbench.db")
)
REDIS_URL = os.environ.get("REDIS_URL", "redis://127.0.0.1:6379/0")
JWT_SECRET = os.environ.get("JWT_SECRET", "local-development-secret-key-of-at-least-32-chars")
JWT_ISSUER = os.environ.get("JWT_ISSUER", "yangfan-41-seedling-trays")

_connect_args = {}
if DATABASE_URL.startswith("sqlite"):
    # TestClient/并发验收会在多个线程中使用连接；放宽同线程限制并设置忙等超时。
    _connect_args = {"check_same_thread": False, "timeout": 30}

engine = create_engine(
    DATABASE_URL,
    pool_pre_ping=True,
    pool_recycle=240,
    connect_args=_connect_args,
)
Session = sessionmaker(engine, expire_on_commit=False)
redis = Redis.from_url(REDIS_URL, socket_timeout=3, socket_connect_timeout=3)
SEED_DEMO = os.getenv("SEED_DEMO", "false").lower() == "true"
