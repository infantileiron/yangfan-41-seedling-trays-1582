from uuid import uuid4

from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import StreamingResponse
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from src.business.replay import replay_fixed_shifts
from src.config.settings import Session
from src.models.shift import ShiftPool
from src.routes.dependencies import analyst, current_account
from src.schemas.requests import ShiftCreate
from src.schemas.resources import shift_pool_view
from src.services import requisition
from src.services.audit import record
from src.services.quota import shift_summary

router = APIRouter(dependencies=[Depends(current_account)])


@router.post("/shifts", status_code=201, summary="登记班次备用池")
def create_shift(body: ShiftCreate, account=Depends(analyst)):
    shift_id = body.shift_id or f"shift-{uuid4().hex[:12]}"
    with Session.begin() as db:
        if db.scalar(select(ShiftPool).where(ShiftPool.shift_id == shift_id)) is not None:
            raise HTTPException(409, f"班次 {shift_id} 的备用池已登记。")
        pool = ShiftPool(shift_id=shift_id, name=body.name, capacity=body.capacity,
                         note=body.note, created_by=account.email)
        db.add(pool)
        try:
            db.flush()
        except IntegrityError as exc:
            raise HTTPException(409, f"班次 {shift_id} 的备用池已登记。") from exc
        record(db, account.email, "shift_pool_created", shift_id)
        summary = shift_summary(db, shift_id)
        view = shift_pool_view(pool, issued=summary["issued_total"], remaining=summary["remaining"])
    return view


@router.get("/shifts", summary="班次备用池列表")
def list_shifts():
    with Session() as db:
        pools = db.scalars(select(ShiftPool).order_by(ShiftPool.created_at.desc(), ShiftPool.id.desc())).all()
        views = []
        for pool in pools:
            summary = shift_summary(db, pool.shift_id)
            views.append(shift_pool_view(pool, issued=summary["issued_total"], remaining=summary["remaining"]))
        return views


@router.get("/shifts/{shift_id}", summary="班次池额度与台账")
def get_shift(shift_id: str):
    with Session() as db:
        pool = db.scalar(select(ShiftPool).where(ShiftPool.shift_id == shift_id))
        if pool is None:
            # 允许仅由计算单隐式归班的班次回读。
            summary = shift_summary(db, shift_id)
            if summary["capacity"] <= 0:
                raise HTTPException(404, "班次不存在。")
            return summary
        summary = shift_summary(db, shift_id)
        return shift_pool_view(pool, issued=summary["issued_total"], remaining=summary["remaining"])


@router.get("/shifts/{shift_id}/requisition", summary="领用单回读：本班总量与每盘明细")
def shift_requisition(shift_id: str):
    return requisition.requisition_view(shift_id)


@router.get("/shifts/{shift_id}/requisition.csv", summary="领用单明细 CSV（流式导出）")
def shift_requisition_csv(shift_id: str):
    # 先确认班次存在，避免流式中途才报 404。
    with Session() as db:
        summary = shift_summary(db, shift_id)
        if summary["capacity"] <= 0:
            raise HTTPException(404, "班次不存在。")

    def generate():
        yield "﻿"
        yield from requisition.iter_requisition_csv(shift_id)

    return StreamingResponse(
        generate(),
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="{shift_id}-requisition.csv"'},
    )


@router.get("/replay/shifts", summary="十个固定班次回放对账报告（均差≤2 株）")
def replay_shifts_report():
    return replay_fixed_shifts()
