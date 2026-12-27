import { useCallback, useEffect, useState } from 'react'
import api from '../api/client'

/**
 * 便の追跡。出した配送依頼が今どこにあり、いつ届いて、いつ受領されるか。
 *
 * タオタロウの追跡とAmazonの納品を別々に開かないと分からなかったので、
 * 依頼から受領（楽天は入荷）までを1本の線で見せる。
 */
const C = {
  line: '#e5e7eb', sub: '#64748b', text: '#0f172a',
  bad: '#dc2626', good: '#16a34a', blue: '#2563eb',
}
const MODE = { sea: '🚢 船便', air: '✈️ 航空便' }
const DEST = {
  fba: { label: 'Amazon', bg: '#fff7ed', fg: '#c2410c' },
  rakuten: { label: '楽天', bg: '#fef2f2', fg: '#b91c1c' },
}
const WEEK = '日月火水木金土'

const parse = (iso) => new Date(`${iso}T00:00:00`)
function md(iso, week = false) {
  if (!iso) return ''
  const d = parse(iso)
  return `${d.getMonth() + 1}/${d.getDate()}${week ? `（${WEEK[d.getDay()]}）` : ''}`
}
const range = (e) => (e.from >= e.to ? md(e.to, true) : `${md(e.from)}〜${md(e.to, true)}`)

function Eta({ label, e }) {
  if (!e) return null
  return (
    <div style={{ minWidth: 150 }}>
      <div style={{ fontSize: 12, color: C.sub }}>{label}</div>
      {e.late_days > 0 ? (
        <div style={{ fontWeight: 700, color: C.bad }}>
          目安の{md(e.to)}を{e.late_days}日過ぎています
        </div>
      ) : (
        <div style={{ fontWeight: 700, fontSize: 17 }}>{range(e)}ごろ</div>
      )}
    </div>
  )
}

function Steps({ steps, now }) {
  return (
    <div style={{ overflowX: 'auto', margin: '14px 0 10px' }}>
      <div style={{ display: 'flex', minWidth: steps.length * 74 }}>
        {steps.map((s, i) => {
          const here = i === now
          return (
            <div key={s.key} style={{ flex: 1, textAlign: 'center', position: 'relative' }}>
              {i > 0 && (
                <div style={{
                  position: 'absolute', top: 8, right: '50%', width: '100%', height: 3,
                  background: s.done ? C.good : C.line,
                }} />
              )}
              <div style={{
                position: 'relative', zIndex: 1, width: 19, height: 19, borderRadius: '50%', margin: '0 auto',
                background: here ? C.blue : s.done ? C.good : '#fff',
                border: s.done ? 'none' : `2px solid ${C.line}`,
                boxShadow: here ? '0 0 0 4px #dbeafe' : 'none',
              }} />
              <div style={{
                fontSize: 12, marginTop: 6, fontWeight: here ? 700 : 400,
                color: here ? C.blue : s.done ? C.text : C.sub,
              }}>{s.label}</div>
              <div style={{ fontSize: 12, color: C.sub, minHeight: 17 }}>{md(s.date)}</div>
            </div>
          )
        })}
      </div>
    </div>
  )
}

function Detail({ r }) {
  const box = { flex: '1 1 300px', minWidth: 0 }
  const head = { fontWeight: 700, fontSize: 13, marginBottom: 6 }
  return (
    <div style={{ display: 'flex', gap: 24, flexWrap: 'wrap', borderTop: `1px solid ${C.line}`, paddingTop: 12, marginTop: 10 }}>
      <div style={box}>
        {r.fba.length > 0 ? r.fba.map(f => (
          <div key={f.fba} style={{ marginBottom: 12 }}>
            <div style={head}>Amazonの受領 {f.received}/{f.shipped}個（{f.fba}{f.fc && `・${f.fc}`}）</div>
            {f.skus.map(k => (
              <div key={k.sku} style={{ display: 'flex', justifyContent: 'space-between', gap: 10, fontSize: 13, padding: '3px 0' }}>
                <span>{k.name} <span style={{ color: C.sub }}>{k.sku}</span></span>
                <b style={{ whiteSpace: 'nowrap', color: f.status === 'CLOSED' && k.received < k.shipped ? C.bad : C.text }}>
                  {k.received}/{k.shipped}
                </b>
              </div>
            ))}
          </div>
        )) : (
          <>
            <div style={head}>中身（注文した数）</div>
            {r.items.map((k, i) => (
              <div key={i} style={{ display: 'flex', justifyContent: 'space-between', gap: 10, fontSize: 13, padding: '3px 0' }}>
                <span>{k.name} <span style={{ color: C.sub }}>{k.sku}</span></span>
                <b>{k.qty}</b>
              </div>
            ))}
          </>
        )}
      </div>
      <div style={box}>
        <div style={head}>これまでの経過</div>
        {r.events.length === 0 && <div style={{ fontSize: 13, color: C.sub }}>追跡の情報はまだありません</div>}
        {r.events.map((e, i) => (
          <div key={i} style={{ display: 'flex', gap: 10, fontSize: 13, padding: '3px 0', color: i ? C.sub : C.text }}>
            <span style={{ whiteSpace: 'nowrap' }}>{e.time.slice(5).replace('-', '/')}</span>
            <span>{e.text}</span>
          </div>
        ))}
        {r.url && r.state_label === '出荷済み' && (
          <a href={r.url} target="_blank" rel="noreferrer" style={{ fontSize: 13 }}>
            業者の追跡ページを開く（番号 {r.sn}）
          </a>
        )}
      </div>
    </div>
  )
}

function Card({ r }) {
  const [open, setOpen] = useState(false)
  const d = DEST[r.dest]
  const names = [...new Set((r.items.length ? r.items : r.fba.flatMap(f => f.skus))
    .map(i => i.name).filter(Boolean))]
  return (
    <div className="card" style={{ marginBottom: 14, borderLeft: `4px solid ${r.late ? C.bad : 'transparent'}` }}>
      <div style={{ display: 'flex', gap: 8, alignItems: 'center', flexWrap: 'wrap' }}>
        <span style={{ background: d.bg, color: d.fg, borderRadius: 6, padding: '2px 8px', fontWeight: 700, fontSize: 12 }}>{d.label}</span>
        <b>便{r.sid}</b>
        <span style={{ color: C.sub, fontSize: 13 }}>
          {MODE[r.mode] || r.carrier}{r.weight ? `・${Number(r.weight)}kg` : ''}
          {r.bundled.length > 0 && `・同梱 便${r.bundled.join('、便')}`}
        </span>
      </div>
      <div style={{ fontSize: 13, color: C.sub, marginTop: 4 }}>
        {names.slice(0, 3).join('、')}{names.length > 3 && ` ほか${names.length - 3}商品`}
      </div>
      <Steps steps={r.steps} now={r.step} />
      <div style={{ display: 'flex', gap: 24, flexWrap: 'wrap', alignItems: 'flex-end' }}>
        <div style={{ flex: '1 1 240px' }}>
          <div style={{ fontSize: 12, color: C.sub }}>今ここ{r.now_at && `（${r.now_at.slice(5).replace('-', '/')}）`}</div>
          <div style={{ fontWeight: 700 }}>{r.now}</div>
        </div>
        <Eta label="届く目安" e={r.eta.deliver} />
        <Eta label="受領が始まる目安" e={r.eta.receive} />
        <button className="btn btn-secondary" onClick={() => setOpen(!open)}>
          {open ? '閉じる' : '中身と経過'}
        </button>
      </div>
      {open && <Detail r={r} />}
    </div>
  )
}

const STAT_ROWS = [
  ['sea:shipped', '🚢 船便　中国出荷 → 配達完了'],
  ['sea:arrived', '🚢 船便　日本到着 → 配達完了'],
  ['air:shipped', '✈️ 航空便　中国出荷 → 配達完了'],
  ['fba:receiving', '📥 配達完了 → Amazonの受領開始'],
  ['fba:closed', '✅ 配達完了 → 受領がそろうまで'],
]

export default function ShipTrackPage() {
  const [data, setData] = useState(null)
  const [err, setErr] = useState('')
  const [dest, setDest] = useState('')
  const [showDone, setShowDone] = useState(false)

  const load = useCallback(async () => {
    try {
      const r = await api.get('/ship-track')
      setData(r.data)
      setErr('')
    } catch (e) {
      setErr(e.response?.data?.detail || '読み込めませんでした。少し待って開き直してください')
    }
  }, [])

  useEffect(() => { load() }, [load])
  // 集め直している間だけ見に行く
  const busy = !!data?.refreshing
  useEffect(() => {
    if (!busy) return undefined
    const t = setInterval(load, 6000)
    return () => clearInterval(t)
  }, [busy, load])

  const refresh = async () => {
    try {
      await api.post('/ship-track/refresh')
      setData(d => ({ ...d, refreshing: true }))
    } catch {
      setErr('更新を始められませんでした')
    }
  }

  const items = (data?.items || []).filter(r => !dest || r.dest === dest)
  const moving = items.filter(r => r.group === 'moving')
  const done = items.filter(r => r.group === 'done')
  const late = moving.filter(r => r.late > 0).length
  const stats = STAT_ROWS.filter(([k]) => data?.stats?.[k])

  return (
    <div>
      <div style={{ display: 'flex', gap: 12, alignItems: 'center', flexWrap: 'wrap', marginBottom: 14 }}>
        <h2 style={{ margin: 0 }}>🚚 便の追跡</h2>
        {[['', 'すべて'], ['fba', 'Amazon'], ['rakuten', '楽天']].map(([k, l]) => (
          <button key={k} className={`btn ${dest === k ? 'btn-primary' : 'btn-secondary'}`} onClick={() => setDest(k)}>{l}</button>
        ))}
        <span style={{ marginLeft: 'auto', fontSize: 13, color: C.sub }}>
          {busy ? '最新の情報を集めています…（1〜3分）' : data?.at && `${data.at.slice(5, 16).replace('-', '/').replace('T', ' ')} 時点`}
        </span>
        <button className="btn btn-secondary" disabled={busy || !data} onClick={refresh}>今すぐ更新</button>
      </div>

      {err && <div className="card" style={{ color: C.bad, marginBottom: 14 }}>{err}</div>}
      {data?.error && <div className="card" style={{ color: C.bad, marginBottom: 14 }}>前回の更新に失敗しました（{data.error}）。下は前に集めた内容です</div>}
      {(data?.notes || []).map(n => <div key={n} className="card" style={{ color: C.bad, marginBottom: 14 }}>{n}</div>)}
      {!data && !err && <div style={{ color: C.sub }}>読み込み中…</div>}

      {data?.at && (
        <>
          <div style={{ marginBottom: 12 }}>
            移動中・受領待ち <b>{moving.length}便</b>
            {late > 0 && <span style={{ color: C.bad, fontWeight: 700 }}> ・目安より遅い {late}便</span>}
          </div>
          {moving.map(r => <Card key={r.sid} r={r} />)}

          {stats.length > 0 && (
            <div className="card" style={{ marginBottom: 14 }}>
              <b>いつもかかっている日数</b>
              <div style={{ fontSize: 12, color: C.sub, margin: '2px 0 8px' }}>目安の日付は、過去の便のこの実績から出しています</div>
              {stats.map(([k, l]) => {
                const s = data.stats[k]
                return (
                  <div key={k} style={{ display: 'flex', justifyContent: 'space-between', gap: 10, padding: '4px 0', fontSize: 13 }}>
                    <span>{l}</span>
                    <span><b>{s.mid}日</b>{s.lo !== s.hi && `（${s.lo}〜${s.hi}日）`}
                      <span style={{ color: C.sub, marginLeft: 10 }}>{s.n}便</span></span>
                  </div>
                )
              })}
            </div>
          )}

          <button className="btn btn-secondary" onClick={() => setShowDone(!showDone)} style={{ marginBottom: 12 }}>
            {showDone ? '終わった便を閉じる' : `終わった便を見る（${done.length}便）`}
          </button>
          {showDone && done.map(r => <Card key={r.sid} r={r} />)}
        </>
      )}
    </div>
  )
}
