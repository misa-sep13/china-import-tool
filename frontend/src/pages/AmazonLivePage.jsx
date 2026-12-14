import { useState } from 'react'
import { useQuery } from '@tanstack/react-query'
import api from '../api/client'

/**
 * 今日の売れ行き（Amazon）。
 *
 * 注文APIから今日の注文を読み、普通・Vine・セールを見分けて並べる。
 * Vineは売上・件数には入れず、注文の流れに印を付けて出すだけにする
 * （tool4sellerの通知がVineかどうかを確かめられるように）。
 */
const C = { line: '#e5e7eb', sub: '#64748b', good: '#16a34a', bad: '#dc2626', warn: '#b45309', vine: '#7c3aed' }
const yen = v => (v == null ? '—' : `¥${Math.round(v).toLocaleString('ja-JP')}`)
const KIND = {
  normal: ['普通', '#dcfce7', '#166534'],
  sale: ['セール', '#fef3c7', '#92400e'],
  vine: ['Vine', '#ede9fe', '#5b21b6'],
  cancel: ['キャンセル', '#f1f5f9', '#64748b'],
}
const FLAG = {
  stopped: ['止まっている', C.bad],
  up: ['いつもより多い', C.good],
  low: ['在庫が少ない', C.warn],
  new: ['久しぶりに売れた', C.good],
}
const today = () => new Date(Date.now() + 9 * 3600e3).toISOString().slice(0, 10)

function Card({ label, value, sub, color }) {
  return (
    <div style={{ background: '#f8fafc', borderRadius: 8, padding: '10px 14px', minWidth: 140, flex: 1 }}>
      <div style={{ fontSize: 12, color: C.sub }}>{label}</div>
      <div style={{ fontSize: 22, fontWeight: 700, color }}>{value}</div>
      {sub && <div style={{ fontSize: 12, color: C.sub }}>{sub}</div>}
    </div>
  )
}

// 商品の写真。名前が似ているもの（歯ブラシスタンドが2つ等）を
// 読まずに見分けられるように、行の先頭に小さく出す。
// 写真が無い商品もあるので、そのときは場所だけ空けて崩さない
function Photo({ src, alt }) {
  const box = { width: 28, height: 28, borderRadius: 4, flex: '0 0 auto' }
  if (!src) return <span style={{ ...box, background: '#f1f5f9', display: 'inline-block' }} />
  return <img src={src} alt={alt || ''} style={{ ...box, objectFit: 'cover' }} />
}

export default function AmazonLivePage() {
  const [day, setDay] = useState(today())
  const [hideVine, setHideVine] = useState(false)
  const q = useQuery({
    queryKey: ['amazon-live', day],
    queryFn: () => api.get('/amazon-sales/live', { params: { day } }).then(r => r.data),
    // 明細が読み切れていないときは1分ごと、読み切ったら5分ごと
    refetchInterval: q => (q.state.data?.unread ? 60 * 1000 : day === today() ? 5 * 60 * 1000 : false),
  })
  const d = q.data
  const c = d?.counts || {}
  const feed = (d?.feed || []).filter(f => !(hideVine && f.kind === 'vine'))
  const diff = d ? Math.round((c.units - c.usual_units_by_now) * 10) / 10 : 0

  return (
    <div style={{ padding: 24, maxWidth: 1100 }}>
      <div style={{ display: 'flex', alignItems: 'center', gap: 12, flexWrap: 'wrap' }}>
        <h1 style={{ margin: 0, fontSize: 22 }}>🛒 今日の売れ行き（Amazon）</h1>
        <input type="date" value={day} max={today()} onChange={e => setDay(e.target.value || today())} />
        <button className="btn" onClick={() => q.refetch()} disabled={q.isFetching}>
          {q.isFetching ? '読み込み中…' : '今すぐ読む'}
        </button>
        {d && <span style={{ fontSize: 12, color: C.sub }}>{d.updated} 時点{d.is_today ? '・5分ごとに読み直します' : ''}</span>}
      </div>
      <div style={{ fontSize: 12, color: C.sub, margin: '6px 0 14px', lineHeight: 1.7 }}>
        Amazonの注文をそのまま読んでいます。<b style={{ color: C.vine }}>Vine</b>の注文は売上・件数に入れず、下の流れに印を付けて出すだけです。
        金額は商品の代金（クーポン・セールの値引き後）で、手数料や広告費は引いていません。注文直後は金額がまだ出ないことがあります。
      </div>

      {q.isError && (
        <div style={{ color: C.bad, fontSize: 13, marginBottom: 12 }}>
          読み込めませんでした（{q.error?.response?.data?.detail || q.error?.message}）。
          <button className="btn" style={{ marginLeft: 8 }} onClick={() => q.refetch()}>もう一度読む</button>
        </div>
      )}
      {q.isLoading && <div style={{ color: C.sub }}>Amazonから読んでいます…</div>}

      {d && d.unread > 0 && (
        <div style={{ fontSize: 12, color: C.warn, marginBottom: 10 }}>
          注文 {d.orders_total}件のうち {d.unread}件は、まだ中身を読んでいません（Amazonの回数制限のため少しずつ読みます。1分ごとに続きを読みます）。
        </div>
      )}

      {d && (
        <>
          <div style={{ display: 'flex', gap: 10, flexWrap: 'wrap', marginBottom: 18 }}>
            <Card label="売れた数（Vine除く）" value={`${c.units}個`}
              sub={d.is_today ? `いつもの今ごろ ${c.usual_units_by_now}個（${diff >= 0 ? '+' : ''}${diff}）` : `いつもの1日 ${c.usual_units_by_now}個`}
              color={diff >= 0 ? C.good : undefined} />
            <Card label="注文" value={`${c.normal + c.sale}件`}
              sub={`うちセール・クーポン ${c.sale}件${c.cancel ? `・キャンセル ${c.cancel}件` : ''}`} />
            <Card label="Vine" value={`${c.vine}件`} sub="売上には入れていません" color={c.vine ? C.vine : undefined} />
            <Card label="売上（Vine除く）" value={yen(d.revenue)}
              sub={d.pending ? `金額がまだ出ていない注文 ${d.pending}件` : '商品の代金の合計'} />
            <Card label="広告費（今日）" value={d.ad_spend == null ? '—' : yen(d.ad_spend)}
              sub={d.ad_spend && d.revenue ? `売上の${Math.round(d.ad_spend / d.revenue * 1000) / 10}%` : '予算の使い具合から'} />
          </div>

          <div style={{ display: 'grid', gridTemplateColumns: 'minmax(0,1.1fr) minmax(0,1fr)', gap: 18 }}>
            <div>
              <div style={{ display: 'flex', alignItems: 'center', gap: 10, marginBottom: 6 }}>
                <b style={{ fontSize: 15 }}>注文の流れ（新しい順）</b>
                <label style={{ fontSize: 12, color: C.sub, marginLeft: 'auto' }}>
                  <input type="checkbox" checked={hideVine} onChange={e => setHideVine(e.target.checked)} /> Vineを隠す
                </label>
              </div>
              <div className="card" style={{ padding: 0 }}>
                {!feed.length && <div style={{ padding: 14, color: C.sub, fontSize: 13 }}>まだ注文はありません。</div>}
                {feed.map((f, i) => {
                  const [label, bg, fg] = KIND[f.kind] || KIND.normal
                  return (
                    <div key={f.order_id + i} style={{ display: 'flex', gap: 10, alignItems: 'center', padding: '8px 12px',
                      borderTop: i ? `1px solid ${C.line}` : 'none', fontSize: 13, opacity: f.kind === 'cancel' ? 0.6 : 1 }}>
                      <span style={{ color: C.sub, width: 42 }}>{f.at}</span>
                      <span style={{ background: bg, color: fg, borderRadius: 6, padding: '1px 8px', fontSize: 12, whiteSpace: 'nowrap' }}>{label}</span>
                      <Photo src={f.photo_url} alt={f.name} />
                      <span style={{ flex: 1, minWidth: 0, overflow: 'hidden', textOverflow: 'ellipsis', whiteSpace: 'nowrap' }} title={f.name}>
                        {f.name}<span style={{ color: C.sub }}>（{f.sku}）</span>
                      </span>
                      <span style={{ whiteSpace: 'nowrap' }}>{f.qty}個</span>
                      <span style={{ width: 70, textAlign: 'right', color: f.kind === 'vine' ? C.sub : undefined }}>
                        {f.kind === 'vine' ? '¥0' : f.pending ? '確定前' : yen(f.price)}
                      </span>
                    </div>
                  )
                })}
              </div>
            </div>

            <div>
              <b style={{ fontSize: 15 }}>商品ごと（今日／いつもの1日）</b>
              <div className="card" style={{ padding: 0, marginTop: 6 }}>
                {!(d.rows || []).length && <div style={{ padding: 14, color: C.sub, fontSize: 13 }}>まだありません。</div>}
                {(d.rows || []).map((r, i) => {
                  const fl = FLAG[r.flag]
                  return (
                    <div key={r.sku} style={{ display: 'flex', gap: 10, alignItems: 'center', padding: '8px 12px',
                      borderTop: i ? `1px solid ${C.line}` : 'none', fontSize: 13 }}>
                      <Photo src={r.photo_url} alt={r.name || r.sku} />
                      <span style={{ flex: 1, minWidth: 0, overflow: 'hidden', textOverflow: 'ellipsis', whiteSpace: 'nowrap' }} title={r.name}>
                        {r.name || r.sku}<span style={{ color: C.sub }}>（{r.sku}）</span>
                      </span>
                      <span style={{ whiteSpace: 'nowrap' }}><b>{r.today}</b> ／ {r.usual}</span>
                      <span style={{ width: 70, textAlign: 'right', color: C.sub, whiteSpace: 'nowrap' }}>
                        {r.days_left != null ? `在庫${r.days_left}日` : ''}
                      </span>
                      <span style={{ width: 100, textAlign: 'right', color: fl?.[1], whiteSpace: 'nowrap' }}>{fl?.[0] || ''}</span>
                    </div>
                  )
                })}
              </div>
              <div style={{ fontSize: 11, color: C.sub, marginTop: 4 }}>
                いつもの1日＝直近14日のVineを除いた平均。「止まっている」は、いつも1日1個以上売れるのに、昼をすぎても0個のもの。
              </div>
            </div>
          </div>
        </>
      )}
    </div>
  )
}
