import { useEffect, useState } from 'react'
import { createPortal } from 'react-dom'
import api from '../api/client'

/**
 * タオタロウへ直接発注する確認画面。
 *
 * これまではExcelを作って管理画面へ手で上げていた。APIで直接発注できる
 * ようになったが、「どの色・どのサイズを買うか」を機械が決めることになる。
 * 違う色が届いても取り返しがつかないので、送る前に必ずここで目視する。
 *
 * ・一度確かめた組み合わせは商品マスタに覚え、次から自動で入る
 * ・決められなかったものはプルダウンで選ぶまで送らない
 * ・検品オプションは注文作成時にしか指定できないため、ここで確定させる
 */

const C = {
  line: '#e5e7eb', sub: '#64748b', text: '#0f172a',
  good: '#16a34a', warn: '#b45309', bad: '#dc2626', key: '#2563eb',
}

// アプリ共通のCSSが input, select, textarea に width:100% を当てている。
// チェックボックスがそのままだと行いっぱいに広がって本文を潰すので、
// この画面のチェックボックスだけ幅を戻す
const check = { width: 'auto', flex: '0 0 auto', margin: 0 }

// 1件の発注を何回かに分けるときに、備考の後ろへ足す印。
// タオタロウは同じ中身の注文を1つにまとめてしまうので、
// 別々の注文として扱ってもらうには備考を変えるしかない
const SPLIT_MARK = ['①', '②', '③', '④', '⑤', '⑥', '⑦', '⑧', '⑨', '⑩']
const mark = (i) => SPLIT_MARK[i] || `(${i + 1})`

// 「200個を50個ずつ」を、送る形（50が4行）に開く。
// 分けないときは1行のまま返す
function splitRow(r) {
  const total = Number(r.qty) || 0
  const every = Number(r.splitEvery) || 0
  if (!every || every <= 0 || every >= total) return [{ ...r, splitNote: '' }]
  const out = []
  let left = total
  const times = Math.ceil(total / every)
  for (let i = 0; i < times; i++) {
    const q = Math.min(every, left)
    left -= q
    out.push({
      ...r,
      qty: q,
      // 備考が空でも印だけは入れる。何も書かないと合算される
      remark: [r.remark, `${mark(i)} ${i + 1}/${times}`].filter(Boolean).join(' '),
      splitNote: `${i + 1}/${times}`,
    })
  }
  return out
}

// 仕様書「検品オプション」より。var8/9/11/12 は使わない
const INSPECT = [
  ['var1', 'アパレル検品'],
  ['var10', '全量開封検品'],
  ['var2', 'OPP袋交換'],
  ['var3', '織ネーム取り外し'],
  ['var4', '織ネーム縫い付け'],
  ['var5', '下げ札取り付け'],
  ['var6', '下げ札取り外し'],
]

// 動画撮影のオプションはAPIにも仕様書にも無い。現場スタッフが読む
// 「その他のご要望」に定型文を入れて頼む。新商品の商品紹介動画に
// そのまま使える品質のものが欲しい、という用途なのでそこまで書く
const VIDEO_REQ = '動画撮影をお願いします。開封・全体・動作等が分かるもので商品紹介動画として使えるレベルのもの'

export default function TaotaroOrderModal({
  items, onClose, onDone,
  // 叩く先。楽天とAmazonで置き場所が違うだけで、中身も画面も同じ
  previewUrl = '/taotaro/order-preview',
  submitUrl = '/taotaro/order-submit',
}) {
  const [rows, setRows] = useState(null)
  const [busy, setBusy] = useState(true)
  const [err, setErr] = useState('')
  const [sending, setSending] = useState(false)
  const [result, setResult] = useState(null)
  // 下調べのやり直し回数。通信が一瞬切れただけでも下調べは落ちるが、
  // そこで閉じさせると画面の行の選び直しからやり直しになる。
  // 選んだ状態のまま、この画面の中で引き直せるようにしておく
  const [retry, setRetry] = useState(0)

  // 開いたらすぐ下調べ。価格と在庫はキャッシュされるので、
  // 発注の直前に取り直すよう仕様書で勧められている
  useEffect(() => {
    let alive = true
    const run = async () => {
      setBusy(true); setErr('')
      try {
        const r = await api.post(previewUrl, {
          items: items.map(it => ({
            sku: it.sku, qty: it.qty, buy_url: it.buy_url || '',
            name: it.name || '', color: it.color || '',
            size: it.size || '', spec: it.spec || '',
            // 船便・航空便を分けて頼むので、どちらの便かも渡す
            shipping: it.shipping || '',
          })),
        })
        if (!alive) return
        // Amazonの発注画面から来たものは、全部FBA行き。ASINの有無では
        // 決めない。付属品（a017_hook・a021_squeezer）は自分のASINを
        // 持たないので、ASINで決めると本体だけFBA、フックは普通の荷物、
        // という形になってしまう。自宅へ送るときは外せる
        const toFba = !/rakuten/.test(submitUrl)
        setRows(r.data.items.map(x => ({
          ...x,
          skuId: (x.chosen && x.chosen.sku_id) || '',
          // 商品マスタの備考をそのまま入れておく。「ケースのみ購入」など、
          // 現場に伝えないと違うものが届く指示が書かれている。
          // FBA行きはまだAPIで指定できないので、そのお願いも足しておく
          // （毎回手で書くと、書き忘れた便が普通の配送で来てしまう）
          // FBA納品。Amazon（ASINあり）は既定で入れるが、外せるようにする。
          // 一時的に自宅へ送ってもらう、ということがあるため
          // 付属品は本体に合わせる。本体がAmazon行きなら付属品もFBA
          fba: toFba,
          // 航空便の行だけ「航空便用」を備考の先頭に入れる。
          // 船便は既定の送り方なので、わざわざ書くと全行に付いてしまい、
          // 「ケースのみ購入」のような本当に伝えたい指示が埋もれる。
          // どちらの便かは配送依頼の備考でも伝わる（services/taotaro.py の
          // create_send_order）が、航空便は急ぎの指定なので念を押しておく
          remark: [
            x.shipping === 'air' ? '航空便用' : '',
            x.note || '',
          ].filter(Boolean).join(' / '),
          inspect: x.inspect || {},
          // 「その他」は、タオタロウの画面と同じくチェックを入れてから書く形。
          // 商品マスタに覚えた文章があるなら、最初から入れた状態で開く
          otherOn: !!((x.inspect || {}).var7 || '').trim(),
          rememberInspect: false,
          // 最近頼んだ商品は、「追加で頼む」にチェックを入れるまで送らない
          again: false,
          send: x.ok,
          // 開いたときの数。数を変えたあと、発注済みに残す販売単位の数を
          // 割り戻すのに使う（2個セットなら、ここでの数は個数になっている）
          qty0: x.qty, originQty0: x.origin_qty,
        })))
      } catch (e) {
        if (alive) setErr(e.response?.data?.detail || e.message)
      } finally {
        if (alive) setBusy(false)
      }
    }
    run()
    return () => { alive = false }
  }, [items, previewUrl, submitUrl, retry])

  const patch = (i, v) => setRows(rs => rs.map((r, n) => n === i ? { ...r, ...v } : r))

  // 色・サイズと数から、送れるかどうかを決め直す。
  // 最小発注数や在庫で弾かれた行を、この画面で数を変えて通せるようにする
  const recheck = (r, skuId, qty) => {
    const s = (r.skus || []).find(x => x.sku_id === skuId)
    let bad = ''
    if (!s) bad = '選んでください'
    else if (!(qty > 0)) bad = '数を入れてください'
    else if (s.stock != null && qty > s.stock) bad = `在庫 ${s.stock} 個を超えています`
    return { skuId, qty, chosen: s || null, error: bad, ok: !bad }
  }

  // SKUを選び直したら、在庫と最小発注数をその場で見直す
  const pickSku = (i, skuId) => {
    setRows(rs => rs.map((r, n) => {
      if (n !== i) return r
      const v = recheck(r, skuId, r.qty)
      return { ...r, ...v, send: v.ok }
    }))
  }

  // 数を変えたら同じく見直す。弾かれていた行が通るようになったら、
  // 送る側にチェックを入れる（入れ忘れて送られないのを防ぐ）
  const changeQty = (i, qty) => {
    setRows(rs => rs.map((r, n) => {
      if (n !== i) return r
      const v = recheck(r, r.skuId, qty)
      // 発注済みには販売単位の数で残る。開いたときの数と販売単位の数の比で
      // 割り戻す（2個セット30セット＝60個 を 80個にしたら 40セット）。
      // 付属品・部材の行は本体の数とは別物なので触らない。最小発注数に
      // 合わせて付属品を増やしても、売る数が増えたことにはならない
      let originQty = r.origin_qty
      if (r.originQty0 && r.qty0 && !r.is_accessory && !r.is_part
          && r.sku === (r.origin_sku || r.sku)) {
        const unit = r.qty0 / r.originQty0
        originQty = Math.max(1, Math.floor(qty / unit))
      }
      return { ...r, ...v, origin_qty: originQty, send: v.ok ? (r.ok ? r.send : true) : false }
    }))
  }

  // 最近（14日以内）頼んであって、まだ「追加で頼む」を押していない行
  const isHeld = (r) => (r.recent || []).length > 0 && !r.again
  const targets = (rows || []).filter(r => r.send && r.ok && r.skuId && !isHeld(r))
  const held = (rows || []).filter(r => r.send && r.ok && r.skuId && isHeld(r))

  // 1688の最低数は、同じページ（仕入先の商品）の色・サイズを合わせた合計で比べる。
  // 足りなくても止めずに注意を出すだけ（代行経由なら少なくても買えることが多い）
  const minWarn = {}
  {
    const sum = {}
    targets.forEach(r => { if (r.product_id) sum[r.product_id] = (sum[r.product_id] || 0) + Number(r.qty || 0) })
    ;(rows || []).forEach((r, i) => {
      const min = r.min_order_quantity || 1
      if (!r.product_id || min <= 1) return
      const total = sum[r.product_id] || 0
      if (r.send && total < min) minWarn[i] = { min, total, short: min - total }
    })
  }
  const warnCount = Object.keys(minWarn).length
  // 色・サイズが決まらないなどで送れない行。黙って外すと、頼んだつもりで
  // 抜ける（たまごっちの単品フィルムが2回とも送られていなかった）
  const blocked = (rows || []).filter(r => !r.ok)

  const submit = async () => {
    if (!targets.length) return
    const names = targets.map(r => `${r.sku} ×${r.qty}`).join('\n')
    const miss = (blocked.length
      ? `\n\n⚠ 次の${blocked.length}件は発注されません（色・サイズなどが未確定）\n`
        + blocked.map(r => `${r.sku} ×${r.qty}`).join('\n')
      : '')
      + (held.length
        ? `\n\n⚠ 次の${held.length}件は最近頼んであるので送りません\n`
          + held.map(r => `${r.sku} ×${r.qty}`).join('\n')
        : '')
    if (!confirm(`タオタロウへ発注します。取り消しは買付開始前しかできません。\n\n${names}${miss}\n\nよろしいですか？`)) return
    setSending(true); setErr('')
    try {
      // 分ける指定のある行をここで開く。発注履歴は「1回の発注＝1行」で
      // 残したいので、分けた先頭の行に合計を持たせる（サーバーは同じSKUの
      // 2行目以降を1行にまとめ、origin_qty があればそれを数として使う）
      const flat = []
      // どの行から出たか。途中で止まったとき、通った行のチェックを
      // こちらで外すのに使う（手で外すと数え間違える）
      const fromRow = []
      for (const t of targets) {
        const parts = splitRow(t)
        parts.forEach((p, i) => {
          fromRow.push(rows.indexOf(t))
          flat.push(i === 0
            ? { ...p, origin_qty: parts.length > 1 ? Number(t.qty) : p.origin_qty }
            // 2本目以降は先頭の行に合計が入っている。発注履歴で二重に数えない
            : { ...p, split_part: true })
        })
      }
      const r = await api.post(submitUrl, {
        items: flat.map(t => ({
          sku: t.sku, qty: Number(t.qty), buy_url: t.buy_url,
          // どの発注から展開された行か。発注済は販売単位で残すので、
          // 部材ごとに行が増えても数が膨らまないようにサーバーへ渡す
          origin_sku: t.origin_sku || t.sku, origin_qty: t.origin_qty,
          shipping: t.shipping || '',
          is_accessory: !!t.is_accessory, is_part: !!t.is_part,
          title: t.title || t.name, platform: t.platform,
          product_id: t.product_id, sku_id: t.skuId,
          remark: t.remark || '',
          asin: t.asin || '', fnsku: t.fnsku || '',
          fba: t.fba ? '1' : '0',
          inspect: t.inspect || {},
          remember_sku: true,
          remember_inspect: !!t.rememberInspect,
          split_part: !!t.split_part,
          again: !!t.again,
        })),
      })
      const failedAt = new Set(((r.data && r.data.failed) || []).map(f => f.index))
      setResult({
        ...r.data,
        // 発注されていない行。結果の画面に名前と数で出す
        missing: [
          ...blocked.map(x => ({ sku: x.sku, name: x.name, qty: x.qty, why: x.error })),
          ...held.map(x => ({ sku: x.sku, name: x.name, qty: x.qty,
            why: '最近頼んであるので送っていません' })),
          ...((r.data && r.data.failed) || []).map(f => ({
            sku: f.out_id, name: (flat[f.index] || {}).name,
            qty: (flat[f.index] || {}).qty, why: f.error })),
        ],
      })
      // 通った行のチェックを外す。残りだけをそのまま送り直せるように
      // （手で外すと数え間違えて二重発注になる）
      const n = Number((r.data && r.data.ordered) || 0)
      if (n > 0 && n < flat.length) {
        const done = new Set(failedAt.size
          ? fromRow.filter((_, i) => !failedAt.has(i))
          : fromRow.slice(0, n))
        // 通った行と同じSKUの残り（航空便だけ断られた など）は、いま頼んだ分を
        // 見せて、もう一度「追加で頼む」を確かめてもらう
        const sent = {}
        rows.forEach((x, i) => { if (done.has(i)) sent[x.sku] = (sent[x.sku] || 0) + Number(x.qty || 0) })
        setRows(rs => rs.map((x, i) => (done.has(i) ? { ...x, send: false }
          : sent[x.sku] && !x.is_accessory
            ? { ...x, again: false, recent: [{ day: '今', qty: sent[x.sku], via: '' }, ...(x.recent || [])] }
            : x)))
      }
      if (onDone) onDone(targets.map(t => ({ sku: t.sku, qty: t.qty })))
    } catch (e) {
      setErr(e.response?.data?.detail || e.message)
    } finally {
      setSending(false)
    }
  }

  return createPortal((
    <div style={{
      position: 'fixed', inset: 0, background: 'rgba(15,23,42,.45)',
      display: 'flex', alignItems: 'center', justifyContent: 'center',
      padding: 20, zIndex: 50,
    }} onClick={e => { if (e.target === e.currentTarget && !sending) onClose() }}>
      <div style={{
        background: '#fff', borderRadius: 10, width: 'min(1000px, 100%)',
        maxHeight: '90vh', display: 'flex', flexDirection: 'column',
      }}>
        <div style={{ padding: '14px 18px', borderBottom: `1px solid ${C.line}` }}>
          <b style={{ fontSize: 15, color: C.text }}>🛒 タオタロウへ発注</b>
          <span style={{ fontSize: 12, color: C.sub, marginLeft: 10 }}>
            送る前に、色・サイズが合っているか確かめてください
          </span>
        </div>

        <div style={{ padding: 16, overflow: 'auto', flex: 1 }}>
          {err && <Err text={err} />}
          {/* 下調べが取れていないときだけ引き直せる。発注の失敗でこれを出すと、
              せっかく選んだ色・サイズが消えてしまう */}
          {err && !busy && !rows && (
            <button className="btn btn-secondary" style={{ marginBottom: 10 }}
              onClick={() => setRetry(n => n + 1)}>
              もう一度読み込む
            </button>
          )}
          {busy && <div style={{ color: C.sub, fontSize: 13 }}>
            商品情報を取り直しています…（価格と在庫は発注直前に確認します）
          </div>}

          {result && (
            <div style={{
              // 途中で止まったときは、入った分があっても赤で出す。
              // 緑だと全部入ったと思って残りを発注し忘れる
              background: result.error ? '#fef2f2' : '#f0fdf4',
              border: `1px solid ${result.error ? '#fecaca' : '#bbf7d0'}`,
              color: result.error ? '#b91c1c' : '#166534',
              padding: 12, borderRadius: 6, fontSize: 13, lineHeight: 1.7,
            }}>
              <b>{result.ordered}件を発注しました。</b>
              {result.error
                ? <>（送ったのは{result.sent}件）<br />{result.error}<br /></>
                : <br />}
              {result.oids && result.oids.length
                ? <>注文ID: {result.oids.join(', ')}</>
                : <>注文IDは応答に含まれませんでした。タオタロウの管理画面か、
                    管理番号（自社SKU）での検索で確認できます。</>}
              <br />発注できた{result.ordered}件は発注済みリストに記録しました。
            </div>
          )}

          {result && (result.missing || []).length > 0 && (
            <div style={{
              background: '#fef2f2', border: '2px solid #ef4444', color: '#991b1b',
              padding: 12, borderRadius: 6, marginTop: 10, fontSize: 14, lineHeight: 1.7,
            }}>
              <b style={{ fontSize: 16 }}>
                ⚠ {result.missing.length}件は発注されていません
              </b>
              {result.missing.map((m, i) => (
                <div key={i} style={{ marginTop: 6 }}>
                  <b>{m.name || m.sku}（{m.sku}）×{m.qty}</b>
                  {m.why && <div style={{ fontSize: 12 }}>{m.why}</div>}
                </div>
              ))}
              <div style={{ marginTop: 8 }}>
                必要なら、もう一度この商品だけ選んで、色・サイズを決めて発注してください。
              </div>
            </div>
          )}

          {!busy && !result && rows && rows.map((r, i) => (
            // 4色セットや付属品は、同じSKUの行が並ぶ。SKUだけを鍵にすると
            // Reactが別の行と取り違えて、選んだ色が隣の行に移ることがある
            <Row key={r.sku + '#' + i} r={r} i={i} patch={patch} pickSku={pickSku}
              changeQty={changeQty} minWarn={minWarn[i]} />
          ))}
        </div>

        <div style={{
          padding: '12px 18px', borderTop: `1px solid ${C.line}`,
          display: 'flex', alignItems: 'center', gap: 12,
        }}>
          {!result && (
            <span style={{ fontSize: 12, color: C.sub }}>
              発注する {targets.length} 件
              {rows && rows.length - targets.length > 0 &&
                ` ／ 送らない ${rows.length - targets.length} 件`}
              {blocked.length > 0 && (
                <b style={{ color: '#b91c1c', fontSize: 14, marginLeft: 8 }}>
                  ⚠ このままだと {blocked.length} 件は発注されません（{blocked.map(r => r.sku).join('、')}）
                </b>
              )}
              {held.length > 0 && (
                <b style={{ color: '#b91c1c', fontSize: 14, marginLeft: 8 }}>
                  ⚠ {held.length} 件は最近頼んであります（{held.map(r => r.sku).join('、')}）
                </b>
              )}
              {warnCount > 0 && (
                <span style={{ color: C.warn, marginLeft: 8 }}>
                  ⚠ 1688の最低数に届かない {warnCount} 件（タオタロウに断られます）
                </span>
              )}
            </span>
          )}
          <div style={{ marginLeft: 'auto', display: 'flex', gap: 8 }}>
            <button className="btn btn-secondary" onClick={onClose} disabled={sending}>
              {result ? '閉じる' : 'やめる'}
            </button>
            {!result && (
              <button className="btn btn-primary" onClick={submit}
                disabled={sending || busy || !targets.length}>
                {sending ? '送っています…' : `この ${targets.length} 件を発注する`}
              </button>
            )}
          </div>
        </div>
      </div>
    </div>
  ), document.body)
}

function Err({ text }) {
  return (
    <div style={{
      background: '#fef2f2', border: '1px solid #fecaca', color: '#991b1b',
      padding: 10, borderRadius: 6, marginBottom: 10, fontSize: 13,
      whiteSpace: 'pre-wrap',
    }}>{text}</div>
  )
}

function Row({ r, i, patch, pickSku, changeQty, minWarn }) {
  const [open, setOpen] = useState(false)
  const ng = !r.ok
  return (
    <div style={{
      border: `1px solid ${ng ? '#fecaca' : C.line}`, borderRadius: 8,
      padding: 12, marginBottom: 8, background: ng ? '#fff7f7' : '#fff',
    }}>
      <div style={{ display: 'flex', gap: 10, alignItems: 'flex-start' }}>
        <input type="checkbox" checked={!!r.send} disabled={ng}
          onChange={e => patch(i, { send: e.target.checked })}
          style={{ ...check, marginTop: 3 }} />
        {/* 絵は1つだけ出す。出すのは仕入先の絵（今まさに頼もうとしている
            色・規格のもの）。無いときだけ自社の出品画像を出す。
            2つ並べると、どちらを見ればいいのか分からなかった */}
        {(r.chosen && r.chosen.image) || r.photo_url
          ? <img src={(r.chosen && r.chosen.image) || r.photo_url} alt="" loading="lazy"
              referrerPolicy="no-referrer"
              title={(r.chosen && r.chosen.image)
                ? '仕入先の商品画像（選んでいる色・規格）'
                : '自社の出品画像（仕入先の画像が読めません）'}
              onError={e => { e.currentTarget.style.display = 'none' }}
              style={{
                width: 44, height: 44, objectFit: 'contain', flexShrink: 0,
                border: `1px solid ${C.line}`, borderRadius: 4 }} />
          : null}
        <div style={{ flex: 1, minWidth: 0 }}>
          <div style={{ fontSize: 13, fontWeight: 600, color: C.text }}>
            {r.sku}
            {/* 最小発注数・在庫で弾かれることが多いので、ここで数を変えられる */}
            <span style={{ fontWeight: 400, color: C.sub, marginLeft: 6 }}>×</span>
            <input type="number" min={1} value={r.qty ?? ''}
              onChange={e => changeQty(i, e.target.value === '' ? '' : Number(e.target.value))}
              style={{ width: 80, fontSize: 13, padding: '2px 6px', marginLeft: 2,
                border: `1px solid ${r.qty !== r.qty0 ? C.key : C.line}`, borderRadius: 4,
                background: r.qty !== r.qty0 ? '#eff6ff' : '#fff' }} />
            {r.qty !== r.qty0 && (
              <span style={{ fontSize: 11, fontWeight: 400, color: C.key, marginLeft: 6 }}>
                （元は {r.qty0}）
              </span>
            )}
            {r.shipping === 'air' && (
              <span style={{ marginLeft: 6, fontSize: 11, fontWeight: 700, color: '#1d4ed8',
                background: '#eff6ff', border: '1px solid #bfdbfe', borderRadius: 4, padding: '1px 6px' }}>
                航空便
              </span>
            )}
            {r.shipping === 'sea' && (
              <span style={{ marginLeft: 6, fontSize: 11, fontWeight: 700, color: '#0f766e',
                background: '#f0fdfa', border: '1px solid #99f6e4', borderRadius: 4, padding: '1px 6px' }}>
                船便
              </span>
            )}
            {r.remembered && <span style={{
              fontSize: 11, color: C.good, marginLeft: 8,
            }}>前回と同じ組み合わせ</span>}
          </div>
          <div style={{ fontSize: 12, color: C.sub, marginTop: 2 }}>
            {r.title || r.name}
          </div>

          {(r.recent || []).length > 0 && (
            <div style={{ marginTop: 6, padding: '6px 10px', borderRadius: 6, fontSize: 13,
              background: '#fef2f2', border: '2px solid #ef4444', color: '#991b1b' }}>
              <b>⚠ もう頼んであります：{r.recent.map(o =>
                `${o.day}に${o.qty}個${o.via ? `（${o.via}）` : ''}`).join('、')}</b>
              <label style={{ display: 'flex', alignItems: 'center', gap: 6, marginTop: 4,
                cursor: 'pointer' }}>
                <input type="checkbox" checked={!!r.again} style={check}
                  onChange={e => patch(i, { again: e.target.checked })} />
                それとは別に、追加で頼む
              </label>
            </div>
          )}

          {/* 色・サイズ。自動で決まったものも、ここで選び直せる */}
          {r.skus && r.skus.length > 0 && (
            <div style={{ marginTop: 6, display: 'flex', gap: 8,
              alignItems: 'center', flexWrap: 'wrap' }}>
              <select value={r.skuId} onChange={e => pickSku(i, e.target.value)}
                style={{ fontSize: 12, padding: '5px 7px', width: 'auto', maxWidth: 420,
                  border: `1px solid ${r.skuId ? C.line : C.bad}`, borderRadius: 5 }}>
                <option value="">（色・サイズを選ぶ）</option>
                {r.skus.map(s => (
                  <option key={s.sku_id} value={s.sku_id}>
                    {s.label}　{s.price != null ? `${s.price}元` : ''}
                    {s.stock != null ? `　在庫${s.stock}` : ''}
                  </option>
                ))}
              </select>
              <span style={{ fontSize: 12, color: C.sub }}>
                マスタ: {r.color || '—'} / {r.size || '—'}
              </span>
              {/* 表示はタオタロウの取込画面と同じ中国語にしてある。
                  読みづらいときのために訳を添える */}
              {(() => {
                const s = (r.skus || []).find(x => x.sku_id === r.skuId)
                return s && s.label_ja && s.label_ja !== s.label
                  ? <span style={{ fontSize: 11, color: C.sub, width: '100%' }}>
                      訳: {s.label_ja}
                    </span>
                  : null
              })()}
            </div>
          )}

          {minWarn && (
            <div style={{ fontSize: 12, color: C.warn, marginTop: 5 }}>
              ⚠ 1688の最低数は {minWarn.min} 個。同じページの合計が {minWarn.total} 個で、
              あと {minWarn.short} 個足りません。この行はタオタロウに断られます
              （ほかの行はそのまま発注されます）
              <button onClick={() => changeQty(i, Number(r.qty || 0) + minWarn.short)}
                style={{ marginLeft: 8, fontSize: 11, padding: '2px 8px',
                  border: `1px solid ${C.key}`, color: C.key, background: '#fff',
                  borderRadius: 4, cursor: 'pointer' }}>
                この行を {Number(r.qty || 0) + minWarn.short} 個にする
              </button>
            </div>
          )}
          {r.error && (
            <div style={{ fontSize: 12, color: ng ? C.bad : C.warn, marginTop: 5 }}>
              {r.error}
              {(() => {
                const s = (r.skus || []).find(x => x.sku_id === r.skuId)
                return s && s.stock != null && s.stock > 0 && Number(r.qty) > s.stock
                  ? <button onClick={() => changeQty(i, s.stock)}
                      style={{ marginLeft: 8, fontSize: 11, padding: '2px 8px',
                        border: `1px solid ${C.key}`, color: C.key, background: '#fff',
                        borderRadius: 4, cursor: 'pointer' }}>
                      在庫の {s.stock} 個にする
                    </button>
                  : null
              })()}
            </div>
          )}

          {/* 商品マスタの単価と、仕入先の実売価が大きく違うときに出す。
              手入力で円と元を取り違えていると、ここで開きが出る */}
          {(() => {
            const s = (r.skus || []).find(x => x.sku_id === r.skuId)
            const mine = Number(r.master_price || 0)
            const real = Number((s && s.price) || 0)
            if (!mine || !real) return null
            const gap = mine / real
            if (gap < 3 && gap > 0.34) return null
            return (
              <div style={{ fontSize: 12, color: C.warn, marginTop: 5,
                background: '#fffbeb', border: '1px solid #fde68a',
                borderRadius: 5, padding: '4px 7px' }}>
                マスタの単価 {mine} 元 に対し、仕入先は {real} 元です。
                {gap >= 3 && '　円で入れていませんか？'}
                　発注はマスタの数量だけを使うので発注自体は通りますが、
                残高の見積もりがずれます
              </div>
            )
          })()}

          {/* 備考は開かないと見えないと、伝え忘れに気づけない。
              マスタに書いてあるものは畳まずに出す */}
          {r.remark && (
            <div style={{ fontSize: 12, color: C.warn, marginTop: 5,
              background: '#fffbeb', border: '1px solid #fde68a',
              borderRadius: 5, padding: '4px 7px' }}>
              📝 備考として送ります：{r.remark}
            </div>
          )}

          <button onClick={() => setOpen(o => !o)} style={{
            marginTop: 6, fontSize: 11, color: C.key, background: 'none',
            border: 'none', padding: 0, cursor: 'pointer',
          }}>
            {open ? '▲ 検品オプション・備考を閉じる' : '▼ 検品オプション・備考'}
            {!open && !!r.splitEvery && splitRow(r).length > 1
              && `　（${splitRow(r).length}回に分けて発注）`}
            {/* 外したチェックは 0 で残るので、中身のあるものだけ数える */}
            {Object.values(r.inspect || {}).some(v =>
              typeof v === 'string' ? v.trim() : v) && ' （指定あり）'}
            {/* 閉じていてもFBAかどうかは見えるようにする。開かないと
                分からないと、付け忘れ・外し忘れに気づけない */}
            {r.fba && (
              <span style={{ color: C.good, fontWeight: 700 }}> 📦FBA</span>
            )}
          </button>

          {open && (
            <div style={{ marginTop: 8, padding: 10, background: '#f8fafc',
              borderRadius: 6 }}>
              <div style={{ fontSize: 11, color: C.warn, marginBottom: 6 }}>
                検品オプションは発注時にしか指定できません。買付が始まると変更できません
              </div>
              <div style={{ display: 'flex', gap: 12, flexWrap: 'wrap' }}>
                {INSPECT.map(([k, labelText]) => (
                  <label key={k} style={{ fontSize: 12, display: 'flex',
                    alignItems: 'center', gap: 4 }}>
                    <input type="checkbox" checked={!!r.inspect[k]} style={check}
                      onChange={e => patch(i, {
                        inspect: { ...r.inspect, [k]: e.target.checked ? 1 : 0 },
                      })} />
                    {labelText}
                  </label>
                ))}
                {/* FBA納品。APIの fba 項目で送る。ASIN・FNSKUは別物で、
                    あれば一緒に送る（仕様書2026-10-27版で指定できると確認）。
                    まだASINが決まっていない新商品でもFBAには送るので、
                    ASINが無くてもチェックできる */}
                <label style={{ fontSize: 12, display: 'flex',
                  alignItems: 'center', gap: 4 }}
                  title={r.asin
                    ? 'タオタロウにFBA納品として扱ってもらいます（ASIN・FNSKUも送ります）'
                    : 'タオタロウにFBA納品として扱ってもらいます（ASINはまだ無いので送りません）'}>
                  <input type="checkbox" style={check}
                    checked={!!r.fba}
                    onChange={e => patch(i, { fba: e.target.checked })} />
                  📦 FBA納品
                </label>
                {/* 仕様書に無いので、その他のご要望に定型文を入れて頼む。
                    チェックを外したら定型文だけを消し、手で書いた分は残す */}
                <label style={{ fontSize: 12, display: 'flex',
                  alignItems: 'center', gap: 4 }}
                  title="その他のご要望に文章を入れて頼みます（有料になることがあります）">
                  <input type="checkbox" style={check}
                    checked={(r.inspect.var7 || '').includes(VIDEO_REQ)}
                    onChange={e => {
                      const cur = (r.inspect.var7 || '').trim()
                      let next
                      if (e.target.checked) {
                        next = cur ? `${VIDEO_REQ}／${cur}` : VIDEO_REQ
                      } else {
                        next = cur.replace(VIDEO_REQ, '')
                          .replace(/^[／\/\s]+|[／\/\s]+$/g, '').trim()
                      }
                      const ins = { ...r.inspect }
                      if (next) ins.var7 = next
                      else delete ins.var7
                      patch(i, { otherOn: !!next, inspect: ins })
                    }} />
                  🎥 動画撮影 ※初回のみ
                </label>
                {/* タオタロウの画面と同じ並び。チェックを入れると下の欄に書ける。
                    外したときは書きかけを消す。残ったまま送ると、頼んでいない
                    ことが現場へ伝わってしまう */}
                <label style={{ fontSize: 12, display: 'flex',
                  alignItems: 'center', gap: 4 }}>
                  <input type="checkbox" checked={!!r.otherOn} style={check}
                    onChange={e => {
                      const on = e.target.checked
                      const ins = { ...r.inspect }
                      if (!on) delete ins.var7
                      patch(i, { otherOn: on, inspect: ins })
                    }} />
                  その他
                </label>
              </div>
              <input type="text" disabled={!r.otherOn}
                placeholder={r.otherOn
                  ? 'その他のご要望（現場スタッフが見ます）'
                  : '「その他」にチェックを入れると書けます'}
                value={r.inspect.var7 || ''}
                onChange={e => patch(i, { inspect: { ...r.inspect, var7: e.target.value } })}
                style={{ width: '100%', marginTop: 8, fontSize: 12, padding: '6px 8px',
                  border: `1px solid ${C.line}`, borderRadius: 5, boxSizing: 'border-box',
                  background: r.otherOn ? '#fff' : '#f1f5f9',
                  color: r.otherOn ? C.text : C.sub }} />
              <input type="text" placeholder="タオタロウへ伝える備考（商品マスタの備考が入っています）"
                value={r.remark}
                onChange={e => patch(i, { remark: e.target.value })}
                style={{ width: '100%', marginTop: 6, fontSize: 12, padding: '6px 8px',
                  border: `1px solid ${C.line}`, borderRadius: 5, boxSizing: 'border-box' }} />
              {/* 1回の発注を何回かに分ける。タオタロウ側で数量を変えられない
                  ので、小分けにしたいときはこうして別々の注文にする。
                  同じ中身だと合算されるため、備考に①②…を足して送る */}
              <div style={{ marginTop: 8, fontSize: 12 }}>
                <label style={{ display: 'flex', alignItems: 'center', gap: 5 }}>
                  <input type="checkbox" style={check}
                    checked={!!r.splitEvery}
                    onChange={e => patch(i, {
                      splitEvery: e.target.checked
                        ? Math.max(1, Math.ceil(Number(r.qty || 0) / 2)) : 0,
                    })} />
                  分けて発注する（タオタロウで数量を変えられないとき）
                </label>
                {!!r.splitEvery && (
                  <div style={{ marginTop: 5, display: 'flex', alignItems: 'center',
                    gap: 6, flexWrap: 'wrap' }}>
                    1回あたり
                    <input type="number" min="1" value={r.splitEvery}
                      onChange={e => patch(i, { splitEvery: Number(e.target.value) || 0 })}
                      style={{ width: 70, fontSize: 12, padding: '4px 6px',
                        border: `1px solid ${C.line}`, borderRadius: 5 }} />
                    個
                    <span style={{ color: C.sub }}>
                      {(() => {
                        const parts = splitRow(r)
                        if (parts.length < 2) return '（分かれません。発注数より少なくしてください）'
                        const qs = parts.map(x => x.qty).join('＋')
                        return `→ ${parts.length}回に分けて送ります（${qs}＝${r.qty}個）。`
                          + `備考の後ろに ①②… を足して、別々の注文にします`
                      })()}
                    </span>
                  </div>
                )}
              </div>
              <label style={{ fontSize: 12, display: 'flex', alignItems: 'center',
                gap: 5, marginTop: 8 }}>
                <input type="checkbox" checked={!!r.rememberInspect} style={check}
                  onChange={e => patch(i, { rememberInspect: e.target.checked })} />
                この検品オプションを商品マスタに覚えさせる（次回から自動で入る）
              </label>
            </div>
          )}
        </div>
      </div>
    </div>
  )
}
