import { useCallback, useEffect, useState } from 'react'
import { useNavigate, useSearchParams } from 'react-router-dom'
import api from '../api/client'

/** メイン画像をAmazonに断られた商品の、箱型を頼む画面（LINEのリンクから開く）。 */
export default function ImageBoxPage() {
  const [q] = useSearchParams()
  const id = q.get('l')
  const nav = useNavigate()
  const [d, setD] = useState(null)
  const [msg, setMsg] = useState('')
  const [busy, setBusy] = useState(false)
  const load = useCallback(() => api.get(`/image-intake/box/${id}`).then(r => setD(r.data))
    .catch(e => setMsg(e.response?.data?.detail || '読み込めませんでした')), [id])
  useEffect(() => { load() }, [load])
  if (!d) return <div style={{ padding: 16 }}>{msg || 'Amazonの状態を見ています…'}</div>
  const want = d.box === 'used' || d.box.startsWith('white') ? 'メイン画像の白抜き（文字なし）' : '箱型'
  const ask = async () => {
    setBusy(true); setMsg('')
    try {
      const r = await api.post(`/image-intake/box/${id}`)
      if (r.data.state === 'arrived') { nav(`/image-in?id=${r.data.id}`); return }
    } catch (e) { setMsg(e.response?.data?.detail || '返事がありませんでした。開き直して確かめてください') }
    await load(); setBusy(false)
  }
  return (
    <div style={{ maxWidth: 560, margin: '0 auto', padding: 14, fontSize: 15 }}>
      <h2 style={{ fontSize: 17, margin: '0 0 8px' }}>{d.sku} {d.name}</h2>
      <div style={{ color: d.searchable ? '#15803d' : '#dc2626' }}>
        {d.searchable ? '✅ 検索に出る状態です' : '⚠️ Amazonの検索に出ない状態です'}</div>
      {d.main_ng && <div style={{ marginTop: 4 }}>メイン画像の文字やロゴを指摘されています</div>}
      {d.box === 'used' && <div style={{ marginTop: 4 }}>箱型はもう使っています</div>}
      {d.box.endsWith('asked') ? <p><b>📦 {want}を頼んであります。</b>届いたら自動で差し替えて、Amazonに送ります。</p>
        : d.box === 'white_used' ? <p>箱型も白抜きも使っています。直してほしい所は、チャットワークで伝えてください。</p>
          : <>
            <button type="button" onClick={ask} disabled={busy} style={{ width: '100%', padding: 14, marginTop: 14, fontSize: 16,
              fontWeight: 700, border: 0, borderRadius: 10, color: '#fff', background: '#4f46e5', opacity: busy ? 0.5 : 1 }}>
              {busy ? '確かめています…' : `📦 ${want}を頼む`}</button>
            <div style={{ color: '#64748b', fontSize: 13, marginTop: 6 }}>
              チャットワークに「{d.sku}の{want}作成お願いします。」と送ります。もう届いていれば、送らずにその画像を出します</div>
          </>}
      {msg && <div style={{ color: '#dc2626', marginTop: 10 }}>{msg}</div>}
    </div>
  )
}
