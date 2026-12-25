import { useCallback, useEffect, useState } from 'react'
import { Link, useSearchParams } from 'react-router-dom'
import api from '../api/client'

const btn = { display: 'block', boxSizing: 'border-box', width: '100%', padding: 14, marginTop: 14, fontSize: 16, fontWeight: 700,
  border: 0, borderRadius: 10, color: '#fff', background: '#4f46e5', textAlign: 'center', textDecoration: 'none' }
const warn = { background: '#fff7ed', border: '1px solid #fdba74', borderRadius: 8, padding: '8px 10px', marginTop: 10, color: '#9a3412', whiteSpace: 'pre-wrap' }

/** FBA宛の便の中身を見て、Amazonへ送る画面（LINEのリンクから開く）。 */
export default function ShipGoPage() {
  const [q] = useSearchParams()
  const sid = q.get('sid')
  const [d, setD] = useState(null)
  const [msg, setMsg] = useState('')
  const [busy, setBusy] = useState(false)
  const [edit, setEdit] = useState(null)   // 直している途中の {SKU: {箱番号: 個数}}
  const load = useCallback(() => api.get(`/ship-go/${sid}`).then(r => { setD(r.data); setMsg('') })
    .catch(e => setMsg(e.response?.data?.detail || '読み込めませんでした。少し待って開き直してください')), [sid])
  useEffect(() => { load() }, [load])
  const running = d?.phase === 'running'
  useEffect(() => {
    if (!running) return undefined
    const t = setInterval(load, 6000)
    return () => clearInterval(t)
  }, [running, load])
  if (!d) return <div style={{ padding: 16 }}>{msg || '便の中身を確かめています…（1分ほどかかることがあります）'}</div>

  const go = async () => {
    if (!confirm(`${d.units}個・${d.box_count}箱をAmazonへ送ります。\n納品先まで確定するので、あとから簡単には戻せません。`)) return
    setBusy(true)
    let err = ''
    try { await api.post(`/ship-go/${sid}`, { box_of: d.box_of || {}, sn: d.sn }) }
    catch (e) { err = e.response?.data?.detail || '返事がありませんでした。開き直して確かめてください' }
    await load(); setMsg(err); setBusy(false)
  }
  // いまの箱ごとの数から直し始める
  const openEdit = () => setEdit(Object.fromEntries(d.items.map(x => [x.our_sku, Object.fromEntries(d.boxes.map(b =>
    [b.box_no, b.items.filter(i => i.sku === x.our_sku).reduce((a, i) => a + (i.qty || 0), 0)]))])))
  const check = async () => {
    setBusy(true); setMsg('')
    try {
      const box_of = Object.fromEntries(Object.entries(edit).map(([k, v]) => [k, Object.fromEntries(Object.entries(v).map(([b, n]) => [b, Number(n) || 0]))]))
      const r = await api.post(`/ship-go/${sid}/check`, { box_of })
      setD(r.data); setEdit(null)
    } catch (e) { setMsg(e.response?.data?.detail || '確かめられませんでした。もう一度押してください') }
    setBusy(false)
  }
  const bad = d.problems || []
  const notes = d.notes || []
  return (
    <div style={{ maxWidth: 560, margin: '0 auto', padding: 14, fontSize: 15, lineHeight: 1.6 }}>
      <h2 style={{ fontSize: 17, margin: '0 0 4px' }}>配送依頼 {d.sn}</h2>
      {d.phase === 'pay' && <>
        <div style={{ fontWeight: 700 }}>💰 支払い待ちです</div>
        <div>金額 {d.total ?? '—'} 元{d.balance && `　残高 ${d.balance}`}</div>
        {d.short && <div style={warn}>残高が足りません。先に入金してください</div>}
        <a href={d.pay_url} target="_blank" rel="noreferrer" style={btn}>タオタロウで支払う</a>
        <div style={{ color: '#64748b', fontSize: 13, marginTop: 6 }}>支払いが済むと、Amazonへ送るリンクがLINEに届きます</div>
      </>}
      {d.phase === 'wait' && <p>まだ送れる状態ではありません。支払いとインボイスがそろったらLINEでお知らせします。</p>}
      {d.phase === 'void' && <p>この配送依頼は無効になっています。</p>}
      {running && <>
        <p><b>Amazonへ送っています…</b><br />数分かかります。閉じても進み、終わったらLINEに届きます。</p>
        {d.steps.map((s, i) => <div key={i}>✓ {s}</div>)}
      </>}
      {d.phase === 'done' && <>
        <div style={{ color: '#15803d', fontWeight: 700 }}>✅ Amazonの納品プランはできています</div>
        {d.shipments.map(s => (
          <div key={s.fba} style={{ marginTop: 14 }}>
            <div>{s.fba}　{s.to}　{s.boxes}箱</div>
            {s.label ? <a href={s.label} target="_blank" rel="noreferrer" style={{ ...btn, marginTop: 6 }}>輸送箱ラベルを開く</a>
              : <div style={warn}>ラベルを取れませんでした。少し待って開き直してください{s.error && `\n${s.error}`}</div>}
          </div>))}
        <div style={{ color: '#64748b', fontSize: 13, marginTop: 8 }}>開いたPDFを、WeChatでタオタロウへ送ってください</div>
      </>}
      {d.phase === 'ready' && d.error && <div style={warn}><b>前回、途中で止まりました</b>{`\n${d.error}\n`}もう一度押すと、続きから進みます</div>}
      {(d.phase === 'ready' || d.phase === 'pay') && d.items?.length > 0 && (
        <div style={{ marginTop: 12 }}>
          {d.items.map(x => (
            <div key={x.sku} style={{ display: 'flex', gap: 10, alignItems: 'center', padding: '6px 0', borderBottom: '1px solid #e2e8f0' }}>
              {x.photo_url ? <img src={x.photo_url} alt="" style={{ width: 44, height: 44, objectFit: 'cover', borderRadius: 6 }} /> : <div style={{ width: 44 }} />}
              <div style={{ flex: 1, minWidth: 0 }}>
                <div style={{ fontSize: 13, overflow: 'hidden', textOverflow: 'ellipsis', whiteSpace: 'nowrap' }}>{x.name}</div>
                <div style={{ fontSize: 12, color: '#64748b', overflowWrap: 'anywhere' }}>{x.our_sku}</div>
              </div>
              {edit ? <div style={{ display: 'flex', gap: 6, flexWrap: 'wrap', justifyContent: 'flex-end', maxWidth: 170 }}>
                {d.boxes.map(b => <label key={b.box_no} style={{ fontSize: 12 }}>箱{b.box_no}
                  <input type="number" inputMode="numeric" min={0} value={edit[x.our_sku]?.[b.box_no] ?? 0}
                    onFocus={e => e.target.select()}
                    onChange={e => setEdit({ ...edit, [x.our_sku]: { ...edit[x.our_sku], [b.box_no]: e.target.value } })}
                    style={{ width: 52, fontSize: 16, padding: 4, marginLeft: 3 }} /></label>)}
              </div> : <b>{x.qty}個</b>}
            </div>))}
          {!edit && <div style={{ textAlign: 'right', marginTop: 6 }}>合計 <b>{d.units}個・{d.box_count}箱</b></div>}
          {d.phase === 'ready' && (edit
            ? <button type="button" onClick={check} disabled={busy} style={{ ...btn, background: '#0f766e' }}>{busy ? '確かめています…' : 'この箱分けで確かめる'}</button>
            : <button type="button" onClick={openEdit} style={{ padding: '8px 12px', margin: '6px 0', border: '1px solid #cbd5e1', borderRadius: 8, background: '#fff', color: '#334155' }}>📦 箱分け・数を直す</button>)}
          <details style={{ fontSize: 13 }} open={d.boxes.length > 1}>
            <summary>箱ごとの中身</summary>
            {d.boxes.map(b => <div key={b.box_no} style={{ marginTop: 4, overflowWrap: 'anywhere' }}>箱{b.box_no}（{b.weight_kg ?? '—'}kg）：{b.items.map(i => `${i.sku || '不明'}×${i.qty}`).join('、') || '空'}</div>)}
          </details>
        </div>)}
      {notes.length > 0 && <div style={warn}>{notes.join('\n')}</div>}
      {bad.length > 0 && <div style={warn}><b>このままでは送れません</b>{'\n' + bad.map(x => `・${x}`).join('\n')}
        <div style={{ marginTop: 6 }}><Link to="/fba-plan">ほかの問題は、納品プランの画面で直す（パソコン向き）</Link></div></div>}
      {d.phase === 'ready' && bad.length === 0 && !edit && <>
        <button type="button" onClick={go} disabled={busy} style={{ ...btn, opacity: busy ? 0.5 : 1 }}>{busy ? '確かめています…' : 'この中身でAmazonへ送る'}</button>
        <div style={{ color: '#64748b', fontSize: 13, marginTop: 6 }}>納品プラン → 箱の中身 → 納品先 → 配送 → 輸送箱ラベルまで進みます。出荷日は明日で入れます</div>
      </>}
      {msg && <div style={{ color: '#dc2626', marginTop: 10 }}>{msg}</div>}
    </div>
  )
}
