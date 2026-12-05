// UI-only preview data type; no API dependency.
export type CardDocumentOption = {
  document_id: string
  name?: string
  issuer?: string
}

export type PdfRequestStatus = 'idle' | 'loading' | 'success' | 'error'

type CardDocumentSelectorProps = {
  documents: CardDocumentOption[]
  selectedDocumentId: string | null
  listStatus: 'loading' | 'success' | 'error'
  pdfStatus: PdfRequestStatus
  listError?: string
  pdfError?: string
  onSelect: (documentId: string) => void
  onStart: () => void
  onRetry: () => void
}

function CardGlyph() {
  return (
    <svg viewBox="0 0 36 28" aria-hidden="true">
      <rect x="1" y="1" width="34" height="26" rx="5" />
      <path d="M7 9h9M7 19h13" />
    </svg>
  )
}

export function CardDocumentSelector({
  documents,
  selectedDocumentId,
  listStatus,
  pdfStatus,
  listError,
  pdfError,
  onSelect,
  onStart,
  onRetry,
}: CardDocumentSelectorProps) {
  const selectedDocument = documents.find((document) => document.document_id === selectedDocumentId)
  const isLoadingPdf = pdfStatus === 'loading'
  const isBusy = isLoadingPdf || pdfStatus === 'success'

  return (
    <div className="card-document-selector">
      <div className="card-selector-heading">
        <div>
          <h2>분석할 카드 선택</h2>
          <p>PDF가 등록된 카드 중 한 장을 선택해 주세요.</p>
        </div>
        <span>카드 목록 · 예시</span>
      </div>

      <div className="card-selector-list" role="radiogroup" aria-label="분석할 카드">
        {listStatus === 'loading' && <div className="card-list-message">카드 목록을 불러오고 있습니다.</div>}
        {listStatus === 'error' && (
          <div className="card-list-message error">
            <strong>카드 목록을 불러오지 못했습니다.</strong>
            <span>{listError}</span>
          </div>
        )}
        {listStatus === 'success' && documents.length === 0 && (
          <div className="card-list-message">
            <strong>분석 가능한 카드가 없습니다.</strong>
            <span>PDF가 등록된 카드가 추가되면 이곳에 표시됩니다.</span>
          </div>
        )}
        {listStatus === 'success' &&
          documents.map((document, index) => {
            const selected = document.document_id === selectedDocumentId
            return (
              <button
                key={document.document_id}
                className={`card-selector-item ${selected ? 'selected' : ''}`}
                type="button"
                role="radio"
                aria-checked={selected}
                disabled={isBusy}
                onClick={() => onSelect(document.document_id)}
              >
                <span className={`card-selector-glyph card-tone-${(index % 3) + 1}`}>
                  <CardGlyph />
                </span>
                <span className="card-selector-copy">
                  <strong>{document.name || `문서 ${document.document_id}`}</strong>
                  <small>{document.issuer || '카드사 정보 없음'}</small>
                </span>
                <span className="card-selector-radio" aria-hidden="true" />
              </button>
            )
          })}
      </div>

      <div className="card-selector-actions">
        <div>
          <span>선택한 카드</span>
          <strong>{selectedDocument?.name ?? '선택되지 않음'}</strong>
        </div>
        <button
          className="primary-button card-analysis-button"
          type="button"
          disabled={!selectedDocumentId || isBusy}
          onClick={onStart}
        >
          {isLoadingPdf ? '요청 중...' : '분석 시작'}
        </button>
      </div>

      {pdfStatus !== 'idle' && (
        <div className="pdf-request-status" aria-live="polite">
          {pdfStatus === 'loading' && (
            <div className="pdf-status-message loading">
              <span className="status-spinner" aria-hidden="true" />
              <div>
                <strong>PDF 가져오는 중</strong>
                <span>선택한 카드의 PDF를 불러오고 있습니다.</span>
              </div>
            </div>
          )}
          {pdfStatus === 'success' && (
            <div className="pdf-status-message success">
              <span className="status-symbol" aria-hidden="true">✓</span>
              <div>
                <strong>PDF 준비 완료</strong>
                <span>원문 패널에서 PDF를 확인할 수 있습니다.</span>
              </div>
            </div>
          )}
          {pdfStatus === 'error' && (
            <div className="pdf-status-message error" title={pdfError}>
              <span className="status-symbol" aria-hidden="true">!</span>
              <div>
                <strong>가져오기 실패</strong>
                <span>PDF를 불러오지 못했습니다.</span>
              </div>
              <button className="secondary-button" type="button" onClick={onRetry}>
                다시 시도
              </button>
            </div>
          )}
        </div>
      )}
    </div>
  )
}
