import { useEffect, useState } from 'react'
import api from '../api/client'
import { isPublicView } from '../lib/publicView'

/**
 * 卸の請求書 → 楽天マスタの原価。
 *
 * 請求書を書類タブに入れると、その単価（税抜×1.1）でマスタの原価が変わる。
 * セットの原価も差額×入数で動く。変えたあとの利益（売価−原価−手数料−送料）で
 * 赤字・薄利（10%未満）を出す。品名で当たらなかった行は「要確認」で、勝手には変えない。
 */

const C = { line: '#e5e7eb', sub: '#64748b', good: '#16a34a', bad: '#dc2626', warn: '#b45309' }
const th = { padding: '6px 8px', fontSize: 12, color: C.sub, background: '#f8fafc', whiteSpace: 'nowrap', textAlign: 'right' }
const td = { padding: '6px 8px', borderTop: `1px solid ${C.line}`, fontSize: 13, textAlign: 'right', whiteSpace: 'nowrap' }
const yen = v => (v == null ? '—' : `¥${Math.round(v).toLocaleString('ja-JP')}`)
const STATUS = { applied: '変更', same: '同じ', older: '古い請求書', near: '要確認', unmatched: '要確認' }

function Alert({ a }) {
  if (!a) return null
  return <span style={{ color: a === '赤字' ? C.bad : C.warn, fontWeight: 700, marginLeft: 4 }}>{a}</span>
}

function ProfitCell({ d }) {
  if (d.profit == null) return <td style={{ ...td, color: C.sub }}>売価なし</td>
  return (
    <td style={{ ...td, color: d.profit < 0 ? C.bad : undefined }}>
      {yen(d.profit)}（{d.profit_rate}%）<Alert a={d.alert} />
    </td>
  )
}

/** 書類を入れた直後の結果（upload の cost）を短く見せる */
export function WholesaleCostResult({ cost }) {
  if (!cost) return null
  if (cost.error) return <div style={{ fontSize: 12, color: C.bad }}>{cost.error}</div>
  const ch = cost.changes || []
  const al = cost.alerts || []
  const rv = cost.review || []
  const same = cost.same || []
  if (!ch.length && !rv.length && !same.length && !(cost.older || []).length) {
    return <div style={{ fontSize: 12, color: C.sub }}>明細を読めず、原価は変えていません{(cost.failed || []).length ? `（${cost.failed[0].why}）` : ''}</div>
  }
  return (
    <div style={{ fontSize: 12, lineHeight: 1.8 }}>
      {al.map(d => (
        <div key={'a' + d.sku} style={{ color: d.alert === '赤字' ? C.bad : C.warn, fontWeight: 700 }}>
          ⚠️{d.alert}：{d.name}（{d.sku}）売価{yen(d.selling_price)}・原価{yen(d.new_cost)} → 利益{yen(d.profit)}（{d.profit_rate}%）
        </div>
      ))}
      {ch.filter(d => d.kind === 'single').map(d => (
        <div key={'c' + d.sku}>原価を変更：{d.name}　{yen(d.old_cost)} → <b>{yen(d.new_cost)}</b></div>
      ))}
      {ch.some(d => d.kind === 'set') && <div style={{ color: C.sub }}>セット {ch.filter(d => d.kind === 'set').length}件の原価も合わせて変えました</div>}
      {same.length > 0 && <div style={{ color: C.sub }}>前と同じ原価：{same.map(d => d.name).join('、')}</div>}
      {(cost.older || []).length > 0 && <div style={{ color: C.sub }}>もっと新しい請求書があるので変えなかった：{cost.older.map(d => d.name).join('、')}</div>}
      {rv.length > 0 && <div style={{ color: C.warn }}>要確認（マスタの商品と結び付けられず、原価は変えていません）：{rv.map(d => d.line_name).join('、')}</div>}
    </div>
  )
}

export default function WholesaleCostCard() {
  const [rows, setRows] = useState(null)
  const [plan, setPlan] = useState(null)
  const [pick, setPick] = useState({})
  const [msg, setMsg] = useState('')
  const [err, setErr] = useState('')
  const [busy, setBusy] = useState(false)

  const load = () => api.get('/accounting/wholesale-costs')
    .then(r => setRows(r.data.rows || []))
    .catch(e => setErr(e.response?.data?.detail || e.message))
  useEffect(() => { load() }, [])

  const openPlan = () => {
    setErr(''); setMsg('')
    api.get('/accounting/wholesale-costs/latest-plan')
      .then(r => {
        setPlan(r.data)
        const p = {}
        ;(r.data.rows || []).forEach(d => { if (Math.abs(d.diff) >= 1) p[d.sku] = true })
        setPick(p)
      })
      .catch(e => setErr(e.response?.data?.detail || e.message))
  }

  const applyPlan = async () => {
    const skus = Object.keys(pick).filter(k => pick[k])
    if (!skus.length) return
    if (!window.confirm(`${skus.length}商品の原価を、一番新しい請求書の単価に書き換えます。セットの原価も合わせて動きます。よろしいですか？`)) return
    setBusy(true); setErr('')
    try {
      const r = await api.post('/accounting/wholesale-costs/apply-latest', { skus })
      setMsg(`${(r.data.changes || []).length}件の原価を書き換えました`
        + ((r.data.alerts || []).length ? `（赤字・薄利 ${(r.data.alerts || []).length}件）` : ''))
      setPlan(null)
      await load()
    } catch (e) {
      setErr(e.response?.data?.detail || e.message)
    } finally { setBusy(false) }
  }

  const alerts = (rows || []).filter(d => d.alert && ['applied', 'same'].includes(d.status)).slice(0, 10)
  const review = (rows || []).filter(d => ['near', 'unmatched'].includes(d.status)).slice(0, 10)

  return (
    <div className="card" style={{ marginBottom: 12, overflowX: 'auto' }}>
      <div style={{ display: 'flex', alignItems: 'center', gap: 12, flexWrap: 'wrap' }}>
        <b style={{ fontSize: 15 }}>💴 請求書の単価 → 楽天マスタの原価</b>
        {!isPublicView() && !plan && (
          <button className="btn" onClick={openPlan}>過去の請求書とマスタの差を見る</button>
        )}
      </div>
      <div style={{ fontSize: 12, color: C.sub, marginTop: 6, lineHeight: 1.8 }}>
        書類タブに卸の請求書を入れると、その場で<b>単価（税抜）×1.1</b>を楽天マスタの原価にします（最後に入った請求書の単価が残ります）。
        その単品を使うセットの原価も差額×入数で動きます。変えたあとの利益（売価−原価−手数料−送料）が
        <b style={{ color: C.bad }}>赤字</b>・<b style={{ color: C.warn }}>薄利（10%未満）</b>ならLINEで知らせます。
        品名がマスタと当たらない行は「要確認」で、原価は変えません。
      </div>
      {msg && <div style={{ fontSize: 12, color: C.good, marginTop: 6 }}>{msg}</div>}
      {err && <div style={{ fontSize: 12, color: C.bad, marginTop: 6 }}>{err}</div>}

      {plan && (
        <div style={{ marginTop: 10 }}>
          <b style={{ fontSize: 13 }}>過去の請求書とマスタの差（まだ書き換えていません）</b>
          <table style={{ width: '100%', borderCollapse: 'collapse', minWidth: 760, marginTop: 4 }}>
            <thead><tr>
              <th style={th}></th>
              <th style={{ ...th, textAlign: 'left' }}>商品</th>
              <th style={th}>一番新しい請求書</th>
              <th style={th}>単価（税抜）</th>
              <th style={th}>今の原価</th>
              <th style={th}>新しい原価</th>
              <th style={th}>差</th>
              <th style={th}>変えたあとの利益</th>
            </tr></thead>
            <tbody>
              {(plan.rows || []).map(d => (
                <tr key={d.sku}>
                  <td style={td}>
                    <input type="checkbox" checked={!!pick[d.sku]} disabled={Math.abs(d.diff) < 1}
                      onChange={e => setPick(p => ({ ...p, [d.sku]: e.target.checked }))} />
                  </td>
                  <td style={{ ...td, textAlign: 'left', whiteSpace: 'normal' }}>{d.name}<span style={{ color: C.sub }}>（{d.sku}）</span></td>
                  <td style={td}>{d.issued} {d.supplier}</td>
                  <td style={td}>{yen(d.unit_price)}</td>
                  <td style={td}>{yen(d.old_cost)}</td>
                  <td style={{ ...td, fontWeight: 700 }}>{yen(d.new_cost)}</td>
                  <td style={{ ...td, color: d.diff > 0 ? C.bad : d.diff < 0 ? C.good : C.sub }}>
                    {d.diff > 0 ? '+' : ''}{d.diff.toLocaleString('ja-JP')}
                  </td>
                  <ProfitCell d={d} />
                </tr>
              ))}
            </tbody>
          </table>
          {(plan.review || []).length > 0 && (
            <div style={{ fontSize: 12, color: C.warn, marginTop: 6 }}>
              要確認（マスタの商品と結び付けられない品名）：{plan.review.map(d => d.line_name).join('、')}
            </div>
          )}
          <div style={{ display: 'flex', gap: 8, marginTop: 8 }}>
            <button className="btn btn-primary" disabled={busy} onClick={applyPlan}>
              {busy ? '書き換えています…' : `選んだ${Object.values(pick).filter(Boolean).length}商品を書き換える`}
            </button>
            <button className="btn" onClick={() => setPlan(null)}>閉じる</button>
          </div>
          <div style={{ fontSize: 11, color: C.sub, marginTop: 4 }}>
            ※セットの利益はここには出ません。書き換えたあと、下の記録とLINEに出ます。
          </div>
        </div>
      )}

      {alerts.length > 0 && (
        <div style={{ marginTop: 10 }}>
          {alerts.map(d => (
            <div key={d.id} style={{ fontSize: 12, color: d.alert === '赤字' ? C.bad : C.warn, fontWeight: 700 }}>
              ⚠️{d.alert}：{d.name}（{d.sku}）売価{yen(d.selling_price)}・原価{yen(d.new_cost)} → 利益{yen(d.profit)}（{d.profit_rate}%）　{d.issued}
            </div>
          ))}
        </div>
      )}
      {review.length > 0 && (
        <div style={{ fontSize: 12, color: C.warn, marginTop: 6 }}>
          要確認：{review.map(d => `${d.line_name}（${d.issued}）`).join('、')}
        </div>
      )}

      {rows && rows.length > 0 && (
        <table style={{ width: '100%', borderCollapse: 'collapse', minWidth: 760, marginTop: 10 }}>
          <thead><tr>
            <th style={{ ...th, textAlign: 'left' }}>請求日</th>
            <th style={{ ...th, textAlign: 'left' }}>商品</th>
            <th style={th}>単価（税抜）</th>
            <th style={th}>原価</th>
            <th style={th}>利益</th>
            <th style={th}>結果</th>
          </tr></thead>
          <tbody>
            {rows.slice(0, 60).map(d => (
              <tr key={d.id}>
                <td style={{ ...td, textAlign: 'left' }}>{d.issued}<div style={{ fontSize: 11, color: C.sub }}>{d.supplier}</div></td>
                <td style={{ ...td, textAlign: 'left', whiteSpace: 'normal' }}>
                  {d.name || d.line_name}{d.sku && <span style={{ color: C.sub }}>（{d.sku}）</span>}
                  {d.kind === 'set' && <span style={{ fontSize: 11, color: C.sub }}>　セット {d.note}</span>}
                  {d.kind !== 'set' && d.note && <div style={{ fontSize: 11, color: C.sub }}>{d.note}</div>}
                </td>
                <td style={td}>{d.kind === 'set' ? '' : yen(d.unit_price)}</td>
                <td style={td}>{d.old_cost != null || d.new_cost != null ? <>{yen(d.old_cost)} → <b>{yen(d.new_cost)}</b></> : '—'}</td>
                {d.status === 'applied' || d.status === 'same' ? <ProfitCell d={d} /> : <td style={td}>—</td>}
                <td style={{ ...td, color: ['near', 'unmatched'].includes(d.status) ? C.warn : C.sub }}>{STATUS[d.status] || d.status}</td>
              </tr>
            ))}
          </tbody>
        </table>
      )}
      {rows && rows.length === 0 && (
        <div style={{ fontSize: 12, color: C.sub, marginTop: 8 }}>まだ記録はありません。次に卸の請求書を入れたときから、ここに出ます。</div>
      )}
    </div>
  )
}
