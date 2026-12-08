import { useEffect, useState } from 'react'
import api from '../api/client'

// やったことの記録と、その前後の販売数の比べ。
// 始める前14日 ↔ 始めてから（最大14日・昨日まで）の1日あたり販売数。

const KIND = { coupon: 'クーポン', rpp: 'RPP広告', price: '価格', review: 'レビュー施策',
  image: '画像', title: '商品名・キーワード', stock: '在庫', other: 'その他' }
const card = { background: '#fff', border: '1px solid #e2e8f0', borderRadius: 10, padding: 16, marginBottom: 16 }

// OKと見送りは並べて押すので、形をそろえる（片方だけブラウザ既定の
// ボタンだと、背が違って別物に見えるし、押し間違えやすい）
const btnBase = {
  fontSize: 13, fontWeight: 600, lineHeight: '18px', padding: '5px 14px',
  borderRadius: 6, cursor: 'pointer', fontFamily: 'inherit',
}
const btnOk = { ...btnBase, background: '#2563eb', color: '#fff', border: '1px solid #2563eb' }
const btnGhost = { ...btnBase, background: '#fff', color: '#475569', border: '1px solid #cbd5e1' }
const today = () => new Date(Date.now() + 9 * 3600e3).toISOString().slice(0, 10)

export default function RakutenActionsTab({ reloadKey }) {
  const [rows, setRows] = useState([])
  const [f, setF] = useState({ manage_number: '', kind: 'coupon', detail: '', start_date: today(), end_date: '', note: '' })
  const [msg, setMsg] = useState('')
  // RPPの提案は、入札額を入れて予約まで画面の中で済ませる
  const [bids, setBids] = useState({})
  const [bidMsg, setBidMsg] = useState({})

  const load = async () => {
    try { const r = await api.get('/rakuten/growth/actions'); setRows(r.data) }
    catch (e) { setMsg(e.response?.data?.detail || e.message) }
  }
  useEffect(() => { load() }, [reloadKey])

  const add = async () => {
    if (!f.detail) { setMsg('何をやったかを入れてください'); return }
    try {
      await api.post('/rakuten/growth/actions', [{ ...f, end_date: f.end_date || null }])
      setF({ ...f, manage_number: '', detail: '', note: '' }); setMsg('記録しました'); load()
    } catch (e) { setMsg(e.response?.data?.detail || e.message) }
  }
  const stop = async (a) => {
    await api.patch(`/rakuten/growth/actions/${a.id}`, { ...a, status: 'stopped', end_date: a.end_date || today() })
    load()
  }
  // 提案の文から入札額を拾う（「入札20円で始める」など）。無ければ下限の20円
  const bidOf = a => {
    if (bids[a.id] != null) return bids[a.id]
    const m = /入札\s*([0-9]+)\s*円/.exec(a.detail || '')
    return m ? Number(m[1]) : 20
  }

  // RPPには楽天のAPIが無いので、ここでは予約を置くだけ。
  // 次にRMSの広告画面が開いたときに拡張機能が実行する
  const putBid = async (a) => {
    const bid = Number(bidOf(a))
    try {
      await api.post(`/rakuten/ads/bid-request/${encodeURIComponent(a.manage_number)}`,
        { bid, reason: (a.detail || '').slice(0, 200) })
      await api.post(`/rakuten/growth/actions/${a.id}/decide`, { decision: 'ok' })
      setBidMsg(m => ({ ...m, [a.id]: `入札${bid}円で予約しました` }))
      load()
    } catch (e) {
      setBidMsg(m => ({ ...m, [a.id]: e.response?.data?.detail || e.message }))
    }
  }

  const decide = async (a, decision) => {
    try {
      const r = await api.post(`/rakuten/growth/actions/${a.id}/decide`, { decision })
      // 広告停止は予約が入っただけで、止まるのは拡張機能が動いたとき。
      // 押した直後に止まったと思われないよう、何が起きたかを出す
      if (r.data?.queued) setMsg(r.data.queued.message)
      load()
    }
    catch (e) { setMsg(e.response?.data?.detail || e.message) }
  }
  const del = async (a) => {
    if (!window.confirm('この記録を消しますか？')) return
    await api.delete(`/rakuten/growth/actions/${a.id}`); load()
  }

  const asks = rows.filter(a => a.status === 'proposed' || a.status === 'approved')
  const done = rows.filter(a => a.status !== 'proposed' && a.status !== 'approved')

  return (
    <div>
      {asks.length > 0 && (
        <div style={{ ...card, borderColor: '#93c5fd', background: '#f8fbff' }}>
          <div style={{ fontWeight: 700, marginBottom: 4 }}>🤖 クロコの提案</div>
          <div style={{ fontSize: 12, color: '#64748b', marginBottom: 8 }}>
            毎朝、アクセス・転換率・SEO順位・RPPを見て出した案です。
            「広告を止める」「RPPに入れる」はOKを押すと予約が入り、拡張機能が1時間ごとに
            自分で楽天RMSの広告画面を開いて実行します（Chromeが起動していてRMSにログイン中のとき）。
            実行されたら自動で下の記録へ移るので、押し直す必要はありません。
            それ以外（発注など）はOKが印になるだけなので、やったら「やった」を押してください。
            そこから効き目を数え、7日後・14日後に結果を書き足します。
          </div>
          {asks.map(a => (
            <div key={a.id} style={{ borderTop: '1px solid #e2e8f0', padding: '8px 0', display: 'flex', gap: 12, alignItems: 'flex-start' }}>
              <div style={{ flex: 1, fontSize: 13 }}>
                <b>{a.manage_number || '店全体'}</b>　{KIND[a.kind] || a.kind}：{a.detail}
                {a.note && <div style={{ fontSize: 12, color: '#475569', whiteSpace: 'pre-wrap', marginTop: 2 }}>{a.note}</div>}
                <div style={{ fontSize: 11, color: '#94a3b8' }}>{a.start_date} の提案</div>
              </div>
              {a.status === 'proposed' ? (
                <div style={{ whiteSpace: 'nowrap' }}>
                  {a.kind === 'rpp' && a.manage_number && (
                    <div style={{ marginBottom: 6, display: 'flex', gap: 4,
                      alignItems: 'center', justifyContent: 'flex-end' }}>
                      <span style={{ fontSize: 12, color: '#64748b' }}>入札</span>
                      <input type="number" min={20} max={1000} step={10}
                        value={bidOf(a)}
                        onChange={e => setBids(b => ({ ...b, [a.id]: e.target.value }))}
                        style={{ width: 58, fontSize: 13, padding: '4px 6px',
                          border: '1px solid #cbd5e1', borderRadius: 6, textAlign: 'right' }} />
                      <span style={{ fontSize: 12, color: '#64748b' }}>円</span>
                      <button onClick={() => putBid(a)} style={btnOk}
                        title="RMSの広告画面が次に開いたときに、拡張機能が入れます">
                        RPPに入れる
                      </button>
                    </div>
                  )}
                  {bidMsg[a.id] && (
                    <div style={{ fontSize: 11, color: '#15803d', marginBottom: 4 }}>
                      {bidMsg[a.id]}
                    </div>
                  )}
                  <button onClick={() => decide(a, 'ok')} style={btnOk}>OK</button>
                  <button onClick={() => decide(a, 'no')}
                    style={{ ...btnGhost, marginLeft: 6 }}>見送り</button>
                </div>
              ) : (
                <div style={{ whiteSpace: 'nowrap', fontSize: 12, color: '#15803d' }}>
                  OK済み・実行待ち
                  <button onClick={() => decide(a, 'done')}
                    style={{ ...btnGhost, marginLeft: 6 }} title="自分でやったとき">やった</button>
                </div>
              )}
            </div>
          ))}
        </div>
      )}

      <div style={card}>
        <div style={{ fontWeight: 700, marginBottom: 8 }}>✍ やったことを記録する</div>
        <div style={{ display: 'flex', gap: 8, flexWrap: 'wrap', fontSize: 13, alignItems: 'center' }}>
          <input placeholder="商品管理番号（店全体なら空）" value={f.manage_number} style={{ width: 190 }}
            onChange={e => setF({ ...f, manage_number: e.target.value.trim() })} />
          <select value={f.kind} onChange={e => setF({ ...f, kind: e.target.value })}>
            {Object.entries(KIND).map(([k, v]) => <option key={k} value={k}>{v}</option>)}
          </select>
          <input placeholder="何をやったか（例：10%OFFクーポン）" value={f.detail} style={{ width: 240 }}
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
          SSの期間に重なるものは、SSのせいで増えた分も入るので、同じSS中の「何もしていない商品」と比べて見てください。
        </div>
        <table style={{ width: '100%', fontSize: 13, borderCollapse: 'collapse' }}>
          <thead><tr style={{ color: '#64748b', textAlign: 'left' }}>
            <th style={{ padding: 4 }}>始め</th><th>終わり</th><th>商品</th><th>種類</th><th>内容</th>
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
                  <td><b>{a.manage_number || '店全体'}</b></td>
                  <td>{KIND[a.kind] || a.kind}{a.source === 'proposal' || a.source === 'claude' ? ' 🤖' : ''}{a.status === 'rejected' ? '（見送り）' : ''}</td>
                  <td>{a.detail}{a.note && <div style={{ fontSize: 12, color: '#64748b', whiteSpace: 'pre-wrap' }}>{a.note}</div>}</td>
                  <td style={{ textAlign: 'right' }}>{e.before_per_day ?? ''}</td>
                  <td style={{ textAlign: 'right' }}>{e.waiting ? 'まだ' : (e.after_per_day ?? '')}</td>
                  <td style={{ textAlign: 'right', color: c > 0 ? '#15803d' : c < 0 ? '#b91c1c' : '#64748b' }}>
                    {c == null ? '' : `${c > 0 ? '+' : ''}${c}%`}
                    {e.days_after ? <span style={{ color: '#94a3b8', fontSize: 11 }}>（{e.days_after}日{e.in_ss ? '・SS' : ''}）</span> : ''}
                  </td>
                  <td style={{ whiteSpace: 'nowrap' }}>
                    {(a.status === 'done' || a.status === 'planned') && <button onClick={() => stop(a)}>やめた</button>}
                    <button onClick={() => del(a)} style={{ marginLeft: 4 }}>消す</button>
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
