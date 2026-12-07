import { Fragment, useEffect, useState } from 'react'
import api from '../api/client'

/**
 * 月ごとの損益表。楽天利益表（Excel）と同じ並びで1か月を1枚に出す。
 *   売上 → 売上原価（仕入・外注）→ 売上総利益 → 変動費 → 限界利益 → 固定費
 *   → 営業利益 → 営業外 → 経常利益
 * 変動費は売れれば増えるもの（楽天・Amazonの手数料、広告、送料）。
 * 固定費は売れても売れなくても出ていくもの（出店料・月会費・家賃・人件費）。
 * 右の列は売上に対する構成比。
 * 数字は月次サマリー・ヤマト／楽天の請求書・UPSIDERカード・就労支援の作業依頼から自動で集め、
 * 取れないもの（人件費・倉庫代・メルカリなど）だけ手で入れる。
 */

const yen = v => (v == null ? '—' : `¥${Math.round(v).toLocaleString('ja-JP')}`)

const SECTION = {
  sales: '売上高',
  cogs: '売上原価（仕入・外注）',
  variable: '変動費',
  fixed: '固定費',
  non_op_in: '営業外収益',
  non_op_out: '営業外費用',
  tax: '法人税等',
}

function recentMonths(n = 18) {
  const out = []
  const d = new Date()
  for (let i = 0; i < n; i++) {
    const x = new Date(d.getFullYear(), d.getMonth() - i, 1)
    out.push(`${x.getFullYear()}-${String(x.getMonth() + 1).padStart(2, '0')}`)
  }
  return out
}

function ManualEditor({ ym, onChanged }) {
  const [data, setData] = useState(null)
  const [form, setForm] = useState({ group: 'variable', item: '', amount: '', recurring: false, taxable: true })
  const [busy, setBusy] = useState(false)

  const load = () => api.get('/accounting/manual', { params: { ym } }).then(r => setData(r.data))
  useEffect(() => { load() }, [ym])

  const after = async () => { await load(); onChanged() }

  const add = async () => {
    if (!form.item.trim()) return
    setBusy(true)
    try {
      await api.post('/accounting/manual', { ym, ...form, amount: Number(form.amount) || 0 })
      setForm({ ...form, item: '', amount: '' })
      await after()
    } finally { setBusy(false) }
  }
  const update = async (row, patch) => { await api.patch(`/accounting/manual/${row.id}`, patch); await after() }
  const remove = async (row) => {
    if (!window.confirm(`「${row.item}」を消します。よろしいですか。`)) return
    await api.delete(`/accounting/manual/${row.id}`); await after()
  }
  const copyPrev = async () => {
    setBusy(true)
    try {
      const r = await api.post('/accounting/manual/copy-prev', null, { params: { ym } })
      if (!r.data.copied) window.alert('前月に「毎月」の行がないか、もう写してあります')
      await after()
    } finally { setBusy(false) }
  }

  if (!data) return null
  return (
    <div className="card" style={{ padding: 12, marginTop: 16 }}>
      <div style={{ display: 'flex', alignItems: 'center', gap: 8, flexWrap: 'wrap' }}>
        <b>手で入れる数字（{ym}）</b>
        <span style={{ fontSize: 12, color: '#64748b' }}>
          明細から取れないもの。金額は払った額のまま入れてください（「税込」の印で税抜に直します）。
          「毎月」に印を付けた行は、次の月で「前月から写す」で引き継げます。
        </span>
        <button className="btn btn-sm btn-secondary" style={{ marginLeft: 'auto' }}
          disabled={busy} onClick={copyPrev}>前月から写す</button>
      </div>

      <table style={{ width: '100%', fontSize: 13, borderCollapse: 'collapse', marginTop: 8 }}>
        <tbody>
          {data.rows.map(r => (
            <tr key={r.id} style={{ borderBottom: '1px solid #f1f5f9' }}>
              <td style={{ padding: 4, width: 130 }}>
                <select defaultValue={r.group} onChange={e => update(r, { group: e.target.value })}
                  style={{ fontSize: 12 }}>
                  {Object.entries(data.groups).map(([k, v]) => <option key={k} value={k}>{v}</option>)}
                </select>
              </td>
              <td style={{ padding: 4 }}>
                <input defaultValue={r.item} onBlur={e => e.target.value !== r.item && update(r, { item: e.target.value })}
                  style={{ width: '100%', fontSize: 13 }} />
              </td>
              <td style={{ padding: 4, width: 130 }}>
                <input type="number" defaultValue={r.amount}
                  onBlur={e => Number(e.target.value) !== r.amount && update(r, { amount: Number(e.target.value) || 0 })}
                  style={{ width: '100%', fontSize: 13, textAlign: 'right' }} />
              </td>
              <td style={{ padding: 4, width: 130, whiteSpace: 'nowrap', fontSize: 12 }}>
                <label><input type="checkbox" defaultChecked={r.recurring}
                  onChange={e => update(r, { recurring: e.target.checked })} /> 毎月</label>
                {' '}
                <label title="金額に消費税が入っているか（人件費・社保・利息などは外す）">
                  <input type="checkbox" defaultChecked={r.taxable}
                    onChange={e => update(r, { taxable: e.target.checked })} /> 税込</label>
              </td>
              <td style={{ padding: 4, width: 50 }}>
                <button className="btn btn-sm btn-secondary" onClick={() => remove(r)}>消す</button>
              </td>
            </tr>
          ))}
          <tr>
            <td style={{ padding: 4 }}>
              <select value={form.group} onChange={e => setForm({ ...form, group: e.target.value })}
                style={{ fontSize: 12 }}>
                {Object.entries(data.groups).map(([k, v]) => <option key={k} value={k}>{v}</option>)}
              </select>
            </td>
            <td style={{ padding: 4 }}>
              <input list="manual-suggest" placeholder="項目（例: 人件費）" value={form.item}
                onChange={e => {
                  const item = e.target.value
                  const s = data.suggest.find(x => x.item === item)
                  // 人件費・社保・利息などは消費税がかからない
                  const noTax = /人件費|給与|給料|役員報酬|社保|雇保|保険料|利息|補填|租税公課/.test(item)
                    || (/家賃/.test(item) && !/倉庫|事務所/.test(item))
                  setForm({ ...form, item, group: s ? s.group : form.group, taxable: !noTax })
                }}
                style={{ width: '100%', fontSize: 13 }} />
              <datalist id="manual-suggest">
                {data.suggest.map(s => <option key={s.item} value={s.item} />)}
              </datalist>
            </td>
            <td style={{ padding: 4 }}>
              <input type="number" placeholder="金額" value={form.amount}
                onChange={e => setForm({ ...form, amount: e.target.value })}
                onKeyDown={e => e.key === 'Enter' && add()}
                style={{ width: '100%', fontSize: 13, textAlign: 'right' }} />
            </td>
            <td style={{ padding: 4, fontSize: 12, whiteSpace: 'nowrap' }}>
              <label><input type="checkbox" checked={form.recurring}
                onChange={e => setForm({ ...form, recurring: e.target.checked })} /> 毎月</label>
              {' '}
              <label title="金額に消費税が入っているか（人件費・社保・利息などは外す）">
                <input type="checkbox" checked={form.taxable}
                  onChange={e => setForm({ ...form, taxable: e.target.checked })} /> 税込</label>
            </td>
            <td style={{ padding: 4 }}>
              <button className="btn btn-sm btn-primary" disabled={busy || !form.item.trim()} onClick={add}>足す</button>
            </td>
          </tr>
        </tbody>
      </table>
    </div>
  )
}

export default function ProfitLossPage({ share = '' }) {
  const months = recentMonths()
  const [ym, setYm] = useState(months[1])   // 締まった前月から
  const [pl, setPl] = useState(null)
  const [err, setErr] = useState('')
  // 決算は税抜なので既定は税抜。請求書と見比べるときだけ税込にする
  const [tax, setTax] = useState('ex')
  // ▼で開いた行。全部開くボタンもある
  const [open, setOpen] = useState({})
  const [allOpen, setAllOpen] = useState(false)

  const load = () => {
    setErr('')
    api.get('/accounting/pl', { params: { ym, tax } })
      .then(r => setPl(r.data))
      .catch(e => setErr(e.response?.data?.detail || e.message))
  }
  useEffect(() => { setPl(null); load() }, [ym, tax])

  const line = (label, amount, opts = {}) => (
    <tr style={{ borderTop: opts.strong ? '2px solid #cbd5e1' : undefined,
      background: opts.strong ? '#f8fafc' : undefined }}>
      <td style={{ padding: '6px 10px', fontWeight: opts.strong ? 700 : 400 }} colSpan={2}>{label}</td>
      <td style={{ padding: '6px 10px', textAlign: 'right', fontWeight: opts.strong ? 700 : 400,
        color: opts.color && amount != null ? (amount >= 0 ? '#15803d' : '#b91c1c') : undefined,
        whiteSpace: 'nowrap' }}>
        {yen(amount)}
      </td>
      <td style={{ padding: '6px 10px', textAlign: 'right', whiteSpace: 'nowrap',
        fontSize: 11, color: '#64748b', fontWeight: opts.strong ? 700 : 400 }}>
        {(opts.rate != null ? opts.rate : share_(amount)) == null
          ? '' : `${opts.rate != null ? opts.rate : share_(amount)}%`}
      </td>
    </tr>
  )

  // 売上に対する構成比。参考にしている損益計算書と同じで、金額の右に必ず出す
  const share_ = v => (v == null || !pl?.totals?.sales
    ? null : Math.round((v / pl.totals.sales) * 1000) / 10)

  // 販路ごとにまとめる。楽天とAmazonの行が混ざって並ぶと、
  // どちらの販路の費用なのか見ただけでは分からなくなるため。
  // 片方しか無い月はまとめずにそのまま並べる（余計な見出しを出さない）
  const CH_LABEL = { rakuten: '楽天', amazon: 'Amazon', '': '共通（出荷・その他）' }
  const CH_ORDER = ['rakuten', 'amazon', '']

  const section = key => {
    const rows = pl.sections[key] || []
    const chs = CH_ORDER.filter(c => rows.some(r => (r.ch || '') === c))
    const grouped = chs.length > 1 && rows.length > 2

    const row = (r, i) => {
      const k = `${key}-${i}`
      const has = (r.details || []).length > 0
      const isOpen = allOpen || open[k]
      // まとめた中では「楽天 広告」ではなく「広告」でよい
      const label = grouped && r.ch
        ? r.label.replace(/^(楽天|Amazon)\s*/, '') : r.label
      return (
        <Fragment key={k}>
          <tr style={{ borderBottom: '1px solid #f1f5f9', cursor: has ? 'pointer' : undefined }}
            onClick={() => has && setOpen(o => ({ ...o, [k]: !isOpen }))}>
            <td style={{ padding: `4px 10px 4px ${grouped ? 36 : 22}px` }}>
              <span style={{ display: 'inline-block', width: 14, color: '#64748b', fontSize: 11 }}>
                {has ? (isOpen ? '▼' : '▶') : ''}
              </span>
              {label}
              {r.note && <div style={{ fontSize: 11, color: '#b45309', marginLeft: 14 }}>{r.note}</div>}
            </td>
            <td style={{ padding: '4px 10px', fontSize: 11, color: '#94a3b8', lineHeight: 1.3 }}>{r.source}</td>
            <td style={{ padding: '4px 10px', textAlign: 'right', whiteSpace: 'nowrap' }}>{yen(r.amount)}</td>
            <td style={{ padding: '4px 10px', textAlign: 'right', whiteSpace: 'nowrap',
              fontSize: 11, color: '#94a3b8' }}>
              {share_(r.amount) == null ? '' : `${share_(r.amount)}%`}
            </td>
          </tr>
          {has && isOpen && r.details.map((x, j) => (
            <tr key={j} style={{ background: '#f8fafc', fontSize: 12,
              color: x.head ? '#334155' : '#475569' }}>
              <td style={{ padding: `2px 10px 2px ${grouped ? 64 : 50}px`, fontWeight: x.head ? 700 : 400 }} colSpan={2}>
                {x.label}
                {x.note && <span style={{ marginLeft: 8, fontSize: 11, color: '#94a3b8' }}>{x.note}</span>}
              </td>
              <td style={{ padding: '2px 10px', textAlign: 'right', whiteSpace: 'nowrap',
                fontWeight: x.head ? 700 : 400 }}>{yen(x.amount)}</td>
              <td />
            </tr>
          ))}
        </Fragment>
      )
    }

    return (
      <>
        <tr><td colSpan={4} style={{ padding: '10px 10px 2px', fontWeight: 700, color: '#334155' }}>
          {SECTION[key]}
        </td></tr>
        {rows.length === 0 && (
          <tr><td colSpan={4} style={{ padding: '2px 22px', color: '#94a3b8', fontSize: 12 }}>なし</td></tr>
        )}
        {!grouped && rows.map((r, i) => row(r, i))}
        {grouped && chs.map(c => {
          const mine = rows.map((r, i) => [r, i]).filter(([r]) => (r.ch || '') === c)
          const sub = mine.reduce((a, [r]) => a + (r.amount || 0), 0)
          return (
            <Fragment key={`${key}-ch-${c || 'common'}`}>
              <tr style={{ background: '#f8fafc', borderTop: '1px solid #e2e8f0' }}>
                <td style={{ padding: '4px 10px 4px 22px', fontWeight: 600, color: '#475569' }}>
                  {CH_LABEL[c]}
                  <span style={{ marginLeft: 6, fontSize: 11, color: '#94a3b8' }}>{mine.length}</span>
                </td>
                <td />
                <td style={{ padding: '4px 10px', textAlign: 'right', whiteSpace: 'nowrap',
                  fontWeight: 600, color: '#475569' }}>{yen(sub)}</td>
                <td style={{ padding: '4px 10px', textAlign: 'right', whiteSpace: 'nowrap',
                  fontSize: 11, color: '#94a3b8', fontWeight: 600 }}>
                  {share_(sub) == null ? '' : `${share_(sub)}%`}
                </td>
              </tr>
              {mine.map(([r, i]) => row(r, i))}
            </Fragment>
          )
        })}
        {line(`${SECTION[key]} 計`, pl.totals[key])}
      </>
    )
  }

  return (
    <div>
      <div style={{ display: 'flex', alignItems: 'center', gap: 10, marginBottom: 10, flexWrap: 'wrap' }}>
        <select value={ym} onChange={e => setYm(e.target.value)} style={{ fontSize: 14, padding: '4px 8px' }}>
          {months.map(m => <option key={m} value={m}>{m.replace('-', '年')}月</option>)}
        </select>
        <div style={{ display: 'flex', gap: 4 }}>
          {[['ex', '税抜（決算と同じ）'], ['inc', '税込（請求額と見比べる）']].map(([k, l]) => (
            <button key={k} className={`btn btn-sm ${tax === k ? 'btn-primary' : 'btn-secondary'}`}
              onClick={() => setTax(k)}>{l}</button>
          ))}
        </div>
        <button className="btn btn-sm btn-secondary" onClick={() => { setAllOpen(!allOpen); setOpen({}) }}>
          {allOpen ? '内訳をたたむ' : '内訳を全部開く'}
        </button>
        {!share && (
          // 印刷は月を横に並べた別の形（1か月ずつだと見比べられない）。
          // 既定はこの月から3か月。範囲は印刷画面のURLで変えられる
          <button className="btn btn-sm btn-secondary"
            title="この月から3か月を横に並べて、A4に収まる形で開きます"
            onClick={() => {
              const [y, m] = ym.split('-').map(Number)
              const to = new Date(y, m - 1 + 2, 1)
              const toYm = `${to.getFullYear()}-${String(to.getMonth() + 1).padStart(2, '0')}`
              window.open(`#/pl-print?from=${ym}&to=${toYm}&tax=${tax}`, '_blank')
            }}>🖨 印刷</button>
        )}
        <span style={{ fontSize: 12, color: '#64748b' }}>
          {tax === 'ex'
            ? '全部を税抜に揃えています。払った額（税込）の行は1.1で割っています。消費税のかからないもの（中国輸入・関税・外貨払い・人件費など）はそのままです。'
            : '全部を税込に揃えています。請求書・明細の金額と見比べるときに使います。'}
        </span>
      </div>

      {err && <div style={{ color: '#b91c1c' }}>読めませんでした：{err}</div>}
      {!pl && !err && <div>読み込み中…</div>}

      {pl && (
        <>
          {!pl.has_rakuten_sales && (
            <div style={{ background: '#fffbeb', border: '1px solid #fde68a', borderRadius: 6,
              padding: '6px 10px', fontSize: 13, marginBottom: 8 }}>
              この月の楽天の売上がまだ取り込まれていません。利益は売上を入れてから見てください。
            </div>
          )}
          {!pl.card_imported && (
            <div style={{ background: '#f1f5f9', borderRadius: 6, padding: '6px 10px',
              fontSize: 13, marginBottom: 8 }}>
              この月のUPSIDERカードの明細がまだありません（「カード明細」タブで入れられます）。
            </div>
          )}
          {/* 画面いっぱいに広げると、項目名と金額が離れすぎて目で追えない。
              紙の決算書と同じくらいの幅で止める */}
          <div className="card" style={{ padding: 0, overflowX: 'auto', maxWidth: 820 }}>
            <table style={{ width: '100%', fontSize: 13, borderCollapse: 'collapse',
              tableLayout: 'fixed' }}>
              <colgroup>
                <col />
                <col style={{ width: 150 }} />
                <col style={{ width: 110 }} />
                <col style={{ width: 52 }} />
              </colgroup>
              <tbody>
                {section('sales')}
                {section('cogs')}
                {pl.inventory && (pl.inventory.begin != null || pl.inventory.end != null) && (
                  <tr><td colSpan={4} style={{ padding: '0 10px 4px 22px', fontSize: 11, color: '#64748b' }}>
                    期首在庫 {yen(pl.inventory.begin)}／期末在庫 {yen(pl.inventory.end)}
                  </td></tr>
                )}
                {line('売上総利益（a−b）', pl.gross_profit, { strong: true, color: true, rate: pl.gross_rate })}
                {section('variable')}
                {line('限界利益（売上総利益−変動費）', pl.marginal_profit,
                  { strong: true, color: true, rate: pl.marginal_rate })}
                {section('fixed')}
                {line('販売管理費 計（変動費＋固定費）', pl.sga)}
                {line('営業利益', pl.operating_profit, { strong: true, color: true, rate: pl.operating_rate })}
                {section('non_op_in')}
                {section('non_op_out')}
                {line('経常利益', pl.ordinary_profit, { strong: true, color: true, rate: pl.ordinary_rate })}
                {section('tax')}
                {line('税引後当期純利益', pl.net_profit, { strong: true, color: true, rate: pl.net_rate })}
              </tbody>
            </table>
          </div>
          {!share && <ManualEditor ym={ym} onChanged={load} />}
        </>
      )}
    </div>
  )
}
