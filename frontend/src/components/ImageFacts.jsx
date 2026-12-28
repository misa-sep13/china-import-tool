import { useEffect, useState } from 'react'
import api from '../api/client'

/**
 * 画像依頼の「実物」と「見比べ」。
 *
 * 実物に無い天窓が写った画像をそのまま出品し、低評価になった（a07）。
 * 仕入れる型の写真を必ず添え、届いた画像と並べて確かめるまで
 * 「画像制作完了」にできないようにしてある（止めるのはサーバー側）。
 */

const line = '#e5e7eb'
const sub = '#64748b'

// 実物を入れる画面はリサーチシートと同じものを使う（決まりを2か所に書かない）
let loading = null
function factCard() {
  if (window.FactCard) return Promise.resolve(window.FactCard)
  if (!loading) {
    loading = new Promise((ok, ng) => {
      const s = document.createElement('script')
      s.src = `${import.meta.env.BASE_URL}research/fact-card.js?v=2`
      s.onload = () => ok(window.FactCard)
      s.onerror = () => { loading = null; ng(new Error('画面を読めませんでした')) }
      document.head.appendChild(s)
    })
  }
  return loading
}

function Pic({ src, size, onClick }) {
  return (
    <img src={src} alt="実物" referrerPolicy="no-referrer" onClick={onClick}
      style={{ width: size, height: size, objectFit: 'contain', background: '#fff',
        border: `1px solid ${line}`, borderRadius: 4, display: 'block',
        cursor: onClick ? 'zoom-in' : 'default' }} />
  )
}

/** 実物の中身。外注さんの画面と、見比べる画面の左側に出す。 */
export function FactsView({ facts, onOpen, size = 150 }) {
  const text = { whiteSpace: 'pre-wrap', margin: '2px 0 8px' }
  return (
    <div style={{ fontSize: 13, lineHeight: 1.6 }}>
      {(facts?.items || []).map((x, i) => (
        <div key={i} style={{ marginBottom: 12 }}>
          <b>{[x.color, x.sku].filter(Boolean).join('　')}</b>
          {x.image && <Pic src={x.image} size={size} onClick={() => onOpen?.(x.image)} />}
          <div>型：{x.cn}</div>
          <div>サイズ：{x.size}</div>
          <div>セット数・付属品：{x.set}</div>
          {/^https?:\/\//.test(x.url || '') && (
            <div style={{ wordBreak: 'break-all' }}>仕入先：
              <a href={x.url} target="_blank" rel="noopener noreferrer">{x.url.split('?')[0]}</a>
            </div>
          )}
        </div>
      ))}
      <b>あるもの</b>
      <div style={text}>{facts?.has}</div>
      <b style={{ color: '#b91c1c' }}>ないもの</b>
      <div style={{ ...text, color: '#b91c1c', fontWeight: 700 }}>{facts?.hasnot}</div>
      {facts?.ng && <><b>注意</b><div style={text}>{facts.ng}</div></>}
    </div>
  )
}

export function Modal({ title, onClose, children, width = 1200 }) {
  return (
    <div style={{ position: 'fixed', inset: 0, zIndex: 900, padding: 16,
      background: 'rgba(15,23,42,.6)', display: 'flex',
      alignItems: 'center', justifyContent: 'center' }}>
      <div style={{ background: '#fff', borderRadius: 10, padding: 16,
        width: `min(${width}px, 100%)`, maxHeight: '94vh', overflow: 'auto',
        boxSizing: 'border-box' }}>
        <div style={{ display: 'flex', marginBottom: 10 }}>
          <b style={{ fontSize: 16, flex: 1 }}>{title}</b>
          <button className="btn btn-sm btn-secondary" onClick={onClose}>閉じる</button>
        </div>
        {children}
      </div>
    </div>
  )
}

/** 一覧の「実物」の欄。 */
export function FactsCell({ r, share, cfg, reload, checkList, onOpen }) {
  const [view, setView] = useState('')
  const lack = r.facts_missing || []
  const left = checkList.filter(c => !r.checks?.[c.key]).length
  const before = ['requested', 'working', 'review'].includes(r.status)

  const edit = async () => {
    try {
      const FC = await factCard()
      const token = localStorage.getItem('auth_token')
      const v = await FC.open({
        api: api.defaults.baseURL,
        headers: token ? { Authorization: `Bearer ${token}` } : {},
        items: r.facts ? null : [{ color: '', sku: r.sku, cn: '', url: r.main_url }],
        value: r.facts, okLabel: '保存する',
      })
      if (!v) return
      await api.put(`/image-requests/${r.id}/facts`, { facts: v }, cfg())
      await reload()
    } catch (e) { alert(e.response?.data?.detail || e.message) }
  }

  const first = r.facts?.items?.find(x => x.image)?.image
  const small = { fontSize: 11, padding: '2px 6px', whiteSpace: 'nowrap' }
  return (
    <div style={{ display: 'flex', flexDirection: 'column', gap: 4, alignItems: 'flex-start' }}>
      {first && <Pic src={first} size={46} onClick={() => setView('facts')} />}
      {share
        ? (r.facts
          ? <button className="btn btn-sm btn-primary" style={small}
            onClick={() => setView('facts')}>実物を見る</button>
          : <span style={{ fontSize: 11, color: sub }}>—</span>)
        : <button className="btn btn-sm btn-secondary" style={small} onClick={edit}
          title="仕入れる型の写真・サイズ・あるもの/ないもの">
          {lack.length ? (before ? '⚠ 実物を入れる' : '実物を入れる') : '実物を直す'}</button>}
      {!share && before && lack.length === 0 && (
        <button className="btn btn-sm btn-primary" style={small}
          onClick={() => setView('compare')}>
          {left ? `見比べる（残り${left}）` : '見比べ済み ✓'}</button>
      )}
      {view === 'facts' && (
        <Modal title={`この実物で作ってください　${r.sku} ${r.name}`} width={620}
          onClose={() => setView('')}>
          <p style={{ fontSize: 13, color: '#b91c1c', margin: '0 0 10px' }}>
            形・部品・色は、この写真に合わせてください。別の型の写真は使わないでください。</p>
          <FactsView facts={r.facts} onOpen={onOpen} size={300} />
        </Modal>
      )}
      {view === 'compare' && (
        <Compare r={r} cfg={cfg} reload={reload} checkList={checkList}
          onOpen={onOpen} onClose={() => setView('')} />
      )}
    </div>
  )
}

/** 左に実物、右に届いた画像。全項目に印を付けると完成にできる。 */
function Compare({ r, cfg, reload, checkList, onOpen, onClose }) {
  const [pics, setPics] = useState(null)
  const [err, setErr] = useState('')
  const [checks, setChecks] = useState(r.checks || {})
  const [busy, setBusy] = useState(false)

  useEffect(() => {
    let live = true
    api.get(`/image-requests/${r.id}/delivered`, cfg())
      .then(x => { if (live) setPics(x.data) })
      .catch(e => { if (live) setErr(e.response?.data?.detail || e.message) })
    return () => { live = false }
  }, [r.id, cfg])

  const some = (pics?.items?.length || 0) > 0
  const all = checkList.every(c => checks[c.key])

  const save = async (finish) => {
    setBusy(true); setErr('')
    try {
      await api.put(`/image-requests/${r.id}/checks`, { checks }, cfg())
      if (finish) await api.patch(`/image-requests/${r.id}`, { status: 'image_done' }, cfg())
      await reload()
      onClose()
    } catch (e) {
      setErr(e.response?.data?.detail || e.message)
    } finally { setBusy(false) }
  }

  return (
    <Modal title={`実物と見比べる　${r.sku} ${r.name}`} onClose={onClose}>
      <div style={{ display: 'flex', gap: 16, alignItems: 'flex-start', flexWrap: 'wrap' }}>
        <div style={{ width: 260, position: 'sticky', top: 0 }}>
          <div style={{ fontWeight: 700, color: '#166534', marginBottom: 6 }}>実物</div>
          <FactsView facts={r.facts} onOpen={onOpen} size={240} />
        </div>
        <div style={{ flex: 1, minWidth: 320 }}>
          <div style={{ fontWeight: 700, color: '#1d4ed8', marginBottom: 6 }}>
            届いた画像{pics ? `（${pics.items.length}枚）` : ''}</div>
          {!pics && !err && <div style={{ color: sub }}>読んでいます…</div>}
          {pics && !some && (
            <div style={{ color: '#b45309' }}>
              画像がまだありません。「納品データを置く」から入れてください。</div>
          )}
          {pics?.skipped > 0 && (
            <div style={{ color: '#b45309', marginBottom: 6 }}>
              ⚠ {pics.skipped}枚はここに出せませんでした。落として見てください。</div>
          )}
          <div style={{ display: 'grid', gap: 8,
            gridTemplateColumns: 'repeat(auto-fill, minmax(230px, 1fr))' }}>
            {pics?.items.map((p, i) => (
              <figure key={i} style={{ margin: 0 }}>
                <img src={p.data} alt={p.name} onClick={() => onOpen(p.data)}
                  style={{ width: '100%', border: `1px solid ${line}`,
                    borderRadius: 4, cursor: 'zoom-in', display: 'block' }} />
                <figcaption style={{ fontSize: 10, color: sub, wordBreak: 'break-all' }}>
                  {p.name}</figcaption>
              </figure>
            ))}
          </div>
        </div>
      </div>
      <div style={{ borderTop: `1px solid ${line}`, marginTop: 12, paddingTop: 10 }}>
        {checkList.map(c => (
          <label key={c.key} style={{ display: 'block', fontSize: 14, padding: '3px 0',
            cursor: 'pointer' }}>
            <input type="checkbox" checked={!!checks[c.key]} disabled={!some}
              onChange={e => setChecks(v => ({ ...v, [c.key]: e.target.checked }))} />
            {' '}{c.label}
          </label>
        ))}
        {err && <div style={{ color: '#b91c1c', marginTop: 6 }}>{err}</div>}
        <div style={{ display: 'flex', gap: 8, marginTop: 10 }}>
          <button className="btn btn-primary" disabled={busy || !some || !all}
            onClick={() => save(true)}>実物どおりなので「画像制作完了」にする</button>
          <button className="btn btn-secondary" disabled={busy || !some}
            onClick={() => save(false)}>途中まで保存する</button>
        </div>
        <div style={{ fontSize: 12, color: sub, marginTop: 6 }}>
          違うところがあれば印を付けずに閉じて、「連絡」の欄に直してほしいところを書いてください。</div>
      </div>
    </Modal>
  )
}
