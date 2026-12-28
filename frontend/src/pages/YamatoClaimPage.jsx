import { useCallback, useEffect, useRef, useState } from 'react'
import api from '../api/client'

/**
 * ヤマトの破損・紛失で、代品の代金を請求する。
 *
 * 楽天の問い合わせを選ぶと、注文・伝票番号・商品・お客様の写真が入り、
 * 角印つきの請求書PDFとメールができる。電話などで受けたときは手で入れる。
 * メールは取り消せないので、確認してから自分で送る。
 */
const C = { line: '#e5e7eb', sub: '#64748b', bad: '#dc2626', good: '#16a34a' }
const EMPTY = { kind: 'damage', order_number: '', tracking: '', lines: [{ name: '', qty: 1, unit_price: '' }] }
const GUESS = { damage: '破損かも', lost: '届いていないかも' }
const yen = (n) => `¥${Number(n || 0).toLocaleString()}`
const digits = (v) => String(v).normalize('NFKC').replace(/\D/g, '')

function detail(e, fallback) {
  const d = e.response?.data?.detail
  return typeof d === 'string' ? d : fallback
}

// スマホの写真は1枚数MBあり、そのままだとメールが重くて断られることがある
async function shrink(file) {
  let bmp
  try {
    bmp = await createImageBitmap(file)
  } catch {
    throw new Error(`「${file.name}」を読めませんでした。JPEGかPNGの写真を選んでください`)
  }
  const k = Math.min(1, 1600 / Math.max(bmp.width, bmp.height))
  const cv = document.createElement('canvas')
  cv.width = Math.round(bmp.width * k)
  cv.height = Math.round(bmp.height * k)
  const g = cv.getContext('2d')
  g.fillStyle = '#fff'
  g.fillRect(0, 0, cv.width, cv.height)
  g.drawImage(bmp, 0, 0, cv.width, cv.height)
  const blob = await new Promise(r => cv.toBlob(r, 'image/jpeg', 0.85))
  return { blob, url: URL.createObjectURL(blob) }
}

function Label({ children, hint }) {
  return (
    <div style={{ fontWeight: 700, margin: '16px 0 6px' }}>
      {children}{hint && <span style={{ fontWeight: 400, color: C.sub, marginLeft: 8, fontSize: 13 }}>{hint}</span>}
    </div>
  )
}

function Inquiries({ picked, busy, onPick }) {
  const [list, setList] = useState(null)
  const [all, setAll] = useState(false)
  const [err, setErr] = useState('')
  const load = useCallback(async () => {
    setList(null); setErr('')
    try {
      setList((await api.get('/yamato-claims/inquiries')).data.items)
    } catch (e) { setErr(detail(e, '問い合わせを読めませんでした')) }
  }, [])
  useEffect(() => { load() }, [load])
  const rows = (list || []).filter(x => all || x.guess)

  return (
    <div className="card" style={{ marginBottom: 16, maxWidth: 860 }}>
      <div style={{ display: 'flex', gap: 8, alignItems: 'center', flexWrap: 'wrap', marginBottom: 10 }}>
        <h2 style={{ margin: 0 }}>問い合わせから選ぶ</h2>
        <span style={{ color: C.sub, fontSize: 13 }}>30日分</span>
        <span style={{ marginLeft: 'auto', display: 'flex', gap: 6 }}>
          <button className={`btn btn-sm ${all ? 'btn-secondary' : 'btn-primary'}`} onClick={() => setAll(false)}>破損・未着らしいもの</button>
          <button className={`btn btn-sm ${all ? 'btn-primary' : 'btn-secondary'}`} onClick={() => setAll(true)}>すべて</button>
          <button className="btn btn-sm btn-secondary" disabled={!list && !err} onClick={load}>更新</button>
        </span>
      </div>
      {err && <div style={{ color: C.bad }}>{err}</div>}
      {!list && !err && <div style={{ color: C.sub }}>楽天から読み込み中…</div>}
      {list && !rows.length && <div style={{ color: C.sub }}>ありません</div>}
      <div style={{ maxHeight: 380, overflowY: 'auto' }}>
        {rows.map(x => (
          <button
            key={x.number} type="button" disabled={busy} onClick={() => onPick(x)} aria-pressed={picked === x.number}
            style={{
              display: 'block', width: '100%', textAlign: 'left', padding: '10px 12px', cursor: 'pointer', font: 'inherit',
              color: 'inherit', border: 'none', borderTop: `1px solid ${C.line}`, background: picked === x.number ? '#dbeafe' : 'transparent',
            }}
          >
            <span style={{ display: 'flex', gap: 10, flexWrap: 'wrap', alignItems: 'baseline' }}>
              <span style={{ color: C.sub, fontSize: 13 }}>{x.date.slice(5, 10).replace('-', '/')}</span>
              <b>{x.user_name || '（名前なし）'}</b>
              {x.guess && <span style={{ color: C.bad, fontSize: 13 }}>{GUESS[x.guess]}</span>}
              {x.photos > 0 && <span style={{ fontSize: 13 }}>📷{x.photos}枚</span>}
              {x.claimed && <span style={{ color: C.good, fontSize: 13 }}>請求済み</span>}
              {!x.order_number && <span style={{ color: C.sub, fontSize: 13 }}>注文番号なし</span>}
            </span>
            <span style={{ display: 'block', fontSize: 14, marginTop: 3, overflow: 'hidden', textOverflow: 'ellipsis', whiteSpace: 'nowrap' }}>{x.message}</span>
          </button>
        ))}
      </div>
    </div>
  )
}

export default function YamatoClaimPage() {
  const [data, setData] = useState(null)
  const [f, setF] = useState(EMPTY)
  const [order, setOrder] = useState(null)
  const [photos, setPhotos] = useState([])
  const [mail, setMail] = useState(null)      // 確認の中身。入力を直したら作り直す
  const [busy, setBusy] = useState('')
  const [err, setErr] = useState('')
  const [done, setDone] = useState('')
  const [inq, setInq] = useState(null)        // 選んだ問い合わせ
  const [photoNote, setPhotoNote] = useState('')
  const fileRef = useRef(null)
  const formRef = useRef(null)

  const load = useCallback(async () => {
    try {
      setData((await api.get('/yamato-claims')).data)
    } catch (e) {
      setErr(detail(e, '読み込めませんでした。少し待って開き直してください'))
    }
  }, [])
  useEffect(() => { load() }, [load])

  const edit = (patch) => { setF(v => ({ ...v, ...patch })); setMail(null); setDone('') }
  const editLine = (i, patch) => edit({ lines: f.lines.map((x, j) => (j === i ? { ...x, ...patch } : x)) })

  const pick = async (x) => {
    setBusy('inquiry'); setErr(''); setDone(''); setPhotoNote('')
    setOrder(null); setPhotos([]); setMail(null); setInq(null); setF(EMPTY)
    formRef.current?.scrollIntoView({ behavior: 'smooth' })
    try {
      const d = (await api.get(`/yamato-claims/inquiries/${x.number}`)).data
      setInq(d)
      edit({ ...EMPTY, kind: d.guess || 'damage', order_number: d.order_number })
      await Promise.all([
        d.order_number ? lookup(d.order_number, true) : null,
        loadPhotos(d.photos),
      ])
    } catch (e) {
      setErr(detail(e, '問い合わせを読めませんでした'))
    } finally { setBusy('') }
  }

  const loadPhotos = async (list) => {
    const got = []
    let note = ''
    for (const p of list.slice(0, 6)) {
      try {
        const r = await api.get('/yamato-claims/inquiry-photo', { params: { path: p.path }, responseType: 'blob' })
        got.push(await shrink(new File([r.data], p.label || '写真')))
      } catch (e) {
        note = e.response?.status === 409
          ? '楽天の写真を自動で読む許可がまだありません。'
          : '自動で読めなかった写真があります。'
        if (e.response?.status === 409) break
      }
    }
    setPhotos(got)
    if (note) setPhotoNote(`${note}お客様の写真は${list.length}枚です。R-Messeで保存して、ここに入れてください`)
    else if (list.length > 6) setPhotoNote(`お客様の写真は${list.length}枚あり、最初の6枚を入れました`)
  }

  // 問い合わせを選んだときは、写真も読み終わるまで pick の側で待たせる
  const lookup = async (number, inPick = false) => {
    if (!inPick) setBusy('order')
    setErr(''); setDone('')
    try {
      const o = (await api.get('/yamato-claims/order', { params: { number: number.trim() } })).data
      setOrder(o)
      // 商品が1つなら選ぶまでもない。複数のときは、だめになった商品だけ選ぶ
      edit({
        tracking: o.shipments.length === 1 ? o.shipments[0].tracking : '',
        lines: o.items.length === 1 ? [toLine(o.items[0])] : [],
      })
    } catch (e) {
      setOrder(null)
      setErr(detail(e, '注文を読めませんでした'))
    } finally { if (!inPick) setBusy('') }
  }
  const toLine = (it) => ({
    name: it.name, qty: it.units, unit_price: it.price, manage_number: it.manage_number,
    price: it.price, from_master: it.from_master, tax_included: it.tax_included, tax_rate: it.tax_rate,
  })
  const toggle = (it) => {
    const on = f.lines.some(x => x.src === it)
    edit({ lines: on ? f.lines.filter(x => x.src !== it) : [...f.lines, { ...toLine(it), src: it }] })
  }

  const addPhotos = async (files) => {
    setErr(''); setDone('')
    try {
      const add = []
      for (const x of files) add.push(await shrink(x))
      setPhotos(p => [...p, ...add].slice(0, 6))
    } catch (e) { setErr(e.message) }
    if (fileRef.current) fileRef.current.value = ''
  }

  const payload = () => ({
    kind: f.kind, order_number: f.order_number.trim() || null, tracking: digits(f.tracking),
    lines: f.lines.map(x => ({
      name: x.name.trim(), qty: Number(x.qty), unit_price: Number(x.unit_price),
      manage_number: x.manage_number || null,
    })),
  })
  const lack = []
  if (digits(f.tracking).length !== 12) lack.push('伝票番号（12桁）')
  if (!f.lines.length) lack.push('商品')
  if (f.lines.some(x => !x.name.trim() || !(Number(x.qty) > 0) || !(Number(x.unit_price) > 0))) lack.push('品名・数量・単価')
  if (f.kind === 'damage' && !photos.length) lack.push('写真')

  const preview = async () => {
    setBusy('preview'); setErr('')
    try {
      const r = (await api.post('/yamato-claims/preview', payload())).data
      const bin = Uint8Array.from(atob(r.pdf_base64), c => c.charCodeAt(0))
      setMail({ ...r, url: URL.createObjectURL(new Blob([bin], { type: 'application/pdf' })) })
    } catch (e) {
      setErr(detail(e, '請求書を作れませんでした'))
    } finally { setBusy('') }
  }

  const send = async () => {
    const again = !!mail.already
    if (!window.confirm(`${mail.mail_to} へ送ります。\n請求額 ${yen(mail.total)}\n${again ? '\nこの伝票番号は前にも送っています。もう一度送りますか？' : '\nよろしいですか？'}`)) return
    setBusy('send'); setErr('')
    const fd = new FormData()
    fd.append('payload', JSON.stringify({
      ...payload(), mail_to: mail.mail_to, subject: mail.subject, body: mail.body, again,
    }))
    if (f.kind === 'damage') photos.forEach((p, i) => fd.append('photos', p.blob, `${i + 1}.jpg`))
    try {
      const r = (await api.post('/yamato-claims/send', fd)).data
      setDone(`送りました（${r.file_name}・${yen(r.total)}）${r.note ? `。${r.note}` : ''}`)
      setF(EMPTY); setOrder(null); setPhotos([]); setMail(null); setInq(null); setPhotoNote('')
    } catch (e) {
      setErr(detail(e, '送れたかどうか確認できませんでした。下の一覧と送信済みトレイを見てから、やり直してください'))
    } finally { setBusy(''); load() }
  }

  const openPdf = async (c) => {
    const w = window.open('', '_blank')
    try {
      const r = await api.get(`/yamato-claims/${c.id}/pdf`, { responseType: 'blob' })
      w.location = URL.createObjectURL(r.data)
    } catch { w?.close(); setErr('請求書を開けませんでした') }
  }
  const setPaid = async (c, paid) => {
    try { await api.post(`/yamato-claims/${c.id}/paid`, { paid }); load() } catch { setErr('変更できませんでした') }
  }

  const items = data?.items || []
  const waiting = items.filter(c => c.status === 'sent' && !c.paid_at)

  return (
    <div>
      <h1 style={{ marginBottom: 14 }}>📮 ヤマトへの請求（破損・紛失）</h1>
      {data?.missing?.length > 0 && <div className="card" style={{ color: C.bad, marginBottom: 14 }}>請求書に載せる自社の情報がまだ入っていません</div>}
      {data && !data.mail_configured && <div className="card" style={{ color: C.bad, marginBottom: 14 }}>メールの送信設定が入っていません</div>}
      {done && <div className="card" style={{ color: C.good, fontWeight: 700, marginBottom: 14 }}>✅ {done}</div>}

      <Inquiries picked={inq?.number} busy={!!busy} onPick={pick} />

      <div ref={formRef} className="card" style={{ marginBottom: 16, maxWidth: 860 }}>
        {busy === 'inquiry' && <div style={{ color: C.sub, marginBottom: 12 }}>問い合わせを読み込み中…</div>}
        {inq && (
          <details open style={{ marginBottom: 16, padding: 12, background: '#f8fafc', borderRadius: 8 }}>
            <summary style={{ cursor: 'pointer', fontWeight: 700 }}>{inq.user_name || '（名前なし）'}さんとのやり取り</summary>
            <div style={{ maxHeight: 260, overflowY: 'auto', marginTop: 8 }}>
              {inq.messages.filter(m => m.text).map((m, i) => (
                <div key={i} style={{ marginBottom: 10 }}>
                  <div style={{ fontSize: 13, color: C.sub }}>{m.from === 'merchant' ? '店' : 'お客様'}　{m.date.slice(5).replace('-', '/').replace('T', ' ')}</div>
                  <div style={{ whiteSpace: 'pre-wrap', overflowWrap: 'anywhere' }}>{m.text}</div>
                </div>
              ))}
            </div>
          </details>
        )}
        <div style={{ display: 'flex', gap: 8 }}>
          {[['damage', '破損（写真＋請求書）'], ['lost', '紛失（請求書のみ）']].map(([k, l]) => (
            <button key={k} className={`btn ${f.kind === k ? 'btn-primary' : 'btn-secondary'}`} onClick={() => edit({ kind: k })}>{l}</button>
          ))}
        </div>

        <Label hint="入れると、伝票番号と商品が自動で入ります">楽天の注文番号</Label>
        <form style={{ display: 'flex', gap: 8 }} onSubmit={e => { e.preventDefault(); lookup(f.order_number) }}>
          <input style={{ flex: 1, maxWidth: 340 }} aria-label="楽天の注文番号" value={f.order_number} onChange={e => edit({ order_number: e.target.value })} />
          <button className="btn btn-secondary" disabled={!f.order_number.trim() || !!busy}>{busy === 'order' ? '読み込み中…' : '読み込む'}</button>
        </form>

        <Label>伝票番号</Label>
        <input style={{ width: 220 }} aria-label="伝票番号" inputMode="numeric" value={f.tracking} onChange={e => edit({ tracking: e.target.value })} />
        {order && order.shipments.length === 0 && <span style={{ color: C.sub, marginLeft: 10 }}>この注文には伝票番号が入っていません。手で入れてください</span>}
        {order?.shipments.length > 1 && (
          <div style={{ marginTop: 6 }}>
            {order.shipments.map(s => (
              <button key={s.tracking} className="btn btn-secondary btn-sm" style={{ marginRight: 6 }} onClick={() => edit({ tracking: s.tracking })}>{s.tracking}</button>
            ))}
          </div>
        )}

        <Label hint="単価は税抜で、消費税10%が足されます">請求する商品</Label>
        {order?.items.length > 1 && (
          <div style={{ marginBottom: 8 }}>
            <div style={{ fontSize: 13, color: C.sub }}>破損・紛失した商品を選んでください</div>
            {order.items.map((it, i) => (
              <label key={i} style={{ display: 'flex', gap: 8, padding: '4px 0', alignItems: 'flex-start' }}>
                <input type="checkbox" style={{ width: 'auto', marginTop: 4 }} checked={f.lines.some(x => x.src === it)} onChange={() => toggle(it)} />
                <span>{it.name}（{it.units}個・{yen(it.price)}）</span>
              </label>
            ))}
          </div>
        )}
        {f.lines.map((x, i) => (
          <div key={i} style={{ marginBottom: 10 }}>
            <div style={{ display: 'flex', gap: 8, flexWrap: 'wrap', alignItems: 'center' }}>
              <input style={{ flex: '1 1 220px' }} aria-label="品名" placeholder="品名（例：ディスペンサー）" maxLength={60} value={x.name} onChange={e => editLine(i, { name: e.target.value })} />
              <input style={{ width: 70 }} aria-label="数量" type="number" min="1" value={x.qty} onChange={e => editLine(i, { qty: e.target.value })} />個
              <input style={{ width: 110 }} aria-label="単価" type="number" min="1" placeholder="単価" value={x.unit_price} onChange={e => editLine(i, { unit_price: e.target.value })} />円
              {f.lines.length > 1 && <button className="btn btn-secondary btn-sm" onClick={() => edit({ lines: f.lines.filter((_, j) => j !== i) })}>外す</button>}
            </div>
            {x.price > 0 && x.tax_included && (
              <div style={{ fontSize: 13, color: C.sub, marginTop: 4 }}>
                {x.from_master ? '商品マスタの価格' : '楽天の売価'}は{yen(x.price)}（税込）です。単価は自由に変えられます。
                {Number(x.unit_price) === x.price ? (
                  <button className="btn btn-secondary btn-sm" style={{ marginLeft: 6 }} onClick={() => editLine(i, { unit_price: Math.round(x.price / (1 + (x.tax_rate || 0.1))) })}>税抜の単価に直す</button>
                ) : (
                  <button className="btn btn-secondary btn-sm" style={{ marginLeft: 6 }} onClick={() => editLine(i, { unit_price: x.price })}>税込の価格に戻す</button>
                )}
              </div>
            )}
          </div>
        ))}
        {!order && <button className="btn btn-secondary btn-sm" onClick={() => edit({ lines: [...f.lines, { name: '', qty: 1, unit_price: '' }] })}>＋ 商品を足す</button>}

        {f.kind === 'damage' && (
          <>
            <Label hint="6枚まで">破損の写真</Label>
            {photoNote && <div style={{ color: C.bad, marginBottom: 6 }}>{photoNote}</div>}
            <div
              onDragOver={e => e.preventDefault()}
              onDrop={e => { e.preventDefault(); addPhotos([...e.dataTransfer.files]) }}
              style={{ border: `2px dashed ${C.line}`, borderRadius: 8, padding: 12, display: 'flex', gap: 10, flexWrap: 'wrap', alignItems: 'center' }}
            >
              {photos.map((p, i) => (
                <div key={p.url} style={{ textAlign: 'center' }}>
                  <img src={p.url} alt={`写真${i + 1}`} style={{ height: 90, borderRadius: 6, display: 'block', marginBottom: 4 }} />
                  <button className="btn btn-secondary btn-sm" onClick={() => setPhotos(photos.filter(q => q !== p))}>外す</button>
                </div>
              ))}
              <input ref={fileRef} type="file" accept="image/*" multiple hidden onChange={e => addPhotos([...e.target.files])} />
              <button className="btn btn-secondary" onClick={() => fileRef.current.click()}>写真を選ぶ</button>
              <span style={{ color: C.sub, fontSize: 13 }}>ここに置いても入ります</span>
            </div>
          </>
        )}

        <div style={{ marginTop: 18, display: 'flex', gap: 12, alignItems: 'center', flexWrap: 'wrap' }}>
          <button className="btn btn-primary" disabled={!!lack.length || !!busy || !!mail || !data || data.missing.length > 0} onClick={preview}>
            {busy === 'preview' ? '作っています…' : '請求書とメールを確認する'}
          </button>
          {lack.length > 0 && <span style={{ color: C.sub, fontSize: 13 }}>あと必要なもの：{lack.join('、')}</span>}
        </div>
        {err && <div role="alert" style={{ color: C.bad, marginTop: 10, fontWeight: 700 }}>{err}</div>}
      </div>

      {mail && (
        <div className="card" style={{ marginBottom: 16 }}>
          <h2 style={{ marginTop: 0 }}>送る内容の確認</h2>
          {mail.already && (
            <div style={{ color: C.bad, fontWeight: 700, marginBottom: 10 }}>
              この伝票番号は{mail.already.sent_at ? `${new Date(mail.already.sent_at).toLocaleDateString('ja-JP')}に` : ''}すでに送っています（{yen(mail.already.total)}）
            </div>
          )}
          <div style={{ display: 'flex', gap: 18, flexWrap: 'wrap' }}>
            <div style={{ flex: '1 1 380px' }}>
              <Label>宛先</Label>
              <input style={{ width: '100%' }} aria-label="宛先" value={mail.mail_to} onChange={e => setMail({ ...mail, mail_to: e.target.value })} />
              <Label>件名</Label>
              <input style={{ width: '100%' }} aria-label="件名" value={mail.subject} onChange={e => setMail({ ...mail, subject: e.target.value })} />
              <Label>本文</Label>
              <textarea style={{ width: '100%', minHeight: 380, lineHeight: 1.6 }} aria-label="本文" value={mail.body} onChange={e => setMail({ ...mail, body: e.target.value })} />
              <Label>添付</Label>
              <div>{mail.file_name}{f.kind === 'damage' && `、写真${photos.length}枚`}</div>
            </div>
            <div style={{ flex: '1 1 420px' }}>
              <Label hint={`税抜${yen(mail.subtotal)}＋消費税${yen(mail.tax)}`}>請求額 {yen(mail.total)}</Label>
              <iframe title="請求書" src={mail.url} style={{ width: '100%', height: 620, border: `1px solid ${C.line}`, borderRadius: 6 }} />
            </div>
          </div>
          <div style={{ marginTop: 14, display: 'flex', gap: 10 }}>
            <button className="btn btn-success" disabled={!!busy || !!lack.length || !mail.mail_to.trim()} onClick={send}>{busy === 'send' ? '送っています…' : 'ヤマトへ送る'}</button>
            <button className="btn btn-secondary" disabled={!!busy} onClick={() => setMail(null)}>入力に戻る</button>
          </div>
        </div>
      )}

      <div className="card">
        <h2 style={{ marginTop: 0 }}>送った請求</h2>
        <div style={{ marginBottom: 10 }}>入金待ち <b>{waiting.length}件・{yen(waiting.reduce((a, c) => a + c.total, 0))}</b></div>
        {data && !items.length && <div style={{ color: C.sub }}>まだありません</div>}
        {items.length > 0 && (
          <div style={{ overflowX: 'auto' }}>
            <table>
              <thead><tr><th>日付</th><th>種類</th><th>商品</th><th>伝票番号</th><th>請求額</th><th>状態</th><th></th></tr></thead>
              <tbody>
                {items.map(c => (
                  <tr key={c.id}>
                    <td>{c.invoice_date.replaceAll('-', '/')}</td>
                    <td style={{ whiteSpace: 'nowrap' }}>{c.kind_label}</td>
                    <td>{c.lines.map(x => `${x.name}×${x.qty}`).join('、')}</td>
                    <td>{c.tracking}</td>
                    <td style={{ textAlign: 'right' }}>{yen(c.total)}</td>
                    <td>
                      {c.status === 'failed' && <span style={{ color: C.bad }}>送れませんでした</span>}
                      {c.status === 'sending' && <span style={{ color: C.bad }}>送信を確認できていません。送信済みトレイを見てください</span>}
                      {c.status === 'sent' && (c.paid_at ? <span style={{ color: C.good }}>入金済み（{c.paid_at.slice(5).replace('-', '/')}）</span> : '入金待ち')}
                    </td>
                    <td style={{ whiteSpace: 'nowrap' }}>
                      <button className="btn btn-secondary btn-sm" onClick={() => openPdf(c)}>請求書</button>{' '}
                      {c.status === 'sent' && <button className="btn btn-secondary btn-sm" onClick={() => setPaid(c, !c.paid_at)}>{c.paid_at ? '入金待ちに戻す' : '入金済みにする'}</button>}
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        )}
      </div>
    </div>
  )
}
