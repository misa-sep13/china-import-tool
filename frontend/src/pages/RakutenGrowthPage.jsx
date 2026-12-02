import { Fragment, useEffect, useRef, useState } from 'react'
import api from '../api/client'
import RakutenSsPlanTab from './RakutenSsPlanTab'
import RakutenActionsTab from './RakutenActionsTab'

// 売上 ＝ アクセス人数 × 転換率 × 客単価。
// RMSの「商品分析」CSVから、商品ごとにどこが弱いかと、打つ手を出す。

const KINDS = {
  low_cvr: { label: '来るのに買われない', color: '#b91c1c', bg: '#fef2f2',
    hint: 'アクセスは来ているのに、同じ価格帯の普通より転換率が3割以上低い商品。クーポン・レビュー・1枚目の画像が効く' },
  low_access: { label: '買われるのに来ない', color: '#1d4ed8', bg: '#eff6ff',
    hint: '来た人はよく買うのに、アクセスが少ない商品。広告の入札やキーワードでアクセスを増やすと伸びる' },
  stockout: { label: '在庫切れ', color: '#92400e', bg: '#fffbeb', hint: '在庫0のままアクセスが来ている' },
  few_reviews: { label: 'レビューが少ない', color: '#7c3aed', bg: '#f5f3ff', hint: 'レビュー5件以下でアクセス100人以上' },
  ok: { label: '普通', color: '#475569', bg: '#fff', hint: '' },
}
const yen = n => (n == null ? '' : Math.round(n).toLocaleString())
const card = { background: '#fff', border: '1px solid #e2e8f0', borderRadius: 10, padding: 16, marginBottom: 16 }

function Diff({ now, prev, unit = '', digits = 0 }) {
  if (prev == null || !prev) return null
  const d = now - prev
  const pct = prev ? (d / prev) * 100 : 0
  const c = d > 0 ? '#15803d' : d < 0 ? '#b91c1c' : '#64748b'
  return <span style={{ color: c, fontSize: 12, marginLeft: 6 }}>
    {d > 0 ? '+' : ''}{digits ? d.toFixed(digits) : yen(d)}{unit}（{pct > 0 ? '+' : ''}{pct.toFixed(0)}%）</span>
}

function DiagTab() {
  const [periods, setPeriods] = useState([])
  const [sel, setSel] = useState('')
  const [d, setD] = useState(null)
  const [msg, setMsg] = useState('')
  const [open, setOpen] = useState({ low_cvr: true, low_access: true, stockout: true, few_reviews: true, ok: false })

  const loadPeriods = async () => {
    const r = await api.get('/rakuten/growth/periods')
    setPeriods(r.data)
    return r.data
  }
  // 遅れて返ってきた古い読み込みで、新しい結果を上書きしないように
  const seq = useRef(0)
  const load = async (key) => {
    const my = ++seq.current
    try {
      const params = key ? { period_from: key.split('_')[0], period_to: key.split('_')[1] } : {}
      const r = await api.get('/rakuten/growth/diagnosis', { params })
      if (my !== seq.current) return
      setD(r.data)
      if (r.data.from) setSel(`${r.data.from}_${r.data.to}`)
    } catch (e) { setMsg(e.response?.data?.detail || e.message) }
  }
  useEffect(() => { loadPeriods().then(() => load()) }, [])

  const upload = async (e) => {
    const files = [...e.target.files]
    if (!files.length) return
    const fd = new FormData()
    files.forEach(f => fd.append('files', f))
    setMsg('取り込んでいます…')
    try {
      const r = await api.post('/rakuten/growth/import', fd, { headers: { 'Content-Type': 'multipart/form-data' } })
      setMsg('取り込みました：' + r.data.imported.map(x => `${x.from}〜${x.to}（${x.items}商品）`).join('、'))
      await loadPeriods()
      const x = r.data.imported[0]
      load(`${x.from}_${x.to}`)
    } catch (err) { setMsg(err.response?.data?.detail || err.message) }
    e.target.value = ''
  }

  const groups = d?.items ? Object.keys(KINDS).map(k => [k, d.items.filter(x => x.kind === k)]) : []
  const s = d?.summary, p = d?.prev

  return (
    <div>

      <div style={card}>
        <div style={{ display: 'flex', gap: 12, flexWrap: 'wrap', alignItems: 'center' }}>
          <label style={{ background: '#2563eb', color: '#fff', padding: '6px 12px', borderRadius: 6, cursor: 'pointer', fontSize: 13 }}>
            📥 商品分析のCSVを入れる
            <input type="file" accept=".csv" multiple onChange={upload} style={{ display: 'none' }} />
          </label>
          {periods.length > 0 && (
            <select value={sel} onChange={e => load(e.target.value)}>
              {periods.map(x => <option key={x.from + x.to} value={`${x.from}_${x.to}`}>{x.from} 〜 {x.to}（{x.days}日）</option>)}
            </select>
          )}
          <span style={{ fontSize: 12, color: '#64748b' }}>
            RMS →「3 アクセス・流入分析」→「商品分析」→ 期間を選んで CSVダウンロード。週1回入れると前の期間と比べられます。
          </span>
        </div>
        {msg && <div style={{ marginTop: 8, fontSize: 13, color: '#1d4ed8' }}>{msg}</div>}
      </div>

      {d?.empty && <div style={card}>まだCSVが入っていません。上のボタンから入れてください。</div>}

      {s && (
        <div style={{ ...card, display: 'flex', gap: 28, flexWrap: 'wrap' }}>
          <div><div style={{ fontSize: 12, color: '#64748b' }}>売上</div>
            <div style={{ fontSize: 20, fontWeight: 700 }}>{yen(s.sales)}円<Diff now={s.sales} prev={p?.sales} /></div></div>
          <div><div style={{ fontSize: 12, color: '#64748b' }}>アクセス人数</div>
            <div style={{ fontSize: 20, fontWeight: 700 }}>{yen(s.access)}<Diff now={s.access} prev={p?.access} /></div></div>
          <div><div style={{ fontSize: 12, color: '#64748b' }}>転換率</div>
            <div style={{ fontSize: 20, fontWeight: 700 }}>{s.cvr}%<Diff now={s.cvr} prev={p?.cvr} unit="pt" digits={2} /></div></div>
          <div><div style={{ fontSize: 12, color: '#64748b' }}>客単価</div>
            <div style={{ fontSize: 20, fontWeight: 700 }}>{yen(s.aov)}円<Diff now={s.aov} prev={p?.aov} /></div></div>
          <div style={{ fontSize: 12, color: '#64748b', alignSelf: 'center' }}>
            物差し（アクセス100人以上の商品の真ん中）：転換率 {d.median_cvr}%・アクセス {d.median_access}人
            {d.band_cvr && <div>価格帯別の転換率：{Object.entries(d.band_cvr).map(([k, v]) => `${k} ${v}%`).join(' ／ ')}</div>}
            {p && <div>比べている期間：{p.from} 〜 {p.to}</div>}
          </div>
        </div>
      )}

      {groups.map(([k, items]) => items.length > 0 && (
        <div key={k} style={{ ...card, borderLeft: `4px solid ${KINDS[k].color}` }}>
          <div style={{ cursor: 'pointer', display: 'flex', gap: 10, alignItems: 'baseline' }}
            onClick={() => setOpen({ ...open, [k]: !open[k] })}>
            <span>{open[k] ? '▼' : '▶'}</span>
            <b style={{ color: KINDS[k].color }}>{KINDS[k].label}</b>
            <span style={{ fontSize: 13 }}>{items.length}商品</span>
            {items.some(x => x.gain) && <span style={{ fontSize: 13, color: '#15803d' }}>
              伸びしろの目安 合計 約{yen(items.reduce((a, x) => a + x.gain, 0))}円/期間</span>}
            <span style={{ fontSize: 12, color: '#64748b' }}>{KINDS[k].hint}</span>
          </div>
          {open[k] && (
            <div style={{ overflowX: 'auto', marginTop: 8 }}>
              <table style={{ width: '100%', fontSize: 13, borderCollapse: 'collapse' }}>
                <thead><tr style={{ color: '#64748b', textAlign: 'right' }}>
                  <th style={{ textAlign: 'left', padding: 4 }}>商品</th><th>アクセス</th><th>転換率</th>
                  <th>客単価</th><th>売上</th><th>レビュー</th><th>お気に入り</th><th>在庫</th>
                  <th>RPP広告</th><th>伸びしろ目安</th></tr></thead>
                <tbody>
                  {items.map(x => (
                    <Fragment key={x.manage_number}>
                      <tr style={{ borderTop: '1px solid #f1f5f9', textAlign: 'right', background: KINDS[k].bg }}>
                        <td style={{ textAlign: 'left', padding: 4, maxWidth: 320 }}>
                          <b>{x.manage_number}</b> <span style={{ color: '#475569' }}>{(x.name || '').slice(0, 28)}</span></td>
                        <td>{yen(x.access)}{x.prev && <Diff now={x.access} prev={x.prev.access} />}</td>
                        <td>{x.cvr}%</td>
                        <td>{yen(x.aov)}</td>
                        <td>{yen(x.sales)}</td>
                        <td>{x.total_reviews}件{x.rating ? ` ★${x.rating}` : ''}</td>
                        <td>{x.fav_users}</td>
                        <td>{x.stock}</td>
                        <td style={{ fontSize: 12 }}>{x.ad ? `${x.ad.clicks}クリック・${yen(x.ad.cost)}円` : '—'}</td>
                        <td style={{ color: '#15803d' }}>{x.gain ? `+${yen(x.gain)}円` : ''}</td>
                      </tr>
                      {x.actions.length > 0 && (
                        <tr><td colSpan={10} style={{ padding: '2px 4px 8px 20px', fontSize: 12, color: '#334155' }}>
                          {x.actions.map((a, i) => <div key={i}>→ {a}</div>)}</td></tr>
                      )}
                    </Fragment>
                  ))}
                </tbody>
              </table>
            </div>
          )}
        </div>
      ))}
      {d?.items && <div style={{ fontSize: 12, color: '#64748b' }}>
        伸びしろ目安：「来るのに買われない」は同じ価格帯の普通の転換率まで上がったとき、「買われるのに来ない」はアクセスが5割増えたときの、この期間の売上の増え方です。目安なので、順番を決めるのに使ってください。
      </div>}
    </div>
  )
}


const TABS = [
  ['diag', '📊 診断（どこが弱いか）'],
  ['ss', '🛍 SS準備（クーポン・広告の案）'],
  ['actions', '✍ やったこと・効き目'],
]

export default function RakutenGrowthPage() {
  const [tab, setTab] = useState(() => {
    try { return localStorage.getItem('rakutenGrowthTab') || 'diag' } catch { return 'diag' }
  })
  const [reloadKey, setReloadKey] = useState(0)
  const choose = (t) => { setTab(t); try { localStorage.setItem('rakutenGrowthTab', t) } catch { /* 保存できなくても動く */ } }
  return (
    <div style={{ padding: 24, maxWidth: 1200 }}>
      <h1 style={{ fontSize: 22, margin: '0 0 6px' }}>🚀 売上を伸ばす（楽天）</h1>
      <div style={{ fontSize: 13, color: '#475569', marginBottom: 12 }}>
        売上 ＝ <b>アクセス人数</b> × <b>転換率</b> × <b>客単価</b>。弱いところを見つけて → 手を打って → 記録して効き目を確かめる、をここでまとめて回します。
      </div>
      <div style={{ display: 'flex', gap: 6, marginBottom: 16, flexWrap: 'wrap' }}>
        {TABS.map(([k, l]) => (
          <button key={k} onClick={() => choose(k)} style={{
            padding: '8px 14px', borderRadius: 8, border: '1px solid #cbd5e1', cursor: 'pointer',
            background: tab === k ? '#1e293b' : '#fff', color: tab === k ? '#fff' : '#1e293b', fontWeight: 600 }}>{l}</button>
        ))}
      </div>
      {tab === 'diag' && <DiagTab />}
      {tab === 'ss' && <RakutenSsPlanTab onRecorded={() => setReloadKey(k => k + 1)} />}
      {tab === 'actions' && <RakutenActionsTab reloadKey={reloadKey} />}
    </div>
  )
}
