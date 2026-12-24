import { useCallback, useEffect, useState } from 'react'
import { useSearchParams, Link } from 'react-router-dom'
import api from '../api/client'

/**
 * LINEの「この内容で出品する」から開く画面。
 *
 * go=1 で開いたときは、数えてから自動で出品を始める。押し間違いを止められるように
 * 5秒だけ待つ（Amazonから消すと、同じSKUは半日〜1日作り直せないため）。
 * 二重に始まらないのはサーバーが見ている（1回の知らせにつき1度だけ）。
 */
const WAIT = 5
const C = { line: '#e5e7eb', sub: '#64748b', key: '#4f46e5', bad: '#dc2626', good: '#16a34a' }

function Part({ name, children }) {
  return (
    <section style={{ borderTop: `1px solid ${C.line}`, padding: '10px 0' }}>
      <div style={{ fontSize: 12, color: C.sub, marginBottom: 4 }}>{name}</div>
      <div style={{ whiteSpace: 'pre-wrap', wordBreak: 'break-word', lineHeight: 1.7 }}>{children}</div>
    </section>
  )
}

export default function ListingGoPage() {
  const [q] = useSearchParams()
  const id = q.get('id')
  const nonce = q.get('n') || ''
  const [d, setD] = useState(null)
  const [err, setErr] = useState('')
  const [left, setLeft] = useState(q.get('go') === '1' ? WAIT : null)   // 数えている残り秒
  const [res, setRes] = useState(null)       // 始めたときの返事
  const [busy, setBusy] = useState(false)

  const load = useCallback(() => api.get(`/amazon-listings/${id}/launch`)
    .then(r => setD(r.data))
    .catch(e => setErr(e.response?.data?.detail || '読み込めませんでした')), [id])
  useEffect(() => { load() }, [load])

  const start = useCallback(async (force) => {
    setLeft(null); setBusy(true)
    try {
      const r = await api.post(`/amazon-listings/${id}/launch`, { nonce, force })
      setRes(r.data)
      await load()
    } catch (e) {
      setRes({ state: 'error', reasons: [e.response?.data?.detail
        || '返事がありませんでした。始まっているかもしれないので、開き直して確かめてください'] })
    } finally { setBusy(false) }
  }, [id, nonce, load])

  const shipped = d && (d.state || (d.kind === 'list'
    && d.kids.some(k => k.asin || k.status === 'submitted' || k.status === 'live')))
  const ready = d && !shipped && !d.blocking.length

  // 中身を読み終えてから数え始める。0になったら始める
  useEffect(() => {
    if (left === null || !ready) return undefined
    const t = setTimeout(() => (left <= 1 ? start(false) : setLeft(left - 1)), 1000)
    return () => clearTimeout(t)
  }, [left, ready, start])

  // 送っているあいだは進み具合を見に行く
  useEffect(() => {
    if (!d || !(d.state === 'run' || d.submit_wait)) return undefined
    const t = setTimeout(load, 8000)
    return () => clearTimeout(t)
  }, [d, load])

  if (err) return <div style={{ padding: 16, color: C.bad }}>{err}</div>
  if (!d) return <div style={{ padding: 16, color: C.sub }}>Amazonに載る中身を読んでいます…</div>

  const img = d.kind === 'images'
  const what = img ? '画像をAmazonに送る' : 'この内容で出品する'
  const changed = res?.state === 'changed'
  const note = d.state === 'run' ? '⏳ Amazonに送っています。画面を閉じても進みます。結果はLINEで届きます'
    : d.submit_wait === 'parent' ? '⏳ 親の商品がAmazonにできるのを待っています。できしだい、色ごとの出品を自動で送ります'
    : d.submit_wait === 'check' ? '✅ 送りました。Amazonに載ったかを確かめて、LINEで知らせます'
    : shipped ? '✅ もう出品してあります' : ''
  const btn = (bg) => ({ width: '100%', padding: 14, fontSize: 16, fontWeight: 700,
    border: 0, borderRadius: 10, color: '#fff', background: bg })

  return (
    <div style={{ maxWidth: 680, margin: '0 auto', padding: '12px 12px 130px', fontSize: 14 }}>
      <h2 style={{ fontSize: 17, margin: '0 0 2px' }}>{d.parent_sku}　{d.name}</h2>
      <div style={{ color: C.sub, marginBottom: 8 }}>
        画像 {d.images}枚{d.profit_rate != null ? `・粗利率 ${d.profit_rate}%` : ''}
      </div>
      {d.warnings.map(w => <div key={w} style={{ color: '#b45309', marginBottom: 6 }}>{w}</div>)}
      {d.blocking.map(w => <div key={w} style={{ color: C.bad, marginBottom: 6 }}>・{w}</div>)}

      <Part name="商品名"><b>{d.title}</b></Part>
      <Part name={`バリエーション（${d.kids.length}件）`}>
        {d.kids.map(k => (
          <div key={k.sku} style={{ marginBottom: 6 }}>
            <b>{k.axis || '単品'}</b>　{k.price ? `${k.price.toLocaleString()}円` : '売価なし'}
            <div style={{ fontSize: 12, color: C.sub }}>
              {k.sku}　JAN {k.jan || 'なし'}{k.asin ? `　${k.asin}` : ''}
            </div>
            {k.title !== d.title && <div style={{ fontSize: 13 }}>{k.title}</div>}
          </div>
        ))}
      </Part>
      {d.highlight && <Part name="商品ハイライト">{d.highlight}</Part>}
      <Part name="商品の要点">
        {d.bullets.map((b, i) => <div key={i} style={{ marginBottom: 6 }}>・{b}</div>)}
      </Part>
      <Part name="検索キーワード">{d.keywords || 'なし'}</Part>
      <Part name="ブランド">{d.brand || 'なし'}</Part>
      {/* 要点と同じ内容なので、たたんでおく */}
      <details style={{ borderTop: `1px solid ${C.line}`, padding: '10px 0' }}>
        <summary style={{ color: C.sub }}>商品説明（要点とほぼ同じ内容）</summary>
        <div style={{ whiteSpace: 'pre-wrap', wordBreak: 'break-word', lineHeight: 1.7 }}>
          {d.description || 'なし'}
        </div>
      </details>
      <details style={{ borderTop: `1px solid ${C.line}`, padding: '10px 0' }}>
        <summary style={{ color: C.sub }}>そのほかの項目（{d.other.length}件）</summary>
        {d.other.map((o, i) => (
          <div key={i} style={{ fontSize: 13, padding: '3px 0' }}>
            <span style={{ color: C.sub }}>{o.label}：</span>{o.value}
          </div>
        ))}
      </details>
      <Link to={`/research?r=${encodeURIComponent(d.research_id)}&p=reg`} style={{ color: C.key }}>
        ✏️ 中身を直す（リサーチシートを開く）
      </Link>

      <div style={{ position: 'fixed', left: 0, right: 0, bottom: 0, zIndex: 20, background: '#fff',
        borderTop: `1px solid ${C.line}`, padding: '10px 12px calc(10px + env(safe-area-inset-bottom))' }}>
        <div style={{ maxWidth: 680, margin: '0 auto' }}>
          {note && <div style={{ fontWeight: 700 }}>{note}</div>}
          {!note && res && !['started', 'already'].includes(res.state) && (
            <div style={{ color: C.bad, marginBottom: 8 }}>{res.reasons.join('\n')}</div>
          )}
          {!note && ready && left !== null && (
            <>
              <div style={{ marginBottom: 8, fontWeight: 700 }}>
                {left}秒後に{img ? '画像を送り' : '出品を始め'}ます
              </div>
              <button style={btn(C.sub)} onClick={() => setLeft(null)}>やめる</button>
            </>
          )}
          {!note && ready && left === null && res?.state !== 'old' && (
            nonce
              ? <button style={{ ...btn(C.key), opacity: busy ? 0.6 : 1 }} disabled={busy}
                  onClick={() => start(changed)}>{busy ? '始めています…' : what}</button>
              : <span style={{ color: C.sub }}>出品は、LINEのお知らせのリンクから始められます</span>
          )}
          {!note && !ready && <div style={{ color: C.bad }}>足りないところがあるので、まだ出品できません</div>}
        </div>
      </div>
    </div>
  )
}
