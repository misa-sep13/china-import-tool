import { useEffect, useState } from 'react'
import api from '../api/client'

// Vineでレビューが付いた新商品に、オートの広告を始める。
// 最初は「知らせるだけ」。中身を確かめて「開始」を押したときだけ Amazon へ送る。

const STATUS = {
  ready: ['レビュー付き', '#b45309', '#fef3c7'],
  error: ['失敗', '#b91c1c', '#fee2e2'],
  waiting: ['レビュー待ち', '#475569', '#f1f5f9'],
  launched: ['広告開始済み', '#15803d', '#dcfce7'],
  existing: ['広告あり（作らない）', '#1d4ed8', '#dbeafe'],
  skipped: ['出さない', '#64748b', '#f8fafc'],
}
const MODES = [
  ['propose', '知らせるだけ（「開始」を押したときだけ作る）'],
  ['auto', '自動で始める'],
  ['off', '止める'],
]

const box = { background: '#fff', border: '1px solid #e2e8f0', borderRadius: 10, padding: 16, marginBottom: 20 }
const btn = (bg = '#2563eb') => ({ background: bg, color: '#fff', border: 'none', borderRadius: 6,
  padding: '6px 12px', fontSize: 13, cursor: 'pointer' })

export default function AdsAfterVinePanel() {
  const [s, setS] = useState(null)
  const [busy, setBusy] = useState('')
  const [msg, setMsg] = useState('')
  const [plan, setPlan] = useState(null)   // { asin, plan }
  const [form, setForm] = useState(null)

  const load = async () => {
    try {
      const r = await api.get('/ads/auto')
      setS(r.data)
      setForm({ mode: r.data.mode, daily_budget: r.data.daily_budget, default_bid: r.data.default_bid })
    } catch (e) {
      setMsg('読み込めませんでした: ' + (e.response?.data?.detail || e.message))
    }
  }
  useEffect(() => { load() }, [])

  const err = (e) => setMsg(e.response?.data?.detail || e.message)

  const connect = async () => {
    try {
      const r = await api.get('/ads/connect-url')
      window.open(r.data.url, '_blank')
      setMsg('Amazonの画面で許可したら、ここを開き直してください。')
    } catch (e) { err(e) }
  }
  const save = async () => {
    setBusy('save')
    try { const r = await api.post('/ads/auto/settings', form); setS(r.data); setMsg('保存しました') }
    catch (e) { err(e) } finally { setBusy('') }
  }
  const check = async () => {
    setBusy('check')
    try {
      const r = await api.post('/ads/auto/check')
      setS(r.data)
      const o = r.data.result || {}
      setMsg(o.skipped ? o.skipped
        : `新しくVine ${o.added}件・レビュー付き ${o.reviewed}件・広告開始 ${o.launched}件`)
    } catch (e) { err(e) } finally { setBusy('') }
  }
  const preview = async (asin) => {
    setBusy(asin)
    try { const r = await api.post(`/ads/auto/${asin}/launch`, { dry_run: true }); setPlan({ asin, plan: r.data.plan }) }
    catch (e) { err(e) } finally { setBusy('') }
  }
  const go = async (asin) => {
    setBusy(asin)
    try {
      const r = await api.post(`/ads/auto/${asin}/launch`, { dry_run: false })
      setMsg(r.data.existing ? 'この商品はもう広告があったので、作りませんでした'
        : `広告を始めました（キャンペーンID ${r.data.campaign_id}）`)
      setPlan(null); load()
    } catch (e) { err(e); load() } finally { setBusy('') }
  }
  const setStatus = async (asin, status) => {
    try { const r = await api.post(`/ads/auto/${asin}/status`, null, { params: { status } }); setS(r.data) }
    catch (e) { err(e) }
  }

  if (!s) return <div style={box}>Vineのあとの広告：{msg || '読み込み中…'}</div>

  return (
    <div style={box}>
      <div style={{ fontWeight: 700, fontSize: 16, marginBottom: 6 }}>⭐ Vineのあとの広告</div>
      <div style={{ fontSize: 13, color: '#475569', marginBottom: 12 }}>
        Vineで出荷した商品にレビューが付いたら、オートの広告を始めます。
        同じ商品の広告がもうあれば作りません。毎朝9時以降に1回見回ります。
      </div>

      {/* つなぎ込み */}
      <div style={{ fontSize: 13, marginBottom: 12, padding: 10, borderRadius: 8,
        background: s.connected ? '#f0fdf4' : '#fff7ed' }}>
        {s.connected ? (
          <>✅ 広告APIとつながっています（{s.profile_name || '広告アカウント'}）</>
        ) : !s.has_client ? (
          <>⏳ 広告APIの承認待ちです。承認されたら、RenderにADS_API_CLIENT_ID と ADS_API_CLIENT_SECRET を入れ、
            セキュリティプロフィールの「Allowed Return URLs」に <code>{s.redirect_uri}</code> を入れてから、
            ここの「広告をつなぐ」を押してください。</>
        ) : (
          <>🔌 まだつながっていません。 <button style={btn()} onClick={connect}>広告をつなぐ</button>
            <span style={{ color: '#64748b', marginLeft: 8 }}>
              （Amazonの許可画面が開きます。セラーセントラルの持ち主のアカウントで許可してください）</span></>
        )}
      </div>

      {/* 設定 */}
      {form && (
        <div style={{ display: 'flex', flexWrap: 'wrap', gap: 12, alignItems: 'center', fontSize: 13, marginBottom: 12 }}>
          <select value={form.mode} onChange={e => setForm({ ...form, mode: e.target.value })}>
            {MODES.map(([v, l]) => <option key={v} value={v}>{l}</option>)}
          </select>
          <label>1日の予算 <input type="number" value={form.daily_budget} style={{ width: 80 }}
            onChange={e => setForm({ ...form, daily_budget: Number(e.target.value) })} /> 円</label>
          <label>入札 <input type="number" value={form.default_bid} style={{ width: 60 }}
            onChange={e => setForm({ ...form, default_bid: Number(e.target.value) })} /> 円</label>
          <span style={{ color: '#64748b' }}>オート・ダウンのみ・掲載枠の上乗せ0%</span>
          <button style={btn('#475569')} disabled={busy === 'save'} onClick={save}>保存</button>
          <button style={btn('#0f766e')} disabled={busy === 'check'} onClick={check}>
            {busy === 'check' ? '見回り中…' : '今すぐ見回る'}</button>
        </div>
      )}
      {msg && <div style={{ fontSize: 13, color: '#1d4ed8', marginBottom: 10 }}>{msg}</div>}

      {/* 送る中身（送らない試し） */}
      {plan && (
        <div style={{ border: '2px solid #2563eb', borderRadius: 8, padding: 12, marginBottom: 12, fontSize: 13 }}>
          <div style={{ fontWeight: 700, marginBottom: 6 }}>Amazonへ送る中身（まだ送っていません）</div>
          <div>キャンペーン名：{plan.plan.campaign.name}</div>
          <div>ターゲティング：オート ／ 1日の予算：{plan.plan.campaign.budget.budget}円 ／ 入札戦略：ダウンのみ</div>
          <div>入札：{plan.plan.ad_group.defaultBid}円 ／ 商品：{(plan.plan.product_ads || [plan.plan.product_ad]).map(a => a.sku).join('、')}
            {(plan.plan.product_ads || []).length > 1 && <span style={{ color: '#64748b' }}>（色・サイズ違いを1本にまとめます）</span>}</div>
          <div style={{ color: '#64748b', marginTop: 4 }}>
            止めた状態で作り、中身を読み直して合っていたら配信を始めます。違っていたら作りかけを消して戻します。
          </div>
          <div style={{ marginTop: 8, display: 'flex', gap: 8 }}>
            <button style={btn('#15803d')} disabled={!s.connected || busy === plan.asin}
              onClick={() => go(plan.asin)}>{busy === plan.asin ? '送っています…' : 'この内容で広告を始める'}</button>
            <button style={btn('#94a3b8')} onClick={() => setPlan(null)}>やめる</button>
            {!s.connected && <span style={{ color: '#b45309' }}>広告APIがつながってから送れます</span>}
          </div>
        </div>
      )}

      {/* 一覧 */}
      {s.rows.length === 0 ? (
        <div style={{ fontSize: 13, color: '#64748b' }}>Vineで出荷した商品はまだありません（「今すぐ見回る」で集めます）。</div>
      ) : (
        <div style={{ overflowX: 'auto' }}>
          <table style={{ width: '100%', fontSize: 13, borderCollapse: 'collapse' }}>
            <thead><tr style={{ textAlign: 'left', color: '#64748b' }}>
              <th style={{ padding: 6 }}>状態</th><th>SKU</th><th>商品</th><th>レビュー</th>
              <th>Vine開始</th><th>メモ</th><th></th></tr></thead>
            <tbody>
              {s.rows.map(r => {
                const [label, color, bg] = STATUS[r.status] || [r.status, '#475569', '#fff']
                return (
                  <tr key={r.asin} style={{ borderTop: '1px solid #f1f5f9' }}>
                    <td style={{ padding: 6 }}><span style={{ color, background: bg, padding: '2px 8px',
                      borderRadius: 10, fontWeight: 600, whiteSpace: 'nowrap' }}>{label}</span></td>
                    <td>{r.sku}</td>
                    <td style={{ maxWidth: 260 }}>{(r.name || '').slice(0, 30)}<div style={{ color: '#94a3b8' }}>{r.asin}</div></td>
                    <td>{r.vine_reviews != null ? `${r.vine_reviews}件` : (r.rating ? `★${r.rating}` : '—')}</td>
                    <td>{r.vine_since ? r.vine_since.slice(5, 10).replace('-', '/') : ''}</td>
                    <td style={{ color: '#64748b', maxWidth: 240 }}>{r.note}</td>
                    <td style={{ whiteSpace: 'nowrap' }}>
                      {['ready', 'error'].includes(r.status) && (
                        <button style={btn()} disabled={busy === r.asin} onClick={() => preview(r.asin)}>開始…</button>)}
                      {r.status === 'waiting' && (
                        <button style={btn('#b45309')} onClick={() => setStatus(r.asin, 'ready')}>レビューが付いた</button>)}
                      {['waiting', 'ready', 'error'].includes(r.status) && (
                        <button style={{ ...btn('#94a3b8'), marginLeft: 4 }}
                          onClick={() => setStatus(r.asin, 'skipped')}>出さない</button>)}
                      {r.status === 'skipped' && (
                        <button style={btn('#94a3b8')} onClick={() => setStatus(r.asin, 'waiting')}>待ちに戻す</button>)}
                    </td>
                  </tr>
                )
              })}
            </tbody>
          </table>
        </div>
      )}
    </div>
  )
}
