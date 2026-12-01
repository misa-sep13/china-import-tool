import { useMemo, useState } from 'react'
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import api from '../api/client'
import { normalizeSearch } from '../searchUtil'
import PeriodInventoryPanel from '../components/PeriodInventoryPanel'

const fmtYen = (v) => v == null ? '—' : `¥${Math.round(Number(v) || 0).toLocaleString()}`
const fmtNum = (v) => Number(v || 0).toLocaleString()
const fmtPct = (v) => v == null ? '—' : `${Number(v).toFixed(1)}%`

// cost_rateは後から追加した項目なので、既にインポート済みの月はDBに入っていない。
// その場合は原価と売上から計算して表示する（再インポートしなくても見えるように）
const costRateOf = (r) => {
  if (r?.cost_rate != null) return r.cost_rate
  const sales = Number(r?.sales || 0)
  if (!sales) return null
  return Number(r?.product_cost || 0) / sales * 100
}

function currentMonth() {
  const d = new Date()
  return `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, '0')}`
}

// 税理士・会計に渡すCSV。画面で見るための率（粗利率・広告費率など）は入れず、
// 金額と個数だけを並べる。Excelで開いたときに文字化けしないようBOMを付ける。
// 月をまたいで続けて出せるよう、期間の列を先頭に置いてある
const CSV_COLUMNS = [
  ['period', '期間'],
  ['product_key', '商品管理番号'],
  ['sku_key', 'SKU管理番号'],
  ['product_name', '商品名'],
  ['units', '販売個数'],
  ['sales', '売上高'],
  ['point_cost', 'ポイント原資'],
  ['store_coupon', '店舗クーポン'],
  ['all_coupon', '全体クーポン'],
  ['coupon_fee', 'クーポン手数料'],
  ['rpp_cost', 'RPP広告費'],
  ['coupon_ad_cost', 'その他広告費'],
  ['affiliate_cost', 'アフィリエイト報酬'],
  ['affiliate_fee', 'アフィリエイト手数料'],
  ['platform_fee', 'システム利用料'],
  ['shipping_cost', '送料'],
  ['product_cost', '商品原価'],
]
const NUM_KEYS = CSV_COLUMNS.slice(4).map(c => c[0])

function downloadSalesCsv(period, level, rows) {
  const q = v => {
    const t = v == null ? '' : String(v)
    return /[",\r\n]/.test(t) ? `"${t.replace(/"/g, '""')}"` : t
  }
  // 小数の誤差がそのまま出ると会計側で照合しづらいので、円単位で丸める
  const n2 = v => Math.round((Number(v) || 0) * 100) / 100
  const cell = (r, k) => q(NUM_KEYS.includes(k) ? n2(r[k]) : r[k])

  const lines = [CSV_COLUMNS.map(c => c[1]).join(',')]
  for (const r of rows) lines.push(CSV_COLUMNS.map(c => cell(r, c[0])).join(','))

  const sum = { period: `${period} 合計`, product_key: '', sku_key: '',
    product_name: `${rows.length}${level === 'sku' ? 'SKU' : '商品'}` }
  for (const k of NUM_KEYS) sum[k] = n2(rows.reduce((a, r) => a + (Number(r[k]) || 0), 0))
  lines.push(CSV_COLUMNS.map(c => q(sum[c[0]])).join(','))

  const name = `楽天売上_${level === 'sku' ? 'SKU別' : '商品別'}_${period}.csv`
  const a = document.createElement('a')
  // 先頭のBOMはExcel対策。改行をCRLFにしているのも同じ理由
  const csv = '﻿' + lines.join('\r\n') + '\r\n'
  a.href = URL.createObjectURL(new Blob([csv], { type: 'text/csv;charset=utf-8' }))
  a.download = name
  document.body.appendChild(a)
  a.click()
  a.remove()
}

export default function RakutenSalesPage() {
  const qc = useQueryClient()
  const [period, setPeriod] = useState(currentMonth())
  const [selectedPeriod, setSelectedPeriod] = useState('')
  const [level, setLevel] = useState('parent')
  const [search, setSearch] = useState('')
  const [files, setFiles] = useState({})

  const monthsQuery = useQuery({
    queryKey: ['rakuten-sales-months'],
    queryFn: () => api.get('/rakuten/sales/months').then(r => r.data.months || []),
  })

  const activePeriod = selectedPeriod || monthsQuery.data?.[0]?.period || period

  const summaryQuery = useQuery({
    queryKey: ['rakuten-sales-summary', activePeriod, level],
    queryFn: () => api.get('/rakuten/sales/summary', { params: { period: activePeriod, level } }).then(r => r.data),
    enabled: !!activePeriod,
  })

  // 受注データはRMSから落とさず、受注APIから作れる。既定でそちらを使う
  const [useApi, setUseApi] = useState(true)
  const [apiCheck, setApiCheck] = useState(null)
  const [checking, setChecking] = useState(false)

  const importMutation = useMutation({
    mutationFn: async () => {
      const fd = new FormData()
      fd.append('period', period)
      if (useApi) {
        fd.append('use_api', '1')
      } else {
        const orderFiles = files.order_files || []
        if (orderFiles.length === 0) throw new Error('受注データを選択してください')
        for (const f of orderFiles) fd.append('order_file', f)
      }
      // RPPは通常枠と拡張枠(RPP-EXP)、広告もCPA等でファイルが分かれる。
      // 1枚しか入らないと、入れなかったぶんの広告費が抜けて利益が多く出る
      for (const f of (files.rpp_files || [])) fd.append('rpp_file', f)
      for (const f of (files.coupon_ad_files || [])) fd.append('coupon_ad_file', f)
      if (files.affiliate_file) fd.append('affiliate_file', files.affiliate_file)
      const res = await api.post('/rakuten/sales/import', fd)
      return res.data
    },
    onSuccess: (data) => {
      setSelectedPeriod(data.import.period)
      qc.invalidateQueries(['rakuten-sales-months'])
      qc.invalidateQueries(['rakuten-sales-summary'])
    },
  })

  const rows = summaryQuery.data?.rows || []
  const filteredRows = useMemo(() => {
    const q = normalizeSearch(search.trim())
    if (!q) return rows
    return rows.filter(r =>
      normalizeSearch(r.product_key).includes(q) ||
      normalizeSearch(r.sku_key).includes(q) ||
      normalizeSearch(r.product_name).includes(q)
    )
  }, [rows, search])

  const totalAd = rows.reduce((sum, r) => sum + Number(r.rpp_cost || 0) + Number(r.coupon_ad_cost || 0), 0)
  const totals = summaryQuery.data?.totals || {}
  const importInfo = summaryQuery.data?.import

  const onFile = (key, multiple) => (e) => {
    if (multiple) {
      setFiles(prev => ({ ...prev, [key]: Array.from(e.target.files || []) }))
    } else {
      setFiles(prev => ({ ...prev, [key]: e.target.files?.[0] || null }))
    }
  }

  return (
    <div>
      <div style={{ display: 'flex', alignItems: 'center', gap: 12, marginBottom: 16, flexWrap: 'wrap' }}>
        <h1 style={{ marginBottom: 0 }}>📈 楽天 売上管理</h1>
        <select value={activePeriod} onChange={e => setSelectedPeriod(e.target.value)} style={{ width: 160 }}>
          {monthsQuery.data?.length ? monthsQuery.data.map(m => (
            <option key={m.period} value={m.period}>{m.period}</option>
          )) : <option value={period}>{period}</option>}
        </select>
      </div>

      <PeriodInventoryPanel platform="rakuten" title="📦 期末在庫金額（楽天）" />

      <div className="card" style={{ marginBottom: 16 }}>
        <div className="form-grid" style={{ gridTemplateColumns: '130px repeat(4, minmax(170px, 1fr)) auto', alignItems: 'end', marginBottom: 0 }}>
          <div className="form-group">
            <label>対象月</label>
            <input type="month" value={period} onChange={e => setPeriod(e.target.value)} />
          </div>
          {useApi ? (
            <div className="form-group">
              <label>受注データ</label>
              <div style={{ fontSize: 12, color: '#16a34a', fontWeight: 600,
                padding: '8px 0' }}>
                受注APIから取ります（ファイル不要）
              </div>
            </div>
          ) : (
            <FileInput label="受注データ" required multiple onChange={onFile('order_files', true)} />
          )}
          <FileInput label="RPP（通常は不要）" multiple onChange={onFile('rpp_files', true)} />
          <FileInput label="クーアド・CPA等" multiple onChange={onFile('coupon_ad_files', true)} />
          <FileInput label="アフィ" onChange={onFile('affiliate_file')} />
          <button
            className="btn btn-primary"
            onClick={() => importMutation.mutate()}
            disabled={importMutation.isPending}
            style={{ height: 36, whiteSpace: 'nowrap' }}
          >
            {importMutation.isPending ? '取込中...' : '⬆️ 取込'}
          </button>
        </div>
        <div style={{ fontSize: 12, color: '#16a34a', marginTop: 6 }}>
          RPPは広告管理に溜まっている数字を使います。ファイルを選んだときだけそちらを優先します。
        </div>
        {/* 受注はAPI、RPPは拡張機能が取り込んだもの。
            クーアドとアフィは楽天にAPIが無いのでファイルを選ぶ */}
        <div style={{ display: 'flex', gap: 12, alignItems: 'center',
          marginTop: 10, flexWrap: 'wrap' }}>
          <label style={{ fontSize: 12, color: '#475569', display: 'flex',
            alignItems: 'center', gap: 4 }}>
            <input type="checkbox" checked={useApi} style={{ width: 'auto' }}
              onChange={e => { setUseApi(e.target.checked); setApiCheck(null) }} />
            受注データを受注APIから取る（RMSから落とさなくて済みます）
          </label>
          {useApi && (
            <button className="btn btn-secondary btn-sm" disabled={checking}
              style={{ fontSize: 12 }}
              onClick={async () => {
                setChecking(true); setApiCheck(null)
                try {
                  const r = await api.get('/rakuten/sales/order-rows-preview',
                    { params: { period } })
                  setApiCheck(r.data)
                } catch (e) {
                  setApiCheck({ error: e.response?.data?.detail || e.message })
                } finally { setChecking(false) }
              }}>
              {checking ? '確認中…' : '取込前に確かめる'}
            </button>
          )}
        </div>
        {apiCheck && (
          <div style={{ marginTop: 8, fontSize: 12, padding: '8px 10px',
            borderRadius: 6,
            background: apiCheck.error || (apiCheck.missing || []).length
              ? '#fffbeb' : '#f0fdf4',
            border: `1px solid ${apiCheck.error || (apiCheck.missing || []).length
              ? '#fcd34d' : '#bbf7d0'}`,
            color: apiCheck.error || (apiCheck.missing || []).length
              ? '#92400e' : '#166534' }}>
            {apiCheck.error ? apiCheck.error : (
              <>
                {apiCheck.orders}注文 / {apiCheck.rows}明細を作れました。
                {(apiCheck.missing || []).length > 0 ? (
                  <b>　APIで取れなかった列：{apiCheck.missing.join('、')}
                    （この列を使う計算がずれます）</b>
                ) : '　必要な列はすべて取れています。'}
              </>
            )}
          </div>
        )}
        {importMutation.error && (
          <div className="error-msg" style={{ marginTop: 10 }}>
            {importMutation.error.response?.data?.detail || importMutation.error.message}
          </div>
        )}
        {importMutation.data && (
          <div style={{ marginTop: 10, color: '#16a34a', fontSize: 13, fontWeight: 600 }}>
            {importMutation.data.import.period} 取込済み（親{importMutation.data.parent_count}件 / SKU{importMutation.data.sku_count}件）
          </div>
        )}
        <ImportGuide />
      </div>

      <div style={{ display: 'grid', gridTemplateColumns: 'repeat(4, minmax(130px, 1fr))', gap: 12, marginBottom: 12 }}>
        <Metric label="売上" value={fmtYen(totals.sales)} tone="#2563eb" />
        <Metric label="利益" value={fmtYen(totals.profit)} tone={Number(totals.profit || 0) >= 0 ? '#16a34a' : '#dc2626'} />
        <Metric label="利益率" value={fmtPct(totals.profit_rate)} tone={Number(totals.profit_rate || 0) >= 20 ? '#16a34a' : '#d97706'} />
        <Metric label="販売数" value={fmtNum(totals.units)} tone="#334155" />
      </div>
      <div style={{ display: 'grid', gridTemplateColumns: 'repeat(4, minmax(130px, 1fr))', gap: 12, marginBottom: 16 }}>
        {/* 原価率は商品原価＋梱包資材費。資材は商品ごとに配れないので合計にだけ含める */}
        <Metric
          label="原価"
          value={fmtYen(totals.total_cost)}
          tone="#b45309"
          sub={Number(totals.material_cost || 0) > 0 ? `商品 ${fmtYen(totals.product_cost)} ＋ 資材 ${fmtYen(totals.material_cost)}` : undefined}
        />
        <Metric label="原価率" value={fmtPct(totals.cost_rate)} tone={Number(totals.cost_rate || 0) <= 40 ? '#16a34a' : '#dc2626'} />
        <Metric label="広告費" value={fmtYen(totalAd)} tone="#7c3aed" />
        <Metric label="広告比率" value={fmtPct(Number(totals.sales || 0) > 0 ? totalAd / Number(totals.sales) * 100 : null)} tone={totalAd / Number(totals.sales || 1) * 100 >= 30 ? '#dc2626' : '#7c3aed'} />
      </div>

      {/* 原価が入っていない商品は、その売上がまるごと利益として出てしまう。
          一覧に紛れて気づけないので、件数と影響額をここで知らせる */}
      {(() => {
        const noCost = rows.filter(r => !Number(r.product_cost || 0) && Number(r.sales || 0) > 0)
        if (!noCost.length) return null
        const sales = noCost.reduce((s, r) => s + Number(r.sales || 0), 0)
        const pct = Number(totals.sales || 0) > 0 ? sales / Number(totals.sales) * 100 : 0
        return (
          <div className="card" style={{
            padding: '10px 14px', marginBottom: 16, fontSize: 13,
            background: '#fffbeb', border: '1px solid #fcd34d', color: '#92400e',
          }}>
            ⚠ 原価が未設定の商品が <b>{noCost.length}件</b>あります
            （売上 {fmtYen(sales)}・全体の{pct.toFixed(1)}%）。
            この分は原価0として計算されるため、<b>利益と原価率が実際より良く出ます</b>。
            商品マスタで原価を入れてください。
          </div>
        )
      })()}

      <div className="card" style={{ padding: '12px 16px', marginBottom: 16, display: 'flex', gap: 12, alignItems: 'center', flexWrap: 'wrap' }}>
        <div style={{ display: 'inline-flex', gap: 6 }}>
          <button className={`btn ${level === 'parent' ? 'btn-primary' : 'btn-secondary'}`} onClick={() => setLevel('parent')}>親商品</button>
          <button className={`btn ${level === 'sku' ? 'btn-primary' : 'btn-secondary'}`} onClick={() => setLevel('sku')}>SKU別</button>
        </div>
        <button className="btn btn-secondary"
          disabled={!rows.length}
          title="いま出ている月・いまの並び（親商品／SKU別）を、そのままCSVで落とします。税理士に渡す用に金額だけを入れています"
          onClick={() => downloadSalesCsv(activePeriod, level, rows)}>
          ⬇ CSVで出す
        </button>
        <input
          value={search}
          onChange={e => setSearch(e.target.value)}
          placeholder="商品番号・SKU・商品名"
          style={{ width: 260, marginLeft: 'auto' }}
        />
        {importInfo && (
          <span style={{ color: '#64748b', fontSize: 12 }}>
            受注{importInfo.order_rows}行 / RPP{importInfo.rpp_rows}行 / クーアド{importInfo.coupon_ad_rows}行 / アフィ{importInfo.affiliate_rows}行
          </span>
        )}
      </div>

      <div className="card" style={{ padding: 0 }}>
        <div className="sticky-table-wrap">
          <table className="sticky-table" style={{ width: '100%', borderCollapse: 'collapse', fontSize: 12 }}>
            <thead>
              <tr>
                <th>{level === 'parent' ? '商品管理番号' : '親商品'}</th>
                {level === 'sku' && <th>SKU</th>}
                <th>商品名</th>
                <th style={{ textAlign: 'right' }}>販売数</th>
                <th style={{ textAlign: 'right' }}>売上</th>
                <th style={{ textAlign: 'right' }}>ポイント</th>
                <th style={{ textAlign: 'right' }}>店舗クーポン</th>
                <th style={{ textAlign: 'right' }}>クーポン手数料</th>
                <th style={{ textAlign: 'right' }}>RPP</th>
                <th style={{ textAlign: 'right' }}>クーアド</th>
                <th style={{ textAlign: 'right' }}>アフィ</th>
                <th style={{ textAlign: 'right' }}>楽天手数料</th>
                <th style={{ textAlign: 'right' }}>送料</th>
                <th style={{ textAlign: 'right' }}>原価</th>
                <th style={{ textAlign: 'right' }}>原価率</th>
                <th style={{ textAlign: 'right' }}>利益</th>
                <th style={{ textAlign: 'right' }}>利益率</th>
                <th style={{ textAlign: 'right' }}>RPP比率</th>
                <th style={{ textAlign: 'right' }}>広告比率</th>
              </tr>
            </thead>
            <tbody>
              {summaryQuery.isLoading && (
                <tr><td colSpan={level === 'sku' ? 19 : 18} style={{ textAlign: 'center', padding: 32, color: '#999' }}>読み込み中...</td></tr>
              )}
              {!summaryQuery.isLoading && filteredRows.length === 0 && (
                <tr><td colSpan={level === 'sku' ? 19 : 18} style={{ textAlign: 'center', padding: 32, color: '#999' }}>データがありません</td></tr>
              )}
              {filteredRows.map(r => (
                <tr key={`${r.product_key}-${r.sku_key || ''}`}>
                  <td style={{ fontFamily: 'monospace', whiteSpace: 'nowrap' }}>{r.product_key}</td>
                  {level === 'sku' && <td style={{ fontFamily: 'monospace', whiteSpace: 'nowrap' }}>{r.sku_key || '—'}</td>}
                  <td style={{ minWidth: 220 }}>{r.product_name || '—'}</td>
                  <td style={{ textAlign: 'right' }}>{fmtNum(r.units)}</td>
                  <td style={{ textAlign: 'right', fontWeight: 700 }}>{fmtYen(r.sales)}</td>
                  <td style={{ textAlign: 'right' }}>{fmtYen(r.point_cost)}</td>
                  <td style={{ textAlign: 'right' }}>{fmtYen(r.store_coupon)}</td>
                  <td style={{ textAlign: 'right' }}>{fmtYen(r.coupon_fee)}</td>
                  <td style={{ textAlign: 'right', color: Number(r.rpp_cost || 0) > 0 ? '#7c3aed' : '#94a3b8' }}>{fmtYen(r.rpp_cost)}</td>
                  <td style={{ textAlign: 'right', color: Number(r.coupon_ad_cost || 0) > 0 ? '#7c3aed' : '#94a3b8' }}>{fmtYen(r.coupon_ad_cost)}</td>
                  <td style={{ textAlign: 'right' }}>{fmtYen(Number(r.affiliate_cost || 0) + Number(r.affiliate_fee || 0))}</td>
                  <td style={{ textAlign: 'right' }}>{fmtYen(r.platform_fee)}</td>
                  <td style={{ textAlign: 'right' }}>{fmtYen(r.shipping_cost)}</td>
                  <td style={{ textAlign: 'right' }}>{fmtYen(r.product_cost)}</td>
                  <td style={{ textAlign: 'right', color: Number(costRateOf(r) || 0) <= 40 ? '#16a34a' : '#dc2626' }}>{fmtPct(costRateOf(r))}</td>
                  <td style={{ textAlign: 'right', fontWeight: 700, color: Number(r.profit || 0) >= 0 ? '#16a34a' : '#dc2626' }}>{fmtYen(r.profit)}</td>
                  <td style={{ textAlign: 'right', fontWeight: 700, color: Number(r.profit_rate || 0) >= 20 ? '#16a34a' : '#d97706' }}>{fmtPct(r.profit_rate)}</td>
                  <td style={{ textAlign: 'right' }}>{fmtPct(r.rpp_rate)}</td>
                  <td style={{ textAlign: 'right', color: Number(r.ad_rate || 0) >= 30 ? '#dc2626' : Number(r.ad_rate || 0) >= 15 ? '#d97706' : '#16a34a' }}>{fmtPct(r.ad_rate)}</td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      </div>
    </div>
  )
}

function FileInput({ label, required, multiple, onChange }) {
  return (
    <div className="form-group">
      <label>{label}{required ? ' *' : ''}</label>
      <input type="file" accept=".csv,.tsv,.txt,.xlsx,.xlsm" multiple={multiple} onChange={onChange} />
    </div>
  )
}

function ImportGuide() {
  const [open, setOpen] = useState(false)
  const guideStyle = { fontSize: 12, lineHeight: 1.7, color: '#475569' }
  const sectionStyle = { display: 'flex', gap: 8, alignItems: 'flex-start', padding: '6px 0' }
  const labelStyle = { fontWeight: 700, fontSize: 11, color: '#334155', minWidth: 56, flexShrink: 0 }
  const urlStyle = { color: '#2563eb', textDecoration: 'none', fontSize: 11, wordBreak: 'break-all' }
  const stepStyle = { display: 'inline-block', background: '#f1f5f9', borderRadius: 3, padding: '1px 6px', fontSize: 11, margin: '1px 2px' }
  const data = [
    { name: '受注データ', tab: null, url: 'https://csvdl-rp.rms.rakuten.co.jp/rms/mall/csvdl/CD02_01_001?dataType=opp_order#result', dlUrl: null,
      steps: '注文日時を対象月の初日〜末日 → 出力テンプレート: 全カラムダウンロード用 → DL（5000件超は分割して複数選択可）' },
    { name: 'RPP', tab: null, url: 'https://ad.rms.rakuten.co.jp/rpp/reports', dlUrl: 'https://ad.rms.rakuten.co.jp/rpp/download',
      steps: '商品別 → 月ごとに表示 → 全商品レポートDL → DL先でzip解凍 → zip・csv削除' },
    { name: 'クーアド', tab: null, url: 'https://ad.rms.rakuten.co.jp/cpnadv/performance_reports', dlUrl: 'https://ad.rms.rakuten.co.jp/cpnadv/download_history',
      steps: '商品別 → 月ごとに表示 → この条件でDL → DL先でzip解凍 → zip・csv削除' },
    { name: 'アフィ', tab: null, url: 'https://afl.rms.rakuten.co.jp/report/pending?date=2024-12', dlUrl: null,
      steps: '成果速報－注文一覧 → 対象月に設定 → 受注番号にチェック → ↓マークでDL' },
  ]
  return (
    <div style={{ marginTop: 10, borderTop: '1px solid #e2e8f0', paddingTop: 6 }}>
      <button
        onClick={() => setOpen(v => !v)}
        style={{ background: 'none', border: 'none', cursor: 'pointer', fontSize: 12, color: '#64748b', padding: 0, fontWeight: 600 }}
      >
        {open ? '▾' : '▸'} データ取得手順
      </button>
      {open && (
        <div style={{ ...guideStyle, marginTop: 6 }}>
          {data.map(d => (
            <div key={d.name} style={sectionStyle}>
              <span style={labelStyle}>{d.name}</span>
              <div>
                <a href={d.url} target="_blank" rel="noreferrer" style={urlStyle}>{d.url.replace(/^https?:\/\//, '')}</a>
                {d.dlUrl && <><br /><span style={{ fontSize: 10, color: '#94a3b8' }}>DL先:</span> <a href={d.dlUrl} target="_blank" rel="noreferrer" style={urlStyle}>{d.dlUrl.replace(/^https?:\/\//, '')}</a></>}
                <br />
                {d.steps.split(' → ').map((s, i) => <span key={i} style={stepStyle}>{s}</span>)}
              </div>
            </div>
          ))}
        </div>
      )}
    </div>
  )
}

function Metric({ label, value, tone, sub }) {
  return (
    <div className="card" style={{ marginBottom: 0, padding: '14px 16px', borderTop: `3px solid ${tone}` }}>
      <div style={{ color: '#64748b', fontSize: 12, marginBottom: 6 }}>{label}</div>
      <div style={{ color: tone, fontSize: 18, fontWeight: 800 }}>{value}</div>
      {sub && <div style={{ color: '#64748b', fontSize: 11, marginTop: 4 }}>{sub}</div>}
    </div>
  )
}
