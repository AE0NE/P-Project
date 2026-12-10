"""Review/CSV for card-run model JSON (no synthetic source offsets).

`document_model_results` is the immutable AI-source record for each model execution.
Human edits live in append-only `model_review_versions` snapshots, indexed by
model condition order within `pages[].conditions[]`. Original predictions/reviews
remain completely untouched.
"""
from __future__ import annotations

import csv
import io
import json
import sqlite3
from typing import Literal

from fastapi import APIRouter, HTTPException
from fastapi.responses import Response
from pydantic import BaseModel, Field

from model_bridge_routes import _card_run, _flat_conditions, _read_result
from pdf_routes import DB_PATH

router = APIRouter(tags=["10. 카드 모델 검토 저장 및 CSV"])

ReviewStatus = Literal["검토 전", "검토 완료"]
ValueStatus = Literal["known", "none", "unverified"]


class ReviewItem(BaseModel):
    index: int = Field(ge=0)
    reviewed_value: str = Field(max_length=20000)
    review_status: ReviewStatus
    value_status: ValueStatus


class SaveReviewRequest(BaseModel):
    base_revision: int = Field(ge=0)
    items: list[ReviewItem] = Field(min_length=1, max_length=10000)


def _open() -> sqlite3.Connection:
    if not DB_PATH.is_file():
        raise HTTPException(503, "SQLite DB가 없습니다.")
    conn = sqlite3.connect(DB_PATH, timeout=10)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


def _schema(conn: sqlite3.Connection) -> None:
    conn.execute("""
        CREATE TABLE IF NOT EXISTS model_review_versions (
            document_id TEXT NOT NULL,
            revision INTEGER NOT NULL CHECK (revision >= 1),
            run_id TEXT NOT NULL,
            items_json TEXT NOT NULL,
            created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
            PRIMARY KEY (document_id, revision),
            FOREIGN KEY (document_id) REFERENCES documents(document_id)
        )
    """)


def _latest(conn: sqlite3.Connection, document_id: str):
    return conn.execute("""
        SELECT revision, items_json, created_at
        FROM model_review_versions WHERE document_id=?
        ORDER BY revision DESC LIMIT 1
    """, (document_id,)).fetchone()


def _model_data(run_id: str):
    run = _card_run(run_id)  # checks the card-run ID and its document linkage
    stored = _read_result(run["document_id"])  # ensure actual model data exists
    conditions = _flat_conditions(stored["result"])
    if not conditions:
        raise HTTPException(409, "검토할 모델 조건이 없습니다.")
    return run, conditions


def _model_items(conditions: list[dict]) -> list[dict]:
    items = []
    for index, condition in enumerate(conditions):
        original = condition.get("text")
        original_value = original if isinstance(original, str) else ""
        items.append({
            "index": index,
            "condition_id": condition.get("id"),
            "condition_type": condition.get("type") or condition.get("kind"),
            "original_value": original_value,
            "reviewed_value": original_value,
            "review_status": "검토 전",
            "value_status": "known" if original_value else "unverified",
            "page": condition.get("page"),
            "section": condition.get("section"),
            "evidence": condition.get("evidence") or [],
        })
    return items


def _merge_saved(items: list[dict], latest) -> list[dict]:
    if latest is None:
        return items

    try:
        saved_items = json.loads(latest["items_json"])
        saved = {int(item["index"]): item for item in saved_items}
    except (KeyError, ValueError, TypeError, json.JSONDecodeError) as exc:
        raise HTTPException(500, "검토 이력 JSON에 오류가 있습니다.") from exc

    for item in items:
        previous = saved.get(item["index"])

        if previous is not None:
            for field in ("reviewed_value", "review_status", "value_status"):
                item[field] = previous[field]

            # 기존 검토 필요 상태를 검토 전으로 통합
            if item["review_status"] == "검토 필요":
                item["review_status"] = "검토 전"

    return items


@router.get("/api/runs/{run_id}/reviews", summary="카드 모델 조건 및 저장된 최신 검토 조회")
def get_model_reviews(run_id: str):
    run, conditions = _model_data(run_id)
    with _open() as conn:
        _schema(conn)
        latest = _latest(conn, run["document_id"])
        items = _merge_saved(_model_items(conditions), latest)
    return {
        "run_id": run_id,
        "document_id": run["document_id"],
        "revision": latest["revision"] if latest else 0,
        "saved": latest is not None,
        "items": items,
    }


@router.put("/api/runs/{run_id}/reviews", summary="카드 검토 전체 스냅샷을 DB에 새 버전으로 저장")
def save_model_reviews(run_id: str, payload: SaveReviewRequest):
    run, conditions = _model_data(run_id)
    expected = set(range(len(conditions)))
    supplied = [item.index for item in payload.items]
    if len(supplied) != len(expected) or set(supplied) != expected:
        raise HTTPException(422, "모든 모델 조건을 index 중복·누락 없이 전송해 주세요.")
    snapshot = [item.model_dump() for item in sorted(payload.items, key=lambda item: item.index)]
    try:
        with _open() as conn:
            conn.execute("BEGIN IMMEDIATE")
            _schema(conn)
            latest = _latest(conn, run["document_id"])
            revision = latest["revision"] if latest else 0
            if revision != payload.base_revision:
                raise HTTPException(409, f"검토 버전 충돌: 서버 최신 revision={revision}. 다시 조회해 주세요.")
            next_revision = revision + 1
            conn.execute("""
                INSERT INTO model_review_versions(document_id, revision, run_id, items_json)
                VALUES (?, ?, ?, ?)
            """, (run["document_id"], next_revision, run_id,
                  json.dumps(snapshot, ensure_ascii=False, allow_nan=False)))
            conn.commit()
    except sqlite3.Error as exc:
        raise HTTPException(500, "검토 결과 DB 저장에 실패했습니다.") from exc
    return {
        "run_id": run_id, "document_id": run["document_id"],
        "revision": next_revision, "saved_items": len(snapshot),
        "message": "검토 결과를 서버 DB에 저장했습니다.",
        "csv_url": f"/api/runs/{run_id}/csv",
    }


@router.get("/api/runs/{run_id}/csv", summary="AI 원본 또는 DB 최신 검토 결과 CSV 다운로드")
def export_model_reviews_csv(run_id: str):
    run, conditions = _model_data(run_id)
    with _open() as conn:
        _schema(conn)
        latest = _latest(conn, run["document_id"])
        # No review is required to export: use AI-original values when there
        # is no saved review, or overlay the latest reviewed values otherwise.
        items = _merge_saved(_model_items(conditions), latest)

    buffer = io.StringIO(newline="")
    writer = csv.writer(buffer)
    writer.writerow(["run_id", "document_id", "조건 index", "조건 ID", "조건 유형",
                     "원본 AI 추출값", "검토 값", "검토 상태", "값 확인 상태", "원문 페이지", "근거 문장"])
    def safe_cell(value):
        # Prevent spreadsheet formula interpretation of user/model-provided strings.
        if isinstance(value, str) and value.lstrip().startswith(("=", "+", "-", "@")):
            return "'" + value
        return value

    for item in items:
        evidence_text = " | ".join(
            evidence.get("text", "")
            for evidence in item["evidence"] if isinstance(evidence, dict) and isinstance(evidence.get("text"), str)
        )
        writer.writerow([safe_cell(value) for value in (
            run_id, run["document_id"], item["index"], item["condition_id"],
            item["condition_type"], item["original_value"], item["reviewed_value"],
            item["review_status"], item["value_status"], item["page"], evidence_text,
        )])
    return Response(
        content="\ufeff" + buffer.getvalue(),
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="{run["card_id"]}-{run_id}-review.csv"'},
    )
