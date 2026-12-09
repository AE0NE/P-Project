
from __future__ import annotations

import json
import sqlite3
import unicodedata
import uuid
from typing import Literal

from fastapi import APIRouter, HTTPException, Path as ApiPath
from pydantic import BaseModel, Field, model_validator

from pdf_routes import DB_PATH, find_document

router = APIRouter()


def prepare_analysis_schema():
    """기존 5개 테이블을 유지하며 필요한 컬럼/분석 작업 테이블만 추가."""
    if not DB_PATH.exists():
        raise HTTPException(503, "SQLite DB가 없습니다. python init_db.py를 실행해 주세요.")
    with sqlite3.connect(DB_PATH, timeout=10) as conn:
        conn.execute("PRAGMA foreign_keys = ON")
        required = {"documents", "blocks", "runs", "predictions", "reviews"}
        names = {x[0] for x in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if not required.issubset(names):
            raise HTTPException(503, "기존 테이블이 없습니다. python init_db.py를 실행해 주세요.")

        def add_column(table, name, definition):
            names = {r[1] for r in conn.execute(f"PRAGMA table_info({table})")}
            if name not in names:
                conn.execute(f"ALTER TABLE {table} ADD COLUMN {name} {definition}")

        add_column("blocks", "source_page", "INTEGER")
        add_column("predictions", "benefit_id", "TEXT")
        add_column("predictions", "extra_json", "TEXT")
        conn.executescript("""
            CREATE TABLE IF NOT EXISTS analysis_jobs (
                analysis_id TEXT PRIMARY KEY,
                document_id TEXT NOT NULL,
                status TEXT NOT NULL,
                message TEXT NOT NULL,
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                FOREIGN KEY (document_id) REFERENCES documents(document_id)
            );
            CREATE INDEX IF NOT EXISTS idx_analysis_doc
                ON analysis_jobs(document_id, created_at);
            CREATE TABLE IF NOT EXISTS analysis_results (
                analysis_id TEXT NOT NULL,
                run_id TEXT NOT NULL,
                upstream_document_id TEXT,
                upstream_block_id TEXT,
                source_file TEXT,
                PRIMARY KEY (analysis_id, run_id),
                FOREIGN KEY (analysis_id) REFERENCES analysis_jobs(analysis_id),
                FOREIGN KEY (run_id) REFERENCES runs(run_id)
            );
        """)
        conn.commit()


def db_connection():
    connection = sqlite3.connect(DB_PATH, timeout=10)
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA foreign_keys = ON")
    return connection


class SourceSpan(BaseModel):
    type: Literal["TARGET", "RATE", "SPEND", "LIMIT", "SPEND_EXCL", "BENEFIT_EXCL"] = Field(description="6가지 카드 혜택 조건 종류")
    start: int = Field(ge=0, description="원문에서 추출 시작 위치 (0부터)")
    end: int = Field(ge=0, description="원문에서 추출 종료 위치 (미포함)")
    text: str = Field(description="원문에서 추출한 실제 문자열")
    benefit_id: str | None = Field(default=None, description="소속 혜택 ID (선택)")
    amount: int | float | None = Field(default=None, description="정규화 금액 (선택)")
    operator: str | None = Field(default=None, description="비교 연산자, 예: >= (선택)")
    evidence: str | None = Field(default=None, description="원문 근거 문장 (선택)")
    page: int | None = Field(default=None, ge=1, description="PDF 원본 1부터 시작하는 페이지 (선택)")
    source: Literal["rule", "model"] | None = Field(default=None, description="추출 방법 (선택)")

    @model_validator(mode="after")
    def check_range(self):
        if self.end <= self.start:
            raise ValueError("end는 start보다 커야 합니다.")
        return self


class ExtractionResult(BaseModel):
    """팀원의 기존 sample_run.json 구조를 그대로 사용합니다."""
    run_id: str = Field(min_length=1, description="추출 실행 ID")
    document_id: str = Field(min_length=1, description="모델이 부여한 문서 ID. 업로드 문서 ID와 다르면 연결 정보로 보존")
    block_id: str = Field(min_length=1, description="모델이 부여한 원문 블록 ID")
    data_origin: Literal["real", "synthetic"] = Field(description="실제 데이터인지 가상 데이터인지")
    extractor_type: Literal["model", "rule"] = Field(description="AI 모델 또는 규칙 기반")
    offset_unit: Literal["unicode_code_point"] = Field(description="문자 위치 기준")
    source_file: str | None = Field(default=None, description="모델이 읽은 원본 PDF 파일명 (선택)")
    source_page: int | None = Field(default=None, ge=1, description="PDF 원본 페이지 번호, 1부터 시작 (선택)")
    text: str = Field(description="추출 기준 원문 텍스트")
    spans: list[SourceSpan] = Field(default_factory=list, description="모델이 추출한 원문 범위")

    model_config = {"json_schema_extra": {"examples": [{
        "run_id": "MODEL-R-001", "document_id": "MODEL-D-001",
        "block_id": "MODEL-B-001", "data_origin": "real", "extractor_type": "model",
        "offset_unit": "unicode_code_point", "source_file": "카드설명서.pdf",
        "source_page": 2, "text": "편의점 10% 할인", "spans": [
            {"type": "TARGET", "start": 0, "end": 3, "text": "편의점"},
            {"type": "RATE", "start": 4, "end": 7, "text": "10%"}
        ]
    }]}}


@router.post(
    "/api/documents/{document_id}/analyze", tags=["02. AI 분석"], status_code=202,
    summary="AI 분석 요청 등록 (외부 모델 결과 대기)",
    description=(
        "PDF 문서의 분석 요청 ID를 만듭니다. **현재는 AI 모델이 자동 실행되지 않습니다.** "
        "실제 추출 코드가 연동될 때까지 `awaiting_result` 상태로 남으며, "
        "추후 `POST /api/analyses/{analysis_id}/results`로 실제 JSON을 보내면 결과가 저장됩니다."
    ),
)
def request_analysis(document_id: str = ApiPath(description="PDF 업로드에서 반환된 document_id")):
    document = find_document(document_id)
    if not document["stored_filename"]:
        raise HTTPException(400, "원본 PDF가 없는 문서는 분석을 시작할 수 없습니다.")
    prepare_analysis_schema()
    with db_connection() as conn:
        existing = conn.execute("""
            SELECT analysis_id, status FROM analysis_jobs
            WHERE document_id = ? AND status = 'awaiting_result'
            ORDER BY created_at DESC LIMIT 1
        """, (document_id,)).fetchone()
        if existing:
            job_id = existing["analysis_id"]
        else:
            job_id = "ANA-" + uuid.uuid4().hex[:12].upper()
            conn.execute("""
                INSERT INTO analysis_jobs (analysis_id, document_id, status, message)
                VALUES (?, ?, 'awaiting_result', '분석 요청은 등록됐으나 AI 자동 실행은 미연동 상태입니다.')
            """, (job_id, document_id))
        conn.commit()
    return {"analysis_id": job_id, "document_id": document_id,
            "status": "awaiting_result", "model_connected": False,
            "message": "분석 요청 등록 완료. 모델 자동 실행은 미연동이며 실제 결과 JSON을 기다립니다.",
            "status_url": f"/api/analyses/{job_id}"}


@router.get(
    "/api/analyses/{analysis_id}", tags=["02. AI 분석"], summary="AI 분석 처리 상태 조회",
    description="분석 요청 ID를 넣으면 `awaiting_result` 또는 `completed` 등 상태와 등록된 run_id를 조회합니다.",
)
def get_analysis_status(analysis_id: str = ApiPath(description="분석 요청 응답의 analysis_id (예: ANA-... )")):
    prepare_analysis_schema()
    with db_connection() as conn:
        job = conn.execute("SELECT * FROM analysis_jobs WHERE analysis_id = ?", (analysis_id,)).fetchone()
        if job is None:
            raise HTTPException(404, "해당 분석 요청을 찾을 수 없습니다.")
        results = conn.execute(
            "SELECT run_id FROM analysis_results WHERE analysis_id = ? ORDER BY run_id",
            (analysis_id,),
        ).fetchall()
        return {"analysis_id": analysis_id, "document_id": job["document_id"],
                "status": job["status"], "message": job["message"],
                "run_ids": [r["run_id"] for r in results],
                "created_at": job["created_at"], "updated_at": job["updated_at"]}


@router.post(
    "/api/analyses/{analysis_id}/results", tags=["05. 개발자용 API"], status_code=201,
    summary="실제 추출 JSON 받아 DB에 저장",
    description=(
        "영원님 모델 또는 신혁님 규칙 추출 결과를 기존 `sample_run.json` 구조로 전송합니다. "
        "추출 데이터는 SQLite에 저장되며 원문 페이지, 혜택 ID, 추가 메타데이터도 기록합니다. "
        "업로드된 PDF와 결과의 `source_file`명이 다르면 거부합니다. "
        "원본 예측값은 검토 결과와 분리 저장합니다."
    ),
)
def receive_result(
    payload: ExtractionResult,
    analysis_id: str = ApiPath(description="먼저 AI 분석 요청 API에서 받은 analysis_id"),
):
    prepare_analysis_schema()
    with db_connection() as conn:
        job = conn.execute("SELECT * FROM analysis_jobs WHERE analysis_id = ?", (analysis_id,)).fetchone()
        if job is None:
            raise HTTPException(404, "해당 분석 요청을 찾을 수 없습니다.")
        if job["status"] == "failed":
            raise HTTPException(409, "실패 처리된 분석 요청입니다. 새 분석을 요청해 주세요.")
        doc_id = job["document_id"]
        document = find_document(doc_id)
        if payload.source_file and (
        unicodedata.normalize("NFC", payload.source_file)
        != unicodedata.normalize("NFC", document["original_filename"])
        ):
         raise HTTPException(
            422,
            "업로드된 PDF와 추출 결과의 source_file이 다릅니다."
        )
        # 원문 범위 검증은 DB 저장 전에 모두 수행합니다.
        for span in payload.spans:
            if payload.text[span.start:span.end] != span.text:
                raise HTTPException(422, f"{span.type} 범위(start/end)와 text 값이 일치하지 않습니다.")
            if span.page is not None and payload.source_page is not None and span.page != payload.source_page:
                raise HTTPException(422, "span.page와 source_page가 다릅니다.")
            if span.source and span.source != payload.extractor_type:
                raise HTTPException(422, "span.source와 extractor_type이 다릅니다.")

        try:
            conn.execute("BEGIN IMMEDIATE")
            existing_run = conn.execute("SELECT document_id, offset_unit, extractor_type FROM runs WHERE run_id=?", (payload.run_id,)).fetchone()
            if existing_run:
                if (existing_run["document_id"] != doc_id or existing_run["extractor_type"] != payload.extractor_type
                        or existing_run["offset_unit"] != payload.offset_unit):
                    raise HTTPException(409, "동일 run_id가 다른 문서 또는 추출 유형에 이미 사용됐습니다.")
            else:
                conn.execute("""
                    INSERT INTO runs (run_id, document_id, offset_unit, extractor_type)
                    VALUES (?, ?, ?, ?)
                """, (payload.run_id, doc_id, payload.offset_unit, payload.extractor_type))

            existing_block = conn.execute("SELECT document_id, text, source_page FROM blocks WHERE block_id=?", (payload.block_id,)).fetchone()
            if existing_block:
                if (existing_block["document_id"] != doc_id or existing_block["text"] != payload.text
                        or (existing_block["source_page"] is not None and payload.source_page is not None
                            and existing_block["source_page"] != payload.source_page)):
                    raise HTTPException(409, "같은 block_id가 다른 원문 내용/문서/페이지에 이미 사용됐습니다.")
                if existing_block["source_page"] is None and payload.source_page is not None:
                    conn.execute("UPDATE blocks SET source_page=? WHERE block_id=?", (payload.source_page, payload.block_id))
            else:
                conn.execute("INSERT INTO blocks (block_id, document_id, text, source_page) VALUES (?,?,?,?)",
                             (payload.block_id, doc_id, payload.text, payload.source_page))

            # 기존 prediction과 중복 제출 여부를 검증합니다.
            for span in payload.spans:
                extra = span.model_dump(exclude_none=True, exclude={"type", "start", "end", "text", "benefit_id"})
                saved = conn.execute("""
                    SELECT id, benefit_id, extra_json FROM predictions
                    WHERE run_id=? AND block_id=? AND label=? AND start_offset=? AND end_offset=?
                """, (payload.run_id, payload.block_id, span.type, span.start, span.end)).fetchone()
                extra_json = json.dumps(extra, ensure_ascii=False, sort_keys=True)
                if saved:
                    if saved["benefit_id"] != span.benefit_id or json.loads(saved["extra_json"] or "{}") != extra:
                        raise HTTPException(409, "동일 예측 ID 범위에 다른 메타데이터가 이미 저장돼 있습니다.")
                    continue
                conn.execute("""
                    INSERT INTO predictions
                        (run_id, block_id, label, start_offset, end_offset, raw_text, benefit_id, extra_json)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """, (payload.run_id, payload.block_id, span.type, span.start, span.end, span.text, span.benefit_id, extra_json))

            conn.execute("""
                INSERT OR IGNORE INTO analysis_results
                    (analysis_id, run_id, upstream_document_id, upstream_block_id, source_file)
                VALUES (?, ?, ?, ?, ?)
            """, (analysis_id, payload.run_id, payload.document_id, payload.block_id, payload.source_file))
            conn.execute("""
                UPDATE analysis_jobs SET status='completed',
                    message='추출 결과 JSON이 저장되었습니다. (모델 자동 실행 여부와는 별개)',
                    updated_at=CURRENT_TIMESTAMP
                WHERE analysis_id=?
            """, (analysis_id,))
            conn.commit()
        except HTTPException:
            conn.rollback()
            raise
        except sqlite3.Error as exc:
            conn.rollback()
            raise HTTPException(500, "추출 결과 DB 저장에 실패했습니다.") from exc

        return {"analysis_id": analysis_id, "document_id": doc_id,
                "upstream_document_id": payload.document_id,
                "run_id": payload.run_id, "status": "completed",
                "stored_spans": len(payload.spans),
                "result_url": f"/api/runs/{payload.run_id}",
                "message": "실제 추출 결과 JSON 저장 완료 (AI 자동 호출 기능은 아직 미연동)"}


class AnalysisFailure(BaseModel):
    reason: str = Field(min_length=1, max_length=1000, description="파싱 또는 모델 분석 실패 사유")


@router.post(
    "/api/analyses/{analysis_id}/failed",
    tags=["05. 개발자용 API"],
    summary="분석 실패 상태 기록 (외부 분석 코드용)",
    description="실제 모델이나 파싱 코드가 실패했을 때 분석 요청을 실패 상태로 기록합니다. 사용자 화면에서 실패 안내를 표시할 때 사용합니다.",
)
def report_analysis_failure(
    payload: AnalysisFailure,
    analysis_id: str = ApiPath(description="분석 요청의 analysis_id"),
):
    prepare_analysis_schema()
    with db_connection() as conn:
        job = conn.execute("SELECT status FROM analysis_jobs WHERE analysis_id=?", (analysis_id,)).fetchone()
        if job is None:
            raise HTTPException(404, "해당 분석 요청을 찾을 수 없습니다.")
        if job["status"] == "completed":
            raise HTTPException(409, "이미 결과가 저장된 분석은 실패 처리할 수 없습니다.")
        conn.execute("""
            UPDATE analysis_jobs SET status='failed', message=?, updated_at=CURRENT_TIMESTAMP
            WHERE analysis_id=?
        """, (payload.reason, analysis_id))
        conn.commit()
    return {"analysis_id": analysis_id, "status": "failed", "message": payload.reason}
