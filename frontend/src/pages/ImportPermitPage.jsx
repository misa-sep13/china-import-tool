// 輸入許可書の保管。
// 通関業者から届く許可書をメールから拾って残し、税理士へ渡すときに
// まとめて書き出せるようにする。原本のPDFをそのまま持っている。
import React, { useState, useRef, useEffect } from 'react'
import { useSearchParams } from 'react-router-dom'
import { useQuery, useMutation, useQueryClient } from '@tanstack/react-query'
import api from '../api/client'

const yen = (v) => (v ? `¥${Number(v).toLocaleString()}` : '—')
// 読み取れなかった書類を手で直すときの欄。並びは紙の見た目に合わせる
const EDIT_FIELDS = [
  ['permit_date', '許可日', 'date'],
  ['permit_no', '番号', 'text'],
  ['customs_duty', '関税', 'number'],
  ['consumption_tax', '消費税', 'number'],
  ['local_consumption_tax', '地方消費税', 'number'],
  ['total_tax', '納税額合計', 'number'],
]
const kb = (v) => (v ? `${Math.round(Number(v) / 1024)}KB` : '—')

// 何年ぶんも遡ることは少ないので、よく使う範囲だけ出す
const SPANS = [
  { days: 60, label: '直近2か月' },
  { days: 180, label: '直近半年' },
  { days: 400, label: '直近1年' },
]

/**
 * サーバーから受け取ったファイルを開く、または保存する。
 *
 * saveAs を渡したときは必ず保存する。ZIPは開いても仕方がないので保存、
 * PDFはその場で読みたいので新しいタブ、という使い分け。
 *
 * 以前はファイル名（Content-Disposition）の有無で振り分けていたが、
 * このヘッダーはCORSで既定では読めない。名前が取れず、ZIPまで
 * window.open に回ってポップアップブロックで止まっていた。
 */
async function openBlob(url, params, saveAs) {
  let res
  try {
    res = await api.get(url, { params, responseType: 'blob' })
  } catch (e) {
    // responseType が blob だと、エラーの本文まで Blob で返る。
    // そのままだと detail が読めず「status code 500」しか出なかった
    const b = e.response?.data
    if (b instanceof Blob) {
      try {
        const j = JSON.parse(await b.text())
        if (j.detail) { e.message = j.detail; e.detail = j.detail }
      } catch (x) { /* JSONでなければそのまま */ }
    }
    throw e
  }
  const href = URL.createObjectURL(res.data)
  const cd = res.headers['content-disposition'] || ''
  const fromHeader = /filename="([^"]+)"/.exec(cd)?.[1]
  const name = saveAs && decodeURIComponent(fromHeader || saveAs)
  if (name) {
    const a = document.createElement('a')
    a.href = href
    a.download = name
    // Firefoxなど、DOMに入っていないリンクのクリックを無視するブラウザがある
    document.body.appendChild(a)
    a.click()
    a.remove()
  } else {
    window.open(href, '_blank')
  }
  setTimeout(() => URL.revokeObjectURL(href), 60000)
}

export default function ImportPermitPage() {
  const qc = useQueryClient()
  const fileRef = useRef(null)
  const [zipping, setZipping] = useState(false)
  const [zipErr, setZipErr] = useState('')
  const [year, setYear] = useState('')
  const [month, setMonth] = useState('')
  const [days, setDays] = useState(60)
  const [folder, setFolder] = useState(null)   // null=まだ既定を決めていない
  const [result, setResult] = useState(null)
  const [candidates, setCandidates] = useState(null)
  const [checking, setChecking] = useState(false)
  // タオタロウの配送依頼メールに書かれている「値引きした○元を返金」の集計
  const [refunds, setRefunds] = useState(null)
  const [refundBusy, setRefundBusy] = useState(false)
  const [refundErr, setRefundErr] = useState('')
  // 読み取れなかった書類を手で直すときの、編集中の中身
  const [editing, setEditing] = useState(null)

  const params = {}
  if (year) params.year = Number(year)
  if (month) params.month = Number(month)

  // メールのフォルダ。振り分けていると受信トレイには残らないので選べるようにする
  const { data: folderData } = useQuery({
    queryKey: ['permit-folders'],
    queryFn: () => api.get('/import-permits/folders').then(r => r.data),
    retry: false,
  })
  const folders = (folderData?.items || []).filter(f => !f.skip)

  // 「輸入許可書」のようなフォルダがあれば最初から選んでおく。
  // 毎回選び直させると、選び忘れて0件になって迷う
  if (folder === null && folders.length > 0) {
    const hit = folders.find(f => /許可書|許可通知|permit/i.test(f.label))
    setFolder(hit ? hit.raw : '')
  }

  const { data, isLoading } = useQuery({
    queryKey: ['import-permits', year, month],
    queryFn: () => api.get('/import-permits/', { params }).then(r => r.data),
  })
  const items = data?.items || []

  // 「自動でやったこと」から ?permit=216 で飛んでくる。何百行もあるので、
  // その行まで送って色を付けないと、どれが止まっているのか分からない
  const [sp] = useSearchParams()
  const focusId = Number(sp.get('permit')) || 0
  useEffect(() => {
    if (!focusId || !items.length) return
    const el = document.getElementById(`permit-${focusId}`)
    if (el) el.scrollIntoView({ block: 'center', behavior: 'smooth' })
  }, [focusId, items.length])

  const reload = () => qc.invalidateQueries({ queryKey: ['import-permits'] })

  // タオタロウの請求書。許可書と同じ棚に入れて、税理士へまとめて渡せるようにする
  const fetchInvoices = useMutation({
    mutationFn: () => api.post('/import-permits/fetch-taotaro-invoices', { limit: 20 })
      .then(r => r.data),
    onSuccess: (d) => {
      setResult(null); setCandidates(null); reload()
      const notReady = d.not_ready || []
      // 出荷前の便は請求書がまだ無い。失敗ではないので、名前を並べて知らせる
      alert(`請求書を${d.added}件取り込みました`
        + (d.skipped ? `（取り込み済み ${d.skipped}件はそのまま）` : '')
        + (notReady.length ? `

まだ発行されていない便：
${notReady.join(`
`)}` : ''))
    },
    onError: (e) => alert('取り込めませんでした: ' + (e.response?.data?.detail || e.message)),
  })

  const fetchMail = useMutation({
    mutationFn: () => api.post('/import-permits/fetch-mail', { days, folder: folder || '' }).then(r => r.data),
    onSuccess: (d) => { setResult(d); setCandidates(null); reload() },
    onError: (e) => alert('取り込めませんでした: ' + (e.response?.data?.detail || e.message)),
  })

  const uploadOne = useMutation({
    mutationFn: (file) => {
      const fd = new FormData()
      fd.append('file', file)
      return api.post('/import-permits/upload', fd).then(r => r.data)
    },
    onSuccess: (d) => {
      reload()
      // 文字の入っていないPDF（EMSの課税通知書など）は、取り込みのときに
      // 画像として読んでいる。読めた／読めなかったをそのまま伝える
      if (d.read?.ok) {
        const miss = d.read.unreadable || []
        alert('文字の入っていないPDFだったので、画像として読みました。'
          + (miss.length ? '読めなかった欄：' + miss.join('、') + '。' : '')
          + '数字が合っているか「直す」で確かめてください。')
        return
      }
      if (d.read && !d.read.ok) {
        alert('文字の入っていないPDFでした。画像としても読めなかったので、'
          + '「直す」から手で入れてください。')
        return
      }
      if (!d.looks_like_permit) {
        alert('許可書として読めませんでしたが、ファイルは保管しました。\n金額の欄は空になります。')
      }
    },
    onError: (e) => alert('取り込めませんでした: ' + (e.response?.data?.detail || e.message)),
  })

  const toDrive = useMutation({
    mutationFn: (id) => api.post(`/import-permits/${id}/to-drive`).then(r => r.data),
    onSuccess: reload,
    onError: (e) => alert('ドライブへ置けませんでした: ' + (e.response?.data?.detail || e.message)),
  })

  const remove = useMutation({
    mutationFn: (id) => api.delete(`/import-permits/${id}`),
    onSuccess: reload,
  })

  // 画像だけのPDF（EMSの国際郵便物課税通知書など）は文字が取れないので、
  // 日付も番号も税額も空のまま入る。手で直す口と、1ページ目を絵として
  // AIに読ませる口の2つを用意してある。読んだ値は必ず人が確かめる。
  const startEdit = (p) => setEditing({
    id: p.id,
    permit_date: p.permit_date || '',
    permit_no: p.permit_no || '',
    customs_duty: p.customs_duty || 0,
    consumption_tax: p.consumption_tax || 0,
    local_consumption_tax: p.local_consumption_tax || 0,
    total_tax: p.total_tax || 0,
    note: p.note || '',
  })

  const saveFields = useMutation({
    mutationFn: (e) => api.patch(`/import-permits/${e.id}/fields`, {
      permit_date: e.permit_date,
      permit_no: e.permit_no,
      customs_duty: Number(e.customs_duty) || 0,
      consumption_tax: Number(e.consumption_tax) || 0,
      local_consumption_tax: Number(e.local_consumption_tax) || 0,
      total_tax: Number(e.total_tax) || 0,
      note: e.note,
    }).then(r => r.data),
    onSuccess: () => { setEditing(null); reload() },
    onError: (e) => alert('直せませんでした: ' + (e.response?.data?.detail || e.message)),
  })

  const readImage = useMutation({
    mutationFn: (id) => api.post(`/import-permits/${id}/read-image`).then(r => r.data),
    onSuccess: (d) => {
      reload()
      startEdit(d)
      const miss = d.read?.unreadable || []
      alert('画像から読みました。'
        + (miss.length ? '読めなかった欄：' + miss.join('、') + '。' : '')
        + '数字が合っているか確かめてください。')
    },
    onError: (e) => alert('読めませんでした: ' + (e.response?.data?.detail || e.message)),
  })

  async function showCandidates() {
    setChecking(true)
    try {
      const r = await api.get('/import-permits/scan-candidates', { params: { days, folder: folder || '' } })
      setCandidates(r.data.items || [])
    } catch (e) {
      alert('受信箱を見られませんでした: ' + (e.response?.data?.detail || e.message))
    } finally {
      setChecking(false)
    }
  }

  const years = [...new Set(items.map(x => (x.permit_date || x.mail_date || '').slice(0, 4)).filter(Boolean))]

  return (
    <div>
      <h2 style={{ marginBottom: 4 }}>輸入許可書</h2>
      <div style={{ fontSize: 13, color: '#64748b', marginBottom: 16 }}>
        卸発注で使っているメールから輸入許可書を、タオタロウのAPIから請求書を拾って保管します。
        税理士へ渡すときは、まとめてZIPで書き出してください。
      </div>

      <div className="card" style={{ marginBottom: 16 }}>
        <div style={{ display: 'flex', alignItems: 'center', gap: 10, flexWrap: 'wrap' }}>
          <select value={folder ?? ''} onChange={e => setFolder(e.target.value)}
            style={{ padding: '6px 10px', maxWidth: 220 }}>
            <option value="">受信トレイ</option>
            {folders.map(f => <option key={f.raw} value={f.raw}>{f.label}</option>)}
            <option value="*">すべてのフォルダ（時間がかかります）</option>
          </select>
          <select value={days} onChange={e => setDays(Number(e.target.value))}
            style={{ padding: '6px 10px' }}>
            {SPANS.map(s => <option key={s.days} value={s.days}>{s.label}</option>)}
          </select>
          <button className="btn btn-primary" onClick={() => fetchMail.mutate()}
            disabled={fetchMail.isPending}>
            {fetchMail.isPending ? 'メールを見ています…' : 'メールから取り込む'}
          </button>
          <button className="btn btn-secondary" onClick={() => fetchInvoices.mutate()}
            disabled={fetchInvoices.isPending}>
            {fetchInvoices.isPending ? '取得中…' : 'タオタロウの請求書を取り込む'}
          </button>
          <span style={{ fontSize: 12, color: '#94a3b8' }}>
            同じものは何度押しても増えません
          </span>
          <div style={{ marginLeft: 'auto', display: 'flex', gap: 8 }}>
            <button className="btn btn-secondary"
              onClick={() => fileRef.current?.click()} disabled={uploadOne.isPending}>
              PDFを直接入れる
            </button>
            <input ref={fileRef} type="file" accept=".pdf" style={{ display: 'none' }}
              onChange={e => {
                const f = e.target.files?.[0]
                e.target.value = ''
                if (f) uploadOne.mutate(f)
              }} />
          </div>
        </div>

        {result && (
          <div style={{ marginTop: 10, fontSize: 13 }}>
            <span style={{ color: '#166534', fontWeight: 600 }}>
              {result.added}件を取り込みました
              {result.skipped > 0 && `（取り込み済み ${result.skipped}件はそのまま）`}
            </span>
            {/* 0件のとき、どこで止まったのかが分からないと直せない。
                見たフォルダ・通数・添付PDFの数をそのまま出す */}
            {result.stats && (
              <div style={{ marginTop: 6, color: '#64748b', fontSize: 12 }}>
                見たフォルダ: {(result.stats.folders || []).join('、') || '—'}
                ／ メール {result.stats.messages}通
                ／ 添付PDF {result.stats.pdfs}件
                ／ うち許可書と判定 {result.scanned}件
                {result.stats.unreadable > 0 && (
                  <span style={{ color: '#b45309' }}>
                    {' '}／ 文字が入っていないPDF {result.stats.unreadable}件
                  </span>
                )}
              </div>
            )}
          </div>
        )}
        {/* 拾えたときも、取りこぼしが無いか確かめられるよう常に出す */}
        <div style={{ marginTop: 8 }}>
          <button className="btn btn-sm btn-secondary" style={{ fontSize: 12 }}
            onClick={showCandidates} disabled={checking}>
            {checking ? '確認中…' : 'このフォルダの添付を全部見る'}
          </button>
        </div>
        {(result?.drive_errors || []).length > 0 && (
          <div style={{ marginTop: 6, fontSize: 12, color: '#b91c1c' }}>
            {result.drive_errors.join(' / ')}
          </div>
        )}
      </div>

      {candidates && (
        <div className="card" style={{ marginBottom: 16 }}>
          <div style={{ display: 'flex', alignItems: 'center', marginBottom: 8 }}>
            <b style={{ fontSize: 14 }}>受信箱にあるPDFの添付</b>
            <span style={{ fontSize: 12, color: '#64748b', marginLeft: 10 }}>
              許可書と判定できなかったものも含みます
            </span>
            <button className="btn btn-sm btn-secondary" style={{ marginLeft: 'auto', fontSize: 12 }}
              onClick={() => setCandidates(null)}>閉じる</button>
          </div>
          {candidates.length === 0
            ? <div style={{ fontSize: 13, color: '#94a3b8' }}>この期間にPDFの添付はありませんでした。</div>
            : (
              <table style={{ width: '100%', fontSize: 12 }}>
                <thead><tr>{['フォルダ', '日付', '差出人', '件名', '添付', '判定', '中身の先頭'].map(h =>
                  <th key={h} style={{ textAlign: 'left', padding: '4px 8px' }}>{h}</th>)}</tr></thead>
                <tbody>
                  {candidates.map((c, i) => (
                    <tr key={i} style={{ borderTop: '1px solid #f1f5f9' }}>
                      <td style={{ padding: '4px 8px', whiteSpace: 'nowrap' }}>{c.folder}</td>
                      <td style={{ padding: '4px 8px', whiteSpace: 'nowrap' }}>{c.date}</td>
                      <td style={{ padding: '4px 8px', maxWidth: 180, overflow: 'hidden' }}>{c.from}</td>
                      <td style={{ padding: '4px 8px', maxWidth: 220, overflow: 'hidden' }}>{c.subject}</td>
                      <td style={{ padding: '4px 8px' }}>{c.filename}</td>
                      <td style={{ padding: '4px 8px', color: c.is_permit ? '#15803d' : '#94a3b8' }}>
                        {c.is_permit ? '許可書' : '対象外'}
                      </td>
                      <td style={{ padding: '4px 8px', color: '#94a3b8', maxWidth: 260, overflow: 'hidden' }}>
                        {c.text_head || '（文字が入っていないPDF）'}
                      </td>
                    </tr>
                  ))}
                </tbody>
              </table>
            )}
        </div>
      )}

      {/* タオタロウの配送依頼メールに書かれている値引き（返金）を月ごとに数える。
          メールは読むだけで、既読にも移動にもしない */}
      <div className="card" style={{ marginBottom: 16 }}>
        <div style={{ display: 'flex', alignItems: 'center', gap: 10,
          flexWrap: 'wrap' }}>
          <b style={{ fontSize: 14 }}>💴 タオタロウの値引き（返金）</b>
          <span style={{ fontSize: 12, color: '#64748b' }}>
            配送依頼メールの「値引きした○元を返金させていただきます」を月ごとに合計します
          </span>
          <button className="btn btn-secondary" disabled={refundBusy}
            style={{ marginLeft: 'auto', fontSize: 12 }}
            onClick={async () => {
              setRefundBusy(true); setRefundErr(''); setRefunds(null)
              try {
                const r = await api.get('/taotaro/refunds', { params: { days: 365 } })
                setRefunds(r.data)
              } catch (e) {
                setRefundErr(e.response?.data?.detail || e.message)
              } finally { setRefundBusy(false) }
            }}>
            {refundBusy ? '集計中…（数十秒かかります）' : '📬 1年ぶんを集計する'}
          </button>
        </div>

        {refundErr && (
          <div style={{ marginTop: 10, fontSize: 13, color: '#991b1b',
            background: '#fef2f2', border: '1px solid #fecaca',
            borderRadius: 6, padding: 10 }}>{refundErr}</div>
        )}

        {refunds && (
          <div style={{ marginTop: 12 }}>
            <div style={{ fontSize: 13, marginBottom: 8 }}>
              メール {refunds.scanned}通を見て、
              <b> {refunds.count}件 / 合計 {refunds.total_cny.toLocaleString()}元
                （≒ {refunds.total_jpy?.toLocaleString()}円）</b>
              <span style={{ color: '#64748b', marginLeft: 6 }}>
                レート {refunds.rate}円/元
              </span>
              {refunds.count === 0 && '（「値引きした○元」と書かれたメールが見つかりませんでした）'}
            </div>
            {refunds.months.length > 0 && (
              <table style={{ borderCollapse: 'collapse', minWidth: 320 }}>
                <thead>
                  <tr>{['月', '件数', '返金額（元）', '円'].map(h => (
                    <th key={h} style={{ padding: '4px 10px', fontSize: 11,
                      color: '#64748b', background: '#f8fafc',
                      textAlign: h === '月' ? 'left' : 'right' }}>{h}</th>
                  ))}</tr>
                </thead>
                <tbody>
                  {refunds.months.map(m => (
                    <tr key={m.month}>
                      <td style={{ padding: '4px 10px', fontSize: 13,
                        borderTop: '1px solid #e5e7eb' }}>{m.month}</td>
                      <td style={{ padding: '4px 10px', fontSize: 13,
                        textAlign: 'right', borderTop: '1px solid #e5e7eb' }}>
                        {m.count}
                      </td>
                      <td style={{ padding: '4px 10px', fontSize: 13, fontWeight: 700,
                        textAlign: 'right', borderTop: '1px solid #e5e7eb' }}>
                        {m.total_cny.toLocaleString()}
                      </td>
                      <td style={{ padding: '4px 10px', fontSize: 13, fontWeight: 700,
                        textAlign: 'right', color: '#166534',
                        borderTop: '1px solid #e5e7eb' }}>
                        ¥{(m.total_jpy || 0).toLocaleString()}
                      </td>
                    </tr>
                  ))}
                </tbody>
                {/* 1年ぶんの合計。月ごとを足し上げた数と合う */}
                <tfoot>
                  <tr style={{ background: '#f8fafc' }}>
                    <td style={{ padding: '6px 10px', fontSize: 13, fontWeight: 700,
                      borderTop: '2px solid #cbd5e1' }}>合計</td>
                    <td style={{ padding: '6px 10px', fontSize: 13, fontWeight: 700,
                      textAlign: 'right', borderTop: '2px solid #cbd5e1' }}>
                      {refunds.count}
                    </td>
                    <td style={{ padding: '6px 10px', fontSize: 13, fontWeight: 700,
                      textAlign: 'right', borderTop: '2px solid #cbd5e1' }}>
                      {refunds.total_cny.toLocaleString()}
                    </td>
                    <td style={{ padding: '6px 10px', fontSize: 14, fontWeight: 700,
                      textAlign: 'right', color: '#166534',
                      borderTop: '2px solid #cbd5e1' }}>
                      ¥{(refunds.total_jpy || 0).toLocaleString()}
                    </td>
                  </tr>
                </tfoot>
              </table>
            )}
            {refunds.rows.length > 0 && (
              <details style={{ marginTop: 8 }}>
                <summary style={{ fontSize: 12, color: '#2563eb', cursor: 'pointer' }}>
                  1件ずつ見る（{refunds.rows.length}件）
                </summary>
                <div style={{ fontSize: 12, marginTop: 6, maxHeight: 320,
                  overflow: 'auto' }}>
                  {refunds.rows.map((r, i) => (
                    <div key={i} style={{ padding: '2px 0', color: '#475569' }}>
                      {r.date}　{r.amount_cny}元（¥{(r.amount_jpy || 0).toLocaleString()}）　{r.tracking}
                    </div>
                  ))}
                </div>
              </details>
            )}
          </div>
        )}
      </div>

      <div className="card">
        <div style={{ display: 'flex', alignItems: 'center', gap: 8, marginBottom: 12, flexWrap: 'wrap' }}>
          <select value={year} onChange={e => setYear(e.target.value)} style={{ padding: '6px 10px' }}>
            <option value="">すべての年</option>
            {years.map(y => <option key={y} value={y}>{y}年</option>)}
          </select>
          <select value={month} onChange={e => setMonth(e.target.value)} style={{ padding: '6px 10px' }}>
            <option value="">すべての月</option>
            {Array.from({ length: 12 }, (_, i) => i + 1).map(m =>
              <option key={m} value={m}>{m}月</option>)}
          </select>
          <span style={{ fontSize: 13, color: '#64748b' }}>
            {items.length}件（許可書 {data?.counts?.permit || 0} ／ 請求書 {data?.counts?.invoice || 0}）
            ／ 納税額合計 <b>{yen(data?.total_tax)}</b>
            {data?.duplicates > 0 && (
              <span style={{ marginLeft: 8, color: '#b45309' }}>
                ／ 重複 {data.duplicates}件（ZIPと合計からは除いています）
              </span>
            )}
          </span>
          <button className="btn btn-primary" style={{ marginLeft: 'auto' }}
            disabled={items.length === 0 || zipping}
            onClick={async () => {
              // 39件ぶんのPDFを詰めるので数十秒かかることがある。
              // 何も出ないと「押しても反応しない」に見える
              setZipping(true); setZipErr('')
              try {
                await openBlob('/import-permits/zip', params,
                  `輸入許可書_${new Date().toISOString().slice(0, 10)}.zip`)
              } catch (e) {
                setZipErr(e.detail || e.message)
              } finally { setZipping(false) }
            }}>
            {zipping ? 'まとめています…' : 'まとめてZIPで書き出す'}
          </button>
        </div>
        {zipErr && (
          <div style={{ background: '#fef2f2', border: '1px solid #fecaca',
            color: '#991b1b', padding: 9, borderRadius: 6, fontSize: 13,
            marginBottom: 10 }}>
            ZIPを作れませんでした：{zipErr}
          </div>
        )}

        {isLoading ? <div style={{ color: '#94a3b8' }}>読み込み中…</div> : (
          <table style={{ width: '100%', fontSize: 13 }}>
            <thead><tr style={{ background: '#f8fafc' }}>
              {['種別', '日付', '番号', '納税額', '関税', '消費税', '仕入書(元)', 'レート', '出どころ', ''].map(h =>
                <th key={h} style={{ textAlign: 'left', padding: '6px 8px', whiteSpace: 'nowrap' }}>{h}</th>)}
            </tr></thead>
            <tbody>
              {items.map(p => (
                <React.Fragment key={p.id}>
                <tr id={`permit-${p.id}`} style={{
                  borderTop: '1px solid #f1f5f9',
                  background: p.id === focusId ? '#fff7ed' : undefined,
                  outline: p.id === focusId ? '2px solid #fdba74' : undefined,
                }}>
                  <td style={{ padding: '6px 8px', whiteSpace: 'nowrap' }}>
                    <span style={{ fontSize: 11, fontWeight: 700, padding: '1px 6px',
                      borderRadius: 3,
                      background: p.kind === 'invoice' ? '#fef3c7' : '#dbeafe',
                      color: p.kind === 'invoice' ? '#92400e' : '#1e40af' }}>
                      {p.kind === 'invoice' ? '請求書' : '許可書'}
                    </span>
                    {/* 同じ許可書が2通のメールで届いたもの。ZIPと合計からは外してある */}
                    {p.duplicate && (
                      <span style={{ marginLeft: 4, fontSize: 11, fontWeight: 700,
                        padding: '1px 5px', borderRadius: 3,
                        background: '#fee2e2', color: '#b91c1c' }}>重複</span>
                    )}
                  </td>
                  <td style={{ padding: '6px 8px', whiteSpace: 'nowrap' }}>
                    {p.permit_date || <span style={{ color: '#b45309' }}>{p.mail_date || '—'}（推定）</span>}
                  </td>
                  <td style={{ padding: '6px 8px' }}>{p.permit_no || '—'}</td>
                  <td style={{ padding: '6px 8px', textAlign: 'right', fontWeight: 600 }}>{yen(p.total_tax)}</td>
                  <td style={{ padding: '6px 8px', textAlign: 'right' }}>{yen(p.customs_duty)}</td>
                  <td style={{ padding: '6px 8px', textAlign: 'right' }}>
                    {yen((p.consumption_tax || 0) + (p.local_consumption_tax || 0))}
                  </td>
                  <td style={{ padding: '6px 8px', textAlign: 'right' }}>{p.permit_cny || '—'}</td>
                  <td style={{ padding: '6px 8px', textAlign: 'right' }}>{p.exchange_rate || '—'}</td>
                  <td style={{ padding: '6px 8px', maxWidth: 260 }}>
                    <div style={{ fontSize: 12, overflow: 'hidden', textOverflow: 'ellipsis', whiteSpace: 'nowrap' }}>
                      {p.source === 'upload' ? '手で追加'
                      : p.source === 'taotaro' ? 'タオタロウ'
                      : p.mail_subject || '—'}
                    </div>
                    <div style={{ fontSize: 11, color: '#94a3b8' }}>{p.filename}・{kb(p.size_bytes)}</div>
                  </td>
                  <td style={{ padding: '6px 8px', whiteSpace: 'nowrap' }}>
                    <button className="btn btn-sm btn-secondary" style={{ fontSize: 12 }}
                      onClick={() => openBlob(`/import-permits/${p.id}/pdf`)}>開く</button>
                    {data?.drive_ready && (
                      p.drive_url
                        ? <a href={p.drive_url} target="_blank" rel="noreferrer"
                            style={{ marginLeft: 6, fontSize: 12, color: '#15803d' }}>ドライブ</a>
                        : <button className="btn btn-sm btn-secondary" style={{ marginLeft: 6, fontSize: 12 }}
                            disabled={toDrive.isPending}
                            onClick={() => toDrive.mutate(p.id)}>ドライブへ</button>
                    )}
                    {(p.kind || 'permit') === 'permit' && (
                      <button className="btn btn-sm btn-secondary" style={{ marginLeft: 6, fontSize: 12 }}
                        onClick={() => (editing?.id === p.id ? setEditing(null) : startEdit(p))}>
                        {editing?.id === p.id ? '閉じる' : '直す'}</button>
                    )}
                    {/* 文字の入っていないPDF。1ページ目を絵として読ませる */}
                    {(p.kind || 'permit') === 'permit' && !p.permit_date && (
                      <button className="btn btn-sm btn-secondary" style={{ marginLeft: 6, fontSize: 12, color: '#1d4ed8' }}
                        disabled={readImage.isPending}
                        onClick={() => readImage.mutate(p.id)}>
                        {readImage.isPending ? '読んでいます…' : '画像から読む'}</button>
                    )}
                    <button className="btn btn-sm btn-secondary" style={{ marginLeft: 6, fontSize: 12, color: '#b91c1c' }}
                      onClick={() => { if (confirm('この許可書を削除しますか？')) remove.mutate(p.id) }}>削除</button>
                  </td>
                </tr>
                {editing?.id === p.id && (
                  <tr style={{ background: '#f8fafc' }}>
                    <td colSpan={10} style={{ padding: '10px 8px' }}>
                      <div style={{ display: 'flex', flexWrap: 'wrap', gap: 10, alignItems: 'flex-end' }}>
                        {EDIT_FIELDS.map(([key, label, type]) => (
                          <label key={key} style={{ fontSize: 12, color: '#475569' }}>
                            <div>{label}</div>
                            <input type={type} value={editing[key]}
                              onChange={ev => setEditing({ ...editing, [key]: ev.target.value })}
                              style={{ width: type === 'date' ? 130 : 110, padding: '4px 6px',
                                border: '1px solid #cbd5e1', borderRadius: 4, fontSize: 13,
                                textAlign: type === 'number' ? 'right' : 'left' }} />
                          </label>
                        ))}
                        <button className="btn btn-sm btn-primary" disabled={saveFields.isPending}
                          onClick={() => saveFields.mutate(editing)}>保存</button>
                        <button className="btn btn-sm btn-secondary" onClick={() => setEditing(null)}>やめる</button>
                      </div>
                      <div style={{ marginTop: 8, fontSize: 12, color: '#64748b' }}>
                        {p.note || 'EMSの課税通知書は紙をスキャンしたPDFなので、文字として読めません。「画像から読む」で埋めるか、ここに手で入れてください。'}
                      </div>
                    </td>
                  </tr>
                )}
                </React.Fragment>
              ))}
              {items.length === 0 && (
                <tr><td colSpan={10} style={{ padding: 16, color: '#94a3b8' }}>
                  まだ1件もありません。「メールから取り込む」を押してください。
                </td></tr>
              )}
            </tbody>
          </table>
        )}
      </div>
    </div>
  )
}
