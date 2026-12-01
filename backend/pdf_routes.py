"""
기존 main.py의 문서·추출·검토·CSV 코드를 변경하지 않고 추가하는 라우터입니다.
"""

import os
import re
import sqlite3
import uuid
from pathlib import Path

from fastapi import APIRouter, File, HTTPException, Path as ApiPath, UploadFile
from fastapi.responses import FileResponse

BASE_DIR = Path(__file__).resolve().parent
DATA_DIR = BASE_DIR / "local_data"
DB_PATH = DATA_DIR / "card_cherry.db"
UPLOAD_DIR = DATA_DIR / "uploads"
MAX_PDF_BYTES = 30 * 1024 * 1024  # 최대 30MB

router = APIRouter()


def prepare_schema() -> None:
    """기존 documents 테이블의 데이터를 유지하면서 PDF 정보용 컬럼만 추가합니다."""
    if not DB_PATH.is_file():
        raise HTTPException(
            status_code=503,
            detail="DB 파일이 없습니다. backend 폴더에서 python init_db.py를 먼저 실행해 주세요.",
        )

    with sqlite3.connect(DB_PATH, timeout=10) as conn:
        exists = conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name='documents'"
        ).fetchone()
        if not exists:
            raise HTTPException(
                status_code=503,
                detail="documents 테이블이 없습니다. python init_db.py를 먼저 실행해 주세요.",
            )

        columns = {
            item[1] for item in conn.execute("PRAGMA table_info(documents)").fetchall()
        }
        for column, sql_type in (
            ("original_filename", "TEXT"),
            ("stored_filename", "TEXT"),
            ("uploaded_at", "TEXT"),
        ):
            if column not in columns:
                conn.execute(f"ALTER TABLE documents ADD COLUMN {column} {sql_type}")
        conn.commit()


def find_document(document_id: str) -> dict:
    prepare_schema()
    with sqlite3.connect(DB_PATH) as conn:
        conn.row_factory = sqlite3.Row
        row = conn.execute(
            """SELECT document_id, data_origin, original_filename,
                      stored_filename, uploaded_at
               FROM documents WHERE document_id = ?""",
            (document_id,),
        ).fetchone()
        if row is None:
            raise HTTPException(status_code=404, detail="해당 문서를 찾을 수 없습니다.")
        return dict(row)


@router.post(
    "/api/documents",
    tags=["01. PDF 문서 관리"],
    status_code=201,
    summary="PDF 업로드 및 문서 ID 생성",
    description=(
        "세렴님 화면에서 드래그 앤 드롭한 **원본 PDF 파일**을 업로드합니다. "
        "Swagger에서 **Try it out → Choose File → Execute**를 누르세요. "
        "파일만 보관하며 AI 분석은 **아직 시작하지 않습니다**. "
        "30MB 이하 PDF만 허용합니다."
    ),
)
def upload_pdf(
    file: UploadFile = File(description="업로드할 카드 상품설명서 PDF 파일 (.pdf, 30MB 이하)"),
):
    prepare_schema()

    original_name = (file.filename or "").strip()
    if not original_name.lower().endswith(".pdf"):
        raise HTTPException(status_code=400, detail=".pdf 파일만 업로드할 수 있습니다.")
    original_name = Path(original_name.replace("\\", "/")).name
    if not original_name:
        raise HTTPException(status_code=400, detail="PDF 파일명이 없습니다.")

    UPLOAD_DIR.mkdir(parents=True, exist_ok=True)
    unique = uuid.uuid4().hex
    document_id = "DOC-" + unique[:12].upper()
    stored_filename = unique + ".pdf"
    target = UPLOAD_DIR / stored_filename
    part = UPLOAD_DIR / (unique + ".part")
    total_bytes = 0

    try:
        first = file.file.read(5)
        if first != b"%PDF-":
            raise HTTPException(status_code=400, detail="올바른 PDF 파일이 아닙니다.")
        with part.open("wb") as output:
            output.write(first)
            total_bytes = len(first)
            while True:
                chunk = file.file.read(1024 * 1024)
                if not chunk:
                    break
                total_bytes += len(chunk)
                if total_bytes > MAX_PDF_BYTES:
                    raise HTTPException(
                        status_code=413,
                        detail="PDF 크기는 최대 30MB까지 허용됩니다.",
                    )
                output.write(chunk)
        os.replace(part, target)

        with sqlite3.connect(DB_PATH, timeout=10) as conn:
            conn.execute(
                """INSERT INTO documents
                   (document_id, data_origin, original_filename, stored_filename, uploaded_at)
                   VALUES (?, 'real', ?, ?, CURRENT_TIMESTAMP)""",
                (document_id, original_name, stored_filename),
            )
            conn.commit()
    except HTTPException:
        part.unlink(missing_ok=True)
        target.unlink(missing_ok=True)
        raise
    except (OSError, sqlite3.Error) as exc:
        part.unlink(missing_ok=True)
        target.unlink(missing_ok=True)
        raise HTTPException(status_code=500, detail="PDF 파일 저장에 실패했습니다.") from exc

    return {
        "document_id": document_id,
        "original_filename": original_name,
        "data_origin": "real",
        "pdf_url": f"/api/documents/{document_id}/pdf",
        "analysis_status": "not_started",
        "message": "PDF 업로드 완료 (AI 분석은 아직 시작되지 않았습니다.)",
    }


@router.get(
    "/api/documents/{document_id}",
    tags=["03. 원문·조건 조회"],
    summary="문서 정보 및 PDF 주소 조회",
    description="문서 ID로 원본 PDF 파일명과 PDF URL을 조회합니다. 분석 결과 상세 API는 다음 단계에 연결합니다.",
)
def get_pdf_document(
    document_id: str = ApiPath(description="PDF 업로드 응답에서 받은 document_id (예: DOC-XXXXXXXXXXXX)"),
):
    # DOCUMENT_VIEWS_STEP3: get_pdf_document
    from document_views import get_document_detail
    return get_document_detail(document_id)


@router.get(
    "/api/documents/{document_id}/pdf",
    tags=["01. PDF 문서 관리"],
    summary="업로드한 실제 PDF 원본 열기",
    description=(
        "업로드했던 PDF를 브라우저에서 표시할 수 있도록 반환합니다. "
        "프런트엔드 PDF 뷰어에서 원문별 source_page 값을 사용해 해당 페이지로 이동하세요. "
        "**현재 단계는 PDF 제공까지**이며, 원문 블록의 페이지 연결은 아직 미구현입니다."
    ),
)
def get_pdf(
    document_id: str = ApiPath(description="업로드 응답의 document_id"),
):
    document = find_document(document_id)
    stored_filename = document["stored_filename"]
    if not stored_filename:
        raise HTTPException(
            status_code=404,
            detail="문서 기록은 있지만 업로드된 원본 PDF는 없습니다.",
        )

    # 경로 조작 차단: 서버가 생성한 UUID 형식의 파일명만 사용합니다.
    if not re.fullmatch(r"[0-9a-f]{32}\.pdf", stored_filename):
        raise HTTPException(status_code=500, detail="저장된 PDF 경로가 올바르지 않습니다.")
    file_path = UPLOAD_DIR / stored_filename
    if not file_path.is_file():
        raise HTTPException(status_code=404, detail="원본 PDF 파일을 찾을 수 없습니다.")

    return FileResponse(
        path=file_path,
        media_type="application/pdf",
        filename=document["original_filename"] or "document.pdf",
        content_disposition_type="inline",
    )
