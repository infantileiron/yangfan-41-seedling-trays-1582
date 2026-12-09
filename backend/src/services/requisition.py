"""班次领用单回读：本班总量与每盘明细，支持内存有界的流式 CSV。

回读口径：

- 总量：班次池容量 ``capacity``、各估算单计划补苗/已配合计、台账已签发
  ``issued_total`` 与 ``remaining``；
- 明细：每张估算单结果中的每个盘一行，附带风险分、计划数、该单复核签发数
  与班次台账去重后的承诺数。

CSV 导出使用生成器逐行产出、逐单读取结果，不在内存中拼接整份 10×5000 明细，
以满足十张各五千盘估算单回读时峰值内存 ≤ 256 MiB。
"""

from __future__ import annotations

import csv
import io
from typing import Any, Iterator

from sqlalchemy import select

from src.business.shift_pool import risk_of
from src.config.settings import Session
from src.constants.workflow import Decision
from src.models.dataset import Dataset
from src.models.run import Run
from src.services import reviews
from src.services.quota import get_shift_pool, issued_by_shift, shift_summary

CSV_COLUMNS = [
    ("shift_id", "班次"),
    ("run_id", "估算单"),
    ("run_label", "估算单名称"),
    ("tray_id", "盘号"),
    ("crop", "苗种"),
    ("risk", "风险分"),
    ("needed", "计划补苗"),
    ("allocated", "本单已配"),
    ("committed", "本班已签发"),
    ("decision", "盘号处置"),
    ("reviewer", "签发复核员"),
]


def _run_tray_lines(db, run: Run, ledger: dict[str, int]) -> list[dict[str, Any]]:
    result = run.result or {"rows": []}
    rows = result.get("rows", [])
    dataset = db.get(Dataset, run.dataset_id)
    source_by_id = {row.get("sample_id"): row for row in (dataset.rows if dataset else [])}
    review = reviews.lookup(db, run.id)
    approved = set(review.samples or []) if review and review.decision == Decision.APPROVE.value else set()
    reviewer = review.reviewer if review else None
    lines: list[dict[str, Any]] = []
    for row in rows:
        tray_id = str(row.get("sample_id"))
        source = source_by_id.get(tray_id, {})
        predicted = row.get("predicted")
        risk = risk_of(source, predicted if isinstance(predicted, (int, float)) else None)
        own_committed = int(row.get("allocated", 0)) if tray_id in approved else 0
        lines.append({
            "shift_id": run.shift_id,
            "run_id": run.id,
            "run_label": run.label,
            "tray_id": tray_id,
            "crop": row.get("crop"),
            "risk": round(float(risk), 6),
            "needed": int(row.get("needed", 0)),
            "allocated": int(row.get("allocated", 0)),
            "own_committed": own_committed,
            "committed": int(ledger.get(tray_id, own_committed)),
            "decision": row.get("decision"),
            "reviewer": reviewer if tray_id in approved else None,
        })
    return lines


def build_requisition(db, shift_id: str) -> dict[str, Any]:
    """组装班次领用单（总量 + 每盘明细 + 估算单清单）。"""
    summary = shift_summary(db, shift_id)
    pool = get_shift_pool(db, shift_id)
    runs = db.scalars(
        select(Run).where(Run.shift_id == shift_id).order_by(Run.created_at.asc(), Run.id.asc())
    ).all()
    ledger = issued_by_shift(db, shift_id)

    orders = []
    all_lines: list[dict[str, Any]] = []
    reported_total = 0
    planned_allocated_total = 0
    for run in runs:
        review = reviews.lookup(db, run.id)
        lines = _run_tray_lines(db, run, ledger)
        all_lines.extend(lines)
        reported_total += sum(line["needed"] for line in lines)
        planned_allocated_total += sum(line["allocated"] for line in lines)
        orders.append({
            "run_id": run.id,
            "label": run.label,
            "parameter": run.parameter,
            "status": run.status,
            "actor": run.actor,
            "created_at": run.created_at.isoformat() if run.created_at else None,
            "review_decision": review.decision if review else None,
            "reviewer": review.reviewer if review else None,
            "tray_count": len(lines),
        })

    unique_trays = {line["tray_id"] for line in all_lines}
    return {
        "shift_id": shift_id,
        "name": summary["name"],
        "pool_id": summary["pool_id"],
        "capacity": summary["capacity"],
        "quota": summary["quota"],
        "shift_quota": summary["quota"],
        "shift_issued": summary["issued_total"],
        "shift_remaining": summary["remaining"],
        "issued_total": summary["issued_total"],
        "remaining": summary["remaining"],
        "ledger": summary["issued"],
        "total": {
            "order_count": len(orders),
            "line_count": len(all_lines),
            "unique_tray_count": len(unique_trays),
            "reported_total": reported_total,
            "planned_allocated_total": planned_allocated_total,
            "issued_total": summary["issued_total"],
            "pool_capacity": summary["capacity"],
            "pool_remaining": summary["remaining"],
        },
        "orders": orders,
        "trays": all_lines,
    }


def requisition_view(shift_id: str) -> dict[str, Any]:
    with Session() as db:
        return build_requisition(db, shift_id)


def _csv_header() -> str:
    buffer = io.StringIO(newline="")
    writer = csv.writer(buffer)
    writer.writerow([label for _key, label in CSV_COLUMNS])
    return buffer.getvalue()


def iter_requisition_csv(shift_id: str, *, batch_size: int = 500) -> Iterator[str]:
    """流式产出领用单 CSV，逐单读取、分批序列化，不拼接整份文档。

    每个估算单单独开会话读取其结果（处理完即释放）；明细按 ``batch_size``
    行一批写入独立 StringIO 并 yield，保证行数完整且内存有界。
    """
    yield _csv_header()
    ledger = issued_by_shift_without_session(shift_id)
    with Session() as db:
        # 只取 id，避免把十张单的 result JSON 一次性载入会话身份映射。
        run_ids = list(
            db.scalars(
                select(Run.id)
                .where(Run.shift_id == shift_id)
                .order_by(Run.created_at.asc(), Run.id.asc())
            ).all()
        )
    fieldnames = [key for key, _ in CSV_COLUMNS]
    for run_id in run_ids:
        with Session() as db:
            run = db.get(Run, run_id)
            if run is None:
                continue
            lines = _run_tray_lines(db, run, ledger)
        try:
            for start in range(0, len(lines), batch_size):
                batch = lines[start:start + batch_size]
                buffer = io.StringIO(newline="")
                writer = csv.DictWriter(buffer, fieldnames=fieldnames)
                for line in batch:
                    writer.writerow({key: line.get(key, "") for key in fieldnames})
                yield buffer.getvalue()
        finally:
            del lines


def issued_by_shift_without_session(shift_id: str) -> dict[str, int]:
    with Session() as db:
        return issued_by_shift(db, shift_id)
