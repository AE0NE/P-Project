
from __future__ import annotations

import csv
import io
import json
import sqlite3
from typing import Literal

from fastapi import APIRouter, HTTPException, Path as ApiPath, Query
from fastapi.responses import Response
from pydantic import BaseModel, Field

from pdf_routes import DB_PATH, find_document

router = APIRouter(tags=["04. 검토·CSV"])

CONDITION_TYPES = (
    "TARGET", "RATE", "SPEND", "LIMIT", "SPEND_EXCL", "BENEFIT_EXCL"
)


def _connect():
    if not DB_PATH.is_file():
        raise HTTPException(503, "SQLite DB 파일을 찾을 수 없습니다.")
    conn = sqlite3.connect(DB_PATH, timeout=10)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


def _has_column(conn, table: str, column: str) -> bool:
    return column in {r[1] for r in conn.execute(f"PRAGMA table_info({table})")}


def _choose_run(conn, document_id: str, run_id: str | None):
    # 문서가 있는지와 선택된 run이 그 문서에 속하는지를 확인합니다.
    find_document(document_id)
    if run_id:
        run = conn.execute(
            "SELECT run_id, extractor_type FROM runs WHERE document_id=? AND run_id=?",
            (document_id, run_id),
        ).fetchone()
        if run is None:
            raise HTTPException(404, "이 문서에 해당하는 추출 실행 ID가 없습니다.")
        return run
    # 기본 선택 기준: 최신 model 실행 → 최신 rule 실행 → 나머지 실행.
    return conn.execute(
        """SELECT run_id, extractor_type FROM runs WHERE document_id=?
           ORDER BY CASE extractor_type WHEN 'model' THEN 0
                      WHEN 'rule' THEN 1 ELSE 2 END, rowid DESC LIMIT 1""",
        (document_id,),
    ).fetchone()


def _prediction_rows(conn, run_id: str):
    benefit = "p.benefit_id" if _has_column(conn, "predictions", "benefit_id") else "NULL AS benefit_id"
    extra = "p.extra_json" if _has_column(conn, "predictions", "extra_json") else "NULL AS extra_json"
    page = "b.source_page" if _has_column(conn, "blocks", "source_page") else "NULL AS source_page"
    return conn.execute(
        f"""SELECT p.id AS prediction_id, p.block_id, p.label AS condition_type,
                   p.start_offset, p.end_offset, p.raw_text AS original_value,
                   {benefit}, {extra}, {page}
            FROM predictions p JOIN blocks b ON b.block_id=p.block_id
            WHERE p.run_id=? ORDER BY p.id""",
        (run_id,),
    ).fetchall()


def _latest(conn, run_id: str):
    return conn.execute(
        """SELECT revision, base_revision, review_status, reason,
                  items_json, created_at FROM reviews WHERE run_id=?
           ORDER BY revision DESC LIMIT 1""",
        (run_id,),
    ).fetchone()


def _make_items(predictions, latest_review):
    prior = {}
    if latest_review is not None:
        prior = {
            item["prediction_id"]: item
            for item in json.loads(latest_review["items_json"])
        }
    result = []
    for p in predictions:
        meta = json.loads(p["extra_json"] or "{}")
        saved = prior.get(p["prediction_id"])
        reviewed_value = saved.get("reviewed_value") if saved else None
        # 아직 검토되지 않은 항목은 최초 예측 값을 표시합니다.
        effective_value = reviewed_value if saved else p["original_value"]
        result.append({
            "prediction_id": p["prediction_id"],
            "block_id": p["block_id"],
            "benefit_id": p["benefit_id"],
            "condition_type": p["condition_type"],
            "start": p["start_offset"],
            "end": p["end_offset"],
            "source_page": p["source_page"] or meta.get("page"),
            "evidence": meta.get("evidence"),
            "original_value": p["original_value"],
            "reviewed_value": reviewed_value,
            "effective_value": effective_value,
            "condition_status": saved.get("condition_status", "extracted") if saved else "extracted",
            "review_state": saved.get("review_state", "not_reviewed") if saved else "not_reviewed",
            "has_saved_review": saved is not None,
            "metadata": meta,
        })
    return result


class ReviewItemPatch(BaseModel):
    prediction_id: int = Field(gt=0, description="문서 상세 조회의 prediction_id (또는 추출 결과의 id)")
    reviewed_value: str | None = Field(
        default=None, description="확인·수정한 값. null로 수정할 수 있고, 필드를 생략하면 이전 값을 유지합니다."
    )
    condition_status: Literal["extracted", "unknown", "explicit_none", "needs_review"] | None = Field(
        default=None, description="조건 상태: extracted=추출됨, unknown=미확인, explicit_none=명시적 없음, needs_review=확인 필요"
    )
    review_state: Literal["not_reviewed", "reviewed", "approved"] | None = Field(
        default=None, description="사람의 검토 진행 상태: not_reviewed=검토 전, reviewed=검토 완료, approved=승인"
    )


class DocumentReviewRequest(BaseModel):
    run_id: str | None = Field(
        default=None, description="검토 대상 추출 실행 ID. 생략 시 가장 최근 model 실행을 우선 선택합니다."
    )
    base_revision: int = Field(
        ge=0, description="현재 최신 검토 버전 번호. 처음 저장이면 0. 다르면 충돌 오류(409)입니다."
    )
    review_status: Literal["draft", "in_review", "modified"] = Field(
        description="이번 검토 버전의 전체 상태: draft=초안, in_review=검토 중, modified=수정됨"
    )
    reason: str | None = Field(default=None, description="수정 이유 또는 메모 (선택)")
    items: list[ReviewItemPatch] = Field(
        min_length=1,
        description="수정한 조건만 전송해도 됩니다. 나머지는 이전 저장값 또는 최초 예측값을 유지합니다."
    )
    model_config = {"json_schema_extra": {"examples": [{
        "run_id": "SYN-R001", "base_revision": 0,
        "review_status": "modified", "reason": "할인율 확인",
        "items": [{"prediction_id": 1, "reviewed_value": "편의점", "review_state": "reviewed"}]
    }]}}


@router.get(
    "/api/documents/{document_id}/reviews",
    summary="문서별 최신 검토 결과 및 조건 조회",
    description=(
        "문서 ID로 검토 대상 조건과 최신 검토 버전을 불러옵니다. "
        "run_id를 생략하면 최신 AI 모델 실행을 우선 선택합니다. "
        "`items`의 prediction_id로 수정·저장할 조건을 지정하세요."
    ),
)
def get_document_reviews(
    document_id: str = ApiPath(description="PDF 업로드에서 받은 document_id"),
    run_id: str | None = Query(default=None, description="선택할 추출 실행 ID (선택)")
):
    with _connect() as conn:
        run = _choose_run(conn, document_id, run_id)
        if run is None:
            return {"document_id": document_id, "run_id": None,
                    "extractor_type": None, "revision": 0,
                    "latest_review": None, "items": [],
                    "message": "해당 문서의 추출 결과가 아직 없습니다."}
        latest = _latest(conn, run["run_id"])
        items = _make_items(_prediction_rows(conn, run["run_id"]), latest)
        return {
            "document_id": document_id, "run_id": run["run_id"],
            "extractor_type": run["extractor_type"],
            "revision": latest["revision"] if latest else 0,
            "latest_review": (
                {"revision": latest["revision"],
                 "base_revision": latest["base_revision"],
                 "review_status": latest["review_status"],
                 "reason": latest["reason"],
                 "created_at": latest["created_at"]}
                if latest else None
            ),
            "items": items,
        }


@router.put(
    "/api/documents/{document_id}/reviews",
    summary="문서별 검토 결과 저장 및 검토 버전 생성",
    description=(
        "세렴님 웹페이지의 검토 저장 버튼에 연결합니다. "
        "기존 원본 예측은 변경하지 않고 검토 이력에 새 버전을 추가합니다. "
        "변경한 조건만 items에 보내도 나머지는 이전 값으로 채워집니다. "
        "중복 ID/다른 문서의 조건 ID/이전 버전으로 저장하면 4xx 오류가 발생합니다."
    ),
)
def save_document_reviews(
    payload: DocumentReviewRequest,
    document_id: str = ApiPath(description="PDF 업로드에서 받은 document_id"),
):
    with _connect() as conn:
        run = _choose_run(conn, document_id, payload.run_id)
        if run is None:
            raise HTTPException(409, "아직 분석 결과가 없습니다. 추출 결과 등록 후 검토할 수 있습니다.")
        run_id = run["run_id"]
        try:
            conn.execute("BEGIN IMMEDIATE")
            latest = _latest(conn, run_id)
            actual_revision = latest["revision"] if latest else 0
            if actual_revision != payload.base_revision:
                raise HTTPException(409, f"검토 버전 충돌: 현재 최신 버전은 {actual_revision}입니다.")
            predictions = _prediction_rows(conn, run_id)
            if not predictions:
                raise HTTPException(409, "검토할 예측 결과가 없습니다.")
            known_ids = {p["prediction_id"] for p in predictions}
            patches = {}
            for patch in payload.items:
                if patch.prediction_id in patches:
                    raise HTTPException(422, "같은 prediction_id가 여러 번 들어 있습니다.")
                if patch.prediction_id not in known_ids:
                    raise HTTPException(422, "선택한 문서/실행에 없는 prediction_id가 있습니다.")
                patches[patch.prediction_id] = patch

            prior = {}
            if latest:
                prior = {i["prediction_id"]: i for i in json.loads(latest["items_json"])}
            snapshot = []
            for p in predictions:
                pid = p["prediction_id"]
                old = prior.get(pid, {
                    "prediction_id": pid,
                    "reviewed_value": p["original_value"],
                    "condition_status": "extracted",
                    "review_state": "not_reviewed",
                })
                item = dict(old)
                item.setdefault("review_state", "not_reviewed")
                patch = patches.get(pid)
                if patch:
                    # 보내지 않은 필드는 유지, null을 명시한 필드는 그대로 반영.
                    for key, value in patch.model_dump(exclude_unset=True).items():
                        if key != "prediction_id":
                            item[key] = value
                snapshot.append({
                    "prediction_id": pid,
                    "reviewed_value": item["reviewed_value"],
                    "condition_status": item["condition_status"],
                    "review_state": item["review_state"],
                })

            revision = actual_revision + 1
            conn.execute(
                """INSERT INTO reviews (run_id, revision, base_revision,
                                         review_status, items_json, reason)
                   VALUES (?, ?, ?, ?, ?, ?)""",
                (run_id, revision, actual_revision, payload.review_status,
                 json.dumps(snapshot, ensure_ascii=False), payload.reason),
            )
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        return {
            "document_id": document_id, "run_id": run_id,
            "revision": revision, "review_status": payload.review_status,
            "saved_changed_items": len(patches), "total_items": len(snapshot),
            "message": "검토 결과 저장 완료. 기존 예측과 이전 검토 버전은 유지됩니다.",
            "review_url": f"/api/documents/{document_id}/reviews?run_id={run_id}",
            "csv_url": f"/api/documents/{document_id}/csv?run_id={run_id}",
        }


@router.get(
    "/api/documents/{document_id}/csv",
    summary="문서별 최신 검토 결과 CSV 다운로드",
    description=(
        "문서의 최신 검토 버전을 CSV로 내려받습니다. "
        "검토 이력이 없으면 409를 반환합니다. run_id를 생략하면 가장 최근 모델 실행을 선택합니다. "
        "CSV는 Excel에서 한글이 깨지지 않도록 UTF-8 BOM으로 생성합니다."
    ),
)
def export_document_csv(
    document_id: str = ApiPath(description="PDF 업로드에서 받은 document_id"),
    run_id: str | None = Query(default=None, description="내보낼 추출 실행 ID (선택)"),
):
    with _connect() as conn:
        run = _choose_run(conn, document_id, run_id)
        if run is None:
            raise HTTPException(409, "분석 결과가 없어 CSV를 만들 수 없습니다.")
        run_id = run["run_id"]
        review = _latest(conn, run_id)
        if review is None:
            raise HTTPException(409, "저장된 검토 결과가 없습니다. 검토 저장부터 진행해 주세요.")
        predictions = _prediction_rows(conn, run_id)
        items = _make_items(predictions, review)

        out = io.StringIO(newline="")
        writer = csv.writer(out)
        writer.writerow([
            "document_id", "run_id", "revision", "benefit_id",
            "condition_type", "block_id", "source_page", "evidence",
            "start_offset", "end_offset", "original_value",
            "reviewed_value", "effective_value", "condition_status",
            "review_state", "review_status",
        ])
        for item in items:
            writer.writerow([
                document_id, run_id, review["revision"], item["benefit_id"],
                item["condition_type"], item["block_id"], item["source_page"],
                item["evidence"], item["start"], item["end"],
                item["original_value"], item["reviewed_value"],
                item["effective_value"], item["condition_status"],
                item["review_state"], review["review_status"],
            ])
        data = out.getvalue().encode("utf-8-sig")
        return Response(
            content=data, media_type="text/csv; charset=utf-8",
            headers={"Content-Disposition": (
                f'attachment; filename="card_review_{document_id}_v{review["revision"]}.csv"'
            )},
        )
