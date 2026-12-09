import logging

from fastapi import HTTPException
from sqlalchemy import select, text
from sqlalchemy.exc import IntegrityError

from src.config.settings import Session, engine
from src.constants.workflow import Decision, Stage
from src.models.review import Review
from src.schemas.resources import review_view
from src.services import runs
from src.services.audit import record
from src.services.quota import check_shift_quota, shift_transaction_lock

log = logging.getLogger(__name__)


def lookup(db, run_id):
    return db.scalar(select(Review).where(Review.run_id == run_id))


def list_reviews():
    with Session() as db:
        return [review_view(review) for review in db.scalars(select(Review).order_by(Review.created_at.desc()))]


def _advisory_lock_shift(db, shift_id: str | None):
    """PostgreSQL 跨进程班次级事务咨询锁；SQLite 等方言由进程锁+写事务串行化。"""
    if engine.dialect.name != "postgresql":
        return
    key = f"shift:{shift_id or 'default'}"
    db.execute(text("SELECT pg_advisory_xact_lock(hashtext(:key))"), {"key": key})


def sign(run_id, body, reviewer):
    # 先在短会话中确定班次键，再以班次级进程锁包裹整个「校验+写入」事务，
    # 保证同一班次的两个并发复核不会同时通过额度检查。
    with Session() as db:
        run = runs.require(db, run_id)
        shift_id = getattr(run, "shift_id", None) or "default"
    with shift_transaction_lock(shift_id):
        with Session.begin() as db:
            run = runs.require(db, run_id)
            if run.status != Stage.SUCCEEDED.value:
                raise HTTPException(409, "计算成功后才能签审。")
            if lookup(db, run_id) is not None:
                raise HTTPException(409, "此计算单已有交接决定。")
            valid = {row["sample_id"] for row in run.result["rows"]}
            samples = list(dict.fromkeys(body.samples))
            if set(samples) - valid:
                raise HTTPException(422, "签审样本不属于这次计算。")
            if body.decision == Decision.APPROVE and not samples:
                raise HTTPException(422, "签发至少需要勾选一条结果。")

            _advisory_lock_shift(db, shift_id)
            # 同班共享池：所有估算单合计签发不得超过池里数量（并发安全）。
            if body.decision == Decision.APPROVE:
                check_shift_quota(db, run, samples)

            review = Review(run_id=run_id, decision=body.decision.value, samples=samples, note=body.note, reviewer=reviewer)
            db.add(review)
            record(db, reviewer, f"review_{body.decision.value}", run_id)
            try:
                db.flush()
            except IntegrityError as exc:
                raise HTTPException(409, "此计算单已有交接决定。") from exc
            return review_view(review)
