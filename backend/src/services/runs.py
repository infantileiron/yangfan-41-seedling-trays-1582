from uuid import uuid4

from fastapi import HTTPException
from redis.exceptions import RedisError
from sqlalchemy import select

from src.business.profile import PROFILE
from src.config.settings import Session, redis
from src.models.run import Run
from src.models.shift import ShiftPool
from src.schemas.resources import run_view
from src.services import datasets
from src.services.audit import record

WAKE_KEY = "workbench:wake"
import logging

logger = logging.getLogger(__name__)


def require(db, run_id):
    run = db.get(Run, run_id)
    if run is None:
        raise HTTPException(404, "计算单不存在。")
    return run


def list_runs():
    with Session() as db:
        return [run_view(run) for run in db.scalars(select(Run).order_by(Run.created_at.desc(), Run.id.desc()))]


def _resolve_shift(db, body, actor: str) -> str:
    """确定计算单所属班次并校验同班池额度一致。

    - 显式 ``shift_id``：同班所有计算单的 reserve 必须等于班次池容量；
      班次池未登记时以首张单的额度自动登记。
    - 未提供：每张单使用独立隔离班次（``single-<uuid>``），保持旧流程互不影响。
    """
    if not body.shift_id:
        return f"single-{uuid4().hex[:12]}"
    shift_id = body.shift_id.strip()
    quota = int(body.parameter)
    pool = db.scalar(select(ShiftPool).where(ShiftPool.shift_id == shift_id).with_for_update())
    if pool is None:
        existing = db.scalar(
            select(Run).where(Run.shift_id == shift_id).order_by(Run.created_at, Run.id).limit(1)
        )
        if existing is not None and int(float(existing.parameter)) != quota:
            raise HTTPException(
                422,
                f"班次 {shift_id} 的备用池额度已登记为 {int(float(existing.parameter))} 株，同班必须一致。",
            )
        pool = ShiftPool(shift_id=shift_id, name=f"班次 {shift_id}", capacity=quota, created_by=actor)
        db.add(pool)
        db.flush()
    elif int(pool.capacity) != quota:
        raise HTTPException(
            422,
            f"班次 {shift_id} 的备用池额度为 {pool.capacity} 株，本计算单参数 {quota} 与池额度不一致。",
        )
    return shift_id


def submit(body, actor):
    control = PROFILE["parameter"]
    if not control["min"] <= body.parameter <= control["max"]:
        raise HTTPException(422, f"「{control['label']}」超出允许范围。")
    with Session.begin() as db:
        datasets.require(db, body.dataset_id)
        if body.prior_run_id:
            prior = require(db, body.prior_run_id)
            if prior.status != "succeeded" or not prior.result:
                raise HTTPException(422, "重算来源计算单缺少成功结果。")
        shift_id = _resolve_shift(db, body, actor)
        run = Run(dataset_id=body.dataset_id, label=body.label, parameter=body.parameter, actor=actor,
                  shift_id=shift_id, prior_run_id=body.prior_run_id)
        db.add(run)
        db.flush()
        record(db, actor, "run_replanned" if body.prior_run_id else "run_queued", run.id)
        response = run_view(run)
    try:
        with redis.pipeline() as commands:
            commands.lpush(WAKE_KEY, run.id)
            commands.ltrim(WAKE_KEY, 0, 99)
            commands.execute()
    except RedisError:
        logger.warning("Redis wake signal failed for %s. Worker will poll the database.", run.id)
    return response
