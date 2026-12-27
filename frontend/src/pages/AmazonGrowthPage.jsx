import { useEffect, useState } from 'react'
import api from '../api/client'

// Amazonの「売上を伸ばす」。楽天の RakutenActionsTab と同じ形。
// 毎朝クロコが案を置き、社長がここでOK／見送りを押す。
// 押して「やった」になった日から、前14日と後の1日あたり販売個数を比べる。

const KIND = {
  ads: '広告', price: '価格', image: '画像', title: '商品名・キーワード',
  review: 'レビュー施策', stock: '在庫', listing: '出品', other: 'その他',
}
const card = { background: '#fff', border: '1px solid #e2e8f0', borderRadius: 10, padding: 16, marginBottom: 16 }
const btnBase = {
  fontSize: 13, fontWeight: 600, lineHeight: '18px', padding: '5px 14px',
  borderRadius: 6, cursor: 'pointer', fontFamily: 'inherit',
}
const btnOk = { ...btnBase, background: '#2563eb', color: '#fff', border: '1px solid #2563eb' }
const btnGhost = { ...btnBase, background: '#fff', color: '#475569', border: '1px solid #cbd5e1' }
const today = () => new Date(Date.now() + 9 * 3600e3).toISOString().slice(0, 10)

export default function AmazonGrowthPage() {
  const [rows, setRows] = useState([])
  const [f, setF] = useState({ sku: '', kind: 'ads', detail: '', start_date: today(), end_date: '', note: '' })
  const [msg, setMsg] = useState('')

  const load = async () => {
    try { const r = await api.get('/amazon-growth/actions'); setRows(r.data) }
    catch (e) { setMsg(e.response?.data?.detail || e.message) }
  }
  useEffect(() => { const t = setTimeout(load, 0); return () => clearTimeout(t) }, [])

  const add = async () => {
    if (!f.detail) { setMsg('何をやったかを入れてください'); return }
    try {
      await api.post('/amazon-growth/actions', [{ ...f, end_date: f.end_date || null }])
      setF({ ...f, sku: '', detail: '', note: '' }); setMsg('記録しました'); load()
    } catch (e) { setMsg(e.response?.data?.detail || e.message) }
  }
  const decide = async (a, decision) => {
    try { await api.post(`/amazon-growth/actions/${a.id}/decide`, { decision }); load() }
    catch (e) { setMsg(e.response?.data?.detail || e.message) }
  }
  const del = async (a) => {
    if (!window.confirm('この記録を消しますか？')) return
    await api.delete(`/amazon-growth/actions/${a.id}`); load()
  }

  const asks = rows.filter(a => a.status === 'proposed' || a.status === 'approved')
  const done = rows.filter(a => a.status !== 'proposed' && a.status !== 'approved')

  return (
    <div style={{ padding: 16 }}>
      <h2 style={{ marginTop: 0 }}>📈 Amazon 売上を伸ばす</h2>

      {asks.length > 0 ? (
        <div style={{ ...card, borderColor: '#93c5fd', background: '#f8fbff' }}>
          <div style={{ fontWeight: 700, marginBottom: 4 }}>🤖 クロコの提案</div>
          <div style={{ fontSize: 12, color: '#64748b', marginBottom: 8 }}>
            毎朝、売上・広告・在庫・出品の状態を見て出した案です（1日5件まで）。
            広告の入札や予算を変える案は、OKを押しても自動では動きません。
            やったら「やった」を押してください。そこから効き目を数え、7日後・14日後に結果を書き足します。
          </div>
          {asks.map(a => (
            <div key={a.id} style={{ borderTop: '1px solid #e2e8f0', padding: '8px 0', display: 'flex', gap: 12, alignItems: 'flex-start' }}>
              <div style={{ flex: 1, fontSize: 13 }}>
                <b>{a.sku || '店全体'}</b>{' '}{KIND[a.kind] || a.kind}：{a.detail}
                {a.note && <div style={{ fontSize: 12, color: '#475569', whiteSpace: 'pre-wrap', marginTop: 2 }}>{a.note}</div>}
                <div style={{ fontSize: 11, color: '#94a3b8' }}>{a.start_date} の提案</div>
              </div>
              {a.status === 'proposed' ? (
                <div style={{ whiteSpace: 'nowrap' }}>
                  <button onClick={() => decide(a, 'ok')} style={btnOk}>OK</button>
                  <button onClick={() => decide(a, 'no')} style={{ ...btnGhost, marginLeft: 6 }}>見送り</button>
                </div>
              ) : (
                <div style={{ whiteSpace: 'nowrap', fontSize: 12, color: '#15803d' }}>
                  OK済み・実行待ち
                  <button onClick={() => decide(a, 'done')} style={{ ...btnGhost, marginLeft: 6 }} title="自分でやったとき">やった</button>
                </div>
              )}
            </div>
          ))}
        </div>
      ) : (
        <div style={{ ...card, color: '#64748b', fontSize: 13 }}>
          いまOK待ちの案はありません。気になる数字が無い日は提案は出ません。
        </div>
      )}

      <div style={card}>
        <div style={{ fontWeight: 700, marginBottom: 8 }}>✍ やったことを記録する</div>
        <div style={{ display: 'flex', gap: 8, flexWrap: 'wrap', fontSize: 13, alignItems: 'center' }}>
          <input placeholder="SKU（店全体なら空）" value={f.sku} style={{ width: 170 }}
            onChange={e => setF({ ...f, sku: e.target.value.trim() })} />
          <select value={f.kind} onChange={e => setF({ ...f, kind: e.target.value })}>
            {Object.entries(KIND).map(([k, v]) => <option key={k} value={k}>{v}</option>)}
          </select>
          <input placeholder="何をやったか（例：メイン画像を差し替え）" value={f.detail} style={{ width: 260 }}
            onChange={e => setF({ ...f, detail: e.target.value })} />
          始め <input type="date" value={f.start_date} onChange={e => setF({ ...f, start_date: e.target.value })} />
          終わり <input type="date" value={f.end_date} onChange={e => setF({ ...f, end_date: e.target.value })} />
          <input placeholder="メモ" value={f.note} style={{ width: 160 }} onChange={e => setF({ ...f, note: e.target.value })} />
          <button onClick={add}>記録</button>
          {msg && <span style={{ color: '#1d4ed8' }}>{msg}</span>}
        </div>
      </div>

      <div style={{ ...card, overflowX: 'auto' }}>
        <div style={{ fontSize: 12, color: '#64748b', marginBottom: 8 }}>
          効き目：始める前14日と、始めてから（最大14日・昨日まで）の<b>1日あたり販売個数</b>を比べています。
          Vineは売上ではないので数えていません。セールに重なるものは、セールで増えた分も入ります。
        </div>
        <table style={{ width: '100%', fontSize: 13, borderCollapse: 'collapse' }}>
          <thead><tr style={{ color: '#64748b', textAlign: 'left' }}>
            <th style={{ padding: 4 }}>始め</th><th>終わり</th><th>SKU</th><th>種類</th><th>内容</th>
            <th style={{ textAlign: 'right' }}>前 /日</th><th style={{ textAlign: 'right' }}>後 /日</th>
            <th style={{ textAlign: 'right' }}>増減</th><th></th></tr></thead>
          <tbody>
            {done.map(a => {
              const e = a.effect || {}
              const c = e.change_pct
              return (
                <tr key={a.id} style={{ borderTop: '1px solid #f1f5f9', opacity: a.status === 'stopped' || a.status === 'rejected' ? 0.5 : 1 }}>
                  <td style={{ padding: 4 }}>{a.start_date?.slice(5)}</td>
                  <td>{a.end_date?.slice(5) || ''}</td>
                  <td><b>{a.sku || '店全体'}</b></td>
                  <td>{KIND[a.kind] || a.kind}{a.source === 'claude' ? ' 🤖' : ''}{a.status === 'rejected' ? '（見送り）' : ''}{a.status === 'resolved' ? '（直ったので自動で終了）' : ''}</td>
                  <td>{a.detail}{a.note && <div style={{ fontSize: 12, color: '#64748b', whiteSpace: 'pre-wrap' }}>{a.note}</div>}</td>
                  <td style={{ textAlign: 'right' }}>{e.before_per_day ?? ''}</td>
                  <td style={{ textAlign: 'right' }}>{e.waiting ? 'まだ' : (e.after_per_day ?? '')}</td>
                  <td style={{ textAlign: 'right', color: c > 0 ? '#15803d' : c < 0 ? '#b91c1c' : '#64748b' }}>
                    {c == null ? '' : `${c > 0 ? '+' : ''}${c}%`}
                    {e.days_after ? <span style={{ color: '#94a3b8', fontSize: 11 }}>（{e.days_after}日{e.in_sale ? '・セール' : ''}）</span> : ''}
                  </td>
                  <td style={{ whiteSpace: 'nowrap' }}>
                    <button onClick={() => del(a)}>消す</button>
                  </td>
                </tr>
              )
            })}
            {!done.length && <tr><td colSpan={9} style={{ padding: 8, color: '#64748b' }}>まだ記録がありません</td></tr>}
          </tbody>
        </table>
      </div>
    </div>
  )
}
