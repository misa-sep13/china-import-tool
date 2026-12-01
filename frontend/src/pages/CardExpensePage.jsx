import { useEffect, useRef, useState } from 'react'
import api from '../api/client'

/**
 * UPSIDERカードの利用明細。CSV（または月ごとのZIP）を入れて、費目に振り分ける。
 * 費目は利用先から自動で決まる。違っていたら選び直す（同じ利用先をまとめて直せる）。
 * ここで決めた費目が、損益表のカードの行になる。
 */

const yen = v => (v == null ? '—' : `¥${Math.round(v).toLocaleString('ja-JP')}`)

export default function CardExpensePage({ share = '' }) {
  const [months, setMonths] = useState(null)
  const [cats, setCats] = useState([])
  const [ym, setYm] = useState('')
  const [rows, setRows] = useState(null)
  const [busy, setBusy] = useState(false)
  const [msg, setMsg] = useState('')
  const fileRef = useRef(null)

  const loadMonths = async () => {
    const r = await api.get('/accounting/card/months')
    setMonths(r.data.months)
    if (!ym && r.data.months[0]) setYm(r.data.months[0].ym)
  }
  useEffect(() => {
    api.get('/accounting/card/categories').then(r => setCats(r.data.categories))
    loadMonths()
  }, [])
  useEffect(() => {
    if (!ym) return
    setRows(null)
    api.get('/accounting/card', { params: { ym } }).then(r => setRows(r.data.rows))
  }, [ym])

  const upload = async (files) => {
    if (!files?.length) return
    setBusy(true); setMsg('')
    try {
      const fd = new FormData()
      for (const f of files) fd.append('files', f)
      const r = await api.post('/accounting/card/import', fd,
        { headers: { 'Content-Type': 'multipart/form-data' } })
      setMsg(`取り込みました：${r.data.found}行（新しく ${r.data.added}行）　${r.data.months.join('、')}`)
      await loadMonths()
      if (r.data.months?.length) setYm(r.data.months[r.data.months.length - 1])
    } catch (e) {
      setMsg('取り込めませんでした：' + (e.response?.data?.detail || e.message))
    } finally {
      setBusy(false)
      if (fileRef.current) fileRef.current.value = ''
    }
  }

  const setCategory = async (row, category) => {
    const same = window.confirm(
      `「${row.merchant}」のほかの明細（ほかの月も）も同じ扱いにしますか？
OK＝まとめて / キャンセル＝この1行だけ
※郵便局は切手（非課税）と送料（課税）が混ざるので、1行だけにしてください`)
    await api.patch('/accounting/card/tax',
      { key: row.key, non_taxable: nonTaxable, same_merchant: same })
    const r = await api.get('/accounting/card', { params: { ym } })
    setRows(r.data.rows)
    loadMonths()
  }

  const catLabel = k => cats.find(c => c.key === k)?.label || k
  const groupLabel = { cogs: '原価', variable: '変動費', fixed: '固定費', skip: '損益に入れない' }
  const cur = months?.find(m => m.ym === ym)

  return (
    <div>
      {!share && (
        <div className="card" style={{ padding: 12, marginBottom: 14 }}>
          <b>UPSIDERの利用明細を入れる</b>
          <div style={{ fontSize: 12, color: '#475569', margin: '4px 0 8px', lineHeight: 1.8 }}>
            UPSIDERの「利用明細」から月ごとにダウンロードしたZIP（CSVでも可）を、いくつでもまとめて選べます。
            同じものを何度入れても増えません。
            ヤマトへの支払いは、送料を請求書から計上しているので<b>損益には入れません</b>（二重になるため）。
          </div>
          <input ref={fileRef} type="file" multiple accept=".zip,.csv"
            disabled={busy} onChange={e => upload(e.target.files)} />
          {msg && <div style={{ marginTop: 6, fontSize: 13 }}>{msg}</div>}
        </div>
      )}

      {months && months.length === 0 && (
        <div style={{ color: '#64748b' }}>まだ明細がありません。</div>
      )}

      {months && months.length > 0 && (
        <>
          <div style={{ display: 'flex', gap: 6, flexWrap: 'wrap', marginBottom: 10 }}>
            {months.map(m => (
              <button key={m.ym}
                className={`btn btn-sm ${m.ym === ym ? 'btn-primary' : 'btn-secondary'}`}
                onClick={() => setYm(m.ym)}>
                {m.ym}{m.unknown ? ` ⚠${m.unknown}` : ''}
              </button>
            ))}
          </div>

          {cur && (
            <div className="card" style={{ padding: 12, marginBottom: 12 }}>
              <b>{ym} の費目ごとの合計</b>
              <table style={{ fontSize: 13, marginTop: 6, borderCollapse: 'collapse' }}>
                <tbody>
                  {Object.entries(cur.by_category).sort((a, b) => b[1] - a[1]).map(([k, v]) => {
                    const g = cats.find(c => c.key === k)?.group
                    return (
                      <tr key={k} style={{ color: g === 'skip' ? '#94a3b8' : undefined }}>
                        <td style={{ padding: '2px 12px 2px 0' }}>{catLabel(k)}</td>
                        <td style={{ padding: '2px 12px', fontSize: 11 }}>{groupLabel[g] || ''}</td>
                        <td style={{ padding: '2px 0', textAlign: 'right' }}>{yen(v)}</td>
                      </tr>
                    )
                  })}
                  <tr style={{ borderTop: '1px solid #e2e8f0', fontWeight: 700 }}>
                    <td style={{ paddingTop: 4 }}>損益に入る合計</td><td />
                    <td style={{ textAlign: 'right', paddingTop: 4 }}>{yen(cur.total_counted)}</td>
                  </tr>
                </tbody>
              </table>
            </div>
          )}

          <div style={{ overflowX: 'auto' }}>
            <table style={{ width: '100%', fontSize: 13, borderCollapse: 'collapse' }}>
              <thead><tr style={{ background: '#f8fafc' }}>
                {['日付', '利用先', '金額', 'カード', '備考', '費目', '非課税'].map(h => (
                  <th key={h} style={{ padding: '6px 8px', textAlign: 'left', whiteSpace: 'nowrap' }}>{h}</th>
                ))}
              </tr></thead>
              <tbody>
                {rows === null && <tr><td colSpan={7} style={{ padding: 8 }}>読み込み中…</td></tr>}
                {rows?.map(r => (
                  <tr key={r.key} style={{ borderBottom: '1px solid #f1f5f9',
                    background: r.category === 'unknown' ? '#fffbeb' : undefined }}>
                    <td style={{ padding: '5px 8px', whiteSpace: 'nowrap' }}>{r.used_on.slice(5)}</td>
                    <td style={{ padding: '5px 8px' }}>{r.merchant}</td>
                    <td style={{ padding: '5px 8px', textAlign: 'right', whiteSpace: 'nowrap',
                      color: r.amount < 0 ? '#15803d' : undefined }}>
                      {yen(r.amount)}
                      {r.currency !== 'JPY' && r.fx_amount != null && (
                        <div style={{ fontSize: 11, color: '#94a3b8' }}>{r.fx_amount} {r.currency}</div>
                      )}
                    </td>
                    <td style={{ padding: '5px 8px', whiteSpace: 'nowrap' }}>{r.card_name}</td>
                    <td style={{ padding: '5px 8px', fontSize: 12, color: '#64748b' }}>{r.note}</td>
                    <td style={{ padding: '5px 8px' }}>
                      {share ? catLabel(r.category) : (
                        <select value={r.category} onChange={e => setCategory(r, e.target.value)}
                          style={{ fontSize: 12, padding: '2px 4px', maxWidth: 260 }}>
                          {cats.map(c => <option key={c.key} value={c.key}>{c.label}</option>)}
                        </select>
                      )}
                      {r.category_manual && <span style={{ fontSize: 11, color: '#94a3b8' }}> 手で決めた</span>}
                    </td>
                    <td style={{ padding: '5px 8px', textAlign: 'center', whiteSpace: 'nowrap' }}>
                      {share ? (r.non_taxable ? '非課税' : '') : (
                        <input type="checkbox" checked={!!r.non_taxable}
                          title="切手・郵便書簡など消費税のかからない利用。印を付けると、損益表で1.1で割らずにそのまま載せます"
                          onChange={e => setTax(r, e.target.checked)} />
                      )}
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        </>
      )}
    </div>
  )
}
