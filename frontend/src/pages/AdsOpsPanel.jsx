import { useEffect, useState } from 'react'
import api from '../api/client'

// Amazon広告の自動運用。処理ごとに 止める／送らない試し／送る を切り替える。
// 初めは全部「送らない試し」。試しの中身を見て、よければ「送る」にする。

const MODES = [['off', '止める', '#64748b'], ['dry', '送らない試し', '#b45309'], ['live', '送る', '#15803d']]
const PARAM_LABELS = {
  target_tacos: ['目標のTACOS', '%'],
  alert_tacos: ['毎朝知らせるTACOS', '%'],
  weekly_max_cut: ['1週間で削る広告費の上限', '%'],
  zero_cut: ['注文0の語の入札を下げる幅', '%'],
  strong_orders: ['強い語：60日の注文', '件'],
  strong_up: ['強い語を上げる幅（週）', '%'],
  promote_a: ['昇格 A→P/G：60日の注文', '件'],
  promote_p: ['昇格 P→E：60日の注文', '件'],
  default_cvr: ['数字が少ない商品のCVR', '%'],
  neg_min_age: ['除外の判定に使うデータの古さ', '日'],
  neg_expire: ['除外を外すまで', '日'],
  archive_days: ['アーカイブ：作ってから・注文0', '日'],
  budget_up: ['黒字で予算切れ → 予算を上げる幅', '%'],
  budget_cap: ['1キャンペーンの予算の上限', '円'],
  loss_bid_down: ['赤字で予算切れ → 入札を下げる幅', '%'],
  min_bid: ['入札の下限', '円'],
  new_cap_rate: ['新商品の入札の上限（1個の広告前利益×）', '%'],
  new_days: ['新商品として扱う日数', '日'],
  new_loss_limit: ['新商品1つの広告の赤字の上限', '円'],
  runaway: ['見張り：広告費が普段の何倍で', '倍'],
  control_share: ['比べる組の広告費の割合', '%'],
  rollback_drop: ['比べる組より売上の伸びが低ければ戻す', 'pt'],
  sale_after: ['セール後も下げを止める日数', '日'],
  sale_topup: ['セール中の予算の継ぎ足し', '倍'],
  budget_a: ['新しく作るオートの予算', '円'],
  budget_pge: ['新しく作る P/G/E の予算', '円'],
}
const STATUS = {
  planned: ['試し', '#b45309'], sent: ['送った', '#15803d'], failed: ['失敗', '#b91c1c'],
  skipped: ['送らなかった', '#64748b'], reverted: ['戻した', '#1d4ed8'],
}

const box = { background: '#fff', border: '1px solid #e2e8f0', borderRadius: 10, padding: 16, marginBottom: 20 }
const btn = (bg = '#2563eb') => ({ background: bg, color: '#fff', border: 'none', borderRadius: 6,
  padding: '5px 10px', fontSize: 12, cursor: 'pointer' })
const th = { textAlign: 'left', padding: '6px 8px', fontSize: 12, color: '#475569', borderBottom: '1px solid #e2e8f0' }
const td = { padding: '6px 8px', fontSize: 12, borderBottom: '1px solid #f1f5f9', verticalAlign: 'top' }
const fmt = (v) => {
  const n = Number(v)
  return v === '' || v === null || v === undefined || v === 'None' ? '' : Number.isFinite(n) ? n.toLocaleString() : v
}
const when = (s) => s ? new Date(s).toLocaleString('ja-JP', { month: 'numeric', day: 'numeric', hour: '2-digit', minute: '2-digit' }) : ''

export default function AdsOpsPanel() {
  const [s, setS] = useState(null)
  const [msg, setMsg] = useState('')
  const [busy, setBusy] = useState('')
  const [changes, setChanges] = useState(null)   // { title, run_id, mode, rows }
  const [form, setForm] = useState(null)
  const [base, setBase] = useState(null)
  const [open, setOpen] = useState('')

  const err = (e) => setMsg(e.response?.data?.detail || e.message)
  const load = async () => {
    try {
      const r = await api.get('/ads/ops')
      setS(r.data)
      setForm(r.data.params)
    } catch (e) { err(e) }
  }
  useEffect(() => { load() }, [])
  useEffect(() => {
    if (s?.bg?.reports?.status !== 'running') return
    const t = setTimeout(load, 5000)
    return () => clearTimeout(t)
  }, [s])

  const setMode = async (job, mode) => {
    if (mode === 'live' && !window.confirm('この処理を「送る」にすると、Amazonの広告が自動で変わります。よろしいですか？')) return
    try { await api.put('/ads/ops/switch', { job, mode }); load() } catch (e) { err(e) }
  }
  const tryRun = async (job) => {
    setBusy(job)
    try {
      const r = await api.post(`/ads/ops/run/${job}?mode=dry`)
      setChanges({ title: `${s.jobs.find(j => j.id === job)?.name}（送らない試し）`, run_id: r.data.run_id,
        mode: 'dry', rows: r.data.changes })
      setMsg(r.data.planned ? `${r.data.planned}件の案が出ました（まだ送っていません）` : '今日は動かすものがありません')
      load()
    } catch (e) { err(e) } finally { setBusy('') }
  }
  const showRun = async (run) => {
    try {
      const r = await api.get(`/ads/ops/changes?run_id=${encodeURIComponent(run.run_id)}`)
      setChanges({ title: `${s.jobs.find(j => j.id === run.job)?.name || run.job}（${when(run.at)}）`,
        run_id: run.run_id, mode: run.mode, rows: r.data })
    } catch (e) { err(e) }
  }
  const revert = async (run_id) => {
    if (!window.confirm('この回で送った変更を元に戻します（アーカイブは戻せません）。よろしいですか？')) return
    try { const r = await api.post(`/ads/ops/revert/${encodeURIComponent(run_id)}`); setMsg(`${r.data.reverted}件を戻しました`); load() }
    catch (e) { err(e) }
  }
  const pull = async () => {
    try { await api.post('/ads/ops/reports?days=60'); setMsg('60日分の広告レポートを取り込み中です（数分かかります）'); load() }
    catch (e) { err(e) }
  }
  const saveParams = async () => {
    try { const r = await api.put('/ads/ops/params', form); setForm(r.data); setMsg('つまみを保存しました'); load() }
    catch (e) { err(e) }
  }
  const baseline = async () => {
    setBusy('base')
    try { const r = await api.get('/ads/ops/baseline?days=60'); setBase(r.data) } catch (e) { err(e) } finally { setBusy('') }
  }
  const assign = async () => {
    if (!window.confirm('比べる組をくじで選び直します。よろしいですか？')) return
    try { await api.post('/ads/ops/control/assign'); load() } catch (e) { err(e) }
  }
  const saleToggle = async (w) => {
    try { await api.put(`/ads/ops/sale/${w.id}?participate=${!w.participate}`); load() } catch (e) { err(e) }
  }

  if (!s) return <div style={box}>🤖 広告の自動運用：読み込み中… {msg}</div>
  const t = s.tacos || {}
  const target = s.params.target_tacos

  return (
    <div style={box}>
      <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'baseline', flexWrap: 'wrap', gap: 8 }}>
        <h2 style={{ fontSize: 17, margin: 0 }}>🤖 広告の自動運用</h2>
        <div style={{ fontSize: 13 }}>
          店全体TACOS（直近7日・税込）：
          <b style={{ color: t.tacos > target ? '#b91c1c' : '#15803d' }}>
            {t.tacos != null ? `${t.tacos.toFixed(1)}%` : '—'}
          </b>
          <span style={{ color: '#64748b' }}>（目標 {target}%{t.from ? `・${t.from.slice(5)}〜${t.to.slice(5)}` : ''}）</span>
        </div>
      </div>
      <div style={{ fontSize: 12, color: '#64748b', margin: '6px 0 10px' }}>
        広告レポート：{s.reports.from ? `${s.reports.from} 〜 ${s.reports.to}` : 'まだ取り込んでいません'}
        {s.bg?.reports?.status === 'running' && <b style={{ color: '#b45309' }}>　取り込み中…</b>}
        {s.bg?.reports?.status === 'error' && <b style={{ color: '#b91c1c' }}>　取り込み失敗：{s.bg.reports.error}</b>}
        {s.last_run?.reports_error && <span style={{ color: '#b91c1c' }}>　（毎朝の取り込み：{s.last_run.reports_error}）</span>}
        <button style={{ ...btn('#475569'), marginLeft: 8 }} onClick={pull}>60日分を取り込む</button>
        {s.weekly_pause_until && <span style={{ color: '#b91c1c' }}>　毎週の調整は {s.weekly_pause_until} まで休み</span>}
      </div>
      {Object.keys(s.serving_alert?.statuses || {}).length > 0 && (
        <div style={{ background: '#fee2e2', color: '#991b1b', padding: 10, borderRadius: 6, fontSize: 13, marginBottom: 10, fontWeight: 600 }}>
          🚨 広告が出ていません：{Object.entries(s.serving_alert.statuses).map(([k, n]) =>
            `${s.serving_ja?.[k] || k}（${n}件）`).join('・')}
          <span style={{ fontWeight: 400 }}>（{when(s.serving_alert.at)} 時点）</span>
        </div>
      )}
      {msg && <div style={{ background: '#f1f5f9', padding: 8, borderRadius: 6, fontSize: 13, marginBottom: 10 }}>{msg}</div>}

      <table style={{ width: '100%', borderCollapse: 'collapse' }}>
        <thead><tr><th style={th}>処理</th><th style={th}>時刻</th><th style={th}>スイッチ</th><th style={th}>最後に動いた日</th><th style={th}></th></tr></thead>
        <tbody>
          {s.jobs.map(j => (
            <tr key={j.id}>
              <td style={td}>{j.name}</td>
              <td style={td}>{j.at}</td>
              <td style={td}>
                {MODES.map(([m, label, color]) => (
                  <button key={m} onClick={() => setMode(j.id, m)} style={{
                    border: `1px solid ${s.switches[j.id] === m ? color : '#cbd5e1'}`,
                    background: s.switches[j.id] === m ? color : '#fff',
                    color: s.switches[j.id] === m ? '#fff' : '#334155',
                    borderRadius: 5, padding: '3px 8px', fontSize: 12, marginRight: 4, cursor: 'pointer' }}>{label}</button>
                ))}
              </td>
              <td style={td}>{s.last_run?.[j.id] || ''}</td>
              <td style={td}>
                {j.id !== 'watch' && (
                  <button style={btn()} disabled={busy === j.id} onClick={() => tryRun(j.id)}>
                    {busy === j.id ? '計算中…' : '試しに動かす'}
                  </button>
                )}
              </td>
            </tr>
          ))}
        </tbody>
      </table>

      {changes && (
        <div style={{ marginTop: 14, border: '1px solid #e2e8f0', borderRadius: 8, padding: 10 }}>
          <div style={{ display: 'flex', justifyContent: 'space-between' }}>
            <b style={{ fontSize: 14 }}>{changes.title}：{changes.rows.length}件</b>
            <span>
              {changes.mode === 'live' && <button style={btn('#1d4ed8')} onClick={() => revert(changes.run_id)}>この回を戻す</button>}
              <button style={{ ...btn('#94a3b8'), marginLeft: 6 }} onClick={() => setChanges(null)}>閉じる</button>
            </span>
          </div>
          <div style={{ maxHeight: 420, overflow: 'auto', marginTop: 8 }}>
            <table style={{ width: '100%', borderCollapse: 'collapse' }}>
              <thead><tr><th style={th}>状態</th><th style={th}>決まり</th><th style={th}>商品</th><th style={th}>語・対象</th><th style={th}>前 → 後</th><th style={th}>理由</th></tr></thead>
              <tbody>
                {changes.rows.map(r => (
                  <tr key={r.id}>
                    <td style={{ ...td, color: (STATUS[r.status] || [])[1], whiteSpace: 'nowrap' }}>{(STATUS[r.status] || [r.status])[0]}</td>
                    <td style={td}>{r.rule}</td>
                    <td style={td}>{r.product}</td>
                    <td style={td}>{r.text}</td>
                    <td style={{ ...td, whiteSpace: 'nowrap' }}>{r.entity === 'campaign_create' ? '新しく作る' : `${fmt(r.before)} → ${fmt(r.after)}`}</td>
                    <td style={td}>{r.why}{r.error && <div style={{ color: '#b91c1c' }}>{r.error}</div>}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        </div>
      )}

      <div style={{ marginTop: 14, display: 'flex', gap: 8, flexWrap: 'wrap' }}>
        {[['runs', 'これまでの回'], ['params', 'つまみ（数字）'], ['control', '比べる組'], ['sales', 'セール'], ['base', '今の基準']].map(([k, label]) => (
          <button key={k} onClick={() => { setOpen(open === k ? '' : k); if (k === 'base' && !base) baseline() }}
            style={{ ...btn(open === k ? '#1e293b' : '#64748b') }}>{label}</button>
        ))}
      </div>

      {open === 'runs' && (
        <table style={{ width: '100%', borderCollapse: 'collapse', marginTop: 10 }}>
          <tbody>
            {s.runs.length === 0 && <tr><td style={td}>まだありません</td></tr>}
            {s.runs.map(r => (
              <tr key={r.run_id}>
                <td style={td}>{when(r.at)}</td>
                <td style={td}>{s.jobs.find(j => j.id === r.job)?.name || r.job}</td>
                <td style={{ ...td, color: r.mode === 'live' ? '#15803d' : '#b45309' }}>{r.mode === 'live' ? '送った' : '試し'}</td>
                <td style={td}>{r.count}件</td>
                <td style={td}><button style={btn('#475569')} onClick={() => showRun(r)}>中身</button></td>
              </tr>
            ))}
          </tbody>
        </table>
      )}

      {open === 'params' && form && (
        <div style={{ marginTop: 10 }}>
          <div style={{ fontSize: 12, color: '#64748b', marginBottom: 6 }}>
            初期値は友人の店の数字です。この店のデータで確かめてから変えてください。
          </div>
          <div style={{ display: 'grid', gridTemplateColumns: 'repeat(auto-fill, minmax(300px, 1fr))', gap: 6 }}>
            {Object.keys(PARAM_LABELS).map(k => (
              <label key={k} style={{ fontSize: 12, display: 'flex', justifyContent: 'space-between', gap: 6 }}>
                <span>{PARAM_LABELS[k][0]}</span>
                <span>
                  <input value={form[k] ?? ''} onChange={e => setForm({ ...form, [k]: e.target.value })}
                    style={{ width: 70, fontSize: 12, padding: 2 }} /> {PARAM_LABELS[k][1]}
                  {Number(form[k]) !== Number(s.defaults[k]) && <span style={{ color: '#b45309' }}>（初期値 {s.defaults[k]}）</span>}
                </span>
              </label>
            ))}
          </div>
          <button style={{ ...btn(), marginTop: 8 }} onClick={saveParams}>保存</button>
        </div>
      )}

      {open === 'control' && (
        <div style={{ marginTop: 10, fontSize: 13 }}>
          <div style={{ fontSize: 12, color: '#64748b' }}>
            この組の商品は、毎週の調整・アーカイブ・赤字の入札下げをしません。削った商品と売上の伸びを比べて、
            15pt以上落ちていたら削りを戻します。初めての毎週の調整のときに、くじで自動で決まります。
          </div>
          <div style={{ margin: '8px 0' }}>
            {s.control.length === 0 ? 'まだ決まっていません' :
              s.control.map(c => <span key={c.product} style={{ display: 'inline-block', margin: 3, padding: '2px 8px', borderRadius: 10,
                background: c.is_control ? '#dbeafe' : '#f1f5f9' }}>{c.is_control ? '比べる組：' : ''}{c.product}</span>)}
          </div>
          <button style={btn('#475569')} onClick={assign}>くじで選び直す</button>
        </div>
      )}

      {open === 'sales' && (
        <div style={{ marginTop: 10, fontSize: 13 }}>
          <div style={{ fontSize: 12, color: '#64748b' }}>
            参加するセールの間と後3日は、下げる動き（入札下げ・除外・アーカイブ・毎週の調整）を止め、予算の9割を使ったら×1.5します。
            参加しないセールは普段どおりです。
          </div>
          {s.sales.map(w => (
            <div key={w.id} style={{ margin: '4px 0' }}>
              {w.name}（{w.start} 〜 {w.end}）
              <button style={{ ...btn(w.participate ? '#15803d' : '#94a3b8'), marginLeft: 8 }} onClick={() => saleToggle(w)}>
                {w.participate ? '参加する' : '参加しない'}
              </button>
            </div>
          ))}
        </div>
      )}

      {open === 'base' && (
        <div style={{ marginTop: 10, fontSize: 13 }}>
          {busy === 'base' && '計算中…'}
          {base && (
            <>
              <div style={{ fontSize: 12, color: '#64748b' }}>直近{base.days}日の語を4つに分けたもの（強い＝{s.params.strong_orders}件以上でACOSが利益率の半分以下）。
                赤字＋注文0の広告費の割合が、売上を落とさずに削れる幅の目安です。</div>
              <table style={{ borderCollapse: 'collapse', marginTop: 6 }}>
                <thead><tr><th style={th}>分け</th><th style={th}>語の数</th><th style={th}>広告費（税込）</th><th style={th}>広告費の割合</th><th style={th}>広告経由の売上の割合</th></tr></thead>
                <tbody>
                  {Object.entries(base.categories).map(([k, v]) => (
                    <tr key={k}><td style={td}>{k}</td><td style={td}>{v.n}</td><td style={td}>{Math.round(v.cost).toLocaleString()}円</td>
                      <td style={td}>{v.cost_share}%</td><td style={td}>{v.sales_share}%</td></tr>
                  ))}
                </tbody>
              </table>
              <div style={{ fontSize: 12, marginTop: 8 }}>
                商品ごとの広告前利益率：{Object.entries(base.profit).map(([k, v]) => `${k} ${v.rate}%（1個${v.unit}円・${v.src}）`).join('　')}
              </div>
            </>
          )}
        </div>
      )}
    </div>
  )
}
