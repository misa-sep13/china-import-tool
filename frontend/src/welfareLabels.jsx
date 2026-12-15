// 就労支援の「荷受け」まわりの見た目。管理画面と就労支援用画面で同じものを使う。
//
// 以前は同じ関数が2つの画面に写してあり、片方だけ直して
// 「管理画面は直ったのに就労支援の画面は直っていない」が起きていた
// （配送依頼No「723360に同梱してください」を「72/33」という月日と読んで
// 別のタブを作っていた件）。写しを作らず、ここだけを直せば両方直る。

const fmtDateJa = (v) => {
  if (!v) return ''
  try { return new Date(v).toLocaleDateString('ja-JP') } catch { return v }
}

// 取り込んだ日（登録日時）をM/Dで返す。シート名から日付が取れないときのタブ名
export const fmtImportDate = (row) => {
  const ts = row.created_at || row.updated_at
  if (!ts) return ''
  const d = new Date(ts)
  if (Number.isNaN(d.getTime())) return ''
  return `${d.getMonth() + 1}/${d.getDate()}`
}

const okMonthDay = (m, d) => m >= 1 && m <= 12 && d >= 1 && d <= 31

// 荷受けのタブ名。シート名が日付なら月日に直し、読めなければ取り込んだ日にする
export const fmtWorkDate = (row) => {
  const sheet = String(row.source_sheet || '').trim()
  if (/^\d{2}$/.test(sheet)) return `${Number(sheet.slice(0, 1))}/${Number(sheet.slice(1))}`
  if (/^\d{3}$/.test(sheet)) return `${Number(sheet.slice(0, 1))}/${Number(sheet.slice(1))}`
  if (/^\d{4}$/.test(sheet)) return `${Number(sheet.slice(0, 2))}/${Number(sheet.slice(2))}`
  const mixed = sheet.match(/^(\d{1,2})[/-](\d{1,2})(.*)$/)
  // 「71/3983に同梱…」のような配送依頼Noを日付と読まない
  if (mixed && okMonthDay(Number(mixed[1]), Number(mixed[2]))) {
    return `${Number(mixed[1])}/${Number(mixed[2])}${mixed[3] || ''}`
  }
  const dotted = sheet.match(/^(\d{1,2})・(\d{1,2})(.*)$/)
  if (dotted) return sheet
  const compact = sheet.match(/^(\d{3,4})(.+)$/)
  if (compact) {
    const d = compact[1]
    const month = d.length === 3 ? Number(d.slice(0, 1)) : Number(d.slice(0, 2))
    const day = d.length === 3 ? Number(d.slice(1)) : Number(d.slice(2))
    // 「723360に同梱してください」を「72/33」と読んでいた
    if (okMonthDay(month, day)) return `${month}/${day}${compact[2]}`
  }
  return fmtImportDate(row) || sheet || fmtDateJa(row.order_date) || '-'
}

// タブは「月日」だけで束ねると、別の取り込みが同じ月日になったとき混ざる。
// 取り込み元までキーに含める
export const workGroupKey = (row) => `${fmtWorkDate(row)}\u0000${row.source_file || ''}`

const CAUTION = /個で1セット|色そろえて/

// 作業依頼の色の内訳。1行に「／」でつなぐと読み飛ばされ、作り方の違うもの
// （4個で1セット と 4色そろえて1セット）まで同じ作り方で作られかねない
export function BreakdownNote({ note, size = 13, color = '#334155' }) {
  if (!note) return null
  return (
    <div style={{ fontSize: size, color, marginTop: 4, lineHeight: 1.6 }}>
      {String(note).split('／').map((t, i) => (
        <div key={i} style={{
          padding: '2px 0',
          color: CAUTION.test(t) ? '#b45309' : undefined,
          fontWeight: CAUTION.test(t) ? 700 : 600,
        }}>・{t.trim()}</div>
      ))}
    </div>
  )
}


// 作業の商品写真。名前と色の内訳だけでは何を作るのか伝わらないので添える。
// 管理画面と就労支援用画面で同じものを使う
export function TaskPhoto({ src, alt, size = 44 }) {
  const box = {
    width: size, height: size, borderRadius: 6, flex: '0 0 auto',
    border: '1px solid #e2e8f0', background: '#f8fafc',
  }
  if (!src) return <span style={{ ...box, display: 'inline-block' }} />
  return <img src={src} alt={alt || ''} style={{ ...box, objectFit: 'cover' }} />
}
