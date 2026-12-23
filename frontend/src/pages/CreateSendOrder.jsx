import { Fragment, useCallback, useEffect, useRef, useState } from 'react'
import api from '../api/client'
import { matchesQuery } from '../searchUtil'

/**
 * 配送依頼をタオタロウへ出す画面。
 *
 * これまでは向こうのサイトで手作業していた。APIで出せるように
 * なったので、入庫済みの注文を選んで、便と届け先を決めるだけにする。
 *
 * 便は船便・航空便の2つだけ出す。向こうの一覧には16種類あるが、
 * 使うものは決まっていて、毎回選ぶと押し間違いが起きる。
 * 備考には毎回「急ぎです。」が入る（サーバー側で付ける）。
 *
 * 届け先は3つある（作業所・FBA・自社）ので、ここは必ず選んでもらう。
 * 間違えると別の場所へ届いてしまうため、既定を置かない。
 */

const C = {
  line: '#e5e7eb', sub: '#64748b', text: '#0f172a',
  good: '#16a34a', warn: '#b45309', bad: '#dc2626', key: '#2563eb',
}

const td = { padding: '6px 8px', borderTop: `1px solid ${C.line}`, fontSize: 12,
  verticalAlign: 'top' }

/**
 * 商品名を短くする。
 *
 * 商品マスタの名前はAmazonの検索対策で長く、頭の【】とキーワードの羅列で
 * 2行になり、肝心のSKUやおすすめの数が見づらかった。
 * 頭の【】を外して、残りを切る。全文はマウスを乗せると出る。
 */
const shortName = (s, max = 26) => {
  const body = String(s || '').replace(/^\s*【[^】]*】\s*/, '').trim() || String(s || '')
  return body.length > max ? body.slice(0, max) + '…' : body
}
const th = { padding: '6px 8px', textAlign: 'left', whiteSpace: 'nowrap',
  fontSize: 12, color: C.sub, background: '#f8fafc' }

/**
 * タオタロウの注文に、ASIN・FNSKU・管理番号を後から入れる。
 *
 * 初回発注のときは、その商品をまだAmazonに出品していないので
 * FNSKUもASINも存在しない。発注画面では入れようがなく、空のまま
 * 注文が作られる。出品してFNSKUが出たあとに、ここで入れる。
 *
 * 空いている欄だけ埋める。すでに入っているものは触らない。
 * 出荷してしまったあとの注文は、もうラベルを貼り終わっているので対象外。
 */
function IdFiller({ onApplied, channel } = {}) {
  const [plan, setPlan] = useState(null)
  const [busy, setBusy] = useState(false)
  const [err, setErr] = useState('')
  const [msg, setMsg] = useState('')
  const [failed, setFailed] = useState([])

  // keep=true のときは、直前に出した結果の文を消さない。
  // 書き込みのあと自動で下見し直すが、そこで「○件入れました」が
  // 消えてしまうと、何が起きたのか分からなくなる
  const preview = async (keep = false) => {
    setBusy(true); setPlan(null)
    if (!keep) { setErr(''); setMsg(''); setFailed([]) }
    try {
      const r = await api.get('/taotaro/ids/preview')
      setPlan(r.data)
      // 候補のうち、仕様（色・サイズ）の文字が注文と合うものが1つだけなら先に選んでおく
      // （32*48 の袋 → z_bag_dp_3248）。入れるのはボタンを押したときだけ
      const norm = s => String(s || '').replace(/[\s　、,，;；/／~～【】()（）]/g, '').toLowerCase()
      const pre = {}
      ;(r.data.skip || []).forEach(x => {
        const p = norm(x.props)
        if (!p || !x.candidates?.length) return
        const hit = x.candidates.filter(c => {
          const s = norm(c.spec)
          return s && (p.includes(s) || s.includes(p))
        })
        if (hit.length === 1) pre[x.oid] = hit[0].sku
      })
      setChoice(c => ({ ...pre, ...c }))
      if (!keep && !(r.data.fill || []).length) {
        setMsg(`入れるものはありませんでした（${r.data.scanned}件みました）`)
      }
    } catch (e) {
      const d = e?.response?.data?.detail || '下見できませんでした'
      // 書き込みの結果を消さないよう、あとから足す
      setErr(p => (keep && p) ? p : d)
    } finally { setBusy(false) }
  }

  const apply = async () => {
    // チェックを外した行は入れない
    const oids = (plan?.fill || []).filter(x => !off.has(x.oid)).map(x => x.oid)
    const n = oids.length
    if (!n) return
    if (!confirm(`タオタロウの注文 ${n}件 に、ASIN・FNSKU・管理番号を入れます。
空いている欄だけ埋めます（入っているものは触りません）。

よろしいですか？`)) return
    setBusy(true); setErr(''); setMsg(''); setFailed([])
    try {
      const r = await api.post('/taotaro/ids/apply', { oids })
      setMsg(`${r.data.done_count}件に入れました`
        + (r.data.failed_count ? `／${r.data.failed_count}件は入りませんでした` : ''))
      setFailed(r.data.failed || [])
      // ログインが切れて止まったときは、理由をそのまま出す
      if (r.data.stopped) setErr(r.data.stopped)
      await preview(true)
      // 管理番号が入ったので、下の一覧の見分けをやり直す
      if (r.data.done_count && onApplied) onApplied()
    } catch (e) {
      setErr(e?.response?.data?.detail || '入れられませんでした')
    } finally { setBusy(false) }
  }

  // この画面の担当（Amazon / 楽天）だけを出す。どちらか決められないもの
  // （候補がAmazonと楽天にまたがる・候補が無い）は両方の画面に出す
  const isMine = (ch) => {
    if (!channel) return true
    const c = String(ch || '')
    if (c.includes('・')) return true                  // 「Amazon・楽天」
    return channel === 'rakuten' ? c.startsWith('楽天') : c.startsWith('Amazon')
  }
  const fill = (plan?.fill || []).filter(x => isMine(x.channel))
  const skip = (plan?.skip || []).filter(x => {
    const chs = [...new Set((x.candidates || []).map(c => String(c.channel || '').startsWith('楽天') ? '楽天' : 'Amazon'))]
    if (chs.length !== 1) return true
    return isMine(chs[0])
  })
  // 入れない行（チェックを外したもの）。Amazon用と楽天用で取り違えていそうなものを外す
  const [off, setOff] = useState(() => new Set())
  const fillOn = fill.filter(x => !off.has(x.oid))
  const label = { asin: 'ASIN', fnsku: 'FNSKU', out_id: '管理番号' }

  // 同じURLの商品が複数あって決められなかった注文で、選んだ商品 {注文番号: SKU}
  const [choice, setChoice] = useState({})
  const applyChoice = async (oid) => {
    const sku = choice[oid]
    if (!sku) return
    if (!confirm(`注文${oid} に、管理番号「${sku}」を入れます。よろしいですか？`)) return
    setBusy(true); setErr(''); setMsg(''); setFailed([])
    try {
      const r = await api.post('/taotaro/ids/apply', { choices: { [oid]: sku } })
      setMsg(r.data.done_count ? `注文${oid} に ${sku} を入れました` : '')
      setFailed(r.data.failed || [])
      if (r.data.stopped) setErr(r.data.stopped)
      await preview(true)
      if (r.data.done_count && onApplied) onApplied()
    } catch (e) {
      setErr(e?.response?.data?.detail || '入れられませんでした')
    } finally { setBusy(false) }
  }

  // 選んだものをまとめて入れる。1件ずつ押すと、候補の多い便では手間がかかる
  const chosenAll = skip.filter(x => choice[x.oid] && (x.candidates || []).some(c => c.sku === choice[x.oid]))
  const applyAllChoices = async () => {
    if (!chosenAll.length) return
    const list = chosenAll.map(x => `注文${x.oid}（${x.qty ?? '?'}個）→ ${choice[x.oid]}`).join('\n')
    if (!confirm(`次の ${chosenAll.length}件に管理番号を入れます。よろしいですか？\n\n${list}`)) return
    setBusy(true); setErr(''); setMsg(''); setFailed([])
    try {
      const choices = {}
      chosenAll.forEach(x => { choices[x.oid] = choice[x.oid] })
      const r = await api.post('/taotaro/ids/apply', { choices })
      setMsg(`${r.data.done_count}件に入れました`
        + (r.data.failed_count ? `／${r.data.failed_count}件は入りませんでした` : ''))
      setFailed(r.data.failed || [])
      if (r.data.stopped) setErr(r.data.stopped)
      await preview(true)
      if (r.data.done_count && onApplied) onApplied()
    } catch (e) {
      setErr(e?.response?.data?.detail || '入れられませんでした')
    } finally { setBusy(false) }
  }

  // 注文の写真と、自社の商品名・Amazon/楽天の札。注文番号と中国語の名前だけでは
  // どの商品か分からない
  const Item = ({ x, name, channel }) => (
    <div style={{ display: 'flex', gap: 8, alignItems: 'flex-start' }}>
      {x.image
        ? <img src={x.image} alt="" referrerPolicy="no-referrer" loading="lazy"
            onError={e => { e.currentTarget.style.visibility = 'hidden' }}
            style={{ width: 40, height: 40, objectFit: 'cover', borderRadius: 4,
              border: `1px solid ${C.line}`, flex: '0 0 40px' }} />
        : <span style={{ width: 40, height: 40, background: '#f1f5f9', borderRadius: 4, flex: '0 0 40px' }} />}
      <div style={{ minWidth: 0 }}>
        <div style={{ fontSize: 12, fontWeight: 600, color: C.text }}>
          {channel && <span style={{ fontSize: 10, padding: '1px 5px', borderRadius: 4, marginRight: 5,
            background: channel.startsWith('楽天') ? '#fee2e2' : '#dbeafe',
            color: channel.startsWith('楽天') ? '#b91c1c' : '#1d4ed8' }}>{channel}</span>}
          {name || (x.title || '').slice(0, 40)}
        </div>
        <div style={{ fontSize: 11, color: C.sub }}>
          注文{x.oid}
          {x.qty != null && <b style={{ color: C.text, marginLeft: 6 }}>{x.qty}個</b>}
          {x.ordered_at && <span style={{ marginLeft: 6 }}>{String(x.ordered_at).slice(5, 10).replace('-', '/')} 発注</span>}
          {x.props ? `　${x.props}` : ''}
        </div>
      </div>
    </div>
  )

  return (
    <div style={{ marginBottom: 12, padding: 10, borderRadius: 6,
      background: '#f8fafc', border: `1px solid ${C.line}` }}>
      <div style={{ display: 'flex', gap: 8, alignItems: 'center',
        flexWrap: 'wrap' }}>
        <b style={{ fontSize: 13 }}>ASIN・FNSKU・管理番号をタオタロウに入れる</b>
        <button onClick={preview} disabled={busy}
          style={{ fontSize: 12, padding: '4px 10px' }}>
          {busy ? '…' : '下見する'}
        </button>
        {!!fill.length && (
          <button onClick={apply} disabled={busy || !fillOn.length}
            style={{ fontSize: 12, padding: '4px 10px', fontWeight: 700,
              background: fillOn.length ? C.key : '#cbd5e1', color: '#fff', border: 'none',
              borderRadius: 4, cursor: fillOn.length ? 'pointer' : 'default' }}>
            チェックした{fillOn.length}件に入れる
          </button>
        )}
        <span style={{ fontSize: 11, color: C.sub }}>
          空いている欄だけ埋めます。出荷済みの注文は触りません
        </span>
      </div>

      {err && (
        <div style={{ marginTop: 8, padding: '8px 10px', borderRadius: 5,
          background: '#fef2f2', border: '1px solid #fca5a5',
          color: '#b91c1c', fontSize: 12, lineHeight: 1.8 }}>
          {err}
          {err.includes('ログイン') && (
            <div style={{ marginTop: 4 }}>
              <a href="#/settings" style={{ color: '#b91c1c', fontWeight: 700 }}>
                → Amazon設定でCookieを貼り直す
              </a>
            </div>
          )}
        </div>
      )}
      {msg && <div style={{ color: C.good, fontSize: 12, marginTop: 6 }}>{msg}</div>}

      {!!fill.length && (
        <table style={{ width: '100%', borderCollapse: 'collapse', marginTop: 8 }}>
          <thead>
            <tr>
              <th style={th}></th>
              <th style={th}>注文</th>
              <th style={th}>SKU</th>
              <th style={th}>入れるもの</th>
              <th style={th}>どう突き合わせたか・最近の発注</th>
              <th style={th}>足りないもの</th>
            </tr>
          </thead>
          <tbody>
            {fill.map(x => (
              <tr key={x.oid} style={{ opacity: off.has(x.oid) ? 0.45 : 1 }}>
                <td style={td}>
                  <input type="checkbox" checked={!off.has(x.oid)}
                    title="外すと、この注文には入れません（Amazon用と楽天用を取り違えていそうなとき）"
                    onChange={() => setOff(s => {
                      const n = new Set(s); n.has(x.oid) ? n.delete(x.oid) : n.add(x.oid); return n
                    })} />
                </td>
                <td style={td}><Item x={x} name={x.name} channel={x.channel} /></td>
                <td style={{ ...td, fontWeight: 600 }}>{x.sku}</td>
                <td style={td}>
                  {Object.entries(x.put).map(([k, v]) => (
                    <div key={k}>{label[k] || k}: <b>{v}</b></div>
                  ))}
                </td>
                <td style={{ ...td, color: C.sub }}>
                  {x.matched_by}
                  {x.history?.length > 0 && (
                    <div style={{ fontSize: 11, marginTop: 2 }}>{x.history.join('　')}</div>
                  )}
                </td>
                <td style={{ ...td, color: C.warn }}>{x.note}</td>
              </tr>
            ))}
          </tbody>
        </table>
      )}

      {!!failed.length && (
        <div style={{ marginTop: 8 }}>
          <div style={{ fontSize: 12, color: C.bad, fontWeight: 700 }}>
            入らなかったもの {failed.length}件
          </div>
          <table style={{ width: '100%', borderCollapse: 'collapse' }}>
            <thead>
              <tr>
                <th style={th}>注文No.</th>
                <th style={th}>SKU</th>
                <th style={th}>入れようとしたもの</th>
                <th style={th}>理由</th>
              </tr>
            </thead>
            <tbody>
              {failed.map(x => (
                <tr key={x.oid}>
                  <td style={td}>{x.oid}</td>
                  <td style={td}>{x.sku}</td>
                  <td style={td}>
                    {Object.entries(x.put || {}).map(([k, v]) => (
                      <div key={k}>{label[k] || k}: <b>{v}</b></div>
                    ))}
                  </td>
                  <td style={{ ...td, color: C.bad }}>{x.error}</td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}

      {!!skip.length && (
        <details style={{ marginTop: 8 }} open>
          <summary style={{ fontSize: 12, color: C.sub, cursor: 'pointer' }}>
            自動では入れられなかったもの {skip.length}件
            （候補があるものは選んで、1件ずつ「この商品で入れる」か、下の「まとめて入れる」を押してください）
          </summary>
          <div style={{ display: 'flex', gap: 8, alignItems: 'center', margin: '6px 0' }}>
            <button onClick={applyAllChoices} disabled={busy || !chosenAll.length}
              style={{ fontSize: 12, padding: '4px 12px', fontWeight: 700, borderRadius: 4,
                border: 'none', color: '#fff',
                background: chosenAll.length ? C.key : '#cbd5e1',
                cursor: chosenAll.length ? 'pointer' : 'default' }}>
              選んだ{chosenAll.length}件をまとめて入れる
            </button>
            <span style={{ fontSize: 11, color: C.sub }}>
              「どの商品？」で選んだものだけ入れます。選んでいないものは触りません
            </span>
          </div>
          <table style={{ width: '100%', borderCollapse: 'collapse', marginTop: 4 }}>
            <tbody>
              {skip.map(x => (
                <tr key={x.oid}>
                  <td style={{ ...td, width: '45%' }}><Item x={x} /></td>
                  <td style={td}>
                    {x.candidates?.length ? (
                      <div style={{ display: 'flex', gap: 6, alignItems: 'center', flexWrap: 'wrap' }}>
                        <select value={choice[x.oid] || ''}
                          onChange={e => setChoice(c => ({ ...c, [x.oid]: e.target.value }))}
                          style={{ fontSize: 12, padding: '3px 6px', maxWidth: 420 }}>
                          <option value="">どの商品？（{x.candidates.length}件）</option>
                          {x.candidates.map(c => (
                            <option key={c.sku} value={c.sku}>
                              [{c.channel}] {c.sku}　{(c.name || '').slice(0, 20)}{c.spec ? `（${c.spec.slice(0, 16)}）` : ''}
                              {c.history?.length ? `　／ ${c.history[0]}` : ''}
                            </option>
                          ))}
                        </select>
                        <button onClick={() => applyChoice(x.oid)} disabled={busy || !choice[x.oid]}
                          style={{ fontSize: 12, padding: '3px 10px', borderRadius: 4,
                            border: `1px solid ${C.key}`, background: '#fff', color: C.key,
                            cursor: choice[x.oid] ? 'pointer' : 'default',
                            opacity: choice[x.oid] ? 1 : 0.5 }}>
                          この商品で入れる
                        </button>
                        {/* 候補ごとの最近の発注。注文の数・日付と照らして、Amazon用か楽天用かを決める */}
                        <div style={{ width: '100%', fontSize: 11, color: C.sub, lineHeight: 1.6 }}>
                          {x.candidates.map(c => (
                            <div key={c.sku}>
                              <b style={{ color: C.text }}>{c.sku}</b>：
                              {c.history?.length ? c.history.join('　') : '最近の発注記録なし'}
                            </div>
                          ))}
                        </div>
                      </div>
                    ) : (
                      <span style={{ fontSize: 11, color: C.sub }}>
                        {x.reason}（商品マスタに無い商品です。梱包資材などならそのままで構いません）
                      </span>
                    )}
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        </details>
      )}
    </div>
  )
}


// onCreated(sid)：配送依頼ができたら呼ぶ。納品プランの画面がその便を選ぶのに使う
/** 倉庫に残っている数。控えが無ければ注文した数。 */
const stockOf = (r) => r.left_quantity ?? r.quantity

/**
 * WeChatの「ID：5911174 50点残っています」から注文番号と残数を読む。
 * 「30個のみ作業しました」は残数ではないので読まない。
 * 1行に番号が2つある文（合計で書いてある）も、分けられないので読まない。
 */
function parseLeft(text) {
  const half = text.replace(/[０-９]/g, c => String.fromCharCode(c.charCodeAt(0) - 0xFEE0))
  const items = [], bad = []
  half.split(/\r?\n/).map(s => s.trim()).filter(Boolean).forEach(line => {
    const ids = line.match(/(?<!\d)\d{7}(?!\d)/g) || []
    if (!ids.length) return
    const nums = [...line.replace(ids[0], ' ').matchAll(/(?<!\d)(\d{1,5})\s*(?:点|個|个|件|枚)/g)]
    if (ids.length === 1 && nums.length === 1 && /残|のこ|剩/.test(line)) {
      items.push({ oid: Number(ids[0]), qty: Number(nums[0][1]) })
    } else bad.push(line)
  })
  return { items, bad }
}

/** 倉庫の残数を、WeChatの文を貼って入れる。 */
function LeftFiller({ rows, onSaved, stuck, ask }) {
  const [copied, setCopied] = useState(false)
  const askText = '倉庫の在庫を確認したいです。以下の注文の残数を、1行に1件ずつ教えてください。\n'
    + '（例）ID：5911174　50点残っています。\n\n' + ask.map(r => `ID：${r.oid}`).join('\n')
  const copyAsk = async () => {
    try { await navigator.clipboard.writeText(askText); setCopied(true) }
    catch { setMsg({ ok: false, text: 'コピーできませんでした' }) }
  }
  const [text, setText] = useState('')
  const [busy, setBusy] = useState(false)
  const [msg, setMsg] = useState(null)
  const { items, bad } = parseLeft(text)
  const save = async () => {
    setBusy(true); setMsg(null)
    try {
      const r = await api.post('/taotaro/left', { items })
      setMsg({ ok: true, items: r.data.items || [] })
      setText('')
      onSaved()
    } catch (e) {
      setMsg({ ok: false, text: e?.response?.data?.detail || '入れられませんでした' })
    } finally { setBusy(false) }
  }
  return (
    <details style={{ margin: '0 0 10px', padding: '8px 10px', borderRadius: 6,
      border: `1px solid ${C.line}`, background: '#fff', fontSize: 12 }}>
      <summary style={{ cursor: 'pointer', fontWeight: 700 }}>
        📦 倉庫の残数を入れる（WeChatの文を貼る）
      </summary>
      <div style={{ color: C.sub, margin: '6px 0' }}>
        下の一覧で「送る」数を減らして配送依頼を出せば、残数は自動で引かれます。
        連絡が来たときや、倉庫の数を確かめたときだけ、ここに貼ってください。
      </div>
      {ask.length > 0 && (
        <button onClick={copyAsk} style={{ fontSize: 12, padding: '4px 10px', marginBottom: 6,
          border: `1px solid ${C.key}`, color: C.key, background: '#fff', borderRadius: 5, cursor: 'pointer' }}>
          {copied ? '✓ コピーしました' : `残数を聞く文をコピー（${ask.length}件）`}
        </button>
      )}
      {stuck.length > 0 && (
        <div style={{ color: C.warn, marginBottom: 6 }}>
          便に入っていて、倉庫に残りがある注文：
          {stuck.map(x => `${x.oid}（${x.out_id || '管理番号なし'}）残り${x.left_quantity}個・便${x.sid}`).join('、')}
        </div>
      )}
      <textarea value={text} onChange={e => setText(e.target.value)} rows={4}
        placeholder={'ID：5911174　50点残っています。\nID：5965007　2点残っています。'}
        style={{ width: '100%', boxSizing: 'border-box', fontSize: 13, padding: 8,
          border: `1px solid ${C.line}`, borderRadius: 4 }} />
      {items.map(x => {
        const r = rows.find(y => y.oid === x.oid)
        return (
          <div key={x.oid} style={{ padding: '2px 0' }}>
            注文{x.oid}　{r ? `${r.out_id || '管理番号なし'}　注文 ${r.quantity}個 → ` : '（この一覧に無い注文）　'}
            <b>残り {x.qty}個</b>
          </div>
        )
      })}
      {bad.map((b, i) => (
        <div key={i} style={{ color: C.warn }}>⚠ 残数を読み取れませんでした（入れません）：{b}</div>
      ))}
      {items.length > 0 && (
        <button onClick={save} disabled={busy}
          style={{ marginTop: 6, padding: '6px 14px', border: 'none', borderRadius: 6,
            background: busy ? '#cbd5e1' : C.key, color: '#fff', fontWeight: 700,
            cursor: busy ? 'default' : 'pointer' }}>
          {busy ? '入れています…' : `この${items.length}件の残数を入れる`}
        </button>
      )}
      {msg && !msg.ok && <div style={{ color: C.bad, marginTop: 6 }}>{msg.text}</div>}
      {msg?.ok && msg.items.map(x => (
        <div key={x.oid} style={{ color: x.sid ? C.bad : C.good, marginTop: 4 }}>
          注文{x.oid}（{x.out_id || '管理番号なし'}）：残り {x.left}個 で控えました
          {x.sid ? `　⚠ この注文はもう便${x.sid}に入っています。便には注文数の${x.ordered}個で載っています` : ''}
        </div>
      ))}
    </details>
  )
}

// channel：'amazon'（配送依頼・納品プラン）か 'rakuten'（楽天の配送依頼）。その担当の注文だけを出す
export default function CreateSendOrder({ onCreated, channel = 'amazon' } = {}) {
  const [opts, setOpts] = useState(null)
  const [rows, setRows] = useState([])
  const [picked, setPicked] = useState(() => new Set())
  // 今回送る個数（注文番号ごと）。書き換えたものだけ入る
  const [useQty, setUseQty] = useState({})
  // 便に入ったまま、倉庫に残りがある注文
  const [stuck, setStuck] = useState([])
  // 楽天の在庫の状況（SKUごと）と、船便の所要日数
  const [hints, setHints] = useState({})
  const [seaDays, setSeaDays] = useState(0)
  const [way, setWay] = useState('')
  const [addrId, setAddrId] = useState('')
  const [flag, setFlag] = useState(3)
  const [note, setNote] = useState('')
  const [q, setQ] = useState('')
  const [err, setErr] = useState('')
  const [busy, setBusy] = useState(false)
  const [result, setResult] = useState(null)
  // 選んだ注文の確認結果。タオタロウの配送依頼は、セット組みの付属品が
  // 入っていなくても通ってしまうので、ここで止める
  const [check, setCheck] = useState({ kinds: {}, problems: [] })
  const [checking, setChecking] = useState(false)
  const [override, setOverride] = useState(false)

  const load = useCallback(async () => {
    setErr('')
    try {
      // 注文は新しい順に返ってくる。1ページ（100件）だけ読んでいたため、
      // 発注から日が経って後ろへ押し出された注文が画面に出てこなかった
      // （a025_white・a023_orange が倉庫に着いているのに出なかった）。
      // 確かめ（send_check）は5ページぶん見ているので、そちらに揃える
      const fetchOrders = async () => {
        const items = []
        for (let page = 1; page <= 5; page++) {
          const r = await api.get('/taotaro/orders', { params: { page, limit: 100 } })
          items.push(...(r.data.items || []))
          if (!r.data.has_more_pages) break
        }
        return items
      }
      const [o, items] = await Promise.all([
        api.get('/taotaro/ship-options'),
        fetchOrders(),
      ])
      setOpts(o.data)
      // 入庫済み（state 4）で、まだどの便にも入っていないものが対象
      const arrived = items.filter(x => x.state === 4 && !x.sid)
      // Amazon／楽天の振り分けと自社の商品名は、商品マスタだけで決まるので先に取る。
      // セット組みの確かめ（タオタロウを読むので遅い）を待たずに出す
      try {
        const c = await api.post('/taotaro/classify', {
          // fba・asin・fnsku は、同じSKUをAmazonと楽天の両方で使っている商品の見分けに使う
          orders: arrived.map(x => ({ oid: x.oid, out_id: x.out_id, url: x.url, sku_props: x.sku_props,
            fba: x.fba, asin: x.asin, fnsku: x.fnsku,
            // どちらで発注したかを、発注履歴の日付と数から見つけるのに使う
            created_at: x.created_at, quantity: x.ordered_quantity ?? x.quantity })),
        })
        setCheck(prev => ({ ...prev, kinds: c.data.kinds || {} }))
        // 楽天の在庫から、船便で間に合うかを見る。
        // 振り分けで決まったSKUで引く（管理番号と違うことがある）
        const kinds = c.data.kinds || {}
        const skus = [...new Set(arrived
          .map(x => (kinds[x.oid] || {}).sku || x.out_id)
          .filter(Boolean))]
        try {
          const h = await api.post('/taotaro/stock-hints', { skus })
          setHints(h.data.items || {})
          setSeaDays(h.data.sea_days || 0)
        } catch { /* 在庫が見られなくても配送依頼は出せる */ }
      } catch { /* 取れなければ send-check の結果を待つ */ }
      setRows(arrived)
      setStuck(items.filter(x => x.sid && x.left_quantity > 0))
    } catch (e) {
      setErr(e?.response?.data?.detail || '読み込めませんでした')
    }
  }, [])

  useEffect(() => { load() }, [load])

  // 倉庫にある実物の個数。残数の控えが無ければ、注文した数×入数
  const piecesOf = (r) => r.left_quantity
    ?? r.quantity * (((check.kinds || {})[r.oid] || {}).pack_size || 1)
  // 送る数が注文した数と違うものだけ {注文番号: 個数}
  const useMap = () => {
    const m = {}
    rows.filter(r => picked.has(r.oid)).forEach(r => {
      const n = useQty[r.oid] ?? piecesOf(r)
      if (r.left_quantity != null || n !== piecesOf(r)) m[r.oid] = n
    })
    return m
  }

  // 選び直すたびに確かめる（少し待ってから。連続でチェックしたときに何度も呼ばない）
  useEffect(() => {
    if (!rows.length) return
    setChecking(true)
    const t = setTimeout(async () => {
      try {
        const r = await api.post('/taotaro/send-check', { oids: [...picked], use: useMap() })
        // 見分け（kinds）は先に取ってあるので、上書きではなく足す
        setCheck(prev => ({ kinds: { ...(prev.kinds || {}), ...((r.data || {}).kinds || {}) },
          problems: (r.data || {}).problems || [] }))
      } catch (e) {
        setCheck(prev => ({ kinds: prev.kinds || {}, problems: [{ level: 'warn', add_oids: [],
          text: '確認できませんでした：' + (e?.response?.data?.detail || e.message) }] }))
      } finally { setChecking(false) }
    }, 400)
    setOverride(false)
    return () => clearTimeout(t)
  }, [picked, rows, useQty])

  // 何個・どの便で送るかのおすすめ（納品プランの「計算する」と同じ計算）。
  // 別の画面にあると、配送依頼を出す前に見忘れるので、ここで各商品の横に出す
  const [splitBySku, setSplitBySku] = useState({})
  const [splitMsg, setSplitMsg] = useState('計算中…')
  useEffect(() => {
    // FBAへ何個送るかのおすすめはAmazonだけ
    if (channel !== 'amazon') { setSplitMsg('楽天'); return }
    api.get('/fba-plan/restock-split')
      .then(r => {
        const m = {}
        ;(r.data.items || []).forEach(x => { m[x.sku] = x })
        setSplitBySku(m)
        setSplitMsg((r.data.items || []).length ? '' : (r.data.note || ''))
      })
      .catch(e => setSplitMsg('計算できませんでした：' + (e?.response?.data?.detail || e.message)))
  }, [])

  // 選んだ便のおすすめがある商品の注文を選ぶ。付属品は本体と一緒に選ぶ
  const pickByPlan = () => {
    const key = way === 'air' ? 'air_pieces' : 'sea_pieces'
    const n = new Set()
    const groups = new Set()
    rows.filter(r => inChan(r, 'amazon')).forEach(r => {
      const k = kindOf(r)
      if (k.kind === 'component') return
      const rec = splitBySku[k.sku || r.out_id]
      if (rec && rec[key] > 0) { n.add(r.oid); groups.add(k.sku || r.out_id) }
    })
    rows.forEach(r => {
      const k = kindOf(r)
      if (k.kind === 'component' && groups.has(k.group)) n.add(r.oid)
    })
    setPicked(n)
  }

  const errors = (check.problems || []).filter(p => p.level === 'error')
  const blocked = errors.length > 0 && !override
  const addOids = (oids) => setPicked(s => {
    const n = new Set(s)
    oids.forEach(o => n.add(o))
    return n
  })

  // Amazon と楽天は同じ倉庫に入るが、送り先も作業も違うので画面を分けた。
  // この画面はどちらか一方だけを出す
  const chan = channel
  const kindOf = (r) => (check.kinds || {})[r.oid] || {}
  const chanOf = (r) => {
    const k = kindOf(r)
    if (k.kind === 'noid') return 'noid'
    if (k.channel === 'both') return 'both'
    return k.channel || (k.kind === 'unknown' ? 'unknown' : '')
  }
  // 商品マスタでの見分けが返ってきたか
  const kindsReady = Object.keys(check.kinds || {}).length > 0
  // 見分けがつくまでは、Amazon・楽天のタブには何も出さない（混ざって見えるため）
  // 両方で売っている（both）・マスタに無い（unknown）・管理番号なし（noid）は、
  // どちらの担当か決められないので両方の画面に出す（noid は一番下）
  const inChan = (r, c) => kindsReady && (chanOf(r) === c
    || ['both', 'unknown', 'noid'].includes(chanOf(r)))
  const countOf = (c) => rows.filter(r => inChan(r, c)).length
  const noidCount = rows.filter(r => chanOf(r) === 'noid').length
  const shown = rows
    .filter(r => inChan(r, chan))
    .filter(r => !q.trim()
      || matchesQuery(q, [r.out_id, r.title, r.title_trans, kindOf(r).name, kindOf(r).sku]))
    // 本体のすぐ下に付属品が来るよう、本体のSKUでまとめて並べる
    .sort((a, b) => {
      const na = chanOf(a) === 'noid' ? 1 : 0, nb = chanOf(b) === 'noid' ? 1 : 0
      if (na !== nb) return na - nb
      const ga = kindOf(a).group || a.out_id || '', gb = kindOf(b).group || b.out_id || ''
      if (ga !== gb) return ga < gb ? -1 : 1
      const ca = kindOf(a).kind === 'component' ? 1 : 0
      const cb = kindOf(b).kind === 'component' ? 1 : 0
      return ca - cb
    })
  const daysAgo = (iso) => {
    if (!iso) return null
    const d = Math.floor((Date.now() - new Date(iso).getTime()) / 86400000)
    return isNaN(d) ? null : d
  }

  const toggle = (oid) => setPicked(s => {
    const n = new Set(s)
    if (n.has(oid)) n.delete(oid); else n.add(oid)
    return n
  })

  const allShownPicked = shown.length > 0 && shown.every(r => picked.has(r.oid))
  const toggleAll = () => setPicked(s => {
    const n = new Set(s)
    if (allShownPicked) shown.forEach(r => n.delete(r.oid))
    else shown.forEach(r => n.add(r.oid))
    return n
  })

  // 送る前に、何がどこへ行くのかを文章で見せる。
  // 押したあとに「違う便だった」では取り返しがつかない
  const wayDef = (opts?.ways || []).find(w => w.key === way)
  const addrDef = (opts?.addresses || []).find(a => String(a.address_id) === String(addrId))
  // 一部を使った注文は、便には注文数で載る。実際の数を備考で伝える
  const uses = useMap()
  const badUse = rows.filter(r => r.oid in uses
    && !(Number.isInteger(uses[r.oid]) && uses[r.oid] > 0 && uses[r.oid] <= piecesOf(r)))
  const leftNote = rows.filter(r => r.oid in uses).map(r => {
    const rest = piecesOf(r) - uses[r.oid]
    return rest > 0
      ? `注文${r.oid}は${uses[r.oid]}個だけ使ってください（残り${rest}個は倉庫に保管）`
      : `注文${r.oid}は倉庫の残り${uses[r.oid]}個を全部使ってください`
  }).join('、')
  const fullNote = [note.trim(), leftNote].filter(Boolean).join('　')
  const remarkPreview = [opts?.always_remark, wayDef?.note, fullNote]
    .filter(Boolean).join('　')

  // 送るボタンは画面の下に貼り付いているので、一覧の途中で押すと
  // 結果が画面の外になる。結果のところまで動かす
  const resultRef = useRef(null)
  const showResult = () => setTimeout(() =>
    resultRef.current?.scrollIntoView({ block: 'center' }), 50)

  const submit = async () => {
    if (!picked.size || !way || !addrId || blocked || checking || badUse.length) return
    // 長い備考は途中で切れて送られる。数の指示が欠けるので止める
    if (remarkPreview.length > 1000) {
      setErr(`備考が${remarkPreview.length}文字あります。1000文字までなので、便を分けてください`)
      return
    }
    const msg = '配送依頼を出します。\n\n'
      + `便　　：${wayDef.delivery_name}\n`
      + `届け先：${addrDef.consignee}\n`
      + `注文　：${picked.size}件\n`
      + `備考　：${remarkPreview}\n\n`
      + 'よろしいですか？'
    if (!window.confirm(msg)) return
    setBusy(true); setErr(''); setResult(null)
    try {
      const r = await api.post('/taotaro/send-orders', {
        oids: [...picked], way, address_id: Number(addrId),
        made_in_china_flag: Number(flag), note: fullNote, use: uses,
      })
      setResult(r.data)
      if (r.data?.sid && onCreated) onCreated(r.data.sid)
      setPicked(new Set())
      setUseQty({})
      load().then(showResult)     // 送った注文が消えて位置がずれるので、もう一度
    } catch (e) {
      setErr(e?.response?.data?.detail || '出せませんでした')
    } finally { setBusy(false); showResult() }
  }

  if (!opts) {
    return <div style={{ padding: 20, color: C.sub, fontSize: 13 }}>
      {err || '読み込み中...'}
    </div>
  }

  const dests = (opts.addresses || []).filter(a => a.type === 1)

  return (
    <div>
      {err && <div style={{ color: C.bad, fontSize: 12, marginBottom: 8 }}>{err}</div>}

      {/* 先に管理番号を入れておく。空のままだとAmazon・楽天の見分けや
          付属品のチェックができず、取り込みでも照合できない */}
      <div style={{ fontSize: 14, fontWeight: 700, margin: '4px 0 6px' }}>
        はじめに：管理番号の空いている注文があれば入れる
      </div>
      <IdFiller onApplied={load} channel={channel} />

      <div style={{ fontSize: 14, fontWeight: 700, margin: '16px 0 6px' }}>① 便と届け先を選ぶ</div>
      <div style={{ display: 'flex', gap: 10, alignItems: 'flex-end',
        flexWrap: 'wrap', marginBottom: 12, padding: 10,
        background: '#f8fafc', borderRadius: 6 }}>
        <label style={{ fontSize: 12, color: C.sub }}>
          <div style={{ marginBottom: 3 }}>便</div>
          <select value={way} onChange={e => setWay(e.target.value)}
            style={{ fontSize: 13, padding: '5px 8px', minWidth: 180 }}>
            <option value="">選んでください</option>
            {opts.ways.map(w => (
              <option key={w.key} value={w.key}>{w.label}</option>
            ))}
          </select>
        </label>
        <label style={{ fontSize: 12, color: C.sub }}>
          <div style={{ marginBottom: 3 }}>届け先</div>
          <select value={addrId} onChange={e => setAddrId(e.target.value)}
            style={{ fontSize: 13, padding: '5px 8px', minWidth: 220 }}>
            <option value="">選んでください</option>
            {dests.map(a => (
              <option key={a.address_id} value={a.address_id}>{a.consignee}</option>
            ))}
          </select>
        </label>
        <label style={{ fontSize: 12, color: C.sub }}>
          <div style={{ marginBottom: 3 }}>MADE IN CHINA シール</div>
          <select value={flag} onChange={e => setFlag(e.target.value)}
            style={{ fontSize: 13, padding: '5px 8px' }}>
            <option value={3}>貼らない</option>
            <option value={1}>記載のない商品すべてに貼る</option>
            <option value={2}>外国語表記のあるものだけ貼る</option>
          </select>
        </label>
        <label style={{ fontSize: 12, color: C.sub, flex: 1, minWidth: 200 }}>
          <div style={{ marginBottom: 3 }}>備考に足すこと（任意）</div>
          <input value={note} onChange={e => setNote(e.target.value)}
            placeholder="例：10/25までに出してください"
            style={{ fontSize: 13, padding: '5px 8px', width: '100%',
              border: `1px solid ${C.line}`, borderRadius: 4 }} />
        </label>
      </div>

      <div style={{ fontSize: 12, color: C.sub, marginBottom: 10 }}>
        備考はこう入ります：<b style={{ color: C.text }}>{remarkPreview || '—'}</b>
      </div>

      <div style={{ fontSize: 14, fontWeight: 700, margin: '14px 0 2px' }}>② 送る注文を選ぶ</div>
      {/* 便は1つしか選べない。1行でも切れていれば、ここでまとめて知らせる。
          全部を航空便にすると送料が跳ねるので、切れているものだけ
          別の便に分ける案内も出す */}
      {(() => {
        const urgent = rows.filter(r => {
          const k = kindOf(r)
          const h = hints[k.sku || r.out_id]
          return h && h.level !== 'ok'
        })
        if (!urgent.length) return null
        const outs = urgent.filter(r => {
          const k = kindOf(r)
          return (hints[k.sku || r.out_id] || {}).level === 'out'
        })
        return (
          <div style={{ margin: '6px 0 8px', padding: '8px 10px', borderRadius: 6,
            background: '#fef2f2', border: '1px solid #fecaca', fontSize: 12, color: '#b91c1c' }}>
            <b>船便では間に合わない商品が {urgent.length}件あります</b>
            {outs.length > 0 && <span>（うち在庫0が {outs.length}件）</span>}
            <div style={{ color: '#7f1d1d', marginTop: 3, fontWeight: 400 }}>
              {urgent.map(r => (kindOf(r).sku || r.out_id)).join('、')}
              　… この便を<b>航空便</b>にするか、急ぎのものだけ別の便に分けてください。
              全部を航空便にすると送料が大きく変わります。
            </div>
          </div>
        )
      })()}
      {chan === 'amazon' ? (
        <div style={{ fontSize: 12, color: C.sub, marginBottom: 8 }}>
          右の「おすすめ」は、いまの売れ行きとFBA在庫から計算した数です（航空便＝欠品しそうな分だけ、船便＝目標日数までの残り）。
          便を選んでから「おすすめで選ぶ」を押すと、その便で送る商品と付属品にチェックが入ります。
          おすすめより多い注文は、チェックを入れて「送る」の数を減らせます（備考に自動で書かれ、残りは倉庫の残数になります）。
          付属品が足りないなどの問題は、③の上に赤で出ます。
        </div>
      ) : (
        <div style={{ fontSize: 12, color: C.sub, marginBottom: 8 }}>
          倉庫に着いている楽天の注文です。送るものにチェックを入れてください。
          Amazonの注文はここには出ません（「配送依頼・納品プラン」で出します）。
          どちら用か決められない注文（管理番号が無いものなど）は、両方の画面に出ます。
        </div>
      )}
      <div style={{ display: 'flex', gap: 10, alignItems: 'center',
        flexWrap: 'wrap', marginBottom: 8 }}>
        <span style={{ fontSize: 13, fontWeight: 700, padding: '5px 12px', borderRadius: 6,
          background: chan === 'rakuten' ? '#fee2e2' : '#dbeafe',
          color: chan === 'rakuten' ? '#b91c1c' : '#1d4ed8' }}>
          {chan === 'rakuten' ? '楽天' : 'Amazon'}の注文（{countOf(chan)}件）
        </span>
        <input value={q} onChange={e => setQ(e.target.value)}
          placeholder="SKU・商品名で絞り込み"
          style={{ padding: '6px 10px', border: `1px solid ${C.line}`,
            borderRadius: 6, fontSize: 13, width: 200 }} />
        <span style={{ fontSize: 12, color: C.sub }}>
          選択中 <b style={{ color: C.text }}>{picked.size}</b>件
          {!kindsReady && rows.length > 0 && '　（Amazon・楽天を見分けています…）'}
          {kindsReady && noidCount > 0 && `　管理番号の無い注文 ${noidCount}件は一番下にあります（どちら用か決められないため両方の画面に出ます）`}
        </span>
        {chan === 'amazon' && (
          <button onClick={pickByPlan} disabled={!way || !!splitMsg}
            title={!way ? '先に便を選んでください' : ''}
            style={{ fontSize: 12, padding: '5px 10px', borderRadius: 6,
              border: `1px solid ${C.key}`, background: '#fff', color: C.key,
              cursor: (!way || splitMsg) ? 'default' : 'pointer', opacity: (!way || splitMsg) ? 0.5 : 1 }}>
            ✓ おすすめで選ぶ（{way === 'air' ? '航空便' : way === 'sea' ? '船便' : '便を選んでから'}）
          </button>
        )}
      </div>

      <LeftFiller rows={rows} onSaved={load} stuck={stuck}
        ask={picked.size ? shown.filter(r => picked.has(r.oid)) : shown} />

      <table style={{ width: '100%', borderCollapse: 'collapse',
        background: '#fff', border: `1px solid ${C.line}` }}>
        <thead>
          <tr>
            <th style={th}>
              <input type="checkbox" checked={allShownPicked} onChange={toggleAll} />
            </th>
            <th style={th}>商品</th>
            <th style={{ ...th, textAlign: 'right' }}>数</th>
            <th style={th}>倉庫に来て</th>
            {chan === 'amazon' && <th style={th}>Amazon在庫</th>}
            <th style={th}>
              {chan === 'amazon' ? 'おすすめ（いまの売れ行きで計算）' : ''}
              {chan === 'amazon' && splitMsg && <span style={{ fontWeight: 400, marginLeft: 6 }}>{splitMsg}</span>}
            </th>
          </tr>
        </thead>
        <tbody>
          {shown.map(r => {
            // 本体か付属品か。付属品は管理番号が違っていても仕様で見分けた結果
            const k = kindOf(r)
            const tag = { body: ['本体', '#dbeafe', '#1d4ed8'],
              component: ['付属品', '#fef3c7', '#92400e'],
              unknown: ['マスタに無い', '#fee2e2', '#b91c1c'],
              noid: ['管理番号なし', '#f1f5f9', '#64748b'] }[k.kind]
            const ch = { amazon: 'Amazon', rakuten: '楽天', both: 'Amazon・楽天' }[k.channel]
            const isComp = k.kind === 'component'
            const rec = !isComp ? splitBySku[k.sku || r.out_id] : null
            // 付属品は本体の下にぶら下げる。ただし本体がこの一覧に無い
            // （もう便に入った・出荷済み）ときに下げると、直前の別商品の
            // 子に見える（替えロールがおしりふきウォーマーの下に出た）。
            // そのときは下げずに、どの本体のものかを文字で出す
            const parentHere = isComp && k.group
              && shown.some(x => (kindOf(x).sku || x.out_id) === k.group)
            const orphan = isComp && !parentHere
            const d = daysAgo(r.arrived_at)
            const spec = (r.sku_props || []).map(p => p.value).join(' / ')
            return (
              <Fragment key={r.oid}>
              <tr style={{ background: picked.has(r.oid) ? '#eff6ff' : '#fff' }}>
                <td style={td}>
                  <input type="checkbox" checked={picked.has(r.oid)}
                    onChange={() => toggle(r.oid)} />
                </td>
                <td style={{ ...td, paddingLeft: (isComp && !orphan) ? 34 : 8 }}>
                  <div style={{ display: 'flex', gap: 8, alignItems: 'flex-start' }}>
                    {isComp && !orphan && <span style={{ color: C.sub }}>└</span>}
                    {r.image
                      ? <img src={r.image.startsWith('//') ? 'https:' + r.image : r.image} alt=""
                          referrerPolicy="no-referrer" loading="lazy"
                          onError={e => { e.currentTarget.style.visibility = 'hidden' }}
                          style={{ width: 40, height: 40, objectFit: 'cover', borderRadius: 4,
                            border: `1px solid ${C.line}`, flex: '0 0 40px' }} />
                      : <span style={{ width: 40, height: 40, background: '#f1f5f9', borderRadius: 4, flex: '0 0 40px' }} />}
                    <div style={{ minWidth: 0 }}>
                      <div style={{ fontSize: 13, fontWeight: 600, color: C.text }}
                        title={k.name || r.title_trans || r.title || ''}>
                        {shortName(k.name || r.title_trans || r.title || '')}
                      </div>
                      <div style={{ fontSize: 11, color: C.sub, marginTop: 2 }}>
                        {tag && <span style={{ fontSize: 10, padding: '1px 5px', borderRadius: 4,
                          background: tag[1], color: tag[2], marginRight: 5 }}>{tag[0]}</span>}
                        {/* 両方で売っている商品は、どちらで発注したかを出す */}
                        {(k.channel === 'both' || k.ordered_by) && (() => {
                          const [text, bg, fg] = {
                            rakuten: ['楽天で発注', '#fee2e2', '#b91c1c'],
                            amazon: ['Amazonで発注', '#ffedd5', '#c2410c'],
                          }[k.ordered_by] || [`${ch || 'Amazon・楽天'}（発注元は不明）`, '#f1f5f9', C.sub]
                          return <span style={{ fontSize: 10, padding: '1px 5px', borderRadius: 4,
                            background: bg, color: fg, marginRight: 5 }}>{text}</span>
                        })()}
                        <b style={{ color: C.text }}>{r.out_id || '—'}</b>
                        {isComp && k.sku && k.sku !== r.out_id && (
                          <span style={{ color: C.warn }}>　→ {k.sku} とみなしました</span>
                        )}
                        {spec && <span>　{spec}</span>}
                        <span>　注文{r.oid}</span>
                      </div>
                      {/* 楽天の在庫から、船便で間に合うかを出す。
                          便は1つしか選べないので、1行でも赤ければ
                          上にまとめて出している */}
                      {(() => {
                        const h = hints[k.sku || r.out_id]
                        if (!h || h.level === 'ok') return null
                        const out = h.level === 'out'
                        return (
                          <div style={{ fontSize: 11, marginTop: 3, fontWeight: 700,
                            color: out ? C.bad : C.warn }}>
                            {out ? '🔴 楽天在庫 0' : `🟠 楽天在庫 ${h.stock}（あと${h.days_left}日）`}
                            {h.daily > 0 && <span style={{ fontWeight: 400 }}>　1日 {h.daily}個</span>}
                            <span style={{ fontWeight: 400 }}>
                              　船便（約{seaDays}日）では間に合いません
                            </span>
                          </div>
                        )
                      })()}
                      {/* 再梱包・納品の指示。倉庫へ送る前に見るものなので
                          ここに出す。これが無いと、商品マスタを開き直さないと
                          「どう包むか」が分からなかった。
                          指示はAmazon商品マスタのものなので、楽天の配送依頼には
                          出さない（両方で売る商品で、FBA用の包み方が楽天にも
                          出ていた。y127「ピンクの袋に入れる」など） */}
                      {k.note && channel !== 'rakuten' && (
                        <div style={{ fontSize: 11, marginTop: 4, padding: '4px 7px',
                          background: '#fff7ed', border: '1px solid #fed7aa',
                          borderRadius: 4, color: '#9a3412', whiteSpace: 'pre-wrap' }}>
                          <b>再梱包指示</b>
                          {k.note_from && (
                            <span style={{ fontWeight: 400, color: C.sub }}>
                              （{k.note_from} の指示）
                            </span>
                          )}
                          <b>：</b>{k.note}
                        </div>
                      )}
                    </div>
                  </div>
                </td>
                <td style={{ ...td, textAlign: 'right', fontSize: 13, fontWeight: 600 }}>
                  {stockOf(r)}
                  {r.left_quantity != null && (
                    <div style={{ fontSize: 10, fontWeight: 700, color: C.warn }}>残数（注文 {r.quantity * (k?.pack_size || 1)}）</div>
                  )}
                  {/* 一部だけ送るとき。備考に書き、倉庫の残数からも引く */}
                  {picked.has(r.oid) && (() => {
                    const n = useQty[r.oid] ?? piecesOf(r)
                    const ng = badUse.some(x => x.oid === r.oid)
                    const part = n !== piecesOf(r)
                    return (
                      <div style={{ fontSize: 11, fontWeight: 400, whiteSpace: 'nowrap', marginTop: 3 }}>
                        送る <input type="number" min={1} max={piecesOf(r)}
                          value={Number.isNaN(n) ? '' : n}
                          onChange={e => {
                            const v = parseInt(e.target.value, 10)
                            setUseQty(s => ({ ...s, [r.oid]: v }))
                          }}
                          style={{ width: 58, fontSize: 12, textAlign: 'right', padding: '2px 4px',
                            borderRadius: 4, border: `1px solid ${ng ? C.bad : C.line}`,
                            background: part ? '#fef9c3' : '#fff' }} />
                        {part && !ng && <div style={{ color: C.warn }}>倉庫に残す {piecesOf(r) - n}</div>}
                      </div>
                    )
                  })()}
                  {/* 付属品の注文の数量は仕入先の単位（10巻で1つ など）。
                      セット組みに使えるのは掛け算したあとの数なので、併記する */}
                  {k?.pack_size > 1 && r.left_quantity == null && (
                    <div style={{ fontSize: 10, fontWeight: 400, color: C.sub }}>
                      ×{k.pack_size}入＝{r.quantity * k.pack_size}個
                    </div>
                  )}
                </td>
                <td style={{ ...td, whiteSpace: 'nowrap', color: d !== null && d >= 70 ? C.bad : C.sub }}>
                  {d === null ? '—' : `${d}日`}
                  {d !== null && d >= 70 && <div style={{ fontSize: 10 }}>無料保管あと{Math.max(0, 90 - d)}日</div>}
                </td>
                {/* 「あと何個送るか」はFBAにいま何個あるかで変わる。
                    おすすめの数が妥当かを、ここを見て判断する。
                    納品中（日本へ輸送中）とFC内の作業中は意味が違うので分ける */}
                {chan === 'amazon' && (
                  <td style={{ ...td, whiteSpace: 'nowrap' }}>
                    {rec ? (
                      <>
                        <div style={{ fontWeight: 700,
                          color: rec.fba_available > 0 ? C.text : C.bad }}>
                          受領済 {rec.fba_available ?? 0}個
                        </div>
                        {/* 「納品中」の合計だけだと、まだ出していない分まで
                            輸送中に見える。物がどこにあるかで分けて出す */}
                        {rec.fba_inbound_shipped > 0 && (
                          <div style={{ color: '#7c3aed', fontWeight: 700 }}>
                            輸送中 {rec.fba_inbound_shipped}個
                          </div>
                        )}
                        {rec.fba_inbound_working > 0 && (
                          <div style={{ color: C.warn }}>
                            未発送 {rec.fba_inbound_working}個
                          </div>
                        )}
                        {rec.fba_inbound_receiving > 0 && (
                          <div style={{ color: C.sub }}>受領処理中 {rec.fba_inbound_receiving}個</div>
                        )}
                        {rec.fba_processing > 0 && (
                          <div style={{ color: C.sub }}>FC作業中 {rec.fba_processing}個</div>
                        )}
                        {rec.fba_transshipment > 0 && (
                          <div style={{ color: C.sub }}>FC移動中 {rec.fba_transshipment}個</div>
                        )}
                      </>
                    ) : <span style={{ color: '#cbd5e1' }}>—</span>}
                  </td>
                )}
                <td style={{ ...td, whiteSpace: 'nowrap' }}>
                  {rec ? (
                    <>
                      {rec.air_pieces > 0 && <span style={{ color: '#7c3aed', fontWeight: 700, marginRight: 8 }}>✈ 航空便 {rec.air_pieces}個</span>}
                      {rec.sea_pieces > 0 && <span style={{ color: C.key, fontWeight: 700, marginRight: 8 }}>🚢 船便 {rec.sea_pieces}個</span>}
                      {rec.keep_pieces > 0 && <span style={{ color: C.sub, marginRight: 8 }}>倉庫に残す {rec.keep_pieces}個</span>}
                      <div style={{ fontSize: 10, color: C.sub }}>
                        日販 {rec.daily}　FBA在庫 {rec.fba_days === null ? '—' : `${rec.fba_days}日分`}
                        {rec.rakuten_reserve > 0 && `　楽天ぶん取り置き ${rec.rakuten_reserve}個`}
                      </div>
                    </>
                  ) : orphan ? (
                    <span style={{ fontSize: 11, color: C.warn }}>
                      本体（{k.group}）はこの一覧にありません
                    </span>
                  ) : isComp ? <span style={{ fontSize: 11, color: C.sub }}>本体と一緒に送る</span>
                    : <span style={{ fontSize: 11, color: '#cbd5e1' }}>—</span>}
                </td>
              </tr>
              {/* 同じ本体を別の売り方でも出している商品（歯ブラシスタンドの
                  「のみ」と「チューブ絞りセット」）。倉庫の在庫はどちらにも
                  回せるので、もう一方のFBA在庫と日販も同じ形で並べる。
                  便の数は本体の行で決めるので、こちらには入れない */}
              {(rec?.siblings || []).map(m => (
                <tr key={r.oid + ':' + m.sku} style={{ background: '#fafafa' }}>
                  <td style={td}></td>
                  <td style={td}>
                    <div style={{ display: 'flex', gap: 8, alignItems: 'center' }}>
                      <span style={{ width: 40, flex: '0 0 40px', textAlign: 'right',
                        color: '#cbd5e1' }}>└</span>
                      <div style={{ minWidth: 0 }}>
                        <div style={{ fontSize: 13, fontWeight: 600, color: C.text }}
                          title={m.name}>{shortName(m.name)}</div>
                        <div style={{ fontSize: 11, color: C.sub, marginTop: 2 }}>
                          <span style={{ fontSize: 10, padding: '1px 5px', borderRadius: 4,
                            background: '#ede9fe', color: '#5b21b6', marginRight: 5 }}>別の売り方</span>
                          <b style={{ color: C.text }}>{m.sku}</b>
                          <span>　同じ本体。倉庫の在庫はこちらにも回せます</span>
                        </div>
                      </div>
                    </div>
                  </td>
                  <td style={{ ...td, textAlign: 'right', color: '#cbd5e1' }}>—</td>
                  <td style={{ ...td, color: '#cbd5e1' }}>—</td>
                  {chan === 'amazon' && (
                    <td style={{ ...td, whiteSpace: 'nowrap' }}>
                      <div style={{ fontWeight: 700,
                        color: m.fba_available > 0 ? C.text : C.bad }}>
                        受領済 {m.fba_available ?? 0}個
                      </div>
                      {m.fba_inbound > 0 && (
                        <div style={{ color: '#7c3aed' }}>納品中 {m.fba_inbound}個</div>
                      )}
                    </td>
                  )}
                  <td style={{ ...td, whiteSpace: 'nowrap' }}>
                    <div style={{ fontSize: 10, color: C.sub }}>
                      日販 {m.daily}　FBA在庫 {m.fba_days === null ? '—' : `${m.fba_days}日分`}
                    </div>
                  </td>
                </tr>
              ))}
              </Fragment>
            )
          })}
          {!shown.length && (
            <tr><td colSpan={chan === 'amazon' ? 6 : 5} style={{ ...td, color: C.sub, textAlign: 'center',
              padding: 24 }}>
              {rows.length && !kindsReady ? 'Amazon・楽天を見分けています…'
                : rows.length ? (chan === 'amazon' ? 'Amazonの商品で倉庫に着いているものはありません'
                  : chan === 'rakuten' ? '楽天の商品で倉庫に着いているものはありません'
                  : '絞り込みに合うものがありません')
                : '配送依頼に入れられる注文（入庫済み）がありません'}
            </td></tr>
          )}
        </tbody>
      </table>

      {/* ③ 確かめて送る。一覧が長くても見えるよう、画面の下に貼り付ける */}
      {(() => {
        const off = busy || checking || blocked || badUse.length > 0 || !picked.size || !way || !addrId
        const why = !picked.size ? '注文を選んでください'
          : !way ? '①で便を選んでください'
          : !addrId ? '①で届け先を選んでください'
          : checking ? '確かめています…'
          : badUse.length ? `送る数を直してください（${badUse.map(r => r.out_id || r.oid).join('、')}）`
          : blocked ? '赤い問題を直してください' : ''
        const probs = check.problems || []
        return (
          <div style={{ position: 'sticky', bottom: 0, zIndex: 5, marginTop: 12,
            background: '#fff', borderTop: `2px solid ${C.line}`, padding: '10px 0',
            boxShadow: '0 -4px 12px rgba(15,23,42,.06)' }}>
            {probs.length > 0 && (
              // 選び直した直後は、まだ前の結果が出ている。直したのに赤い
              // 「送れません」が残って見えるので、確かめ直している間は
              // 灰色にして「古い結果」と分かるようにする
              <div style={{ marginBottom: 8, padding: '8px 12px', borderRadius: 8, fontSize: 13,
                lineHeight: 1.7, maxHeight: 200, overflowY: 'auto',
                border: `2px solid ${checking ? C.line : errors.length ? C.bad : '#f59e0b'}`,
                background: checking ? '#f8fafc' : errors.length ? '#fef2f2' : '#fffbeb',
                color: checking ? C.sub : 'inherit' }}>
                {checking && (
                  <div style={{ fontSize: 12, fontWeight: 700, color: C.sub, paddingBottom: 4 }}>
                    ⏳ 選び直したので確かめ直しています…（下は直す前の結果です）
                  </div>
                )}
                {probs.map((p, i) => (
                  <div key={i} style={{ display: 'flex', gap: 8, alignItems: 'flex-start',
                    padding: '3px 0', borderTop: i ? '1px dashed #fecaca' : 'none' }}>
                    <span style={{ fontWeight: 700, whiteSpace: 'nowrap',
                      color: checking ? C.sub : p.level === 'error' ? C.bad : C.warn }}>
                      {p.level === 'error' ? '⛔ 送れません' : '⚠ 確認'}</span>
                    <span style={{ flex: 1 }}>{p.text}</span>
                    {p.add_oids?.length > 0 && (
                      <button onClick={() => addOids(p.add_oids)} disabled={checking}
                        style={{ whiteSpace: 'nowrap', fontSize: 12, padding: '3px 10px',
                          border: `1px solid ${checking ? C.line : C.key}`,
                          color: checking ? C.sub : C.key, background: '#fff',
                          borderRadius: 5, cursor: checking ? 'default' : 'pointer' }}>
                        ＋ 付属品の注文（{p.add_oids.length}件）を入れる
                      </button>
                    )}
                  </div>
                ))}
                {errors.length > 0 && !checking && (
                  <label style={{ display: 'flex', gap: 6, alignItems: 'center', marginTop: 6,
                    fontSize: 12, color: C.sub }}>
                    <input type="checkbox" checked={override} onChange={e => setOverride(e.target.checked)} />
                    承知のうえで送る（付属品は別の便で送る・セット組みしない など）
                  </label>
                )}
              </div>
            )}
            <div style={{ display: 'flex', alignItems: 'center', gap: 10, flexWrap: 'wrap' }}>
              <span style={{ fontSize: 14, fontWeight: 700 }}>③ 確かめて送る</span>
              <span style={{ fontSize: 12, color: C.sub }}>
                {wayDef ? wayDef.label : '便：未選択'}　／　{addrDef ? addrDef.consignee : '届け先：未選択'}
                　／　選択 <b style={{ color: C.text }}>{picked.size}</b>件
              </span>
              <span style={{ marginLeft: 'auto', display: 'inline-flex', alignItems: 'center', gap: 8 }}>
                {why && <span style={{ fontSize: 12, color: blocked ? C.bad : C.sub }}>{why}</span>}
                <button onClick={submit} disabled={off}
                  style={{ padding: '8px 18px', fontSize: 14,
                    border: 'none', borderRadius: 6, fontWeight: 700,
                    background: off ? '#cbd5e1' : C.key, color: '#fff',
                    cursor: off ? 'default' : 'pointer' }}>
                  {busy ? '出しています…' : '🚢 この内容で配送依頼を出す'}
                </button>
              </span>
            </div>
          </div>
        )
      })()}

      {/* 結果は送るボタンのすぐ下に出す。画面の一番上に出していたら、
          押した場所から見えず、ラベルと指示書の案内を見落とした */}
      <div ref={resultRef}>
      {err && <div style={{ color: C.bad, fontSize: 13, fontWeight: 700, marginTop: 10 }}>⛔ {err}</div>}
      {result && (
        <div style={{ marginTop: 12, padding: 10, borderRadius: 6,
          background: '#f0fdf4', border: `1px solid ${C.good}`, fontSize: 13 }}>
          <b style={{ color: C.good }}>
            配送依頼ができました（No. {result.sid}）
          </b>
          {result.duplicate && (
            <span style={{ color: C.warn, marginLeft: 8 }}>
              ※ 同じ内容がすでに出ていたので、新しくは作られていません
            </span>
          )}
          <div style={{ color: C.sub, marginTop: 4 }}>
            {result.use_error && <b style={{ color: C.bad }}>⚠ {result.use_error}<br /></b>}
            {result.delivery_name}　／　{result.oids?.length}件　／　{result.remark}
          </div>
          {/* 配送依頼を出しただけでは倉庫は動けない。ラベルと指示書を
              WeChatで送るまでが1セットなのに、画面が「できました」で
              終わっていて送り忘れが起きた。楽天の便には要らないので出さない */}
          {channel !== 'rakuten' && <div style={{ marginTop: 8, padding: '8px 10px', borderRadius: 5,
            background: '#fffbeb', border: '1px solid #fcd34d', color: '#92400e' }}>
            <b>⚠ このあと、タオタロウへ2つ送ってください</b>
            <ol style={{ margin: '4px 0 0', paddingLeft: 18 }}>
              <li><b>商品ラベル</b>（FBA納品プランの「① 商品ラベル」で刷る）</li>
              <li><b>FBA指示書</b>（同じ画面の「② 便から指示書を取ってくる」で作る）</li>
            </ol>
            <div style={{ marginTop: 4, fontSize: 12 }}>
              2つを<b>一緒にWeChatへ送る</b>まで、倉庫は作業できません。
            </div>
          </div>}
        </div>
      )}
      </div>
    </div>
  )
}
