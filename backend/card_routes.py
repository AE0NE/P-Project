
from __future__ import annotations

import json
import os
import sqlite3
import uuid
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import urlparse
from urllib.request import Request, urlopen

from fastapi import APIRouter, HTTPException, Path as ApiPath
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field

from pdf_routes import DB_PATH, UPLOAD_DIR, MAX_PDF_BYTES, prepare_schema, get_pdf

router = APIRouter(tags=["08. 카드 선택 및 공식 PDF 확보"])
CATALOG_PATH = Path(__file__).resolve().parent / "cards_catalog.json"
DOWNLOAD_TIMEOUT_SECONDS = 20


class CardRequest(BaseModel):
    card_id: str = Field(min_length=1, max_length=100, description="GET /api/cards에서 선택한 카드 ID")


def _api_error(status: int, code: str, message: str) -> HTTPException:
    # 프런트가 에러 사유를 구분할 수 있도록 code를 함께 반환합니다.
    return HTTPException(status_code=status, detail={"code": code, "message": message})


def _catalog() -> dict[str, dict[str, str]]:
    try:
        data = json.loads(CATALOG_PATH.read_text(encoding="utf-8"))
        if not isinstance(data, list):
            raise ValueError("카드 목록은 배열이어야 합니다.")
        cards = {}
        for item in data:
            card_id, name, url = item["card_id"], item["name"], item["pdf_url"]
            if not all(isinstance(x, str) and x.strip() for x in (card_id, name, url)):
                raise ValueError("카드 정보가 비어 있습니다.")
            parsed = urlparse(url)
            if parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password:
                raise ValueError(f"공식 PDF URL은 HTTPS 주소여야 합니다: {card_id}")
            if card_id in cards:
                raise ValueError(f"중복 카드 ID: {card_id}")
            cards[card_id] = {"card_id": card_id, "name": name, "pdf_url": url}
        return cards
    except (OSError, ValueError, KeyError, TypeError, json.JSONDecodeError) as exc:
        raise _api_error(503, "CARD_CATALOG_ERROR", "서버 카드 목록 설정을 확인해 주세요.") from exc


def _prepare_run_schema() -> None:
    prepare_schema()  # 기존 documents 컬럼 추가 및 DB 존재 확인
    try:
        with sqlite3.connect(DB_PATH, timeout=10) as conn:
            conn.execute("PRAGMA foreign_keys = ON")
            conn.execute("""
                CREATE TABLE IF NOT EXISTS card_pdf_runs (
                    run_id TEXT PRIMARY KEY,
                    document_id TEXT NOT NULL,
                    card_id TEXT NOT NULL,
                    card_name TEXT NOT NULL,
                    source_url TEXT NOT NULL,
                    status TEXT NOT NULL CHECK (status = 'pdf_ready'),
                    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                    FOREIGN KEY (document_id) REFERENCES documents(document_id)
                )
            """)
            conn.commit()
    except sqlite3.Error as exc:
        raise _api_error(500, "DATABASE_ERROR", "카드 실행 정보 저장소 준비에 실패했습니다.") from exc


def _download_pdf(url: str, destination: Path) -> None:
    """서버에 미리 등록된 URL만 전달됩니다. 파일은 임시 경로에 스트리밍 저장합니다."""
    request = Request(url, headers={
        "User-Agent": "PERQO-Card-Document-Downloader/1.0",
        "Accept": "application/pdf,application/octet-stream;q=0.8",
    })
    total = 0
    tail = b""
    try:
        with urlopen(request, timeout=DOWNLOAD_TIMEOUT_SECONDS) as response:
            # 공식 URL이 다른 주소로 리디렉션되더라도 HTTPS 유지 확인
            final_url = urlparse(response.geturl())
            if final_url.scheme != "https":
                raise _api_error(502, "PDF_DOWNLOAD_FAILED", "PDF 주소가 보안 연결을 사용하지 않습니다.")
            length = response.headers.get("Content-Length")
            if length and length.isdigit() and int(length) > MAX_PDF_BYTES:
                raise _api_error(413, "PDF_TOO_LARGE", "PDF 크기가 30MB를 초과합니다.")
            with destination.open("wb") as output:
                first = response.read(5)
                if first != b"%PDF-":
                    raise _api_error(422, "INVALID_PDF", "다운로드한 파일이 PDF 형식이 아닙니다.")
                output.write(first)
                total = len(first)
                tail = first
                while True:
                    chunk = response.read(1024 * 1024)
                    if not chunk:
                        break
                    total += len(chunk)
                    if total > MAX_PDF_BYTES:
                        raise _api_error(413, "PDF_TOO_LARGE", "PDF 크기가 30MB를 초과합니다.")
                    output.write(chunk)
                    tail = (tail + chunk)[-2048:]
            # 최소한의 PDF 구조 검증. 완전한 파서 검증은 후속 문서 처리 단계에서 수행.
            if b"%%EOF" not in tail:
                raise _api_error(422, "INVALID_PDF", "다운로드한 PDF 파일이 손상되었거나 불완전합니다.")
    except HTTPException:
        raise
    except HTTPError as exc:
        raise _api_error(502, "PDF_DOWNLOAD_FAILED", f"카드사 서버가 PDF 요청을 거부했습니다 (HTTP {exc.code}).") from exc
    except URLError as exc:
        if isinstance(exc.reason, TimeoutError):
            raise _api_error(504, "PDF_DOWNLOAD_TIMEOUT", "PDF 다운로드 시간이 초과되었습니다.") from exc
        raise _api_error(502, "PDF_DOWNLOAD_FAILED", "공식 PDF 주소에 접속할 수 없습니다.") from exc
    except TimeoutError as exc:
        raise _api_error(504, "PDF_DOWNLOAD_TIMEOUT", "PDF 다운로드 시간이 초과되었습니다.") from exc
    except OSError as exc:
        raise _api_error(502, "PDF_DOWNLOAD_FAILED", "공식 PDF 다운로드에 실패했습니다.") from exc



@router.get("/api/cards", summary="선택 가능한 카드 목록 조회")
def get_cards():
    # 공식 PDF 주소는 프런트에 노출하지 않고 백엔드에서만 관리합니다.
    return [{"card_id": item["card_id"], "name": item["name"]} for item in _catalog().values()]


@router.post("/api/runs", status_code=201, summary="카드 선택 후 공식 PDF 확보 (pdf_ready)")
def create_card_pdf_run(payload: CardRequest):
    card = _catalog().get(payload.card_id)
    if card is None:
        raise _api_error(404, "CARD_NOT_FOUND", "등록되지 않은 카드 ID입니다.")

    _prepare_run_schema()
    UPLOAD_DIR.mkdir(parents=True, exist_ok=True)
    unique = uuid.uuid4().hex
    document_id = "DOC-" + unique[:12].upper()
    run_id = "RUN-" + uuid.uuid4().hex[:12].upper()
    stored_filename = unique + ".pdf"
    temporary_path = UPLOAD_DIR / (unique + ".part")
    pdf_path = UPLOAD_DIR / stored_filename

    try:
        _download_pdf(card["pdf_url"], temporary_path)
        os.replace(temporary_path, pdf_path)
        with sqlite3.connect(DB_PATH, timeout=10) as conn:
            conn.execute("PRAGMA foreign_keys = ON")
            # 기존 POST /api/documents와 동일한 PDF 저장 테이블 및 컬럼을 사용합니다.
            conn.execute("""
                INSERT INTO documents
                    (document_id, data_origin, original_filename, stored_filename, uploaded_at)
                VALUES (?, 'real', ?, ?, CURRENT_TIMESTAMP)
            """, (document_id, f"{payload.card_id}.pdf", stored_filename))
            conn.execute("""
                INSERT INTO card_pdf_runs
                    (run_id, document_id, card_id, card_name, source_url, status)
                VALUES (?, ?, ?, ?, ?, 'pdf_ready')
            """, (run_id, document_id, card["card_id"], card["name"], card["pdf_url"]))
            conn.commit()
    except HTTPException:
        temporary_path.unlink(missing_ok=True)
        pdf_path.unlink(missing_ok=True)
        raise
    except (OSError, sqlite3.Error) as exc:
        temporary_path.unlink(missing_ok=True)
        pdf_path.unlink(missing_ok=True)
        raise _api_error(500, "SAVE_FAILED", "PDF 또는 카드 실행 정보 저장에 실패했습니다.") from exc

    return {
        "run_id": run_id,
        "card_id": card["card_id"],
        "status": "pdf_ready",
        "document_id": document_id,
        "pdf_url": f"/api/documents/{document_id}/pdf",
    }


@router.get("/api/runs/{run_id}/pdf", summary="카드 실행 ID로 저장된 PDF 조회")
def get_card_run_pdf(run_id: str = ApiPath(description="POST /api/runs에서 반환된 run_id")):
    _prepare_run_schema()
    with sqlite3.connect(DB_PATH, timeout=10) as conn:
        row = conn.execute(
            "SELECT document_id FROM card_pdf_runs WHERE run_id = ? AND status = 'pdf_ready'",
            (run_id,),
        ).fetchone()
    if not row:
        raise _api_error(404, "RUN_NOT_FOUND", "해당 카드 실행 기록을 찾을 수 없습니다.")
    # 기존 PDF 원문 조회의 파일명 검증 및 FileResponse 로직 재사용.
    return get_pdf(row[0])
