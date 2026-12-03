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
  const [cp, setCp] = useState(null)        // 作ったクーポンと自動の設定
  const [busy, setBusy] = useState(false)

  const [titles, setTitles] = useState([])
  const loadCoupons = async () => {
    try { const r = await api.get('/rakuten/growth/coupons'); setCp(r.data) } catch { /* 出なくても案は使える */ }
    try { const r = await api.get('/rakuten/growth/titles'); setTitles(r.data) } catch { /* 同上 */ }
  }
  useEffect(() => { loadCoupons() }, [])
  const saveSettings = async (patch) => {
    const r = await api.patch('/rakuten/growth/settings', patch)
    setCp(c => ({ ...c, settings: r.data }))
  }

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

  const issuedNow = (cp?.coupons || []).filter(c => c.ss_key === d.ss.key && c.status === 'issued')
  const issuedRates = new Set(issuedNow.map(c => c.rate))

  const issue = async () => {
    const groups = {}
    Object.entries(byRate).forEach(([r, mns]) => { if (!issuedRates.has(Number(r))) groups[r] = mns })
    const n = Object.keys(groups).length
    if (!n) { setMsg('この率のクーポンはもう作ってあります'); return }
    const txt = Object.entries(groups).map(([r, m]) => `${r}%OFF（${m.length}商品）`).join('、')
    if (!window.confirm(`楽天にクーポンを${n}枚作ります：${txt}\n期間 ${d.ss.start} 20:00〜${d.ss.end} 01:59・1人1回。よいですか？`)) return
    setBusy(true); setMsg('楽天にクーポンを作っています…')
    try {
      const r = await api.post('/rakuten/growth/coupons/issue', { groups })
      const ok = r.data.made.map(m => `${m.rate}%OFF（${m.items}商品）`).join('、')
      const ng = r.data.errors.map(e => `${e.rate}%OFF：${e.error}`).join(' ／ ')
      setMsg([ok && `作りました：${ok}。「やったこと」にも記録しました`, ng && `作れなかったもの：${ng}`].filter(Boolean).join('　'))
      loadCoupons(); onRecorded && onRecorded()
    } catch (e) { setMsg(e.response?.data?.detail || e.message) }
    setBusy(false)
  }
  const removeCoupon = async (c) => {
    if (!window.confirm(`${c.rate}%OFFクーポン（${c.coupon_code}）を楽天から消します。よいですか？`)) return
    try { await api.delete(`/rakuten/growth/coupons/${c.id}`); loadCoupons(); onRecorded && onRecorded() }
    catch (e) { setMsg(e.response?.data?.detail || e.message) }
  }
  const checkApi = async () => {
    try {
      const r = await api.post('/rakuten/growth/coupons/check')
      setMsg(r.data.ok ? `クーポンAPIは使えます（HTTP ${r.data.status}）` : `クーポンAPIが使えません（HTTP ${r.data.status}）：${r.data.body}`)
    } catch (e) { setMsg(e.response?.data?.detail || e.message) }
  }

  const record = async () => {
    const start = d.ss.start, end = d.ss.end
    const body = [
      ...chosen.filter(() => !issuedNow.length).map(([mn, v]) => ({ manage_number: mn, kind: 'coupon', detail: `${v}%OFFクーポン（SS ${d.ss.key}）`,
        start_date: start, end_date: end, status: 'done', source: 'proposal' })),
      ...shortList.map(x => ({ manage_number: x.manage_number, kind: 'rpp', detail: x.ads,
        start_date: start, end_date: end, status: 'done', source: 'proposal' })),
    ]
    if (!body.length) return
    if (!window.confirm(`RMSで変え終わった前提で、${body.length}件を「やったこと」に記録します。よいですか？`)) return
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
          ・利益率 ＝（売価 − 原価 − 楽天手数料{Math.round(d.commission * 100)}% − 送料）÷ 売価。割引後は、割引した売価で計算し、クーポン利用料{d.coupon_fee ?? 55}円（1回ごと）も引いています。売価{d.coupon_min_price ?? 800}円未満の商品には付けません。これはClaudeの案なので、RMSに入れる前に必ず確かめてください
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
          <div style={{ fontWeight: 700, marginBottom: 6 }}>🎟 クーポン（率ごとに1枚ずつ作ります）</div>
          {Object.entries(byRate).sort((a, b) => b[0] - a[0]).map(([rate, mns]) => (
            <div key={rate} style={{ fontSize: 13, marginBottom: 8 }}>
              <b>{rate}%OFF</b>・期間 {d.ss.start} 20:00 〜 {d.ss.end} 01:59・対象 {mns.length}商品：
              <code style={{ background: '#f8fafc', padding: '2px 6px', userSelect: 'all' }}>{mns.join(',')}</code>
            </div>
          ))}
          <div style={{ display: 'flex', gap: 8, flexWrap: 'wrap', alignItems: 'center', marginTop: 8 }}>
            <button disabled={busy} style={{ background: busy ? '#94a3b8' : '#db2777', color: '#fff', border: 'none', borderRadius: 6, padding: '6px 12px', fontWeight: 700 }}
              onClick={issue}>{busy ? '作っています…' : '楽天にクーポンを作る'}</button>
            <button onClick={checkApi} style={{ fontSize: 12 }}>クーポンAPIが使えるか確かめる</button>
            <button onClick={record} style={{ fontSize: 12 }}>RPPを変えたので「やったこと」に記録する</button>
          </div>
          <div style={{ fontSize: 12, color: '#64748b', marginTop: 4 }}>
            「楽天にクーポンを作る」で、RMSのクーポンAPIから直接作ります（1人1回・商品ページに表示）。作ったものは商品ごとに「やったこと」へ自動で記録します。
          </div>
          {msg && <div style={{ marginTop: 6, fontSize: 13, color: '#1d4ed8' }}>{msg}</div>}
        </div>
      )}

      {cp && (
        <div style={card}>
          {issuedNow.length > 0 && (
            <div style={{ marginBottom: 10 }}>
              <div style={{ fontWeight: 700, marginBottom: 4 }}>このSSで作ったクーポン</div>
              {issuedNow.map(c => (
                <div key={c.id} style={{ fontSize: 13, marginBottom: 4 }}>
                  <b>{c.rate}%OFF</b>・{c.items.length}商品・コード {c.coupon_code}{c.source === 'auto' ? '（自動）' : ''}
                  {c.get_url && <a href={c.get_url} target="_blank" rel="noreferrer" style={{ marginLeft: 6 }}>取得ページ</a>}
                  <button onClick={() => removeCoupon(c)} style={{ marginLeft: 8, fontSize: 12 }}>楽天から消す</button>
                </div>
              ))}
            </div>
          )}
          {(() => {
            const js = titles.filter(t => t.status !== 'canceled')
            if (!js.length) return null
            const cnt = k => js.filter(t => t.status === k).length
            const errs = js.filter(t => t.error)
            return (
              <div style={{ fontSize: 13, marginBottom: 10 }}>
                <b>商品名の付け外し</b>：付ける前 {cnt('waiting')}・付けた {cnt('applied')}・戻した {cnt('reverted')}
                {errs.slice(0, 5).map(t => <div key={t.id} style={{ color: '#b91c1c', fontSize: 12 }}>⚠ {t.manage_number}：{t.error}</div>)}
              </div>
            )
          })()}
          {(cp.coupons || []).filter(c => c.ss_key === d.ss.key && c.status === 'error').slice(0, 3).map(c => (
            <div key={c.id} style={{ fontSize: 12, color: '#b91c1c' }}>⚠ {c.rate}%OFF は作れませんでした：{c.error}</div>
          ))}
          <div style={{ fontWeight: 700, margin: '6px 0 4px' }}>⚙ 自動</div>
          <div style={{ fontSize: 13, display: 'flex', gap: 14, flexWrap: 'wrap', alignItems: 'center' }}>
            <label>
              <input type="checkbox" checked={cp.settings.coupon_auto} onChange={e => saveSettings({ coupon_auto: e.target.checked })} />
              {' '}SSクーポンを自動で作る：SS開始の
              <input type="number" value={cp.settings.coupon_days} min={1} max={14} style={{ width: 44, margin: '0 4px' }}
                onChange={e => saveSettings({ coupon_days: Number(e.target.value) })} />日前に、案のとおり（利益率の下限
              <input type="number" value={cp.settings.coupon_min_margin} style={{ width: 44, margin: '0 4px' }}
                onChange={e => saveSettings({ coupon_min_margin: Number(e.target.value) })} />%）
            </label>
            <label>
              <input type="checkbox" checked={cp.settings.title_link} onChange={e => saveSettings({ title_link: e.target.checked })} />
              {' '}クーポンを作ったら、商品名の頭に【SS限定○%OFFクーポン】を付け、SSが終わったら戻す
            </label>
            <label>RPPの見張り（1時間ごと）：
              <select value={cp.settings.rpp_mode} onChange={e => saveSettings({ rpp_mode: e.target.value })}>
                <option value="auto">在庫0は広告を止め、戻ったら再開＋LINE</option>
                <option value="notify">LINEで知らせるだけ</option>
                <option value="off">見張らない</option>
              </select>
            </label>
          </div>
          <div style={{ fontSize: 12, color: '#64748b', marginTop: 4, lineHeight: 1.7 }}>
            ・自動のクーポンは、そのSSでまだ1枚も作っていないときだけ作ります。手で先に作れば、自動では作りません。<br />
            ・商品名は、SSが始まる1時間前から付けます。長すぎるときは、商品名の後ろの言葉を削って楽天の上限（全角127文字）に収めます。戻すときは元の商品名にそのまま戻します（途中で手で直した商品は、頭の印だけ外します）。<br />
            ・広告を止める・再開する、商品名を付け外しするのは、Chromeの拡張機能「輸入管理ツール連携（楽天RMS・Amazon）」が楽天の画面を1時間ごとに裏で開いて行います。Chromeを開いて楽天RMSにログインしたままにしてください。<br />
            {cp.settings.rpp_auto_excluded.length > 0 && <>・在庫0で自動で止めている商品：{cp.settings.rpp_auto_excluded.join(', ')}<br /></>}
            {cp.settings.last_rpp_check && <>・最後に見張った時刻：{cp.settings.last_rpp_check.slice(5, 16).replace('T', ' ')}</>}
          </div>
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
