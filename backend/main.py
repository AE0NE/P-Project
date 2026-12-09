import csv
import io
import json
import sqlite3
from pathlib import Path
from typing import Literal

from fastapi import FastAPI, HTTPException, Path as ApiPath, Query
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import Response
from pydantic import BaseModel, Field


# Swagger 기능 그룹. 프런트엔드는 01~04번을 사용합니다.
API_TAGS = [
    {"name": "01. PDF 문서 관리", "description": "PDF 업로드, 문서 목록, 원본 PDF 파일 조회"},
    {"name": "02. AI 분석", "description": "분석 요청과 상태 조회 (실제 AI 자동 실행은 아직 미연동)"},
    {"name": "03. 원문·조건 조회", "description": "문서 상세, 원문 블록과 추출 조건 조회"},
    {"name": "04. 검토·CSV", "description": "조건 수정·검토 이력·CSV 다운로드"},
    {"name": "05. 개발자용 API", "description": "추출 JSON 수신, run_id 기반 검토 및 규칙·모델 결과 비교"},
    {"name": "06. 서버 상태", "description": "FastAPI 연결 상태"},
]

app = FastAPI(
    title="카드봐줘체리 | 백엔드 API",
    description=(
        "프런트엔드 연동용 API는 **01~04번** 그룹에 있습니다. "
        "PDF 업로드와 분석 요청 접수는 가능하지만, **규칙·AI 모델 자동 분석은 아직 연결 전**입니다. "
        "추출 결과는 개발자용 수신 API를 통해 별도로 등록할 수 있습니다. "
        "document_id=문서, analysis_id=분석 요청, run_id=추출 실행입니다."
    ),
    openapi_tags=API_TAGS,
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=False,
    allow_methods=["*"],
    allow_headers=["*"],
)

BASE_DIR = Path(__file__).resolve().parent
DB_PATH = BASE_DIR / "local_data" / "card_cherry.db"


def get_db():
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    return conn


def get_latest_review(run_id: str):
    conn = get_db()
    try:
        row = conn.execute(
            """
            SELECT run_id, revision, base_revision,
                   review_status, items_json, reason, created_at
            FROM reviews
            WHERE run_id = ?
            ORDER BY revision DESC
            LIMIT 1
            """,
            (run_id,),
        ).fetchone()

        if row is None:
            return None

        return {
            "run_id": row["run_id"],
            "revision": row["revision"],
            "base_revision": row["base_revision"],
            "review_status": row["review_status"],
            "items": json.loads(row["items_json"]),
            "reason": row["reason"],
            "created_at": row["created_at"],
        }
    finally:
        conn.close()


# ① 서버 상태 확인: 별도 입력 없이 Execute
@app.get(
    "/health",
    tags=["06. 서버 상태"],
    summary="서버 정상 작동 확인",
    description="입력값 없이 실행합니다. `{'status': 'ok'}`가 나오면 서버가 작동 중입니다.",
)
def health():
    return {"status": "ok"}


# ② 문서 목록 조회: 별도 입력 없이 Execute
@app.get(
    "/api/documents",
    tags=["01. PDF 문서 관리"],
    summary="저장된 카드 문서 목록 조회",
    description="DB에 등록된 문서 ID와 데이터 출처를 보여줍니다. `synthetic`은 테스트용 가상 데이터라는 의미입니다.",
)
def get_documents():
    # DOCUMENT_VIEWS_STEP3: get_documents
    from document_views import get_document_list
    return get_document_list()


# ③ 특정 추출 실행 조회
@app.get(
    "/api/runs/{run_id}",
    tags=["05. 개발자용 API"],
    summary="원문·최초 추출 결과·최신 검토 결과 조회",
    description=(
        "`run_id`에 예시로 `SYN-R001`을 입력합니다. "
        "`blocks`는 원문, `original_predictions`는 최초 추출값, "
        "`latest_review`는 사람이 마지막으로 저장한 검토값입니다."
    ),
)
def get_run(
    run_id: str = ApiPath(description="조회할 추출 실행 ID (예: SYN-R001)"),
):
    conn = get_db()
    try:
        run = conn.execute(
            """
            SELECT r.run_id, r.document_id,
                   r.offset_unit, r.extractor_type,
                   d.data_origin
            FROM runs AS r
            JOIN documents AS d
              ON r.document_id = d.document_id
            WHERE r.run_id = ?
            """,
            (run_id,),
        ).fetchone()

        if run is None:
            raise HTTPException(
                status_code=404,
                detail="해당 추출 실행을 찾을 수 없습니다.",
            )

        blocks = conn.execute(
            """
            SELECT block_id, text
            FROM blocks
            WHERE document_id = ?
            ORDER BY block_id
            """,
            (run["document_id"],),
        ).fetchall()

        predictions = conn.execute(
            """
            SELECT p.id, p.block_id, p.label,
                   p.start_offset, p.end_offset,
                   p.raw_text
            FROM predictions AS p
            JOIN blocks AS b
              ON p.block_id = b.block_id
            WHERE p.run_id = ?
              AND b.document_id = ?
            ORDER BY p.id
            """,
            (run_id, run["document_id"]),
        ).fetchall()

        return {
            "run_id": run["run_id"],
            "document_id": run["document_id"],
            "data_origin": run["data_origin"],
            "offset_unit": run["offset_unit"],
            "extractor_type": run["extractor_type"],
            "blocks": [dict(row) for row in blocks],
            "original_predictions": [dict(row) for row in predictions],
            "latest_review": get_latest_review(run_id),
        }
    finally:
        conn.close()


class ReviewItem(BaseModel):
    prediction_id: int = Field(
        description="검토할 최초 예측 결과의 ID. 추출 결과 조회 API의 original_predictions에서 id를 확인하세요."
    )
    reviewed_value: str | None = Field(
        description="사람이 확인하거나 수정한 최종 값. 값이 없으면 null을 사용할 수 있습니다."
    )
    condition_status: Literal[
        "extracted", "unknown", "explicit_none", "needs_review"
    ] = Field(
        description=(
            "조건 상태: extracted=추출됨, unknown=미확인, "
            "explicit_none=명시적으로 없음, needs_review=추가 확인 필요"
        )
    )


class ReviewRequest(BaseModel):
    base_revision: int = Field(
        ge=0,
        description="현재 저장된 최신 검토 버전 번호. 검토 이력이 전혀 없다면 0으로 입력합니다.",
    )
    review_status: Literal[
        "draft", "in_review", "modified"
    ] = Field(
        description="검토 진행 상태: draft=초안, in_review=검토 중, modified=수정됨"
    )
    reason: str | None = Field(
        default=None,
        description="이번 검토를 저장한 이유나 수정 메모 (선택 사항)",
    )
    items: list[ReviewItem] = Field(
        description="해당 run_id의 모든 예측 ID를 하나씩 포함해야 합니다."
    )

    model_config = {
        "json_schema_extra": {
            "examples": [
                {
                    "base_revision": 2,
                    "review_status": "modified",
                    "reason": "할인 조건 확인 후 수정",
                    "items": [
                        {
                            "prediction_id": 1,
                            "reviewed_value": "편의점",
                            "condition_status": "extracted",
                        },
                        {
                            "prediction_id": 2,
                            "reviewed_value": "10% 할인",
                            "condition_status": "extracted",
                        },
                    ],
                }
            ]
        }
    }


# ④ 검토 결과 저장: 이 API는 실제로 DB의 검토 버전을 추가함
@app.post(
    "/api/runs/{run_id}/reviews",
    tags=["05. 개발자용 API"],
    summary="검토한 조건 저장 (새 검토 버전 생성)",
    description=(
        "사용자가 수정한 조건을 새로운 검토 버전으로 저장합니다. "
        "`run_id`에는 예: `SYN-R001`을 입력합니다. "
        "**중요:** `base_revision`은 현재 최신 검토 버전과 같아야 하며, "
        "`items`에는 해당 실행의 모든 예측 ID가 들어가야 합니다. "
        "아래 예시의 ID와 버전 번호는 현재 DB 상태에 맞게 바꾸세요. "
        "이 API를 실행하면 DB 내용이 변경됩니다."
    ),
)
def save_review(
    request: ReviewRequest,
    run_id: str = ApiPath(description="검토 결과를 저장할 실행 ID (예: SYN-R001)"),
):
    conn = get_db()
    try:
        conn.execute("BEGIN IMMEDIATE")

        run = conn.execute(
            "SELECT run_id FROM runs WHERE run_id = ?",
            (run_id,),
        ).fetchone()
        if run is None:
            raise HTTPException(404, "실행 ID가 없습니다.")

        row = conn.execute(
            """
            SELECT COALESCE(MAX(revision), 0)
            FROM reviews WHERE run_id = ?
            """,
            (run_id,),
        ).fetchone()
        latest = row[0]

        if request.base_revision != latest:
            raise HTTPException(409, "검토 버전이 충돌했습니다.")

        expected = [
            row[0]
            for row in conn.execute(
                "SELECT id FROM predictions WHERE run_id = ?",
                (run_id,),
            ).fetchall()
        ]
        received = [item.prediction_id for item in request.items]

        if sorted(expected) != sorted(received):
            raise HTTPException(422, "검토 대상 조건 ID가 일치하지 않습니다.")

        revision = latest + 1
        items_json = json.dumps(
            [item.model_dump() for item in request.items],
            ensure_ascii=False,
        )

        conn.execute(
            """
            INSERT INTO reviews
            (run_id, revision, base_revision,
             review_status, items_json, reason)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (
                run_id,
                revision,
                request.base_revision,
                request.review_status,
                items_json,
                request.reason,
            ),
        )
        conn.commit()

        return {
            "run_id": run_id,
            "revision": revision,
            "review_status": request.review_status,
            "message": "검토 결과 저장 완료",
        }
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


# ⑤ 검토 버전 조회
@app.get(
    "/api/runs/{run_id}/reviews/{revision}",
    tags=["05. 개발자용 API"],
    summary="특정 검토 버전의 수정 내용 조회",
    description="예시: `run_id=SYN-R001`, `revision=1`. 과거 검토 버전을 조회하며 DB는 수정하지 않습니다.",
)
def get_review(
    run_id: str = ApiPath(description="검토 실행 ID (예: SYN-R001)"),
    revision: int = ApiPath(ge=1, description="불러올 검토 버전 번호 (예: 1 또는 2)"),
):
    conn = get_db()
    try:
        review = conn.execute(
            """
            SELECT run_id, revision, base_revision,
                   review_status, items_json,
                   reason, created_at
            FROM reviews
            WHERE run_id = ? AND revision = ?
            """,
            (run_id, revision),
        ).fetchone()

        if review is None:
            raise HTTPException(
                status_code=404,
                detail="해당 검토 결과를 찾을 수 없습니다.",
            )

        return {
            "run_id": review["run_id"],
            "revision": review["revision"],
            "base_revision": review["base_revision"],
            "review_status": review["review_status"],
            "reason": review["reason"],
            "created_at": review["created_at"],
            "items": json.loads(review["items_json"]),
        }
    finally:
        conn.close()


# ⑥ CSV 파일 내려받기
@app.get(
    "/api/runs/{run_id}/reviews/{revision}/export.csv",
    tags=["05. 개발자용 API"],
    summary="검토한 결과를 CSV 파일로 다운로드",
    description="예시: `run_id=SYN-R001`, `revision=2`. 검토한 조건과 최초 예측값을 CSV로 내려받습니다.",
)
def export_review_csv(
    run_id: str = ApiPath(description="내보낼 검토 실행 ID (예: SYN-R001)"),
    revision: int = ApiPath(ge=1, description="내보낼 검토 버전 번호 (예: 2)"),
):
    conn = get_db()
    try:
        review = conn.execute(
            """
            SELECT items_json, review_status
            FROM reviews
            WHERE run_id = ? AND revision = ?
            """,
            (run_id, revision),
        ).fetchone()

        if review is None:
            raise HTTPException(404, "검토 결과를 찾을 수 없습니다.")

        predictions = conn.execute(
            """
            SELECT id, block_id, label, raw_text
            FROM predictions
            WHERE run_id = ?
            ORDER BY id
            """,
            (run_id,),
        ).fetchall()

        items = {
            item["prediction_id"]: item
            for item in json.loads(review["items_json"])
        }

        output = io.StringIO()
        writer = csv.writer(output)
        writer.writerow(
            [
                "run_id", "revision", "block_id", "label",
                "original_value", "reviewed_value",
                "condition_status", "review_status",
            ]
        )

        for prediction in predictions:
            item = items[prediction["id"]]
            writer.writerow(
                [
                    run_id,
                    revision,
                    prediction["block_id"],
                    prediction["label"],
                    prediction["raw_text"],
                    item["reviewed_value"],
                    item["condition_status"],
                    review["review_status"],
                ]
            )

        csv_data = output.getvalue().encode("utf-8-sig")
        return Response(
            content=csv_data,
            media_type="text/csv",
            headers={
                "Content-Disposition":
                    f'attachment; filename="review_v{revision}.csv"'
            },
        )
    finally:
        conn.close()


# ⑦ 규칙 기반 추출과 AI 모델 추출 비교 (카드 두 개 비교 아님)
@app.get(
    "/api/comparisons/extractions",
    tags=["05. 개발자용 API"],
    summary="규칙 기반 추출과 AI 모델 추출의 일치·차이 확인",
    description=(
        "동일한 문서를 규칙과 AI 모델이 각각 추출했을 때의 결과를 비교합니다. "
        "예시: `rule_run_id=SYN-RULE-001`, `model_run_id=SYN-MODEL-001`. "
        "`matching`=둘 다 추출, `rule_only`=규칙만 추출, `model_only`=모델만 추출. "
        "**서로 다른 카드 상품 두 개를 비교하는 기능은 아닙니다.**"
    ),
)
def compare_extractions(
    rule_run_id: str = Query(description="규칙 기반 추출 실행 ID (예: SYN-RULE-001)"),
    model_run_id: str = Query(description="AI 모델 추출 실행 ID (예: SYN-MODEL-001)"),
):
    conn = get_db()
    try:
        rule_run = conn.execute(
            """
            SELECT document_id, offset_unit, extractor_type
            FROM runs WHERE run_id = ?
            """,
            (rule_run_id,),
        ).fetchone()
        model_run = conn.execute(
            """
            SELECT document_id, offset_unit, extractor_type
            FROM runs WHERE run_id = ?
            """,
            (model_run_id,),
        ).fetchone()

        if rule_run is None or model_run is None:
            raise HTTPException(404, "실행 ID를 찾을 수 없습니다.")

        if (
            rule_run["extractor_type"] != "rule"
            or model_run["extractor_type"] != "model"
        ):
            raise HTTPException(400, "규칙 실행과 모델 실행을 각각 선택해야 합니다.")

        if rule_run["document_id"] != model_run["document_id"]:
            raise HTTPException(400, "서로 다른 문서입니다.")

        if rule_run["offset_unit"] != model_run["offset_unit"]:
            raise HTTPException(400, "문자 위치 기준이 다릅니다.")

        def get_spans(run_id):
            rows = conn.execute(
                """
                SELECT block_id, label, start_offset,
                       end_offset, raw_text
                FROM predictions
                WHERE run_id = ?
                """,
                (run_id,),
            ).fetchall()
            return {
                (
                    row["block_id"],
                    row["label"],
                    row["start_offset"],
                    row["end_offset"],
                    row["raw_text"],
                )
                for row in rows
            }

        rule_spans = get_spans(rule_run_id)
        model_spans = get_spans(model_run_id)

        matching = rule_spans & model_spans
        rule_only = rule_spans - model_spans
        model_only = model_spans - rule_spans

        def format_spans(spans):
            return [
                {
                    "block_id": s[0],
                    "label": s[1],
                    "start": s[2],
                    "end": s[3],
                    "text": s[4],
                }
                for s in sorted(spans)
            ]

        return {
            "document_id": rule_run["document_id"],
            "rule_run_id": rule_run_id,
            "model_run_id": model_run_id,
            "matching": format_spans(matching),
            "rule_only": format_spans(rule_only),
            "model_only": format_spans(model_only),
        }
    finally:
        conn.close()

# 원본 PDF 업로드·조회 API 추가
from pdf_routes import router as pdf_router
app.include_router(pdf_router)

# 분석 요청·진행 상태·실제 추출 JSON 수신
from analysis_routes import router as analysis_router
app.include_router(analysis_router)

# DOCUMENT_REVIEW_STEP4
from document_review_routes import router as document_review_router
app.include_router(document_review_router)

# 카드 선택 -> 공식 PDF 다운로드 -> pdf_ready
from card_routes import router as card_router
app.include_router(card_router)

# PERQO_MODEL_BRIDGE_V1
from model_bridge_routes import router as model_bridge_router
app.include_router(model_bridge_router)

# PERQO_MODEL_REVIEW_DB_ROUTER
from model_review_routes import router as model_review_router
app.include_router(model_review_router)


# PERQO_MAIN_SWAGGER_ONLY_V2
# Swagger/OpenAPI documentation grouping. All actual API routes stay unchanged.
# This block intentionally lives in main.py; swagger_groups.py is not imported.
from fastapi.openapi.utils import get_openapi as _perqo_get_openapi

_PERQO_GROUPS = [
    {"name": "01. 카드 선택 및 공식 PDF 확보", "description": "카드 목록, 카드 선택, 공식 PDF 다운로드 및 조회"},
    {"name": "02. AI 모델 실행 및 결과 조회", "description": "카드 PDF 모델 분석 실행과 저장된 모델 결과 조회"},
    {"name": "03. 카드 검토 저장 및 CSV", "description": "AI 모델 결과 검토·수정 저장, CSV 다운로드"},
    {"name": "04. 기존 PDF 업로드 및 문서 조회", "description": "기존 수동 PDF 업로드 및 원본 문서 조회 (유지)"},
    {"name": "05. 기존 분석 요청 및 비교", "description": "기존 분석 요청·결과 확인·비교 API (유지)"},
    {"name": "06. 기존 검토 및 이력 (호환)", "description": "이전 검토·이력 및 CSV API (유지)"},
    {"name": "07. 서버 상태", "description": "백엔드 상태 확인"},
]


def _perqo_group_index(path: str, method: str) -> int:
    """Tag final OpenAPI operations by path AND HTTP method, not old route tags."""
    method = method.upper()
    if path in {"/api/cards", "/api/runs", "/api/runs/{run_id}/pdf"}:
        return 1
    if path in {"/api/runs/{run_id}/predict", "/api/runs/{run_id}/model-result"}:
        return 2
    if path in {"/api/runs/{run_id}/csv"}:
        return 3
    if path == "/api/runs/{run_id}/reviews":
        return 6 if method == "POST" else 3
    if path in {"/api/documents", "/api/documents/{document_id}", "/api/documents/{document_id}/pdf"}:
        return 4
    if path in {
        "/api/documents/{document_id}/reviews",
        "/api/documents/{document_id}/csv",
        "/api/runs/{run_id}/reviews/{revision}",
        "/api/runs/{run_id}/reviews/{revision}/export.csv",
    }:
        return 6
    if path == "/health":
        return 7
    return 5


app.openapi_tags = _PERQO_GROUPS
app.description = (
    "카드 선택 → 공식 PDF 확보 → AI 모델 분석 → 사용자 검토·수정 → DB 저장 및 "
    "CSV 내보내기를 지원합니다. 기존 PDF 직접 업로드와 이전 분석·검토 API도 유지합니다."
)


def _perqo_openapi():
    """Build and cache one authoritative schema after all routers were registered."""
    if app.openapi_schema is not None:
        return app.openapi_schema
    schema = _perqo_get_openapi(
        title=app.title,
        version=app.version,
        description=app.description,
        routes=app.routes,
        tags=_PERQO_GROUPS,
    )
    schema["tags"] = _PERQO_GROUPS
    valid_methods = {"get", "post", "put", "patch", "delete", "head", "options", "trace"}
    for path, methods in schema.get("paths", {}).items():
        for method, operation in methods.items():
            if method.lower() in valid_methods and isinstance(operation, dict):
                group = _perqo_group_index(path, method)
                operation["tags"] = [_PERQO_GROUPS[group - 1]["name"]]
    app.openapi_schema = schema
    return schema


app.openapi_schema = None
app.openapi = _perqo_openapi
