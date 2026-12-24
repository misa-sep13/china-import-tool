import { useCallback, useEffect, useState } from 'react'
import { useSearchParams } from 'react-router-dom'
import api from '../api/client'

/**
 * 届いた商品動画を見て、Amazonに載せる画面（LINEのリンクから開く）。
 * 載せるのはセラーセントラルでしかできないので、要るものを1か所に並べる。
 */
const ORIGIN = new URL(api.defaults.baseURL, window.location.href).origin
const btn = { display: 'block', width: '100%', boxSizing: 'border-box', textAlign: 'center', padding: 13,
  fontSize: 15, fontWeight: 700, borderRadius: 10, border: '1px solid #4f46e5', textDecoration: 'none',
  background: '#fff', color: '#4f46e5', marginTop: 10 }

export default function VideoInPage() {
  const [q] = useSearchParams()
  const id = q.get('id')
  const [d, setD] = useState(null)
  const [msg, setMsg] = useState('')
  const load = useCallback(() => api.get(`/secretary/video-in/${id}`).then(r => setD(r.data))
    .catch(e => setMsg(e.response?.data?.detail || '読み込めませんでした')), [id])
  useEffect(() => { load() }, [load])

  if (!d) return <div style={{ padding: 16 }}>{msg || '動画を読んでいます…'}</div>
  const copy = t => navigator.clipboard.writeText(t)
    .then(() => setMsg(`${t} をコピーしました`), () => setMsg('コピーできませんでした。長押しで選んでください'))
  const done = async () => {
    if (!window.confirm('Amazonに載せましたか？ 預かっている動画はここから消えます（元のメールは残ります）')) return
    try { await api.post(`/secretary/video-in/${id}/done`) } catch { setMsg('できませんでした。もう一度押してください') }
    load()
  }
  const src = `${ORIGIN}${d.url}`
  return (
    <div style={{ maxWidth: 560, margin: '0 auto', padding: 12, fontSize: 14 }}>
      <h2 style={{ fontSize: 17, margin: '0 0 8px' }}>🎬 商品の動画</h2>
      {d.items.map(p => (
        <div key={p.sku} style={{ marginBottom: 8 }}>
          <b>{p.sku}</b> {p.name}
          <div>{p.asin
            ? <button type="button" onClick={() => copy(p.asin)} style={{ border: '1px solid #e5e7eb', background: '#fff',
              borderRadius: 8, padding: '8px 12px', marginTop: 4 }}>ASIN {p.asin}・コピー</button>
            : <span style={{ color: '#b45309' }}>ASINはまだ付いていません</span>}</div>
        </div>
      ))}
      {!d.items.length && <div style={{ color: '#b45309', marginBottom: 8 }}>どの商品か分かりませんでした：{d.filename}</div>}
      {d.ready ? <>
        <video src={src} controls playsInline preload="metadata"
          style={{ width: '100%', maxHeight: '55vh', background: '#000', borderRadius: 10 }} />
        <a href={src} target="_blank" rel="noreferrer" style={btn}>① 動画を開いて保存する</a>
        <a href={d.upload_url} target="_blank" rel="noreferrer" style={btn}>② セラーセントラルで載せる</a>
        <div style={{ color: '#475569', marginTop: 4 }}>メニューの「カタログ」→「動画のアップロードと管理」で、上のASINを入れて載せます</div>
        <button type="button" onClick={done} style={{ ...btn, background: '#4f46e5', color: '#fff' }}>③ 載せました</button>
      </> : <b>{d.state === 'done' ? '✅ 載せ終わった動画です' : 'この動画は預かりの期限が切れました。元のメールで見てください'}</b>}
      {msg && <div style={{ marginTop: 10, color: '#475569' }}>{msg}</div>}
    </div>
  )
}
