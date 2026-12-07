import { useMemo, useState } from 'react'
import { useQuery } from '@tanstack/react-query'
import api from '../api/client'
import { normalizeSearch } from '../searchUtil'

/**
 * Amazonの商品利益。
 * 「実力」と「実績（その月）」を分けて出す。
 *   実力   … 保管料は年平均の料率。ブランド割引・Vine・新商品特典は入れない。
 *            年間を通して儲かる商品かを見る数字で、発注の✔・値下げ・船便もこれを見る
 *   実績   … その月に実際に請求された保管料（10〜12月は繁忙期料金）と特典・
 *            ブランド割引を含む。月次管理表（PL）と突き合わせる数字
 * 商品利益率（上）と1個利益（下）。1個利益 = 商品利益 ÷ 販売数（Vineを除く）。
 * 右の列は「全部を船便で運んでいたら」の利益率と1個利益。
 * セルにマウスを当てると内訳が出る。
 */

const C = { line: '#e5e7eb', sub: '#64748b', good: '#16a34a', warn: '#b45309',
  bad: '#dc2626', key: '#2563eb' }
const yen = (v) => (v == null ? '—' : `¥${Math.round(Number(v) || 0).toLocaleString()}`)
const th = { padding: '6px 8px', fontSize: 11, color: C.sub, background: '#f8fafc',
  whiteSpace: 'nowrap', textAlign: 'right' }
const td = { padding: '5px 8px', fontSize: 12, borderTop: `1px solid ${C.line}`,
  textAlign: 'right', whiteSpace: 'nowrap' }
const rateColor = (r) => (r == null ? C.sub : r >= 20 ? C.good : r >= 10 ? C.warn : C.bad)

export function breakdown(i) {
  const L = [
    `売上高(税込) ${yen(i.revenue)}`,
    `− プロモ割引 ${yen(i.promo)}`,
    `− 返金 ${yen(i.refund)}`,
    `＝ 純売上高 ${yen(i.net_sales)}`,
    '',
    `原価 ${yen(i.cost)}（1個 ${yen(i.cost_unit)}・補充原価）`,
    `販売手数料 ${yen(i.commission)}`,
    `FBA配送代行 ${yen(i.fba)}`,
    i.fee_other ? `ほかの手数料 ${yen(i.fee_other)}` : null,
    `広告(税込) ${yen(i.ads)}`,
    `推定保管料 ${yen(i.storage_est)}（年平均の料率）${i.no_dims ? '・サイズ不明で0' : ''}`,
    `Amazonポイント ${yen(i.points)}`,
    `返金関連の手数料調整 ${yen(i.refund_fees)}`,
    `＝ 総コスト ${yen(i.total_cost)}`,
    '',
    `商品利益＝実力（年平均の保管料・特典なし） ${yen(i.profit)}`,
    `実績（その月・特典込み） ${yen(i.actual_profit)}`,
    `　└ 保管料 実力 ${yen(i.storage_est)} → 実績 ${yen(i.storage_real)}（${i.storage_src}）`,
    i.storage_season !== i.storage_est
      ? `　└ その月の料率で計算すると保管料 ${yen(i.storage_season)}` : null,
    i.brand_discount ? `ブランド割引 ${yen(i.brand_discount)}（利益に入れていない・月次管理表に出す）` : null,
    `販売数 ${i.paid_units}個`,
    i.vine_units ? `Vine ${i.vine_units}個の費用 ${yen(i.vine_cost)}（原価＋FBA配送代行。商品利益には入れていません）` : null,
    `手数料の出どころ：${i.fee_source}`,
  ]
  return L.filter(x => x !== null).join('\n')
}

export function seaTip(i) {
  if (i.sea_profit == null) return '船便の原価が出せません（仕入れの記録が無いか、船便の便が1つも無い）'
  return [
    `船便の原価 1個 ${yen(i.sea_cost_unit)}${i.sea_est ? '（推定）' : '（船便の実績・2便以上）'}`,
    `今の原価 1個 ${yen(i.cost_unit)}`,
    `船便だった場合の商品利益 ${yen(i.sea_profit)}`,
  ].join('\n')
}

const ACT_HEAD = `その月の実績の利益率（純売上高に対して）。
実際に請求された保管料（10〜12月は繁忙期料金で高い）と、新商品特典・ブランド割引を含みます。
月次管理表（PL）と突き合わせる数字で、商品の実力の比べ合いには左の「実力」を見てください。`
const actRate = (i) => (i.net_sales > 0
  ? Math.round((i.actual_profit / i.net_sales) * 1000) / 10 : null)

export default function AmazonProductProfit({ period }) {
  const [mode, setMode] = useState('30')
  const [search, setSearch] = useState('')
  const params = mode === 'period' ? { period } : { days: Number(mode) }
  const q = useQuery({
    queryKey: ['amazon-profit', mode, mode === 'period' ? period : ''],
    queryFn: () => api.get('/amazon-sales/profit', { params }).then(r => r.data),
  })
  const rows = useMemo(() => {
    const items = (q.data?.items || []).filter(i => i.units || i.ads || i.refund)
    const s = normalizeSearch(search.trim())
    return s ? items.filter(i => normalizeSearch(`${i.sku} ${i.name}`).includes(s)) : items
  }, [q.data, search])
  const t = q.data?.totals

  return (
    <div className="card" style={{ padding: 0, marginBottom: 16 }}>
      <div style={{ padding: 10, display: 'flex', gap: 10, alignItems: 'center',
        flexWrap: 'wrap' }}>
        <b style={{ fontSize: 14 }}>💴 商品利益</b>
        {[['30', '直近30日'], ['7', '直近7日'], ['period', `${period}（月）`]].map(([v, l]) => (
          <button key={v} onClick={() => setMode(v)}
            style={{ fontSize: 12, padding: '3px 10px',
              background: mode === v ? C.key : '#fff', color: mode === v ? '#fff' : '#334155',
              border: `1px solid ${mode === v ? C.key : C.line}`, borderRadius: 6 }}>
            {l}
          </button>
        ))}
        <input value={search} onChange={e => setSearch(e.target.value)}
          placeholder="SKU・商品名で絞り込み" className="search-input-ja"
          style={{ width: 200 }} />
        {q.data && (
          <span style={{ fontSize: 11, color: C.sub }}>
            {q.data.start}〜{q.data.end}／お金の記録 {q.data.data.finance_to || 'まだ無し'}まで・
            広告 {q.data.data.ads_to || 'まだ無し'}まで
          </span>
        )}
      </div>

      {q.isLoading && <div style={{ padding: 10, color: C.sub }}>計算中…</div>}
      {q.isError && <div style={{ padding: 10, color: C.bad }}>読み込めませんでした</div>}

      {t && (
        <div style={{ padding: '0 10px 8px', fontSize: 12, display: 'flex', gap: 18,
          flexWrap: 'wrap' }}>
          <span>純売上高 <b>{yen(t.net_sales)}</b></span>
          <span title="保管料は年平均の料率・特典なし。商品の実力">商品利益（実力）
            <b style={{ color: t.profit >= 0 ? C.good : C.bad }}>{yen(t.profit)}</b>
            （{t.profit_rate ?? '—'}%）</span>
          <span>1個利益 <b>{yen(t.per_unit)}</b></span>
          <span>広告(税込) {yen(t.ads)}</span>
          {t.vine_cost > 0 && <span style={{ color: C.warn }}>Vine費用 {yen(t.vine_cost)}（別）</span>}
          <span>船便なら {t.sea_profit_rate ?? '—'}%</span>
          <span style={{ color: C.sub }} title={ACT_HEAD}>実績（その月・特典込み） {yen(t.actual_profit)}
            （{actRate(t) ?? '—'}%）・保管料 実力 {yen(t.storage_est)} → 実績 {yen(t.storage_real)}
            {q.data.shop.storage_actual > 0 ? '（実請求）' : '（季節料率の推定／実請求はまだ無し）'}</span>
        </div>
      )}

      {(q.data?.no_cost?.length > 0 || q.data?.no_dims?.length > 0) && (
        <div style={{ margin: '0 10px 8px', fontSize: 11, padding: '6px 8px', borderRadius: 6,
          background: '#fffbeb', border: '1px solid #fcd34d', color: '#92400e' }}>
          {q.data.no_cost.length > 0 && <div>原価が無く利益が多めに出ている：{q.data.no_cost.join('、')}</div>}
          {q.data.no_dims.length > 0 && <div>サイズが無く保管料を0で計算：{q.data.no_dims.join('、')}</div>}
        </div>
      )}

      {rows.length > 0 && (
        <div style={{ overflow: 'auto' }}>
          <table style={{ width: '100%', borderCollapse: 'collapse' }}>
            <thead>
              <tr>
                <th style={th}></th>
                <th style={{ ...th, textAlign: 'left' }}>SKU</th>
                <th style={{ ...th, textAlign: 'left' }}>商品名</th>
                <th style={th}>販売数</th>
                <th style={th}>純売上高</th>
                <th style={th}>広告</th>
                <th style={th} title="実力の商品利益率（上）と1個利益（下）。保管料は年平均の料率・特典なし">実力<br />利益率/1個</th>
                <th style={th} title={ACT_HEAD}>実績(その月)<br />利益率</th>
                <th style={th} title="全部を船便で運んでいた場合">船便なら<br />1個利益</th>
              </tr>
            </thead>
            <tbody>
              {rows.map(i => (
                <tr key={i.sku}>
                  <td style={{ ...td, padding: '3px 6px', width: 40 }}>
                    {i.photo_url
                      ? <img src={i.photo_url} alt="" loading="lazy" referrerPolicy="no-referrer"
                        style={{ width: 32, height: 32, objectFit: 'cover', borderRadius: 4,
                          display: 'block' }} />
                      : <div style={{ width: 32, height: 32, borderRadius: 4,
                        background: '#f1f5f9' }} />}
                  </td>
                  <td style={{ ...td, textAlign: 'left', fontFamily: 'monospace', fontSize: 11 }}>{i.sku}</td>
                  <td style={{ ...td, textAlign: 'left', maxWidth: 240, overflow: 'hidden',
                    textOverflow: 'ellipsis' }} title={i.name}>{i.name}</td>
                  <td style={td}>{i.paid_units}{i.vine_units ? <span style={{ color: C.warn, fontSize: 10 }}> +V{i.vine_units}</span> : null}</td>
                  <td style={td}>{yen(i.net_sales)}</td>
                  <td style={{ ...td, color: i.ads ? '#334155' : '#cbd5e1' }}>{i.ads ? yen(i.ads) : '—'}</td>
                  <td style={{ ...td, cursor: 'help' }} title={breakdown(i)}>
                    <div style={{ fontWeight: 700, color: rateColor(i.profit_rate) }}>
                      {i.profit_rate == null ? '—' : `${i.profit_rate}%`}</div>
                    <div style={{ fontSize: 11, color: (i.per_unit ?? 0) >= 0 ? '#334155' : C.bad }}>
                      {yen(i.per_unit)}</div>
                  </td>
                  <td style={{ ...td, cursor: 'help', color: C.sub }} title={ACT_HEAD}>
                    <div>{actRate(i) == null ? '—' : `${actRate(i)}%`}</div>
                    <div style={{ fontSize: 10 }}>{yen(i.actual_profit)}</div>
                  </td>
                  <td style={{ ...td, cursor: 'help' }} title={seaTip(i)}>
                    <div style={{ fontWeight: 600, color: rateColor(i.sea_profit_rate) }}>
                      {i.sea_profit_rate == null ? '—' : `${i.sea_profit_rate}%`}
                      {i.sea_est && <span style={{ fontSize: 10, color: C.warn }}> 推</span>}</div>
                    <div style={{ fontSize: 11 }}>{yen(i.sea_per_unit)}</div>
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}

      <div style={{ fontSize: 11, color: C.sub, padding: 10, lineHeight: 1.8 }}>
        補充原価ベースの推定商品利益。商品代・輸入費用・Amazon手数料・FBA配送代行・広告費・推定保管料を反映。会計上の粗利益とは違います。<br />
        純売上高 ＝ 売上高(税込) − プロモ割引 − 返金／総コスト ＝ 原価 ＋ 販売手数料 ＋ FBA配送代行 ＋ 広告(税込) ＋ 推定保管料 ＋ Amazonポイント ＋ 返金関連の手数料調整。<br />
        売上は注文日。手数料・ポイントは直近60日のお金の記録から出した率で推定、返金は期間内に計上された分。<br />
        Vine（レビュー用の無料配布）の原価とFBA配送代行は、商品利益に入れず「Vine費用」として別に出しています。<br />
        <b>実力と実績を分けています。</b>「実力」は保管料を<b>年平均の料率</b>（標準 6.16円／大型 5.22円・1,000cm³あたり1か月）で推定し、ブランド割引・Vine・新商品特典を入れない数字です。10〜12月は保管料が繁忙期料金（標準 9.17円）で1.8倍になるため、その月の料率で見ると同じ商品の利益率が季節で下がって見えてしまうためです。発注画面の自動✔（赤字で外す）・値下げ提案・船便の判断はこの「実力」を見ます。<br />
        「実績（その月）」は実際に請求された保管料・新商品特典・ブランド割引を含む、月次管理表（PL）と突き合わせる数字です。ブランド割引とVineは月次管理表に出しています。船便：原価だけ船便の原価に置き換え（2便以上の実績、無い商品は航空便の送料を船便の運賃に置き換えた推定「推」）。
      </div>
    </div>
  )
}
