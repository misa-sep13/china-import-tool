import { useEffect, useState } from 'react'
import api from '../api/client'

// SSに向けた、商品ごとのクーポン・広告の案。
// 在庫が前回SSに届かない商品は足さない。余裕があって利益が残る商品だけクーポン。

const yen = n => (n == null ? '' : Math.round(n).toLocaleString())
const card = { background: '#fff', border: '1px solid #e2e8f0', borderRadius: 10, padding: 16, marginBottom: 16 }

export default function RakutenSsPlanTab({ onRecorded }) {
  const [d, setD] = useState(null)
  const [minMargin, setMinMargin] = useState(15)
  const [pick, setPick] = useState({})      // manage_number -> coupon %
  const [msg, setMsg] = useState('')
  const [filter, setFilter] = useState('action')

  const load = async (mm = minMargin) => {
    try {
      const r = await api.get('/rakuten/growth/ss-plan', { params: { min_margin: mm } })
      setD(r.data)
      const p = {}
      r.data.items.forEach(x => { if (x.coupon) p[x.manage_number] = x.coupon })
      setPick(p)
    } catch (e) { setMsg(e.response?.data?.detail || e.message) }
  }
  useEffect(() => { load() }, [])

  if (!d) return <div style={card}>{msg || '読み込み中…'}</div>

  const items = d.items.filter(x =>
    filter === 'all' ? true : filter === 'coupon' ? pick[x.manage_number]
      : filter === 'short' ? x.ads !== 'そのまま' : (pick[x.manage_number] || x.ads !== 'そのまま'))
  const chosen = Object.entries(pick).filter(([, v]) => v > 0)
  const byRate = {}
  chosen.forEach(([mn, v]) => { (byRate[v] = byRate[v] || []).push(mn) })
  const shortList = d.items.filter(x => x.ads !== 'そのまま')

  const record = async () => {
    const start = d.ss.start, end = d.ss.end
    const body = [
      ...chosen.map(([mn, v]) => ({ manage_number: mn, kind: 'coupon', detail: `${v}%OFFクーポン（SS ${d.ss.key}）`,
        start_date: start, end_date: end, status: 'done', source: 'proposal' })),
      ...shortList.map(x => ({ manage_number: x.manage_number, kind: 'rpp', detail: x.ads,
        start_date: start, end_date: end, status: 'done', source: 'proposal' })),
    ]
    if (!body.length) return
    if (!window.confirm(`RMSに入れ終わった前提で、${body.length}件を「やったこと」に記録します。よいですか？`)) return
    try {
      await api.post('/rakuten/growth/actions', body)
      setMsg(`${body.length}件を記録しました。「やったこと」で効き目を見られます`)
      onRecorded && onRecorded()
    } catch (e) { setMsg(e.response?.data?.detail || e.message) }
  }

  return (
    <div>
      <div style={card}>
        <div style={{ fontWeight: 700, marginBottom: 6 }}>
          🛍 スーパーセール {d.ss.start} 20:00 〜 {d.ss.end} 01:59 に向けた案（前回 {d.ss.prev_key} の実績で計算）
        </div>
        <div style={{ fontSize: 13, color: '#475569', lineHeight: 1.7 }}>
          ・在庫が前回SSの販売数の7割に届かない商品は、<b>クーポンを付けず、RPPを控える</b>（楽天のRPPは日予算が無いので、在庫切れの商品に広告が当たり続けるのを避ける）<br />
          ・在庫に余裕があり、割り引いても利益率が下限以上残る商品だけクーポン（5〜20%）。「来るのに買われない」商品は大きめ、それ以外は10%まで<br />
          ・利益率 ＝（売価 − 原価 − 楽天手数料{Math.round(d.commission * 100)}% − 送料）÷ 売価。これはClaudeの案なので、RMSに入れる前に必ず確かめてください
        </div>
        <div style={{ marginTop: 8, fontSize: 13, display: 'flex', gap: 10, alignItems: 'center', flexWrap: 'wrap' }}>
          割引後に残す利益率の下限
          <input type="number" value={minMargin} style={{ width: 60 }} onChange={e => setMinMargin(Number(e.target.value))} />%
          <button onClick={() => load(minMargin)}>計算し直す</button>
          <select value={filter} onChange={e => setFilter(e.target.value)}>
            <option value="action">手を打つ商品だけ</option>
            <option value="coupon">クーポンを付ける商品</option>
            <option value="short">在庫が足りない・広告を控える商品</option>
            <option value="all">全部</option>
          </select>
          {!d.has_analysis && <span style={{ color: '#b45309' }}>商品分析のCSVが無いので、「来るのに買われない」の判定は使っていません</span>}
        </div>
      </div>

      {chosen.length > 0 && (
        <div style={{ ...card, borderLeft: '4px solid #db2777' }}>
          <div style={{ fontWeight: 700, marginBottom: 6 }}>RMSに入れるクーポン（率ごとに1枚ずつ作ると楽です）</div>
          {Object.entries(byRate).sort((a, b) => b[0] - a[0]).map(([rate, mns]) => (
            <div key={rate} style={{ fontSize: 13, marginBottom: 8 }}>
              <b>{rate}%OFF</b>・期間 {d.ss.start} 20:00 〜 {d.ss.end} 01:59・対象 {mns.length}商品：
              <code style={{ background: '#f8fafc', padding: '2px 6px', userSelect: 'all' }}>{mns.join(',')}</code>
            </div>
          ))}
          <div style={{ fontSize: 12, color: '#64748b' }}>
            RMS →「店舗設定」→「クーポン」→ 新規作成 → 対象商品に上の商品管理番号を入れる。利用条件は1人1回・枚数は無制限がおすすめ。
          </div>
          <button style={{ marginTop: 8, background: '#db2777', color: '#fff', border: 'none', borderRadius: 6, padding: '6px 12px' }}
            onClick={record}>RMSに入れたので「やったこと」に記録する</button>
          {msg && <span style={{ marginLeft: 10, fontSize: 13, color: '#1d4ed8' }}>{msg}</span>}
        </div>
      )}

      <div style={{ ...card, overflowX: 'auto' }}>
        <table style={{ width: '100%', fontSize: 13, borderCollapse: 'collapse' }}>
          <thead><tr style={{ color: '#64748b', textAlign: 'right' }}>
            <th style={{ textAlign: 'left', padding: 4 }}>商品</th><th>在庫</th><th>発注済</th><th>前回SS</th>
            <th>在庫÷前回</th><th>売価</th><th>利益率</th><th>クーポン</th><th>割引後</th><th style={{ textAlign: 'left' }}>広告</th></tr></thead>
          <tbody>
            {items.map(x => (
              <tr key={x.manage_number} style={{ borderTop: '1px solid #f1f5f9', textAlign: 'right',
                background: x.ads !== 'そのまま' && !pick[x.manage_number] ? '#fffbeb' : pick[x.manage_number] ? '#fdf2f8' : '#fff' }}>
                <td style={{ textAlign: 'left', padding: 4, maxWidth: 360 }}>
                  <b>{x.manage_number}</b> <span style={{ color: '#475569' }}>{x.name}</span>
                  <div style={{ fontSize: 12, color: '#64748b' }}>{x.reason.join('／')}</div></td>
                <td>{x.stock}</td>
                <td>{x.inbound || ''}</td>
                <td>{x.prev_ss_units || ''}</td>
                <td style={{ color: x.cover != null && x.cover < 0.7 ? '#b91c1c' : undefined }}>
                  {x.cover == null ? '' : `${Math.round(x.cover * 100)}%`}</td>
                <td>{yen(x.price)}</td>
                <td>{x.margin == null ? '' : `${x.margin}%`}</td>
                <td>
                  <select value={pick[x.manage_number] || 0}
                    onChange={e => setPick({ ...pick, [x.manage_number]: Number(e.target.value) })}>
                    {[0, 5, 10, 15, 20].map(v => <option key={v} value={v}>{v ? `${v}%` : 'なし'}</option>)}
                  </select>
                </td>
                <td>{x.margin_after == null ? '' : `${x.margin_after}%`}</td>
                <td style={{ textAlign: 'left', color: x.ads !== 'そのまま' ? '#b45309' : '#64748b' }}>{x.ads}</td>
              </tr>
            ))}
          </tbody>
        </table>
      </div>
    </div>
  )
}
