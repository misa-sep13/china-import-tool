import { useState, useEffect } from 'react'
import { useQuery, useMutation, useQueryClient } from '@tanstack/react-query'
import api from '../api/client'
import { normalizeSearch } from '../searchUtil'

const CATEGORIES = ['標準', 'ファッション', '大型']

// 画像URL・リパックは使っていないので編集欄から外した（値と列はそのまま）
const EMPTY = {
  sku: '', fnsku: '', asin: '', name: '', buy_url: '',
  color: '', size: '', spec: '', customer_memo: '', price: '', cost_jpy: '',
  // 普段はSP-APIが入れるが、取れない商品があるので手でも入れられるようにする
  selling_price: '',
  note: '',
  // 納品（FBAへ送るとき）の指示。買付の備考とは別に持つ
  delivery_note: '',
  set_size: 1, extra_stock: 0, amazon_fee_rate: 0.1, category: '標準',
  // 発注用付属品。本体と一緒にタオタロウへ頼むもの。在庫には連動しない
  purchase_components: '',
  // タオタロウ発注の検品オプション（JSON文字列）
  taotaro_inspect: '',
}
const EDITABLE_FIELDS = Object.keys(EMPTY)

const toNumber = (value, fallback) => {
  if (value === '' || value == null) return fallback
  const n = Number(value)
  return Number.isFinite(n) ? n : fallback
}

const buildFormData = (source) => {
  const data = {}
  EDITABLE_FIELDS.forEach(key => {
    data[key] = source[key] ?? ''
  })
  data.price = toNumber(source.price, 0)
  data.cost_jpy = toNumber(source.cost_jpy, 0)
  // 空のまま送ると0で上書きしてしまう。入っていなければ空のままにする
  data.selling_price = source.selling_price ?? ''
  data.taotaro_inspect = source.taotaro_inspect ?? ''
  data.set_size = Math.max(1, Math.trunc(toNumber(source.set_size, 1)))
  data.extra_stock = Math.max(0, Math.trunc(toNumber(source.extra_stock, 0)))
  data.amazon_fee_rate = toNumber(source.amazon_fee_rate, 0.1)
  return data
}

/**
 * タオタロウ発注の検品オプション。
 *
 * これまでは発注画面で選んで「覚える」しか登録の口が無かったので、
 * 発注前にマスタへ入れておけなかった。ここで直接登録できるようにする。
 * 中身は発注時にそのまま送る形（{"var1":"1", "var7":"..."}）で持つ。
 */
function InspectPicker({ value, onChange }) {
  const [opts, setOpts] = useState({ flags: [], texts: [] })
  useEffect(() => {
    api.get('/products/inspect-options')
      .then(r => setOpts(r.data))
      .catch(() => {})
  }, [])

  let cur = {}
  try { cur = value ? JSON.parse(value) : {} } catch (e) { cur = {} }

  const set = (key, v) => {
    const next = { ...cur }
    if (v) next[key] = v
    else delete next[key]
    onChange(Object.keys(next).length ? JSON.stringify(next) : '')
  }

  return (
    <div style={{ border: '1px solid #e2e8f0', borderRadius: 6, padding: 8,
      background: '#f8fafc' }}>
      <div style={{ display: 'flex', flexWrap: 'wrap', gap: '4px 14px' }}>
        {opts.flags.map(o => (
          <label key={o.key} style={{ fontSize: 12, display: 'flex',
            alignItems: 'center', gap: 4, cursor: 'pointer', margin: 0 }}>
            <input type="checkbox" checked={!!cur[o.key]}
              onChange={e => set(o.key, e.target.checked ? '1' : '')}
              style={{ width: 'auto', margin: 0 }} />
            {o.label}
          </label>
        ))}
      </div>
      {opts.texts.map(o => (
        <input key={o.key} value={cur[o.key] || ''} placeholder={o.label}
          onChange={e => set(o.key, e.target.value)}
          style={{ marginTop: 6, fontSize: 12 }} />
      ))}
      <div style={{ fontSize: 11, color: '#94a3b8', marginTop: 4 }}>
        ここで入れておくと、次のタオタロウ発注で最初から選ばれた状態になります。
      </div>
    </div>
  )
}

const formatApiError = (e) => {
  const detail = e.response?.data?.detail
  if (Array.isArray(detail)) {
    return detail.map(item => {
      const loc = Array.isArray(item.loc) ? item.loc.join('.') : ''
      return [loc, item.msg].filter(Boolean).join(': ')
    }).join(' / ') || '保存に失敗しました'
  }
  if (typeof detail === 'string') return detail
  if (detail) return JSON.stringify(detail)
  return e.message || '保存に失敗しました'
}

const SORT_OPTIONS = { numeric: true, sensitivity: 'base' }

const compareProducts = (a, b) => {
  const sku = String(a.sku || '').localeCompare(String(b.sku || ''), 'ja', SORT_OPTIONS)
  if (sku) return sku
  const name = String(a.name || '').localeCompare(String(b.name || ''), 'ja', SORT_OPTIONS)
  if (name) return name
  return (a.id || 0) - (b.id || 0)
}

function calcProfit(p) {
  // 原価は円（cost_jpy）。price は発注用の単価（元）なので、
  // そのまま引くと桁がまるで合わない
  const cost = p.cost_jpy
  if (!p.selling_price || !cost) return null
  // fba_fee はSP-APIのTotalFeesEstimate＝「販売手数料＋FBA配送代行」の合計。
  // ここにさらに手数料率を掛けて引くと、販売手数料を二重に引くことになる
  // （売価を上げたのに利益が増えない、という形で出ていた）。
  // 取れていない商品だけ、率で概算する
  const hasFees = p.fba_fee != null && p.fba_fee > 0
  // 取れていないときは販売手数料ぶんしか引けない。FBA配送代行が丸ごと
  // 抜けて甘く出るので、数字は出しつつ「概算」と分かるようにする
  const fees = hasFees
    ? p.fba_fee
    : p.selling_price * (p.amazon_fee_rate ?? 0.1)
  const profit = p.selling_price - cost - fees
  const rate = profit / p.selling_price
  return { profit: Math.round(profit), rate: (rate * 100).toFixed(1),
           rough: !hasFees }
}

export default function ProductsPage() {
  const qc = useQueryClient()
  const [modal, setModal] = useState(false)
  const [editing, setEditing] = useState(null)
  const [form, setForm] = useState(EMPTY)
  const [initialForm, setInitialForm] = useState(EMPTY)
  const [error, setError] = useState('')
  const [search, setSearch] = useState('')
  const [supplierFilter, setSupplierFilter] = useState('')
  const [inlineEdit, setInlineEdit] = useState(null)
  const [refreshing, setRefreshing] = useState(false)
  const [hoveredImg, setHoveredImg] = useState(null) // { url, x, y }

  const { data: products = [], isLoading } = useQuery({
    queryKey: ['products'],
    queryFn: () => api.get('/products/').then(r => r.data),
  })

  // 元→円の目安と、単価を直したときの原価の動き。
  // リサーチシートと同じ決済レート（市場為替＋補正）を使う。
  // 以前は21円で固定していて、実際の24円台より1割以上安く出ていた
  const { data: rateInfo } = useQuery({
    queryKey: ['products-rate'],
    queryFn: () => api.get('/products/rate').then(r => r.data),
    staleTime: 10 * 60 * 1000,
  })
  const yenOf = (yuan) => {
    const r = Number(rateInfo?.rate) || 0
    return r > 0 ? Math.round(Number(yuan) * r) : null
  }

  const { data: settings } = useQuery({
    queryKey: ['settings'],
    queryFn: () => api.get('/settings/').then(r => r.data),
  })

  const exchangeRate = settings?.exchange_rate ?? 21

  const save = useMutation({
    mutationFn: (d) => editing
      ? api.put(`/products/${editing.id}`, d)
      : api.post('/products/', d),
    onSuccess: () => { qc.invalidateQueries(['products']); closeModal() },
    onError: (e) => setError(formatApiError(e)),
  })

  const del = useMutation({
    mutationFn: (id) => api.delete(`/products/${id}`),
    onSuccess: () => qc.invalidateQueries(['products']),
  })

  const [importing, setImporting] = useState(false)

  const importFromFba = async () => {
    if (!confirm('SP-APIのFBA在庫から商品を自動インポートします。よろしいですか？')) return
    setImporting(true)
    try {
      const res = await api.post('/fba/import')
      const { added, skipped, fixed = 0 } = res.data
      alert(`インポート完了！\n追加: ${added}件\nFNSKU修正: ${fixed}件\nスキップ(既存): ${skipped}件`)
      qc.invalidateQueries(['products'])
    } catch (e) {
      alert('インポート失敗: ' + (e.response?.data?.detail || e.message))
    } finally {
      setImporting(false)
    }
  }

  const handleRefreshFees = async () => {
    if (!confirm('SP-APIから全商品の販売価格・FBA手数料を取得します。\n商品数によっては数分かかります。よろしいですか？')) return
    setRefreshing(true)
    try {
      const res = await api.post('/products/refresh-fees')
      const d = res.data
      alert(`更新完了！${d.updated}件を確認しました。\n価格取得: ${d.price_updated ?? '-'}件 / FBA手数料取得: ${d.fee_updated ?? '-'}件\n販売手数料率: ${d.rate_updated ?? 0}件（内訳から取れたぶん。取れない商品はこれまでの率のまま）\n未取得: 価格${d.price_missing ?? 0}件・FBA${d.fee_missing ?? 0}件`)
      qc.invalidateQueries(['products'])
    } catch (e) {
      alert('更新失敗: ' + (e.response?.data?.detail || e.message))
    } finally {
      setRefreshing(false)
    }
  }

  const openNew = () => {
    const next = { ...EMPTY }
    setEditing(null)
    setForm(next)
    setInitialForm(next)
    setError('')
    setModal(true)
  }
  const openEdit = (p) => {
    const next = { ...EMPTY, ...p }
    setEditing(p)
    setForm(next)
    setInitialForm(next)
    setError('')
    setModal(true)
  }
  const closeModal = () => {
    setModal(false)
    setError('')
  }
  const hasUnsavedChanges = () => (
    JSON.stringify(buildFormData(form)) !== JSON.stringify(buildFormData(initialForm))
  )
  const handleModalClose = () => {
    if (save.isPending) return
    if (hasUnsavedChanges() && !confirm('保存されていない変更があります。閉じますか？')) return
    closeModal()
  }

  const handleSubmit = (e) => {
    e.preventDefault()
    save.mutate(buildFormData(form))
  }

  const f = (k) => ({ value: form[k] ?? '', onChange: e => setForm(p => ({ ...p, [k]: e.target.value })) })

  const saveInlineName = useMutation({
    mutationFn: ({ id, name }) => api.put(`/products/${id}`, { name }),
    onSuccess: () => { qc.invalidateQueries(['products']); setInlineEdit(null) },
    onError: () => alert('商品名の保存に失敗しました'),
  })

  const handleInlineKeyDown = (e, id) => {
    if (e.key === 'Enter') saveInlineName.mutate({ id, name: inlineEdit.value })
    if (e.key === 'Escape') setInlineEdit(null)
  }

  const suppliers = [...new Set(products.map(p => p.supplier).filter(Boolean))].sort()

  // 発注用付属品（部材）は、本体と同じ並びに出すと商品が探しにくくなる。
  // どの本体に付くかは本体側の purchase_components が持っているので、
  // それを引いて、本体の行のすぐ下にぶら下げる
  const partsOf = {}
  const isPart = {}
  products.forEach(p => {
    let comps = []
    try { comps = JSON.parse(p.purchase_components || '[]') } catch (e) { comps = [] }
    const skus = (comps || []).map(c => (c?.sku || '').trim()).filter(Boolean)
    if (!skus.length) return
    partsOf[p.sku] = skus
    skus.forEach(s => { isPart[s] = true })
  })
  const bySku = Object.fromEntries(products.map(p => [p.sku, p]))

  // 本体の purchase_components にSKUが入っていない付属品もある
  // （SKUの欄ができる前に登録したもの）。付属品の印が付いていれば、
  // SKUの頭が一致する本体にぶら下げる（a09_1_tape → a09_1）
  products.forEach(p => {
    if (!p.is_component || isPart[p.sku]) return
    const parent = products
      .filter(x => x.sku !== p.sku && p.sku.startsWith(x.sku + '_'))
      .sort((a, b) => b.sku.length - a.sku.length)[0]
    if (!parent) return            // 親が分からないものは単独で出す
    partsOf[parent.sku] = (partsOf[parent.sku] || []).concat(p.sku)
    isPart[p.sku] = true
  })

  const filteredProducts = products.filter(p => {
    if (isPart[p.sku]) return false   // 本体の下に出すので、単独では並べない
    if (supplierFilter && (p.supplier || '') !== supplierFilter) return false
    if (!search) return true
    const q = normalizeSearch(search)
    return normalizeSearch(p.sku).includes(q) || normalizeSearch(p.name).includes(q) ||
      normalizeSearch(p.asin).includes(q) || normalizeSearch(p.fnsku).includes(q)
  }).sort(compareProducts)

  // 最終更新日時（全商品で最新のもの）
  const lastUpdated = products
    .map(p => p.fees_updated_at)
    .filter(Boolean)
    .sort()
    .at(-1)

  if (isLoading) return <div className="loading">読み込み中...</div>

  return (
    <div>
      {hoveredImg && (
        <div style={{
          position: 'fixed',
          left: hoveredImg.x + 16,
          top: hoveredImg.y + 16,
          zIndex: 9999,
          pointerEvents: 'none',
          background: '#fff',
          border: '1px solid #ddd',
          borderRadius: 8,
          boxShadow: '0 4px 16px rgba(0,0,0,0.18)',
          padding: 6,
        }}>
          <img src={hoveredImg.url} alt="" referrerPolicy="no-referrer" style={{ width: 180, height: 180, objectFit: 'contain', display: 'block' }} />
        </div>
      )}
      <h1>🏷️ 商品マスタ</h1>
      <div className="top-actions">
        <button className="btn btn-primary" onClick={openNew}>＋ 商品を追加</button>
        <button className="btn btn-secondary" onClick={importFromFba} disabled={importing}>
          {importing ? 'インポート中...' : '📦 FBAから自動インポート'}
        </button>
        <button className="btn btn-secondary" onClick={handleRefreshFees} disabled={refreshing}>
          {refreshing ? '取得中...' : '💰 価格・手数料を更新'}
        </button>
        <a
          href={`${api.defaults.baseURL}/products/export/t4s-cost`}
          download="t4s_cost.xlsx"
          className="btn btn-secondary"
        >📥 T4S原価テンプレート</a>
        <span style={{ color: '#888', fontSize: 13 }}>
          {products.length}件登録済み
          {lastUpdated && (
            <span style={{ marginLeft: 8 }}>
              （最終取得: {new Date(lastUpdated).toLocaleDateString('ja-JP')}）
            </span>
          )}
        </span>
      </div>

      <div style={{ margin: '12px 0', display: 'flex', gap: 10, alignItems: 'center', flexWrap: 'wrap' }}>
        <input
          type="text"
          className="search-input-ja"
          value={search}
          onChange={e => setSearch(e.target.value)}
          placeholder="SKU・商品名・ASIN・FNSKUで絞り込み"
          style={{ padding: '8px 12px', width: 260, border: '1px solid #d1d5db', borderRadius: 6, fontSize: 14 }}
        />
        <select value={supplierFilter} onChange={e => setSupplierFilter(e.target.value)}
          style={{ padding: '8px 12px', border: '1px solid #d1d5db', borderRadius: 6, fontSize: 14, width: 160 }}>
          <option value="">仕入れ先: すべて</option>
          {suppliers.map(s => <option key={s} value={s}>{s}</option>)}
        </select>
        {(search || supplierFilter) && <span style={{ color: '#888', fontSize: 13 }}>{filteredProducts.length}件</span>}
      </div>

      {filteredProducts.length === 0 ? (
        <div className="card empty-state">
          <div style={{ fontSize: 40 }}>🏷️</div>
          <p>商品が登録されていません。「＋ 商品を追加」から登録してください。</p>
        </div>
      ) : (
        <div className="card">
          <div className="sticky-table-wrap">
            <table className="sticky-table">
              <thead>
                <tr>
                  <th>SKU</th>
                  <th style={{ minWidth: 280 }}>商品名</th>
                  <th>区分</th>
                  <th>仕様</th>
                  <th style={{ textAlign: 'right' }}>単価(元)</th>
                  <th style={{ textAlign: 'right' }}>仕入原価(円)</th>
                  <th style={{ textAlign: 'right' }}>販売価格(円)</th>
                  <th style={{ textAlign: 'right' }}>FBA手数料</th>
                  <th style={{ textAlign: 'right', width: 56 }}>手数料</th>
                  <th style={{ textAlign: 'right' }}>利益額</th>
                  <th style={{ textAlign: 'right' }}>利益率</th>
                  <th>①発注時の指示</th>
                  <th></th>
                </tr>
              </thead>
              <tbody>
                {filteredProducts.flatMap(p => {
                  const profit = calcProfit(p)
                  const parts = (partsOf[p.sku] || [])
                    .map(s => bySku[s]).filter(Boolean)
                  return [(
                    <tr key={p.id}>
                      <td style={{ fontFamily: 'monospace', fontSize: 12, whiteSpace: 'nowrap' }}>{p.sku}</td>
                      <td style={{ maxWidth: 320, minWidth: 260 }}>
                        {inlineEdit?.id === p.id ? (
                          <div style={{ display: 'flex', gap: 4, alignItems: 'center' }}>
                            <input
                              autoFocus
                              value={inlineEdit.value}
                              onChange={e => setInlineEdit(v => ({ ...v, value: e.target.value }))}
                              onKeyDown={e => handleInlineKeyDown(e, p.id)}
                              style={{ fontSize: 13, padding: '2px 6px', border: '1px solid #3b82f6', borderRadius: 4, width: 240 }}
                            />
                            <button className="btn btn-primary btn-sm"
                              onClick={() => saveInlineName.mutate({ id: p.id, name: inlineEdit.value })}
                              disabled={saveInlineName.isPending}>✓</button>
                            <button className="btn btn-secondary btn-sm"
                              onClick={() => setInlineEdit(null)}>✕</button>
                          </div>
                        ) : (
                          <span style={{ display: 'flex', alignItems: 'center', gap: 6, minWidth: 0 }}>
                          {/* 商品画像。名前が似ている商品を取り違えないよう、
                              一覧でも見えるようにする（読めなければ消す） */}
                          {p.photo_url ? (
                            <img src={p.photo_url} alt="" loading="lazy"
                              referrerPolicy="no-referrer"
                              onError={e => { e.currentTarget.style.display = 'none' }}
                              style={{ width: 28, height: 28, objectFit: 'contain', flexShrink: 0,
                                border: '1px solid #e5e7eb', borderRadius: 3 }} />
                          ) : null}
                          <span
                            onClick={() => setInlineEdit({ id: p.id, value: p.name || '' })}
                            onMouseEnter={p.photo_url ? (e) => setHoveredImg({ url: p.photo_url, x: e.clientX, y: e.clientY }) : undefined}
                            onMouseMove={p.photo_url ? (e) => setHoveredImg(v => v ? { ...v, x: e.clientX, y: e.clientY } : null) : undefined}
                            onMouseLeave={p.photo_url ? () => setHoveredImg(null) : undefined}
                            title="クリックして商品名を編集"
                            style={{
                              display: 'block', overflow: 'hidden', textOverflow: 'ellipsis', whiteSpace: 'nowrap',
                              cursor: 'pointer', padding: '2px 4px', borderRadius: 4,
                              color: p.name ? 'inherit' : '#aaa',
                              background: p.name ? 'transparent' : '#fef9c3',
                            }}
                          >
                            {p.name || '(未入力)'}
                          </span>
                          </span>
                        )}
                      </td>
                      <td style={{ fontSize: 12, whiteSpace: 'nowrap' }}>
                        <span style={{
                          padding: '2px 8px', borderRadius: 4, fontSize: 11, fontWeight: 600,
                          background: p.category === 'ファッション' ? '#fce7f3' : p.category === '大型' ? '#fef9c3' : '#e0f2fe',
                          color: p.category === 'ファッション' ? '#9d174d' : p.category === '大型' ? '#854d0e' : '#0369a1',
                        }}>
                          {p.category || '標準'}
                        </span>
                      </td>
                      <td style={{ maxWidth: 140, overflow: 'hidden', textOverflow: 'ellipsis', whiteSpace: 'nowrap', fontSize: 12 }} title={p.spec}>
                        {p.spec || <span style={{ color: '#bbb' }}>-</span>}
                      </td>
                      <td style={{ textAlign: 'right' }}>
                        {p.price ? `${p.price.toLocaleString()} 元` : <span style={{ color: '#bbb' }}>-</span>}
                      </td>
                      <td style={{ textAlign: 'right' }}>
                        {p.cost_jpy ? `¥${Math.round(p.cost_jpy).toLocaleString()}` : <span style={{ color: '#bbb' }}>-</span>}
                      </td>
                      <td style={{ textAlign: 'right' }}>
                        {p.selling_price ? `¥${p.selling_price.toLocaleString()}` : <span style={{ color: '#bbb' }}>未取得</span>}
                      </td>
                      <td style={{ textAlign: 'right' }}>
                        {p.fba_fee ? `¥${p.fba_fee.toLocaleString()}` : <span style={{ color: '#bbb' }}>-</span>}
                      </td>
                      <td style={{ textAlign: 'right', fontSize: 12, width: 56 }}>
                        {((p.amazon_fee_rate ?? 0.1) * 100).toFixed(0)}%
                      </td>
                      <td style={{ textAlign: 'right', fontWeight: 600, color: profit ? (profit.profit >= 0 ? '#16a34a' : '#dc2626') : '#bbb' }}>
                        {profit ? `¥${profit.profit.toLocaleString()}` : '-'}
                      </td>
                      <td style={{ textAlign: 'right', fontWeight: 600, color: profit ? (parseFloat(profit.rate) >= 20 ? '#16a34a' : parseFloat(profit.rate) >= 10 ? '#ca8a04' : '#dc2626') : '#bbb' }}>
                        {profit ? `${profit.rate}%` : '-'}
                        {profit?.rough && (
                          <span title="FBA配送代行手数料が未取得です。手数料率だけで出した概算なので、実際の利益はこれより低くなります"
                            style={{ color: '#d97706', marginLeft: 3, fontWeight: 700 }}>*</span>
                        )}
                      </td>
                      <td style={{ maxWidth: 160, overflow: 'hidden', textOverflow: 'ellipsis', whiteSpace: 'nowrap', fontSize: 12, color: '#666' }}
                          title={p.note}>
                        {p.note || ''}
                      </td>
                      <td>
                        <div style={{ display: 'flex', gap: 6 }}>
                          <button className="btn btn-secondary btn-sm" onClick={() => openEdit(p)}>編集</button>
                          <button className="btn btn-sm" style={{ background: '#fee2e2', color: '#991b1b' }}
                            onClick={() => { if (confirm('削除しますか？')) del.mutate(p.id) }}>削除</button>
                        </div>
                      </td>
                    </tr>
                  ),
                  // 付属品。本体にぶら下げて、SKUを字下げして出す
                  ...parts.map(c => (
                    <tr key={`p${p.id}-${c.id}`} style={{ background: '#fafafa' }}>
                      <td style={{ fontFamily: 'monospace', fontSize: 12,
                        whiteSpace: 'nowrap', paddingLeft: 24, color: '#64748b' }}>
                        └ {c.sku}
                      </td>
                      <td style={{ color: '#64748b' }}>
                        {c.name || '（名前なし）'}
                        <span style={{ fontSize: 11, marginLeft: 6 }}>付属品</span>
                      </td>
                      <td colSpan={20} style={{ color: '#94a3b8', fontSize: 12 }}>
                        {[c.spec, c.price ? `${c.price} 元` : '']
                          .filter(Boolean).join('　/　')}
                        <button className="btn btn-secondary btn-sm"
                          style={{ marginLeft: 10 }}
                          onClick={() => openEdit(c)}>編集</button>
                      </td>
                    </tr>
                  ))]
                })}
              </tbody>
            </table>
          </div>
        </div>
      )}

      {modal && (
        /* 背景を押しても閉じない。押して入力が消える事故を防ぐ。
           閉じるのは ✕ とキャンセルだけ */
        <div className="modal-overlay">
          <div className="modal">
            <div className="modal-header">
              <h2>{editing ? '商品を編集' : '商品を追加'}</h2>
              <button className="modal-close" onClick={handleModalClose}>✕</button>
            </div>
            <form onSubmit={handleSubmit}>
              <div className="form-grid">
                <div className="form-group">
                  <label>SKU *</label>
                  <input {...f('sku')} required />
                </div>
                <div className="form-group">
                  <label>FNSKU</label>
                  <input {...f('fnsku')} />
                </div>
                <div className="form-group">
                  <label>ASIN</label>
                  <input {...f('asin')} />
                </div>
                <div className="form-group" style={{ gridColumn: 'span 2' }}>
                  <label>商品名</label>
                  <input {...f('name')} />
                </div>
                <div className="form-group">
                  <label>区分</label>
                  <select value={form.category || '標準'} onChange={e => setForm(p => ({ ...p, category: e.target.value }))}>
                    {CATEGORIES.map(c => <option key={c} value={c}>{c}</option>)}
                  </select>
                </div>
                <div className="form-group">
                  {/* タオタロウへ発注するときの単価。Excelの単価欄と
                      APIの発注はこの値を使う。楽天マスタと同じ意味 */}
                  <label>単価（元）</label>
                  <input type="number" step="0.01" {...f('price')} />
                  {/* 手で入れると円と間違えやすい。元は1桁〜十数元のことが
                      多いので、円らしい値なら気づけるようにする */}
                  {form.price > 0 && (
                    <div style={{ fontSize: 11, marginTop: 3,
                      color: Number(form.price) >= 100 ? '#b45309' : '#64748b' }}>
                      {yenOf(form.price) != null
                        && `≒ ${yenOf(form.price).toLocaleString()}円（${rateInfo.rate}円/元）`}
                      {Number(form.price) >= 100 && '　円で入れていませんか？'}
                    </div>
                  )}
                  {/* 単価かセット数を直すと、保存したときに原価もその分動く。
                      黙って変わると驚くので、先に見せる */}
                  {editing && form.cost_jpy
                    && String(form.cost_jpy) === String(initialForm.cost_jpy)
                    && Number(rateInfo?.cost_per_yuan) > 0
                    && (() => {
                      const d = ((Number(form.price) || 0) * (Number(form.set_size) || 1)
                        - (Number(initialForm.price) || 0) * (Number(initialForm.set_size) || 1))
                        * Number(rateInfo.cost_per_yuan)
                      if (Math.abs(d) < 0.5) return null
                      return (
                        <div style={{ fontSize: 11, marginTop: 2, color: '#1d4ed8' }}>
                          保存すると仕入原価が {d > 0 ? '+' : '−'}{Math.round(Math.abs(d))}円
                          （{Math.round(Number(form.cost_jpy) + d)}円）になります
                        </div>
                      )
                    })()}
                </div>
                <div className="form-group">
                  {/* 送料・輸入税まで含んだ1個あたりの原価。利益計算に使う */}
                  <label>仕入原価（円）</label>
                  <input type="number" step="1" {...f('cost_jpy')}
                    placeholder="インボイス取込で自動入力" />
                </div>
                <div className="form-group">
                  <label>セット数</label>
                  <input type="number" min={1} {...f('set_size')} />
                </div>
                <div className="form-group">
                  {/* 普段はSP-APIが入れるが、取れない商品や、取れるまでの間は
                      手で入れたい。入れておけば利益の計算もその値で出る */}
                  <label>販売価格（円）</label>
                  <input type="number" step="1" {...f('selling_price')}
                    placeholder="SP-APIで取れないときだけ手入力" />
                  <label>タオタロウ発注のオプション</label>
                  <InspectPicker
                    value={form.taotaro_inspect}
                    onChange={v => setForm(p => ({ ...p, taotaro_inspect: v }))} />
                  <label>Amazon手数料率</label>
                  <div style={{ display: 'flex', alignItems: 'center', gap: 6 }}>
                    <input type="number" step="0.01" min={0} max={1} {...f('amazon_fee_rate')} style={{ width: 80 }} />
                    <span style={{ color: '#888', fontSize: 13 }}>
                      ({((Number(form.amazon_fee_rate) || 0) * 100).toFixed(0)}%)
                    </span>
                  </div>
                </div>
                <div className="form-group">
                  {/* FBA以外の場所にある在庫。発注数の計算では
                      FBA在庫＋輸送中＋この数、として扱う */}
                  <label>別個数在庫</label>
                  <input type="number" min={0} {...f('extra_stock')} />
                  <div style={{ fontSize: 11, color: '#64748b', marginTop: 3 }}>
                    FBA以外の手元在庫。発注数の計算に足されます
                  </div>
                </div>
                <div className="form-group" style={{ gridColumn: 'span 2' }}>
                  <label>仕入URL（1688/TAOBao）</label>
                  <input {...f('buy_url')} placeholder="https://detail.1688.com/..." />
                </div>
                <div className="form-group" style={{ gridColumn: 'span 2' }}>
                  <label>仕様（Excel出力用・色/サイズをまとめた表記）</label>
                  <input {...f('spec')} placeholder="例: 燕麦色、S 建议75-95斤" />
                </div>
                {/* 「お客様専用メモ」はタオタロウの管理番号（G列）の名残。
                    今は管理番号にSKUが自動で入るので使っていない。
                    中身が入っている商品のときだけ出す */}
                {(form.customer_memo || '').trim() && (
                  <div className="form-group" style={{ gridColumn: 'span 2' }}>
                    <label>（旧）お客様専用メモ — 今は使っていません。①へ移してください</label>
                    <textarea {...f('customer_memo')} rows={2} style={{ resize: 'vertical' }} />
                  </div>
                )}
                <div className="form-group" style={{ gridColumn: 'span 2' }}>
                  <label>① 発注時の指示（仕入先へ。タオタロウの発注に出ます）</label>
                  <textarea {...f('note')} rows={2}
                    placeholder="例: グレーでお願いします／ロゴなし発注OKもらってます。検品は上の検品オプションで選びます"
                    style={{ resize: 'vertical' }} />
                </div>
                {/* 買付の指示（全量検品・写真撮影）は納品の段階では
                    終わっている。FBA指示書に残ると現場が迷うので、
                    納品のときの指示は別に持つ */}
                <div className="form-group" style={{ gridColumn: 'span 2' }}>
                  <label>② 納品時の指示（FBA納品へ。配送依頼のFBA指示書に出ます）</label>
                  <textarea {...f('delivery_note')} rows={2}
                    placeholder="例: a021_squeezer とセット組み／2個1セットにまとめる／袋を折らない"
                    style={{ resize: 'vertical' }} />
                </div>
                {/* 本体と一緒に頼む付属品。楽天マスタと同じ作り。
                    在庫には連動しないが、頼まないと本体だけ届く */}
                <div className="form-group" style={{ gridColumn: 'span 2' }}>
                  <label>発注用付属品（在庫連動しない）</label>
                  <div style={{ fontSize: 11, color: '#64748b', margin: '2px 0 8px' }}>
                    本体と一緒にタオタロウへ頼むもの（収納袋・替えゴムなど）。
                    発注時にこの行が本体の下に足されます。FBA在庫の計算には入りません。
                  </div>
                  <AccessoryEditor
                    value={form.purchase_components || ''}
                    onChange={v => setForm(p => ({ ...p, purchase_components: v }))}
                    allProducts={products}
                  />
                </div>
              </div>
              {error && <p className="error-msg">{error}</p>}
              <div style={{ display: 'flex', gap: 10, justifyContent: 'flex-end', marginTop: 8 }}>
                <button type="button" className="btn btn-secondary" onClick={handleModalClose}>キャンセル</button>
                <button type="submit" className="btn btn-primary" disabled={save.isPending}>
                  {save.isPending ? '保存中...' : '保存'}
                </button>
              </div>
            </form>
          </div>
        </div>
      )}
    </div>
  )
}

/**
 * 発注用付属品の編集。楽天マスタの「発注用付属品」と同じ作りで、
 * 中身（JSON文字列）の形もそろえてある。
 *
 * 本体と一緒に頼まないと本体だけ届くものを並べる。SKUは任意で、
 * 商品マスタに無いもの（1つの1688ページに同梱されている収納袋など）は
 * 発注先URLと仕様だけで頼める。
 */
function AccessoryEditor({ value, onChange, allProducts = [] }) {
  const parse = (v) => { try { return JSON.parse(v || '[]') } catch { return [] } }
  const items = parse(value)
  // 全部消したら空文字で保存する。null だと API 側で「変更なし」になる
  const update = (next) => onChange(next.length > 0 ? JSON.stringify(next) : '')
  const addRow = () => update([...items, {
    sku: '', qty: 1, pack_size: '', buy_url: '', supplier_spec: '', price: '',
    customer_memo: '', notes: '',
  }])
  const removeRow = (i) => update(items.filter((_, n) => n !== i))
  const setField = (i, k, v) => update(items.map((it, n) => n === i ? { ...it, [k]: v } : it))

  const lab = { fontSize: 11, color: '#64748b', marginBottom: 2 }
  const box = { border: '1px solid #e2e8f0', borderRadius: 8, padding: '10px 12px',
    marginBottom: 10, background: '#f8fafc' }

  return (
    <div>
      {items.map((it, i) => (
        <div key={i} style={box}>
          <div style={{ display: 'flex', justifyContent: 'space-between',
            alignItems: 'center', marginBottom: 8 }}>
            <span style={{ fontSize: 12, color: '#64748b' }}>付属品 {i + 1}</span>
            <button type="button" className="btn btn-sm"
              style={{ fontSize: 11, background: '#fee2e2', color: '#991b1b' }}
              onClick={() => removeRow(i)}>✕ 削除</button>
          </div>
          <div style={{ display: 'grid', gridTemplateColumns: '1fr 1fr', gap: 8 }}>
            <div style={{ gridColumn: '1 / -1' }}>
              <div style={lab}>SKU（商品マスタから選ぶ — 空なら保存のときに自動で付けます）</div>
              <select value={it.sku || ''} onChange={e => setField(i, 'sku', e.target.value)}>
                <option value="">— 新しい付属品（保存すると「a021_acc1」のように自動で付く）—</option>
                {allProducts.map(p => (
                  <option key={p.id} value={p.sku}>
                    {p.sku}{p.name ? ` - ${p.name}` : ''}
                  </option>
                ))}
              </select>
            </div>
            <div style={{ gridColumn: '1 / -1' }}>
              <div style={lab}>発注先URL（1688/TAOBAO）</div>
              <input value={it.buy_url || ''} placeholder="https://detail.1688.com/..."
                onChange={e => setField(i, 'buy_url', e.target.value)} />
            </div>
            <div style={{ gridColumn: '1 / -1' }}>
              <div style={lab}>仕様（中国語）</div>
              <input value={it.supplier_spec || ''} placeholder="例: 收纳袋 灰色"
                onChange={e => setField(i, 'supplier_spec', e.target.value)} />
            </div>
            {/* 欄が3つ並ぶので、半分の幅に押し込むと単価が読めなくなる */}
            <div style={{ gridColumn: '1 / -1', display: 'flex', gap: 8 }}>
              <div style={{ flex: 1, minWidth: 100 }}>
                <div style={lab}>単価（元）</div>
                <input type="number" step="0.01" value={it.price ?? ''} placeholder="0.19"
                  onChange={e => setField(i, 'price', e.target.value === '' ? '' : Number(e.target.value))} />
              </div>
              <div style={{ width: 80 }}>
                {/* 本体1つに付ける数。現場のセット組み指示もこの数で出る */}
                <div style={lab}>必要数</div>
                <input type="number" min={1} value={it.qty || 1}
                  style={{ textAlign: 'center' }}
                  title="本体1つに付ける数（例: 替えロールを2本付けるなら 2）"
                  onChange={e => setField(i, 'qty', Number(e.target.value))} />
              </div>
              <div style={{ width: 80 }}>
                {/* 仕入先の1つに何個入っているか。10巻で1つのページから
                    2巻だけ要るとき、必要数2をそのまま送ると10巻パックを
                    2つ＝20巻頼むことになる。発注数はこれで割って切り上げる */}
                <div style={lab}>入数</div>
                <input type="number" min={1} value={it.pack_size ?? ''}
                  placeholder="1" style={{ textAlign: 'center' }}
                  title="仕入先の1つに何個入っているか（例: 替えロール10巻で1つなら 10）。空なら1。発注数は「必要数 ÷ 入数」を切り上げた数になります"
                  onChange={e => setField(i, 'pack_size',
                    e.target.value === '' ? '' : Number(e.target.value))} />
              </div>
            </div>
            {/* 付属品ごとのメモは、今の発注（API）では使われない。
                中身があるものだけ出し、付属品の部材（SKU）側の①に移してもらう */}
            {((it.customer_memo || '').trim() || (it.notes || '').trim()) && (
              <div style={{ gridColumn: '1 / -1', fontSize: 11, color: '#92400e' }}>
                （旧）メモ：{[it.customer_memo, it.notes].filter(Boolean).join(' / ')}
                — 今の発注には使われません。必要なら付属品の部材（{it.sku || 'SKU'}）の「① 発注時の指示」に入れてください
              </div>
            )}
          </div>
        </div>
      ))}
      <button type="button" className="btn btn-secondary btn-sm" onClick={addRow}>
        ＋ 付属品を追加
      </button>
    </div>
  )
}
