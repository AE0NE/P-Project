// Local development demo only. No network or actual AI analysis.
export const demoWait = (ms: number) => new Promise<void>((resolve) => window.setTimeout(resolve, ms))

export function createCardDemoPdf(cardId: string, cardName: string): File {
  // ASCII-only content keeps PDF cross-reference byte offsets exact.
  const safeId = cardId.replace(/[^A-Z0-9-]/g, '')
  const stream = [
    'BT /F1 22 Tf 50 730 Td (PERQO - DEMO ONLY) Tj',
    '0 -36 Td /F1 13 Tf (Sample card: ' + safeId + ') Tj',
    '0 -30 Td (Synthetic terms - not a real product guide.) Tj',
    '0 -36 Td (Convenience stores: 10% off; cafes: 5% off.) Tj',
    '0 -26 Td (Previous month spending: KRW 300,000 or more.) Tj',
    '0 -26 Td (Combined monthly discount limit: KRW 5,000.) Tj',
    '0 -26 Td (Gift card purchases excluded from spending.) Tj',
    '0 -26 Td (Easy-payment transactions excluded from benefits.) Tj',
    'ET',
  ].join('\n') + '\n'
  const objects = [
    '<< /Type /Catalog /Pages 2 0 R >>',
    '<< /Type /Pages /Kids [3 0 R] /Count 1 >>',
    '<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Resources << /Font << /F1 5 0 R >> >> /Contents 4 0 R >>',
    `<< /Length ${stream.length} >>\nstream\n${stream}endstream`,
    '<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>',
  ]
  let pdf = '%PDF-1.4\n'
  const offsets = objects.map((object, index) => {
    const offset = pdf.length
    pdf += `${index + 1} 0 obj\n${object}\nendobj\n`
    return offset
  })
  const xref = pdf.length
  pdf += `xref\n0 ${objects.length + 1}\n0000000000 65535 f \n`
  pdf += offsets.map((offset) => `${String(offset).padStart(10, '0')} 00000 n \n`).join('')
  pdf += `trailer\n<< /Size ${objects.length + 1} /Root 1 0 R >>\nstartxref\n${xref}\n%%EOF\n`
  return new File([pdf], `[DEMO] ${cardName}.pdf`, { type: 'application/pdf' })
}
