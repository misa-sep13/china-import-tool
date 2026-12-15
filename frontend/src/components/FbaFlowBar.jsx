import { useEffect, useState } from 'react'

// 便ごとの進み具合。「配送依頼を出したあと、ラベルと指示書をタオタロウへ
// 送り忘れる」ことが続いたので、どこまで終わったかを便ごとに覚えて上に出す。
//
// 「作った」は自動で付く（ラベルPDFを作った・指示書を取ってきた）。
// 「送った」は人が押す。送るのはWeChatなので機械には分からない。
// ブラウザに覚えさせるだけなので、別のパソコンでは引き継がれない。

const KEY = (sid) => `fbaflow:${sid}`

export const readFlow = (sid) => {
  if (!sid) return {}
  try { return JSON.parse(localStorage.getItem(KEY(sid)) || '{}') } catch { return {} }
}

export const markFlow = (sid, field) => {
  if (!sid) return
  const cur = readFlow(sid)
  if (cur[field]) return
  cur[field] = new Date().toISOString()
  localStorage.setItem(KEY(sid), JSON.stringify(cur))
  window.dispatchEvent(new CustomEvent('fbaflow', { detail: { sid } }))
}

const toggleFlow = (sid, field) => {
  const cur = readFlow(sid)
  if (cur[field]) delete cur[field]
  else cur[field] = new Date().toISOString()
  localStorage.setItem(KEY(sid), JSON.stringify(cur))
  window.dispatchEvent(new CustomEvent('fbaflow', { detail: { sid } }))
}

export const useFlow = (sid) => {
  const [flow, setFlow] = useState(() => readFlow(sid))
  useEffect(() => {
    const read = () => setFlow(readFlow(sid))
    read()
    window.addEventListener('fbaflow', read)
    return () => window.removeEventListener('fbaflow', read)
  }, [sid])
  return flow
}

// ラベルと指示書を送り終えたか。③を押す前の注意に使う
export const notSent = (flow) => {
  const miss = []
  if (!flow.labelSent) miss.push('① 商品ラベル')
  if (!flow.sheetSent) miss.push('② FBA指示書')
  return miss
}

const Step = ({ no, name, made, sent, onToggle }) => {
  const ok = sent || (made && !onToggle)
  const bg = ok ? '#f0fdf4' : made ? '#fffbeb' : '#f8fafc'
  const bd = ok ? '#86efac' : made ? '#fcd34d' : '#e2e8f0'
  return (
    <div style={{
      flex: '1 1 160px', minWidth: 150, padding: '8px 10px', borderRadius: 8,
      background: bg, border: `1px solid ${bd}`,
    }}>
      <div style={{ fontSize: 12, fontWeight: 700, color: '#334155' }}>
        {ok ? '✅' : made ? '🟡' : '⬜'} {no} {name}
      </div>
      {onToggle && (
        <label style={{ fontSize: 12, display: 'flex', alignItems: 'center',
          gap: 5, marginTop: 4, cursor: 'pointer', color: sent ? '#166534' : '#b45309' }}>
          <input type="checkbox" checked={!!sent} onChange={onToggle}
            style={{ width: 'auto', margin: 0 }} />
          タオタロウへ送った
        </label>
      )}
      {!onToggle && (
        <div style={{ fontSize: 11, color: '#64748b', marginTop: 4 }}>
          {made ? '済み' : 'まだ'}
        </div>
      )}
    </div>
  )
}

export default function FbaFlowBar({ sid, label }) {
  const flow = useFlow(sid)
  if (!sid) return null
  const miss = notSent(flow)
  return (
    <div className="card" style={{ marginBottom: 16, border: '2px solid #1e40af' }}>
      <div style={{ display: 'flex', gap: 10, alignItems: 'center',
        flexWrap: 'wrap', marginBottom: 8 }}>
        <b style={{ fontSize: 15, color: '#1e40af' }}>便 {label || sid} の進み</b>
        <span style={{ fontSize: 12, color: '#64748b' }}>
          ラベルと指示書を送り忘れないための覚え書きです（このパソコンにだけ残ります）
        </span>
      </div>
      <div style={{ display: 'flex', gap: 8, flexWrap: 'wrap' }}>
        <Step no="⓪" name="配送依頼" made />
        <Step no="①" name="商品ラベル" made={!!flow.label} sent={!!flow.labelSent}
          onToggle={() => toggleFlow(sid, 'labelSent')} />
        <Step no="②" name="FBA指示書" made={!!flow.sheet} sent={!!flow.sheetSent}
          onToggle={() => toggleFlow(sid, 'sheetSent')} />
        <Step no="③〜⑤" name="Amazonへ" made={!!flow.amazon} />
      </div>
      {miss.length > 0 && (
        <div style={{ marginTop: 10, padding: '8px 12px', borderRadius: 6,
          background: '#fff7ed', border: '1px solid #fdba74',
          color: '#9a3412', fontSize: 13, fontWeight: 600 }}>
          ⚠ まだタオタロウへ送っていません：{miss.join('・')}
          <div style={{ fontWeight: 400, fontSize: 12, marginTop: 2 }}>
            作って保存しただけでは倉庫に届きません。WeChatで送ってから上にチェックを入れてください。
          </div>
        </div>
      )}
    </div>
  )
}
