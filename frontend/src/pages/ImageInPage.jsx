import { useCallback, useEffect, useMemo, useState } from 'react'
import { useSearchParams, Link } from 'react-router-dom'
import api from '../api/client'

/**
 * 届いた商品画像の並びを見て、Amazonへ送る画面（LINEのリンクから開く）。
 *
 * 案はサーバーが作ってある（2枚目はSPEC）。よければ下のボタンを押すだけ。
 * 違うところは、画像を押して選び直すか、矢印で動かす。
 */
const C = { line: '#e5e7eb', sub: '#64748b', key: '#4f46e5', bad: '#dc2626', warn: '#b45309' }
const ORIGIN = new URL(api.defaults.baseURL, window.location.href).origin
const small = { border: `1px solid ${C.line}`, background: '#fff', borderRadius: 8,
  minWidth: 40, minHeight: 36, fontSize: 15 }

function Pic({ f, no, size = 104, onClick, children }) {
  return (
    <div style={{ width: size }}>
      <button type="button" onClick={onClick} aria-label={f ? f.name : '画像を選ぶ'}
        style={{ position: 'relative', width: size, height: size, padding: 0, borderRadius: 8,
          border: f ? `1px solid ${C.line}` : `2px dashed ${C.bad}`, background: '#fff', overflow: 'hidden' }}>
        {f ? <img src={ORIGIN + f.url} alt={f.name} style={{ width: '100%', height: '100%', objectFit: 'contain' }} />
          : <span style={{ color: C.bad, fontSize: 13 }}>＋ 選ぶ</span>}
        {no && <span style={{ position: 'absolute', left: 4, top: 4, background: '#0f172a', color: '#fff',
          borderRadius: 6, fontSize: 11, padding: '1px 6px' }}>{no}</span>}
      </button>
      {children}
    </div>
  )
}

export default function ImageInPage() {
  const [q] = useSearchParams()
  const id = q.get('id')
  const [d, setD] = useState(null)
  const [p, setP] = useState(null)
  const [pick, setPick] = useState(null)     // 選び直している場所 {role, kid} / {at}
  const [err, setErr] = useState('')
  const [msg, setMsg] = useState('')
  const [busy, setBusy] = useState(false)
  const [az, setAz] = useState(null)         // 送ったあとの、Amazonでの状態

  const load = useCallback(() => api.get(`/image-intake/${id}`).then(r => {
    setD(r.data)
    setP(x => x || { common: [], main: {}, variation: {}, ...r.data.plan })
  }).catch(e => setErr(e.response?.data?.detail || '読み込めませんでした')), [id])
  useEffect(() => { load() }, [load])
  useEffect(() => {
    if (d?.status !== 'sending') return undefined
    const t = setTimeout(load, 6000)
    return () => clearTimeout(t)
  }, [d, load])

  useEffect(() => {
    if (d?.status !== 'done' || !d.listed) return
    api.get(`/image-intake/${id}/amazon`).then(r => setAz(r.data)).catch(() => {})
  }, [d, id])

  const byId = useMemo(() => Object.fromEntries((d?.files || []).map(f => [f.id, f])), [d])
  if (err) return <div style={{ padding: 16, color: C.bad }}>{err}</div>
  if (!d || !p) return <div style={{ padding: 16, color: C.sub }}>画像を読んでいます…</div>

  const many = d.kids.length > 1
  const fix = d.kind === 'fix'
  const cap = many ? 7 : 9
  const used = new Set([...p.common, ...(many ? [...Object.values(p.main), ...Object.values(p.variation)] : [])])
  const rest = d.files.filter(f => !used.has(f.id))
  const noMain = many ? d.kids.filter(k => !p.main[k.id]) : []
  const open = d.status === 'proposed'
  const can = open && (fix ? d.swaps.some(s => s.old.length) : (p.common.length > 0 && !noMain.length
    && p.common.length <= cap))

  const move = (i, to) => setP(x => {
    const c = [...x.common]
    const [m] = c.splice(i, 1)
    c.splice(to, 0, m)
    return { ...x, common: c }
  })
  const drop = i => setP(x => ({ ...x, common: x.common.filter((_, n) => n !== i) }))
  const choose = fid => {
    setP(x => pick.role
      ? { ...x, [pick.role]: { ...x[pick.role], [pick.kid]: fid } }
      : { ...x, common: [...x.common.filter(v => v !== fid), fid] })
    setPick(null)
  }
  const clear = () => {
    setP(x => { const r = { ...x[pick.role] }; delete r[pick.kid]; return { ...x, [pick.role]: r } })
    setPick(null)
  }
  const send = async () => {
    setBusy(true); setMsg('')
    try {
      await api.post(`/image-intake/${id}/apply`,
        { common: p.common, main: many ? p.main : {}, variation: many ? p.variation : {} })
    } catch (e) {
      setMsg(e.response?.data?.detail || '返事がありませんでした。開き直して確かめてください')
    }
    await load(); setBusy(false)
  }
  const white = async () => {
    setBusy(true); setMsg('')
    await api.post(`/image-intake/${id}/white-main`).catch(e => setMsg(e.response?.data?.detail || '返事がありませんでした。開き直して確かめてください'))
    setAz(null); await load(); setBusy(false)
  }
  const skip = async () => {
    if (!window.confirm('この画像は使わずに片付けます。よろしいですか？（チャットワークには残ります）')) return
    await api.post(`/image-intake/${id}/skip`).catch(e => setMsg(e.response?.data?.detail || 'できませんでした'))
    load()
  }
  const done = { sending: '⏳ Amazonに送っています。画面を閉じても進みます。結果はLINEで届きます',
    done: d.error ? '⚠️ ' + d.error : d.listed ? '✅ Amazonに送りました。載ったらLINEで知らせます'
      : d.files?.length ? '✅ 出品中のAmazonの画像を、直接差し替えました'   // send-live は画像を消さない
      : '✅ 画像を入れました。Amazonへは出品のときに一緒に送ります',
    skipped: '使わずに片付けました', nolisting: 'ツールに出品の記録が無い商品なので、ここからは送れません',
    error: '開けなかった画像です' }[d.status]

  return (
    <div style={{ maxWidth: 720, margin: '0 auto', padding: '12px 12px 140px', fontSize: 14 }}>
      <h2 style={{ fontSize: 17, margin: '0 0 2px' }}>{d.sku} {d.name}</h2>
      <div style={{ color: C.sub, fontSize: 12, wordBreak: 'break-all' }}>{d.file_name}</div>
      {open && (p.warn || []).map(w => <div key={w} style={{ color: C.warn, marginTop: 6 }}>⚠️ {w}</div>)}
      {open && !fix && d.now > 0 && (
        <div style={{ color: C.warn, marginTop: 6 }}>⚠️ 今入っている{d.now}枚と、まるごと入れ替えます</div>
      )}

      {d.status === 'done' && az?.found && (
        <div style={{ borderTop: `1px solid ${C.line}`, padding: '10px 0', marginTop: 8 }}>
          <div>Amazonに入っている画像：{az.images}枚</div>
          <div style={{ color: az.searchable ? '#15803d' : C.bad }}>
            {az.searchable ? '✅ 検索に出る状態です' : '⚠️ まだ検索に出ない状態です'}</div>
          {az.main_ng && <div style={{ color: C.bad, marginTop: 6 }}>
            メイン画像に文字やロゴがあると、Amazonから指摘されています</div>}
          {az.main_ng && az.white?.length > 0 && <>
            {az.white.map(w => <div key={w.now} style={{ display: 'flex', gap: 10, alignItems: 'center', margin: '10px 0' }}>
              <Pic f={{ name: '今のメイン', url: w.now }} size={130} /> <b>→</b>
              <Pic f={{ name: '白抜き', url: w.to }} size={130} />
            </div>)}
            <button type="button" onClick={white} disabled={busy} style={{ width: '100%', padding: 14, fontSize: 16,
              fontWeight: 700, border: 0, borderRadius: 10, color: '#fff', background: C.key, opacity: busy ? 0.5 : 1 }}>
              白抜きをメインにして送り直す</button>
            <div style={{ color: C.sub, marginTop: 4 }}>今のメインは最後の画像になります</div>
          </>}
          {az.main_ng && <div style={{ marginTop: 10 }}>
            <Link to={`/image-box?l=${az.listing_id}`} style={{ color: C.key }}>📦 箱型や白抜きを頼む</Link></div>}
        </div>
      )}

      {open && fix && d.swaps.map(s => (
        <div key={s.id} style={{ borderTop: `1px solid ${C.line}`, padding: '10px 0' }}>
          {s.old.length ? <>
            <div style={{ marginBottom: 6 }}>{[...new Set(s.old.map(o => o.where))].join('・')}を差し替え</div>
            <div style={{ display: 'flex', gap: 10, alignItems: 'center' }}>
              <Pic f={{ name: '今の画像', url: s.old[0].url }} size={130} /> <b>→</b> <Pic f={s} size={130} />
            </div>
          </> : <>
            <Pic f={s} size={130} />
            <div style={{ color: C.bad }}>差し替える先が見つかりません（{s.name}）</div>
          </>}
        </div>
      ))}

      {open && !fix && many && d.kids.map(k => (
        <div key={k.id} style={{ borderTop: `1px solid ${C.line}`, padding: '10px 0' }}>
          <b>{k.name}</b>
          <div style={{ display: 'flex', gap: 12, marginTop: 6 }}>
            {[['main', 'メイン（1枚目）'], ['variation', 'カラバリ（最後）']].map(([r, t]) => (
              <div key={r}>
                <div style={{ fontSize: 12, color: C.sub }}>{t}</div>
                <Pic f={byId[p[r][k.id]]} size={130} onClick={() => setPick({ role: r, kid: k.id })} />
              </div>
            ))}
          </div>
        </div>
      ))}

      {open && !fix && (
        <div style={{ borderTop: `1px solid ${C.line}`, padding: '10px 0' }}>
          <b>{many ? '全部の色に出る画像' : '並び'}</b>
          <span style={{ color: p.common.length > cap ? C.bad : C.sub }}>　{p.common.length}／{cap}枚</span>
          <div style={{ display: 'flex', flexWrap: 'wrap', gap: 10, marginTop: 6 }}>
            {p.common.map((fid, i) => (
              <Pic key={fid} f={byId[fid]} no={!many && !i ? 'メイン' : `${i + (many ? 2 : 1)}枚目`}
                onClick={() => window.open(ORIGIN + byId[fid].url, '_blank')}>
                <div style={{ display: 'flex', justifyContent: 'space-between', marginTop: 4 }}>
                  <button type="button" style={{ ...small, minWidth: 32 }} aria-label="前へ" disabled={!i}
                    onClick={() => move(i, i - 1)}>◀</button>
                  <button type="button" style={{ ...small, minWidth: 32, color: C.bad }} aria-label="外す"
                    onClick={() => drop(i)}>✕</button>
                  <button type="button" style={{ ...small, minWidth: 32 }} aria-label="後ろへ"
                    disabled={i === p.common.length - 1} onClick={() => move(i, i + 1)}>▶</button>
                </div>
              </Pic>
            ))}
          </div>
        </div>
      )}

      {open && !fix && rest.length > 0 && (
        <div style={{ borderTop: `1px solid ${C.line}`, padding: '10px 0' }}>
          <b>使っていない画像</b><span style={{ color: C.sub }}>　押すと並びの最後に入ります</span>
          <div style={{ display: 'flex', flexWrap: 'wrap', gap: 10, marginTop: 6 }}>
            {rest.map(f => <Pic key={f.id} f={f}
              onClick={() => setP(x => ({ ...x, common: [...x.common, f.id] }))} />)}
          </div>
        </div>
      )}

      {d.research_id && (
        <Link to={`/research?r=${encodeURIComponent(d.research_id)}&p=reg`} style={{ color: C.key }}>
          ✏️ リサーチシートで開く
        </Link>
      )}
      {(open || d.status === 'nolisting') && (
        <button type="button" onClick={skip} style={{ ...small, marginLeft: 12, padding: '0 10px', color: C.sub }}>
          使わない
        </button>
      )}

      {pick && (
        <div role="dialog" aria-label="画像を選ぶ" style={{ position: 'fixed', inset: 0, zIndex: 40, overflow: 'auto',
          background: '#fff', padding: 14 }}>
          <div style={{ display: 'flex', justifyContent: 'space-between', marginBottom: 10 }}>
            <b>画像を選んでください</b>
            <span>
              <button type="button" style={{ ...small, padding: '0 10px', marginRight: 8 }} onClick={clear}>なしにする</button>
              <button type="button" style={{ ...small, padding: '0 10px' }} onClick={() => setPick(null)}>閉じる</button>
            </span>
          </div>
          <div style={{ display: 'flex', flexWrap: 'wrap', gap: 10 }}>
            {d.files.map(f => <Pic key={f.id} f={f} onClick={() => choose(f.id)}>
              <div style={{ fontSize: 11, color: C.sub, wordBreak: 'break-all' }}>{f.name}</div></Pic>)}
          </div>
        </div>
      )}

      <div style={{ position: 'fixed', left: 0, right: 0, bottom: 0, zIndex: 20, background: '#fff',
        borderTop: `1px solid ${C.line}`, padding: '10px 12px calc(10px + env(safe-area-inset-bottom))' }}>
        <div style={{ maxWidth: 720, margin: '0 auto' }}>
          {msg && <div style={{ color: C.bad, marginBottom: 6 }}>{msg}</div>}
          {!open ? <b>{done}</b> : <>
            {noMain.length > 0 && !fix && (
              <div style={{ color: C.bad, marginBottom: 6 }}>メイン画像を選んでください：{noMain.map(k => k.name).join('、')}</div>
            )}
            <button type="button" disabled={!can || busy} onClick={send}
              style={{ width: '100%', padding: 14, fontSize: 16, fontWeight: 700, border: 0, borderRadius: 10,
                color: '#fff', background: C.key, opacity: can && !busy ? 1 : 0.5 }}>
              {busy ? '送っています…' : fix ? '差し替えて、Amazonに送る'
                : d.listed ? 'この並びでAmazonに送る' : 'この並びで入れる'}
            </button>
          </>}
        </div>
      </div>
    </div>
  )
}
