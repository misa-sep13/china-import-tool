import { useCallback, useEffect, useRef, useState } from 'react'
import api from '../api/client'
import { matchesQuery } from '../searchUtil'

/**
 * 状況確認シート。商品ごとに「いま誰の番か」と質問のやり取りを持つ。
 *
 * チャットワークだけでやり取りしていると話が流れてしまい、
 * 「これは誰の番なのか」「この質問は答えたのか」が分からなくなる。
 * 外注さんから一覧で見たいという声が出たので作った。
 *
 * 1行＝商品（SKU）1つ。Amazonも楽天も同じ並びに出す。
 * 外注さん用に、この一覧だけを見せる共有URLがある（WorkStatusPublicPage）。
 */

const C = {
  line: '#e5e7eb', sub: '#64748b', text: '#0f172a',
  good: '#16a34a', warn: '#b45309', bad: '#dc2626', key: '#2563eb',
}

// 誰の番か。一覧の主役なので、色ではっきり分ける。
// 名前ではなく役割で持つ（owner＝ゆな、staff＝外注さん）。
// 外注さんが交代しても保存済みのデータを直さなくて済む
const BALL_COLOR = {
  owner: { bg: '#fef2f2', fg: '#b91c1c' },  // ゆなが止めている
  staff: { bg: '#eff6ff', fg: '#1d4ed8' },  // 外注さんが動いている
  none:  { bg: '#f1f5f9', fg: '#475569' },  // 待ちなし
}

// 質問を書いた人の見せ方
const WHO_LABEL = { owner: 'ゆな', staff: '外注さん' }

const CHANNEL_LABEL = { amazon: 'Amazon', rakuten: '楽天' }

const td = { padding: '6px 8px', borderTop: `1px solid ${C.line}`, fontSize: 12,
  verticalAlign: 'top' }
const th = { padding: '6px 8px', textAlign: 'left', whiteSpace: 'nowrap',
  fontSize: 12, color: C.sub, background: '#f8fafc' }

/**
 * 1688のログイン認証番号の受け渡し。
 *
 * 1688はひと月ももたずにログインが切れる。認証番号はゆなさんの携帯に
 * 届くので、外注さんは自分では入れられない。これまではチャットワークで
 * 「ログインをお願いします」と頼み、ゆなさんが番号を書き、外注さんが
 * 読みに来ていた（2026年の半年で20回以上、ほぼ毎週）。
 *
 * 外注さんはボタンを押すだけ、ゆなさんは届いた番号を入れるだけにする。
 * 番号はその場限りなので、10分で画面から消す（古い番号を入れて
 * 「通らない」と往復するのを防ぐため）。
 */
function LoginCodePanel({ cfg, me }) {
  const [st, setSt] = useState(null)
  const [code, setCode] = useState('')
  const [busy, setBusy] = useState(false)
  const [err, setErr] = useState('')

  const load = useCallback(async () => {
    try {
      const r = await api.get('/work-status/login-code', cfg())
      setSt(r.data)
    } catch (e) {
      // 取れなくても一覧の邪魔はしない
    }
  }, [cfg])

  // 相手の操作が見えないと意味がないので、開いているあいだは見に行く。
  // 返ってくるのは小さなJSONひとつ
  useEffect(() => {
    load()
    const t = setInterval(load, 10000)
    return () => clearInterval(t)
  }, [load])

  const ask = async (site) => {
    setBusy(true); setErr('')
    try {
      const r = await api.post('/work-status/login-code/ask', { site }, cfg())
      setSt(r.data)
    } catch (e) {
      setErr(e?.response?.data?.detail || 'お願いできませんでした')
    }
    setBusy(false)
  }

  const put = async () => {
    const v = code.trim()
    if (!v) return
    setBusy(true); setErr('')
    try {
      const r = await api.post('/work-status/login-code', { code: v }, cfg())
      setSt(r.data)
      setCode('')
    } catch (e) {
      setErr(e?.response?.data?.detail || '入れられませんでした')
    }
    setBusy(false)
  }

  if (!st) return null
  const sites = st.sites || []
  const label = (sites.find(x => x.key === st.site) || {}).label || st.site
  const waiting = st.waiting

  return (
    <div style={{ border: `1px solid ${waiting ? '#fca5a5' : C.line}`,
      background: waiting ? '#fef2f2' : '#f8fafc',
      borderRadius: 8, padding: '8px 10px', marginBottom: 10,
      display: 'flex', gap: 10, alignItems: 'center', flexWrap: 'wrap' }}>
      <b style={{ fontSize: 12, color: C.text }}>🔑 ログイン認証番号</b>

      {/* 外注さん側。押すだけでゆなさんのLINEに飛ぶ */}
      {me === 'staff' && sites.map(x => (
        <button key={x.key} disabled={busy} onClick={() => ask(x.key)}
          style={{ padding: '4px 10px', fontSize: 12, borderRadius: 6,
            border: `1px solid ${C.line}`, background: '#fff',
            cursor: busy ? 'default' : 'pointer' }}>
          {x.label}をお願いする
        </button>
      ))}

      {waiting && (
        <span style={{ fontSize: 12, color: C.bad }}>
          {label}の番号をお願い中です
          {me === 'owner' && '（届いた番号を右に入れてください）'}
        </span>
      )}

      {/* ゆなさん側。携帯に届いた番号をここに入れる */}
      {me === 'owner' && (
        <span style={{ display: 'flex', gap: 6, alignItems: 'center' }}>
          <input value={code} onChange={e => setCode(e.target.value)}
            onKeyDown={e => { if (e.key === 'Enter') put() }}
            placeholder="届いた番号"
            style={{ padding: '4px 8px', border: `1px solid ${C.line}`,
              borderRadius: 6, fontSize: 13, width: 110 }} />
          <button disabled={busy || !code.trim()} onClick={put}
            style={{ padding: '4px 10px', fontSize: 12, borderRadius: 6,
              border: 'none', background: C.key, color: '#fff',
              cursor: busy ? 'default' : 'pointer' }}>
            渡す
          </button>
        </span>
      )}

      {/* 届いた番号。外注さんはこれを見てログインする */}
      {st.code && (
        <span style={{ fontSize: 15, fontWeight: 700, letterSpacing: 2,
          color: C.good, fontFamily: 'monospace' }}>
          {st.code}
        </span>
      )}
      {!st.code && !waiting && (
        <span style={{ fontSize: 12, color: C.sub }}>
          {me === 'staff' ? 'ログインが切れたら押してください'
            : 'いまお願いは来ていません'}
        </span>
      )}
      {st.stale && (
        <span style={{ fontSize: 11, color: C.sub }}>
          （前の番号は古いので消しました）
        </span>
      )}
      {err && <span style={{ fontSize: 12, color: C.bad }}>{err}</span>}
    </div>
  )
}


/**
 * 入れた数を1688の条件と照らす。合計・今の数で効く単価・注意を返す。
 * 段階価格と最低ロットは、同じ店で頼む合計（入数込み）で見る。
 */
export function qtyCheck(a, v, shop) {
  const out = { total: 0, price: null, next: null, warns: [] }
  if (!shop || !shop.kids) return out
  a.kids.forEach(k => {
    const sk = shop.kids[k.key || ''] || {}
    const n = Number((v[k.key || ''] || {}).qty) || 0
    const pcs = n * (sk.set_size || 1)
    if (!sk.other_shop) out.total += pcs
    if (n && sk.stock != null && pcs > sk.stock) {
      out.warns.push(`${k.label || '本体'}：在庫 ${Number(sk.stock).toLocaleString()}個に対して ${pcs.toLocaleString()}個です`)
    }
  })
  if (!out.total) return out
  if (shop.min_order > out.total) {
    out.warns.push(`最低 ${shop.min_order.toLocaleString()}個からの店です（今の合計 ${out.total.toLocaleString()}個）`)
  }
  ;(shop.tiers || []).forEach(([q, p]) => {
    if (out.total >= q) out.price = p
    else if (!out.next) out.next = [q, p]
  })
  return out
}

/**
 * 動画撮影をする色。選んであればそれ、無ければいちばん多く頼む色
 * （サーバーの qty_order.main_key と同じ決まり）。
 */
function videoKey(a, v, o) {
  if (o && o.video !== undefined) return o.video
  let best = null
  a.kids.forEach(k => {
    const n = Number((v[k.key || ''] || {}).qty) || 0
    if (n && (best === null || n > (Number((v[best] || {}).qty) || 0))) best = k.key || ''
  })
  return best
}

function ShopLine({ shop }) {
  if (!shop || !shop.url) return null
  return (
    <div style={{ fontSize: 12, color: C.text, marginBottom: 6 }}>
      {shop.error ? <span style={{ color: C.warn }}>{shop.error}</span> : (
        <>
          最低 {Number(shop.min_order).toLocaleString()}個から
          {!!(shop.tiers || []).length && '　' + shop.tiers
            .map(([q, p]) => `${q.toLocaleString()}個〜 ${p}元`).join('　')}
        </>
      )}
      　<a href={shop.url} target="_blank" rel="noreferrer">1688</a>
    </div>
  )
}

function QtyResult({ r }) {
  if (!r.total) return null
  return (
    <div style={{ fontSize: 12, margin: '4px 0' }}>
      合計 {r.total.toLocaleString()}個
      {r.price != null && `　単価 ${r.price}元　商品代 ${Math.round(r.total * r.price).toLocaleString()}元`}
      {r.next && <span style={{ color: C.sub }}>　（あと{(r.next[0] - r.total).toLocaleString()}個で{r.next[1]}元）</span>}
      {r.warns.map(w => <div key={w} style={{ color: C.bad }}>⚠ {w}</div>)}
    </div>
  )
}


/**
 * 「初回発注数とVINEの確認」に答える欄。ゆなさんの画面だけに出す。
 *
 * これまでは外注さんがチャットワークで聞き、ゆなさんが引用返信で数を
 * 書き、外注さんがそれを読んで発注画面に手で打っていた。
 * ここで答えると、その数でそのまま初回発注まで進む。
 * 商品マスタ登録がまだのもの・発注で止まったものも、ここに残して見せる。
 * 携帯から答えることが多いので、横に広げず縦に積む。
 */
function QtyAskPanel({ cfg }) {
  const [items, setItems] = useState([])
  const [probs, setProbs] = useState([])  // 登録待ち・止まったもの
  const [val, setVal] = useState({})     // {askId: {kidKey: {qty, vine}}}
  const [note, setNote] = useState({})
  const [opt, setOpt] = useState({})     // {askId: {video: 色|'-', open: true}} 初回だけのオプション
  const [busy, setBusy] = useState(0)
  const [err, setErr] = useState('')
  const [shops, setShops] = useState({})  // {askId: 1688の今の条件}
  const asked = useRef({})                // 条件を読みに行った質問（1回だけ）

  // 最低ロット・段階価格・在庫。1688を読むので、質問ごとに1回だけ取る
  useEffect(() => {
    items.forEach(a => {
      if (asked.current[a.id]) return
      asked.current[a.id] = true
      api.get(`/qty-asks/${a.id}/shop`, cfg())
        .then(r => setShops(s => ({ ...s, [a.id]: r.data || {} })))
        .catch(() => {})
    })
  }, [items, cfg])

  const load = useCallback(async () => {
    try {
      const [r, p] = await Promise.all([
        api.get('/qty-asks', cfg({ params: { open_only: 1 } })),
        api.get('/qty-asks', cfg({ params: { problems: 1 } })),
      ])
      setItems(r.data.items || [])
      setProbs(p.data.items || [])
    } catch (e) {
      // 取れなくても一覧の邪魔はしない
    }
  }, [cfg])

  useEffect(() => {
    load()
    const t = setInterval(load, 30000)
    return () => clearInterval(t)
  }, [load])

  const setKid = (id, key, patch) => setVal(v => ({
    ...v, [id]: { ...(v[id] || {}), [key]: { ...((v[id] || {})[key] || {}), ...patch } },
  }))

  const send = async (a) => {
    // 答えるとそのまま発注される。お金が動くので、数を並べて確かめる
    const v = val[a.id] || {}
    const check = qtyCheck(a, v, shops[a.id]).warns
    const lines = a.kids.map(k => {
      const c = v[k.key || ''] || {}
      const o = opt[a.id] || {}
      const done = (a.done || {})[k.key || '']
      if (done) return `・${k.label || '本体'}　発注済み（${done.qty}個）なので頼まない`
      return `・${k.label || '本体'}　${c.qty ? c.qty + '個' : '0個（頼まない）'}${c.vine ? '・VINE' : ''}`
        + (c.qty && c.vine && o.open !== false ? '・全量開封検品' : '')
        + (c.qty && videoKey(a, v, o) === (k.key || '') ? '・動画撮影' : '')
    })
    if (!window.confirm(`${a.sku || ''} ${a.name}\n${lines.join('\n')}\n\n`
      + (check.length ? '⚠ ' + check.join('\n⚠ ') + '\n\n' : '')
      + 'この数でタオタロウへ初回発注します。よろしいですか？\n'
      + '（商品マスタ登録がまだなら、済んだ時点で発注されます）')) return
    setBusy(a.id); setErr('')
    try {
      await api.post(`/qty-asks/${a.id}/answer`,
        { answers: v, note: note[a.id] || '',
          video: videoKey(a, v, opt[a.id]) ?? '-',
          open_check: (opt[a.id] || {}).open !== false }, cfg())
      setItems(xs => xs.filter(x => x.id !== a.id))
      setTimeout(load, 4000)   // 発注の結果（待ち・止まった）を拾い直す
    } catch (e) {
      setErr(e?.response?.data?.detail || '答えを送れませんでした')
    }
    setBusy(0)
  }

  const drop = async (a) => {
    if (!window.confirm(`${a.sku || a.name} の質問を取り下げます。よろしいですか？`)) return
    try {
      await api.post(`/qty-asks/${a.id}/cancel`, {}, cfg())
      setItems(xs => xs.filter(x => x.id !== a.id))
    } catch (e) {
      setErr(e?.response?.data?.detail || '取り下げられませんでした')
    }
  }

  if (!items.length && !probs.length) return null
  return (
    <>
    {!!probs.length && (
      <div style={{ border: '1px solid #fcd34d', background: '#fffbeb',
        borderRadius: 8, padding: '8px 10px', marginBottom: 10 }}>
        <b style={{ fontSize: 13, color: C.text }}>⏳ 初回発注がまだのもの（{probs.length}件）</b>
        {probs.map(a => (
          <div key={a.id} style={{ fontSize: 12, marginTop: 6, background: '#fff',
            border: `1px solid ${C.line}`, borderRadius: 6, padding: 6 }}>
            <b>{a.sku} {a.name}</b>
            <span style={{ marginLeft: 6, color: a.order_state === 'stopped' ? C.bad : C.warn }}>
              {a.order_state === 'stopped' ? '止まりました' : '登録待ち（済んだら自動で発注）'}
            </span>
            <div style={{ color: C.sub, marginTop: 2 }}>{a.order_note}</div>
            <button onClick={() => drop(a)} style={{ marginTop: 4, padding: '2px 8px',
              fontSize: 11, borderRadius: 6, border: `1px solid ${C.line}`, background: '#fff' }}>
              {a.order_state === 'stopped' ? '片付ける（発注画面で頼んだ）' : '取り下げ'}
            </button>
          </div>
        ))}
      </div>
    )}
    {!!items.length && (
    <div style={{ border: '1px solid #fca5a5', background: '#fef2f2',
      borderRadius: 8, padding: '8px 10px', marginBottom: 10 }}>
      <b style={{ fontSize: 13, color: C.text }}>
        ❓ 初回発注数とVINEの確認（{items.length}件）
      </b>
      <div style={{ fontSize: 11, color: C.sub, marginBottom: 6 }}>
        答えるとその数でそのまま初回発注されます
      </div>
      {items.map(a => (
        <div key={a.id} style={{ background: '#fff', border: `1px solid ${C.line}`,
          borderRadius: 6, padding: 8, marginBottom: 8 }}>
          <div style={{ fontSize: 13, fontWeight: 700, color: C.text }}>
            {a.sku && <span style={{ marginRight: 6 }}>{a.sku}</span>}{a.name}
          </div>
          <div style={{ fontSize: 12, color: C.sub, margin: '2px 0 6px' }}>
            {a.price ? `売価 ${Number(a.price).toLocaleString()}円` : ''}
            {a.unit ? `　1688単価 ${a.unit}元` : ''}
            {a.asin && (<>　<a href={`https://www.amazon.co.jp/dp/${a.asin}`}
              target="_blank" rel="noreferrer">競合</a></>)}
          </div>
          <ShopLine shop={shops[a.id]} />
          {a.kids.map(k => {
            const sk = ((shops[a.id] || {}).kids || {})[k.key || '']
            const cur = ((val[a.id] || {})[k.key || '']) || {}
            return (
              <div key={k.key || '_'} style={{ display: 'flex', gap: 8,
                alignItems: 'center', flexWrap: 'wrap', marginBottom: 4 }}>
                <span style={{ fontSize: 12, minWidth: 90 }}>
                  {k.label || '本体'}
                  {k.cn && <span style={{ color: C.sub }}>（{k.cn}）</span>}
                </span>
                {(a.done || {})[k.key || ''] ? (
                  <span style={{ fontSize: 12, color: C.sub }}>
                    ✅ 発注済み {a.done[k.key || ''].qty}個（{a.done[k.key || ''].day}・{a.done[k.key || ''].where}）
                  </span>
                ) : (<>
                <input type="number" inputMode="numeric" min="0" placeholder="初回"
                  value={cur.qty ?? ''}
                  onChange={e => setKid(a.id, k.key || '', { qty: e.target.value })}
                  style={{ width: 70, padding: '4px 6px', fontSize: 14,
                    border: `1px solid ${C.line}`, borderRadius: 6 }} />
                <span style={{ fontSize: 12 }}>個</span>
                <label style={{ fontSize: 12, display: 'flex', alignItems: 'center', gap: 3 }}>
                  <input type="checkbox" checked={!!cur.vine}
                    onChange={e => setKid(a.id, k.key || '', { vine: e.target.checked })} />
                  VINE
                </label>
                {sk && (
                  <span style={{ fontSize: 11, color: sk.found ? C.sub : C.warn }}>
                    {!sk.found ? '在庫は確認できません（中国語名が選択肢に当たりません）'
                      : `在庫 ${sk.stock == null ? '不明' : Number(sk.stock).toLocaleString()}`}
                    {sk.set_size > 1 ? `・1商品に${sk.set_size}個入り` : ''}
                  </span>
                )}
                </>)}
              </div>
            )
          })}
          <QtyResult r={qtyCheck(a, val[a.id] || {}, shops[a.id])} />
          {/* 初回だけのオプション。商品マスタには残らない */}
          <div style={{ display: 'flex', gap: '6px 14px', flexWrap: 'wrap', alignItems: 'center',
            fontSize: 12, margin: '4px 0' }}>
            <span style={{ color: C.sub }}>初回だけ</span>
            <label>🎥 動画撮影{' '}
              <select value={videoKey(a, val[a.id] || {}, opt[a.id]) ?? '-'}
                onChange={e => setOpt(o => ({ ...o, [a.id]: { ...(o[a.id] || {}), video: e.target.value } }))}
                style={{ padding: '3px 6px', borderRadius: 6, border: `1px solid ${C.line}` }}>
                <option value="-">頼まない</option>
                {a.kids.filter(k => !(a.done || {})[k.key || '']).map(k => (
                  <option key={k.key || '_'} value={k.key || ''}>{k.label || '本体'}</option>
                ))}
              </select>
            </label>
            <label style={{ display: 'flex', alignItems: 'center', gap: 4 }}>
              <input type="checkbox" checked={(opt[a.id] || {}).open !== false}
                onChange={e => setOpt(o => ({ ...o, [a.id]: { ...(o[a.id] || {}), open: e.target.checked } }))} />
              VINEの色を全量開封検品
            </label>
          </div>
          <input value={note[a.id] || ''} placeholder="タオタロウへの備考（任意）例：圧縮して3.3cm以下に"
            onChange={e => setNote(n => ({ ...n, [a.id]: e.target.value }))}
            style={{ width: '100%', boxSizing: 'border-box', padding: '4px 8px',
              fontSize: 12, border: `1px solid ${C.line}`, borderRadius: 6,
              margin: '4px 0 6px' }} />
          <div style={{ display: 'flex', gap: 8 }}>
            <button disabled={busy === a.id} onClick={() => send(a)}
              style={{ padding: '5px 14px', fontSize: 13, borderRadius: 6,
                border: 'none', background: C.key, color: '#fff' }}>
              答えて発注する
            </button>
            <button onClick={() => drop(a)}
              style={{ padding: '5px 10px', fontSize: 12, borderRadius: 6,
                border: `1px solid ${C.line}`, background: '#fff', color: C.sub }}>
              取り下げ
            </button>
          </div>
        </div>
      ))}
      {err && <div style={{ fontSize: 12, color: C.bad }}>{err}</div>}
    </div>
    )}
    </>
  )
}


export default function WorkStatusPage({ share = '', me = 'owner' }) {
  const [rows, setRows] = useState([])
  const [balls, setBalls] = useState([])
  const [includeDone, setIncludeDone] = useState(false)
  // 完了したものだけを見る。終わった分をまとめて振り返るときに使う
  const [onlyDone, setOnlyDone] = useState(false)
  const [steps, setSteps] = useState([])
  const [extraSteps, setExtraSteps] = useState([])
  const [q, setQ] = useState('')
  const [onlyMine, setOnlyMine] = useState(false)
  const [err, setErr] = useState('')
  const [open, setOpen] = useState({})       // 質問欄を開いている行
  const [draft, setDraft] = useState({})     // 書きかけの質問
  const [ans, setAns] = useState({})         // 書きかけの答え
  const [adding, setAdding] = useState(false)
  const [form, setForm] = useState({ sku: '', name: '', memo: '', taotaro_oid: '', channel: 'amazon' })

  // 共有URLで開いているときは合言葉を毎回付ける。
  // ログインしていないので、これが唯一の通行証になる
  const cfg = useCallback((extra = {}) => (
    share ? { ...extra, params: { ...(extra.params || {}), share },
      headers: { ...(extra.headers || {}), 'x-work-share': share } } : extra
  ), [share])

  const load = useCallback(async () => {
    setErr('')
    try {
      const r = await api.get('/work-status', cfg({ params: {
        include_done: includeDone ? 1 : 0,
        only_done: onlyDone ? 1 : 0,
      } }))
      setRows(r.data.items || [])
      setSteps(r.data.steps || [])
      setExtraSteps(r.data.extra_steps || [])
      setBalls(r.data.balls || [])
    } catch (e) {
      setErr(e?.response?.data?.detail || '読み込めませんでした')
    }
  }, [cfg, includeDone, onlyDone])

  useEffect(() => { load() }, [load])

  const patch = async (id, body) => {
    try {
      const r = await api.patch(`/work-status/${id}`, body, cfg())
      setRows(rs => rs.map(x => (x.id === id ? r.data : x)))
    } catch (e) {
      setErr(e?.response?.data?.detail || '保存できませんでした')
    }
  }

  const ask = async (id) => {
    const body = (draft[id] || '').trim()
    if (!body) return
    try {
      const r = await api.post(`/work-status/${id}/notes`,
        { who: me, body }, cfg())
      setRows(rs => rs.map(x => (x.id === id ? r.data : x)))
      setDraft(d => ({ ...d, [id]: '' }))
    } catch (e) {
      setErr(e?.response?.data?.detail || '送れませんでした')
    }
  }

  // やり取りを消す。テストや書き間違いが残ると、答えの要る質問が埋もれる
  const removeNote = async (id, noteId) => {
    if (!window.confirm('このやり取りを消します。よろしいですか？')) return
    try {
      const r = await api.delete(`/work-status/${id}/notes/${noteId}`, cfg())
      setRows(rs => rs.map(x => (x.id === id ? r.data : x)))
    } catch (e) {
      setErr(e?.response?.data?.detail || '消せませんでした')
    }
  }

  const reply = async (id, noteId) => {
    const answer = (ans[noteId] || '').trim()
    if (!answer) return
    try {
      const r = await api.patch(`/work-status/${id}/notes/${noteId}`,
        { answer }, cfg())
      setRows(rs => rs.map(x => (x.id === id ? r.data : x)))
      setAns(a => ({ ...a, [noteId]: '' }))
    } catch (e) {
      setErr(e?.response?.data?.detail || '送れませんでした')
    }
  }

  const add = async () => {
    if (!form.sku.trim() && !form.name.trim()) return
    try {
      await api.post('/work-status', form, cfg())
      setForm({ sku: '', name: '', memo: '', taotaro_oid: '', channel: 'amazon' })
      setAdding(false)
      load()
    } catch (e) {
      setErr(e?.response?.data?.detail || '追加できませんでした')
    }
  }

  const del = async (id) => {
    if (!window.confirm('この行を消します。よろしいですか？')) return
    try {
      await api.delete(`/work-status/${id}`, cfg())
      setRows(rs => rs.filter(x => x.id !== id))
    } catch (e) {
      setErr(e?.response?.data?.detail || '消せませんでした')
    }
  }

  const shown = rows.filter(r => {
    if (onlyMine && r.ball !== me) return false
    if (!q.trim()) return true
    return matchesQuery(q, [r.sku, r.name, r.memo, r.taotaro_oid])
  })

  // 自分の番のものが何件あるか。まずここを見てもらう
  const mine = rows.filter(r => r.ball === me).length
  const openQ = rows.reduce((a, r) => a + (r.open_count || 0), 0)

  return (
    <div>
      {/* 1688のログインが切れたときの受け渡し。チャットワークを
          行き来しなくて済むように、一覧の上に置く */}
      <div className="wk-act">
      <LoginCodePanel cfg={cfg} me={me} />
      {/* 答えるのはゆなさんだけ。外注さんの画面には出さない */}
      {me === 'owner' && <QtyAskPanel cfg={cfg} />}
      </div>
      <div style={{ display: 'flex', gap: 10, alignItems: 'center',
        flexWrap: 'wrap', marginBottom: 10 }}>
        <input value={q} onChange={e => setQ(e.target.value)}
          placeholder="SKU・商品名で絞り込み"
          style={{ padding: '6px 10px', border: `1px solid ${C.line}`,
            borderRadius: 6, fontSize: 13, width: 220 }} />
        <label style={{ fontSize: 12, color: C.sub, display: 'flex',
          alignItems: 'center', gap: 4 }}>
          <input type="checkbox" checked={onlyMine}
            onChange={e => setOnlyMine(e.target.checked)} />
          自分の番だけ（{mine}件）
        </label>
        <label style={{ fontSize: 12, color: C.sub, display: 'flex',
          alignItems: 'center', gap: 4 }}>
          <input type="checkbox" checked={includeDone} disabled={onlyDone}
            onChange={e => setIncludeDone(e.target.checked)} />
          完了も出す
        </label>
        <label style={{ fontSize: 12, color: C.sub, display: 'flex',
          alignItems: 'center', gap: 4 }}>
          <input type="checkbox" checked={onlyDone}
            onChange={e => setOnlyDone(e.target.checked)} />
          完了だけ出す
        </label>
        {openQ > 0 && (
          <span style={{ fontSize: 12, color: C.bad, fontWeight: 600 }}>
            答え待ちの質問 {openQ}件
          </span>
        )}
        {(
          <button onClick={() => setAdding(v => !v)}
            style={{ marginLeft: 'auto', padding: '6px 12px', fontSize: 12,
              border: `1px solid ${C.key}`, background: '#fff', color: C.key,
              borderRadius: 6, cursor: 'pointer' }}>
            ＋ 追加
          </button>
        )}
      </div>

      {err && <div style={{ color: C.bad, fontSize: 12, marginBottom: 8 }}>{err}</div>}

      {adding && (
        <div style={{ display: 'flex', gap: 6, marginBottom: 10,
          padding: 10, background: '#f8fafc', borderRadius: 6 }}>
          <select value={form.channel}
            onChange={e => setForm(f => ({ ...f, channel: e.target.value }))}
            style={{ fontSize: 12, padding: '5px 8px' }}>
            <option value="amazon">Amazon</option>
            <option value="rakuten">楽天</option>
          </select>
          <input value={form.sku} placeholder="SKU"
            onChange={e => setForm(f => ({ ...f, sku: e.target.value }))}
            style={{ fontSize: 12, padding: '5px 8px', width: 120 }} />
          <input value={form.name} placeholder="商品名"
            onChange={e => setForm(f => ({ ...f, name: e.target.value }))}
            style={{ fontSize: 12, padding: '5px 8px', flex: 1 }} />
          <input value={form.taotaro_oid || ''} placeholder="注文ID"
            onChange={e => setForm(f => ({ ...f, taotaro_oid: e.target.value }))}
            style={{ fontSize: 12, padding: '5px 8px', width: 110 }} />
          <input value={form.memo || ''} placeholder="メモ（在庫切れ・リンク変更など）"
            onChange={e => setForm(f => ({ ...f, memo: e.target.value }))}
            style={{ fontSize: 12, padding: '5px 8px', flex: 1 }} />
          <button onClick={add}
            style={{ fontSize: 12, padding: '5px 14px', border: 'none',
              background: C.key, color: '#fff', borderRadius: 6,
              cursor: 'pointer' }}>追加</button>
        </div>
      )}

      <table style={{ width: '100%', borderCollapse: 'collapse',
        background: '#fff', border: `1px solid ${C.line}` }}>
        <thead>
          <tr>
            <th style={th}>登録日</th>
            <th style={th}>店</th>
            <th style={th}>SKU</th>
            <th style={th}>商品名</th>
            <th style={th}>注文ID</th>
            <th style={th}>いま誰の番</th>
            <th style={th}>工程（左の3つで完了）</th>
            <th style={th}>メモ</th>
            <th style={th}>質問</th>
            {!share && <th style={th}></th>}
          </tr>
        </thead>
        <tbody>
          {shown.map(r => {
            const bc = BALL_COLOR[r.ball] || BALL_COLOR.none
            const isOpen = !!open[r.id]
            return [
              <tr key={r.id}>
                {/* いつ載せた行かが分かるように。古いまま止まっているものを見つける手がかり */}
                <td style={{ ...td, color: C.sub, whiteSpace: 'nowrap' }}>
                  {(r.created_at || '').slice(0, 10).replace(/-/g, '/')}
                </td>
                <td style={{ ...td, color: C.sub, whiteSpace: 'nowrap' }}>
                  {CHANNEL_LABEL[r.channel] || r.channel}
                </td>
                {/* 新しく足した行はSKUが入らないことがあるので、
                    あとから埋められるようにしてある（外注さんの画面でも） */}
                <td style={{ ...td, fontWeight: 600, whiteSpace: 'nowrap' }}>
                  <input defaultValue={r.sku || ''} placeholder="SKU"
                    onBlur={e => {
                      const v = e.target.value.trim()
                      if (v !== (r.sku || '')) patch(r.id, { sku: v })
                    }}
                    style={{ width: 90, fontSize: 12, padding: '2px 4px',
                      fontWeight: 600 }} />
                </td>
                <td style={td}>
                  <input defaultValue={r.name || ''} placeholder="商品名"
                    onBlur={e => {
                      const v = e.target.value.trim()
                      if (v !== (r.name || '')) patch(r.id, { name: v })
                    }}
                    style={{ width: '100%', fontSize: 12, padding: '2px 4px' }} />
                </td>
                {/* タオタロウの注文ID。初回発注で画像と違うものが来たり、
                    仕入先を変えたりするので、どの注文の話かを押さえる */}
                <td style={td}>
                  <input defaultValue={r.taotaro_oid || ''} placeholder="注文ID"
                    title="タオタロウの注文ID（複数あればカンマ区切り）"
                    onBlur={e => {
                      const v = e.target.value.trim()
                      if (v !== (r.taotaro_oid || '')) patch(r.id, { taotaro_oid: v })
                    }}
                    style={{ width: 110, fontSize: 12, padding: '2px 4px',
                      fontFamily: 'monospace' }} />
                </td>
                <td style={td}>
                  <select value={r.ball}
                    onChange={e => patch(r.id, { ball: e.target.value })}
                    style={{ fontSize: 12, padding: '3px 6px', border: 'none',
                      borderRadius: 4, fontWeight: 600,
                      background: bc.bg, color: bc.fg, cursor: 'pointer' }}>
                    {balls.map(b => (
                      <option key={b.key} value={b.key}>{b.label}</option>
                    ))}
                  </select>
                </td>
                {/* 3つそろったら完了。プルダウンだと「発注は済んだが
                    画像はまだ」という途中を表せなかった */}
                <td style={td}>
                  <div style={{ display: 'flex', gap: 10, flexWrap: 'wrap',
                    alignItems: 'center' }}>
                    {steps.map(st => (
                      <label key={st.key} style={{ fontSize: 12,
                        display: 'flex', alignItems: 'center', gap: 3,
                        cursor: 'pointer',
                        color: r[st.key] ? C.text : C.sub }}>
                        <input type="checkbox" checked={!!r[st.key]}
                          onChange={e => patch(r.id,
                            { [st.key]: e.target.checked })}
                          style={{ width: 'auto', margin: 0 }} />
                        {st.label}
                      </label>
                    ))}
                    {/* 完了の条件には入れない。問い合わせの要らない商品が
                        いつまでも完了にならなくなるため */}
                    {extraSteps.map(st => (
                      <label key={st.key} title="発注後にタオタロウへ問い合わせたり、確認してもらったとき"
                        style={{ fontSize: 12, display: 'flex',
                          alignItems: 'center', gap: 3, cursor: 'pointer',
                          paddingLeft: 8, borderLeft: `1px solid ${C.line}`,
                          color: r[st.key] ? C.text : C.sub }}>
                        <input type="checkbox" checked={!!r[st.key]}
                          onChange={e => patch(r.id,
                            { [st.key]: e.target.checked })}
                          style={{ width: 'auto', margin: 0 }} />
                        {st.label}
                      </label>
                    ))}
                    {r.done && (
                      <span style={{ fontSize: 11, fontWeight: 700,
                        color: '#166534', background: '#f0fdf4',
                        border: '1px solid #bbf7d0', borderRadius: 4,
                        padding: '1px 6px' }}>完了</span>
                    )}
                  </div>
                </td>
                <td style={td}>
                  <input defaultValue={r.memo}
                    onBlur={e => {
                      if (e.target.value !== r.memo) patch(r.id, { memo: e.target.value })
                    }}
                    placeholder="申し送り"
                    style={{ fontSize: 12, padding: '3px 6px', width: '100%',
                      border: `1px solid ${C.line}`, borderRadius: 4 }} />
                </td>
                {/* 3通りで見分ける。答え待ちは赤、やり取りが残っているものは青、
                    何も無いものは薄く。0件と1件が同じ見た目だと見落とす */}
                <td style={{ ...td, whiteSpace: 'nowrap' }}>
                  {(() => {
                    const has = r.notes.length > 0
                    const c = r.open_count
                      ? { bd: C.bad, bg: '#fef2f2', fg: C.bad }
                      : has
                        ? { bd: '#bfdbfe', bg: '#eff6ff', fg: C.key }
                        : { bd: C.line, bg: '#fff', fg: '#94a3b8' }
                    return (
                      <button onClick={() => setOpen(o => ({ ...o, [r.id]: !o[r.id] }))}
                        style={{ fontSize: 12, padding: '3px 10px',
                          border: `1px solid ${c.bd}`, background: c.bg,
                          color: c.fg, borderRadius: 4, cursor: 'pointer',
                          fontWeight: has || r.open_count ? 700 : 400 }}>
                        {r.open_count
                          ? `未回答 ${r.open_count}`
                          : `やり取り ${r.notes.length}`}
                      </button>
                    )
                  })()}
                </td>
                {!share && (
                  <td style={td}>
                    <button onClick={() => del(r.id)}
                      style={{ fontSize: 11, padding: '3px 8px', border: 'none',
                        background: 'none', color: C.sub, cursor: 'pointer' }}>
                      削除
                    </button>
                  </td>
                )}
              </tr>,
              isOpen && (
                <tr key={`${r.id}-notes`}>
                  <td colSpan={share ? 9 : 10}
                    style={{ ...td, background: '#f8fafc' }}>
                    {r.notes.map(n => (
                      <div key={n.id} style={{ marginBottom: 8, paddingBottom: 8,
                        borderBottom: `1px solid ${C.line}` }}>
                        <div style={{ fontSize: 12, color: C.text,
                          display: 'flex', alignItems: 'flex-start', gap: 6 }}>
                          <span style={{ flex: 1 }}>
                            <b style={{ color: n.who === 'staff' ? C.key : C.warn }}>
                              {WHO_LABEL[n.who] || n.who}
                            </b>
                            ：{n.body}
                          </span>
                          {!share && (
                            <button onClick={() => removeNote(r.id, n.id)}
                              title="このやり取りを消す"
                              style={{ fontSize: 11, color: C.bad,
                                background: 'none', border: 'none',
                                cursor: 'pointer', padding: 0 }}>削除</button>
                          )}
                        </div>
                        {n.answer ? (
                          <div style={{ fontSize: 12, color: C.good,
                            marginTop: 3, paddingLeft: 14 }}>
                            → {n.answer}
                          </div>
                        ) : (
                          <div style={{ display: 'flex', gap: 6, marginTop: 4,
                            paddingLeft: 14 }}>
                            <input value={ans[n.id] || ''}
                              onChange={e => setAns(a => ({ ...a, [n.id]: e.target.value }))}
                              onKeyDown={e => { if (e.key === 'Enter') reply(r.id, n.id) }}
                              placeholder="答えを書く"
                              style={{ fontSize: 12, padding: '4px 8px', flex: 1,
                                border: `1px solid ${C.line}`, borderRadius: 4 }} />
                            <button onClick={() => reply(r.id, n.id)}
                              style={{ fontSize: 12, padding: '4px 12px',
                                border: 'none', background: C.good, color: '#fff',
                                borderRadius: 4, cursor: 'pointer' }}>答える</button>
                          </div>
                        )}
                      </div>
                    ))}
                    <div style={{ display: 'flex', gap: 6 }}>
                      <input value={draft[r.id] || ''}
                        onChange={e => setDraft(d => ({ ...d, [r.id]: e.target.value }))}
                        onKeyDown={e => { if (e.key === 'Enter') ask(r.id) }}
                        placeholder="質問・連絡を書く（送ると相手の番になり、チャットワークにも知らせが飛びます）"
                        style={{ fontSize: 12, padding: '5px 8px', flex: 1,
                          border: `1px solid ${C.line}`, borderRadius: 4 }} />
                      <button onClick={() => ask(r.id)}
                        style={{ fontSize: 12, padding: '5px 14px', border: 'none',
                          background: C.key, color: '#fff', borderRadius: 4,
                          cursor: 'pointer' }}>送る</button>
                    </div>
                  </td>
                </tr>
              ),
            ]
          })}
          {!shown.length && (
            <tr><td colSpan={share ? 9 : 10}
              style={{ ...td, color: C.sub, textAlign: 'center', padding: 24 }}>
              {rows.length ? '絞り込みに合うものがありません' : 'まだ1件もありません'}
            </td></tr>
          )}
        </tbody>
      </table>
    </div>
  )
}
