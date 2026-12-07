import { useEffect, useState } from 'react'
import { useLocation } from 'react-router-dom'
import api from '../api/client'

/**
 * 損益表の印刷用。月を横に並べて1枚の紙にする。
 *
 * 画面の損益表は1か月ずつ・内訳を開いて見るための形で、紙にすると
 * 何枚にもなって見比べられない。こちらは月を列にして、項目を縦に
 * 1行ずつ並べる（税理士に渡す・期の途中で見直すときの形）。
 *
 * URL: #/pl-print?from=2026-07&to=2026-09&tax=ex
 *   from / to … 並べる月の範囲（省略すると締まった前月までの3か月）
 *   tax       … ex=税抜（決算と同じ・既定） / inc=税込
 *
 * 行は月によって出たり出なかったりするので、全部の月の項目を集めて
 * 同じ並びに揃える。その月に無い項目は空欄になる。
 */

const yen = v => (v == null ? '' : `${Math.round(v).toLocaleString('ja-JP')}`)

const SECTION = {
  sales: '売上高',
  cogs: '売上原価（仕入・外注）',
  variable: '変動費',
  fixed: '固定費',
  non_op_in: '営業外収益',
  non_op_out: '営業外費用',
  tax: '法人税等',
}

function monthRange(from, to) {
  const parse = s => {
    const m = /^(\d{4})-(\d{2})$/.exec(s || '')
    return m ? new Date(Number(m[1]), Number(m[2]) - 1, 1) : null
  }
  let a = parse(from)
  let b = parse(to)
  if (!a && !b) {
    // 既定は締まった前月までの3か月
    const d = new Date()
    b = new Date(d.getFullYear(), d.getMonth() - 1, 1)
    a = new Date(b.getFullYear(), b.getMonth() - 2, 1)
  }
  if (!a) a = b
  if (!b) b = a
  if (a > b) { const t = a; a = b; b = t }
  const out = []
  const cur = new Date(a)
  // 行き過ぎを止める。24か月より長い指定は切る
  while (cur <= b && out.length < 24) {
    out.push(`${cur.getFullYear()}-${String(cur.getMonth() + 1).padStart(2, '0')}`)
    cur.setMonth(cur.getMonth() + 1)
  }
  return out
}

export default function PlPrintPage() {
  const q = new URLSearchParams(useLocation().search)
  const yms = monthRange(q.get('from'), q.get('to'))
  const tax = q.get('tax') === 'inc' ? 'inc' : 'ex'

  const [data, setData] = useState(null)   // { ym: 損益表 }
  const [err, setErr] = useState('')

  const key = yms.join(',')
  useEffect(() => {
    let alive = true
    setData(null); setErr('')
    Promise.all(yms.map(ym =>
      api.get('/accounting/pl', { params: { ym, tax } }).then(r => [ym, r.data])))
      .then(pairs => { if (alive) setData(Object.fromEntries(pairs)) })
      .catch(e => { if (alive) setErr(e.response?.data?.detail || e.message) })
    return () => { alive = false }
  }, [key, tax])

  if (err) return <div style={{ padding: 20, color: '#b91c1c' }}>読めませんでした：{err}</div>
  if (!data) return <div style={{ padding: 20, color: '#64748b' }}>読み込み中…</div>

  // 項目の並び。先に出てきた月の順を守りつつ、後の月だけにある項目は後ろに足す
  const labelsOf = k => {
    const out = []
    for (const ym of yms) {
      for (const r of (data[ym]?.sections?.[k] || [])) {
        if (!out.includes(r.label)) out.push(r.label)
      }
    }
    return out
  }
  const amountOf = (k, label, ym) => {
    const r = (data[ym]?.sections?.[k] || []).find(x => x.label === label)
    return r ? r.amount : null
  }
  const sum = pick => yms.reduce((a, ym) => a + (pick(ym) || 0), 0)
  const salesSum = sum(ym => data[ym]?.totals?.sales)

  const cells = (pick, opts = {}) => (
    <>
      {yms.map(ym => (
        <td key={ym} className={`num${opts.strong ? ' strong' : ''}`}>{yen(pick(ym))}</td>
      ))}
      <td className={`num total${opts.strong ? ' strong' : ''}`}>{yen(sum(pick))}</td>
    </>
  )

  // 率は月ごとの数字をそのまま使い、合計の列だけ合計から計算し直す
  // （月の率を足しても意味がないため）
  const rateRow = (label, pick, baseKey) => (
    <tr className="rate">
      <td>{label}</td>
      {yms.map(ym => {
        const v = data[ym]?.[baseKey]
        return <td key={ym} className="num">{v == null ? '' : `${v}%`}</td>
      })}
      <td className="num total">
        {salesSum ? `${Math.round(sum(pick) / salesSum * 1000) / 10}%` : ''}
      </td>
    </tr>
  )

  const section = k => (
    <>
      <tr className="head"><td colSpan={yms.length + 2}>{SECTION[k]}</td></tr>
      {labelsOf(k).length === 0 && (
        <tr><td className="item empty" colSpan={yms.length + 2}>なし</td></tr>
      )}
      {labelsOf(k).map(label => (
        <tr key={label}>
          <td className="item">{label}</td>
          {cells(ym => amountOf(k, label, ym))}
        </tr>
      ))}
      <tr className="sub">
        <td>{SECTION[k]} 計</td>
        {cells(ym => data[ym]?.totals?.[k], { strong: true })}
      </tr>
    </>
  )

  const jp = ym => `${ym.slice(0, 4)}年${Number(ym.slice(5))}月`
  const title = yms.length === 1 ? jp(yms[0]) : `${jp(yms[0])} 〜 ${jp(yms[yms.length - 1])}`
  const missingSales = yms.filter(ym => data[ym] && !data[ym].has_rakuten_sales)
  const missingCard = yms.filter(ym => data[ym] && !data[ym].card_imported)

  return (
    <div className="pl-print">
      <style>{`
        /* 画面でも紙でも同じ形にする。印刷のときだけ余白とボタンを落とす */
        .pl-print { background: #fff; color: #000; padding: 18px 22px;
          font-family: "Hiragino Kaku Gothic ProN", "Yu Gothic", Meiryo, sans-serif; }
        .pl-print h1 { font-size: 17px; margin: 0 0 2px; }
        .pl-print .lead { font-size: 11px; color: #444; margin-bottom: 10px; }
        .pl-print table { width: 100%; border-collapse: collapse; font-size: 11px; }
        .pl-print td { padding: 2px 6px; border-bottom: 1px solid #e5e5e5; }
        .pl-print td.num { text-align: right; white-space: nowrap;
          font-variant-numeric: tabular-nums; }
        .pl-print td.total { border-left: 1px solid #bbb; background: #fafafa; }
        .pl-print td.item { padding-left: 16px; }
        .pl-print td.empty { color: #999; }
        .pl-print tr.ymhead td { font-weight: 700; background: #f0f0f0;
          border-bottom: 1.5px solid #888; text-align: right; }
        .pl-print tr.ymhead td:first-child { text-align: left; }
        .pl-print tr.head td { font-weight: 700; background: #f6f6f6; padding-top: 5px; }
        .pl-print tr.sub td { background: #fafafa; }
        .pl-print td.strong { font-weight: 700; }
        .pl-print tr.big td { font-weight: 700; font-size: 12px;
          border-top: 1.5px solid #888; border-bottom: 1.5px solid #888; background: #f2f2f2; }
        .pl-print tr.rate td { font-size: 10px; color: #555; }
        .pl-print .note { font-size: 10px; color: #555; margin-top: 10px; line-height: 1.7; }
        .pl-print .bar { margin-bottom: 12px; }
        .pl-print tr { page-break-inside: avoid; }
        @media print {
          .pl-print { padding: 0; }
          .pl-print .bar { display: none; }
          @page { size: A4 portrait; margin: 12mm 10mm; }
        }
      `}</style>

      <div className="bar">
        <button className="btn btn-primary btn-sm" onClick={() => window.print()}>🖨 印刷する</button>
        <span style={{ fontSize: 12, color: '#64748b', marginLeft: 10 }}>
          A4縦に収まる形です。PDFで残すときは、印刷先に「PDFとして保存」を選んでください。
        </span>
      </div>

      <h1>月次管理表　損益表（発生ベース）　{title}</h1>
      <div className="lead">
        株式会社美園工芸社（みそらマート）　／
        {tax === 'ex' ? '税抜（決算と同じ）' : '税込（請求額と見比べる用）'}　／
        単位：円　／　作成日 {new Date().toLocaleDateString('ja-JP')}
      </div>

      <table>
        <tbody>
          <tr className="ymhead">
            <td>項目</td>
            {yms.map(ym => <td key={ym}>{Number(ym.slice(5))}月</td>)}
            <td>{yms.length === 1 ? '合計' : `${yms.length}か月 合計`}</td>
          </tr>

          {section('sales')}
          {section('cogs')}
          <tr>
            <td className="item" style={{ fontSize: 10, color: '#555' }}>
              （参考）期首在庫 ／ 期末在庫
            </td>
            {yms.map(ym => {
              const iv = data[ym]?.inventory || {}
              return (
                <td key={ym} className="num" style={{ fontSize: 10, color: '#555' }}>
                  {iv.begin == null && iv.end == null ? '' : `${yen(iv.begin)} / ${yen(iv.end)}`}
                </td>
              )
            })}
            <td className="num total" />
          </tr>

          <tr className="big">
            <td>売上総利益（売上高 − 売上原価）</td>
            {cells(ym => data[ym]?.gross_profit)}
          </tr>
          {rateRow('　売上総利益率', ym => data[ym]?.gross_profit, 'gross_rate')}

          {section('variable')}
          <tr className="big">
            <td>限界利益（売上総利益−変動費）</td>
            {cells(ym => data[ym]?.marginal_profit)}
          </tr>
          {rateRow('　限界利益率', ym => data[ym]?.marginal_profit, 'marginal_rate')}

          {section('fixed')}
          <tr className="sub">
            <td>販売管理費 計（変動費＋固定費）</td>
            {cells(ym => data[ym]?.sga, { strong: true })}
          </tr>

          <tr className="big">
            <td>営業利益</td>
            {cells(ym => data[ym]?.operating_profit)}
          </tr>
          {rateRow('　営業利益率', ym => data[ym]?.operating_profit, 'operating_rate')}

          {section('non_op_in')}
          {section('non_op_out')}

          <tr className="big">
            <td>経常利益</td>
            {cells(ym => data[ym]?.ordinary_profit)}
          </tr>

          {section('tax')}
          <tr className="big">
            <td>税引後当期純利益</td>
            {cells(ym => data[ym]?.net_profit)}
          </tr>
          {rateRow('　当期純利益率', ym => data[ym]?.net_profit, 'net_rate')}
        </tbody>
      </table>

      <div className="note">
        ・その月に実際に発生したぶんだけを拾う形（発生ベース）です。タオタロウへのチャージ（前払金）は原価に入れません。<br />
        ・数字は月次サマリー・ヤマト／楽天の請求書・UPSIDERカードの明細・就労支援の作業依頼から自動で集め、
        明細から取れないもの（人件費・倉庫代など）だけ手入力です。<br />
        {tax === 'ex' && (
          <>・全部を税抜に揃えています。払った額（税込）の行は1.1で割っています。
            消費税のかからないもの（中国輸入・関税・外貨払い・人件費・切手など）はそのままです。<br /></>
        )}
        {missingSales.length > 0 && (
          <>・<b>{missingSales.join('、')} の楽天の売上がまだ取り込まれていません。</b><br /></>
        )}
        {missingCard.length > 0 && (
          <>・<b>{missingCard.join('、')} のカード明細がまだありません。</b><br /></>
        )}
      </div>
    </div>
  )
}
