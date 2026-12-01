
from __future__ import annotations

import json
import sqlite3
from collections import OrderedDict

from fastapi import HTTPException
from pdf_routes import DB_PATH, find_document, prepare_schema

LABELS = ("TARGET", "RATE", "SPEND", "LIMIT", "SPEND_EXCL", "BENEFIT_EXCL")


def _connection():
    conn = sqlite3.connect(DB_PATH, timeout=10)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


def _table_exists(conn, table):
    return conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)).fetchone() is not None


def _column_exists(conn, table, col):
    return col in {r[1] for r in conn.execute(f"PRAGMA table_info({table})")}


def _analysis_info(conn, document_id):
    if not _table_exists(conn, "analysis_jobs"):
        return {"analysis_id": None, "status": "not_started", "message": None}
    job = conn.execute(
        """SELECT analysis_id, status, message FROM analysis_jobs
           WHERE document_id=? ORDER BY created_at DESC, rowid DESC LIMIT 1""",
        (document_id,),
    ).fetchone()
    return dict(job) if job else {"analysis_id": None, "status": "not_started", "message": None}


def get_document_list():
    """GET /api/documents: PDF 목록, 분석 상태를 기존 응답에 추가."""
    prepare_schema()
    with _connection() as conn:
        rows = conn.execute(
            """SELECT document_id, data_origin, original_filename, stored_filename, uploaded_at
               FROM documents ORDER BY uploaded_at DESC, rowid DESC"""
        ).fetchall()
        data = []
        for doc in rows:
            analysis = _analysis_info(conn, doc["document_id"])
            doc_id = doc["document_id"]
            data.append({
                "document_id": doc_id,
                "data_origin": doc["data_origin"],
                "original_filename": doc["original_filename"],
                "uploaded_at": doc["uploaded_at"],
                "has_pdf": bool(doc["stored_filename"]),
                "pdf_url": f"/api/documents/{doc_id}/pdf" if doc["stored_filename"] else None,
                "analysis_id": analysis["analysis_id"],
                "analysis_status": analysis["status"],
            })
        return data


def get_document_detail(document_id: str):
    """GET /api/documents/{document_id}: PDF + 원문 + 실행별 결과 + 최신 검토."""
    doc = find_document(document_id)  # 없으면 404
    with _connection() as conn:
        analysis = _analysis_info(conn, document_id)
        has_page = _column_exists(conn, "blocks", "source_page")
        page_col = "source_page" if has_page else "NULL AS source_page"
        blocks = [dict(r) for r in conn.execute(
            f"SELECT block_id, text, {page_col} FROM blocks WHERE document_id=? ORDER BY rowid",
            (document_id,),
        ).fetchall()]
        block_pages = {b["block_id"]: b["source_page"] for b in blocks}

        has_benefit = _column_exists(conn, "predictions", "benefit_id")
        has_extra = _column_exists(conn, "predictions", "extra_json")
        benefit_col = "p.benefit_id" if has_benefit else "NULL AS benefit_id"
        extra_col = "p.extra_json" if has_extra else "NULL AS extra_json"
        runs = []
        # 예전 데이터도 포함. 원본/검토 버전은 덮어쓰지 않음.
        for run in conn.execute(
            """SELECT run_id, document_id, extractor_type, offset_unit FROM runs
               WHERE document_id=? ORDER BY rowid""", (document_id,),
        ).fetchall():
            run_id = run["run_id"]
            preds = conn.execute(
                f"""SELECT p.id, p.block_id, p.label, p.start_offset,
                           p.end_offset, p.raw_text, {benefit_col}, {extra_col}
                    FROM predictions p
                    JOIN blocks b ON b.block_id=p.block_id
                    WHERE p.run_id=? AND b.document_id=? ORDER BY p.id""",
                (run_id, document_id),
            ).fetchall()
            review_row = conn.execute(
                """SELECT revision, base_revision, review_status, reason, items_json, created_at
                   FROM reviews WHERE run_id=? ORDER BY revision DESC LIMIT 1""",
                (run_id,),
            ).fetchone()
            latest_review = None
            reviewed_items = {}
            if review_row:
                latest_review = {k: review_row[k] for k in
                                 ("revision", "base_revision", "review_status", "reason", "created_at")}
                latest_review["items"] = json.loads(review_row["items_json"])
                reviewed_items = {i["prediction_id"]: i for i in latest_review["items"]}

            items = []
            for p in preds:
                meta = json.loads(p["extra_json"] or "{}")
                # 원문 페이지는 블록 단위가 기본. 보조적으로 span.page를 사용.
                page = block_pages.get(p["block_id"]) or meta.get("page")
                saved_review = reviewed_items.get(p["id"])
                items.append({
                    "prediction_id": p["id"],
                    "block_id": p["block_id"],
                    "benefit_id": p["benefit_id"],
                    "type": p["label"],
                    "start": p["start_offset"],
                    "end": p["end_offset"],
                    "original_value": p["raw_text"],
                    "reviewed_value": saved_review.get("reviewed_value") if saved_review else None,
                    "condition_status": saved_review.get("condition_status", "extracted") if saved_review else "extracted",
                    "has_saved_review": saved_review is not None,
                    "source_page": page,
                    "evidence": meta.get("evidence"),
                    "metadata": meta,
                })

            # benefit_id가 없는 초창기 모델 결과는 임의로 여러 혜택에 연결하지 않음.
            grouped = OrderedDict()
            for p in items:
                key = p["benefit_id"] or f"unassigned:{p['block_id']}"
                grouped.setdefault(key, []).append(p)
            benefits = []
            for key, predictions in grouped.items():
                benefits.append({
                    "benefit_id": None if key.startswith("unassigned:") else key,
                    "group_key": key,
                    "grouping_confirmed": not key.startswith("unassigned:"),
                    "conditions": [
                        {"type": label,
                         "status": "extracted" if any(v["type"] == label for v in predictions) else "unknown",
                         "items": [v for v in predictions if v["type"] == label]}
                        for label in LABELS
                    ],
                })
            runs.append({
                "run_id": run_id,
                "extractor_type": run["extractor_type"],
                "offset_unit": run["offset_unit"],
                "original_predictions": items,
                "latest_review": latest_review,
                "benefits": benefits,
            })

    return {
        "document_id": doc["document_id"],
        "data_origin": doc["data_origin"],
        "original_filename": doc["original_filename"],
        "uploaded_at": doc["uploaded_at"],
        "has_pdf": bool(doc["stored_filename"]),
        "pdf_url": f"/api/documents/{document_id}/pdf" if doc["stored_filename"] else None,
        "analysis": analysis,
        "blocks": blocks,
        "runs": runs,
        "condition_types": list(LABELS),
        "note": "미추출 조건 unknown은 명시적으로 혜택이 없다는 의미가 아닙니다.",
    }
