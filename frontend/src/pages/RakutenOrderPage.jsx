import React, { useState, useEffect } from 'react'
import { useQuery, useMutation, useQueryClient } from '@tanstack/react-query'
import api from '../api/client'
import { confirmLinkMismatch } from '../lib/linkCheck'
import { normalizeSearch } from '../searchUtil'
import TaotaroOrderModal from './TaotaroOrderModal'
import SeasonAlertBanner from '../components/SeasonAlertBanner'

// 追跡の色。「配達完了」と「配達中」はどちらも手元へ向かっている状態なので同じ色。
// 就労支援在庫の一覧と揃えてある
const shipTraceColor = (text) => {
  const t = String(text || '')
  if (t.includes('配達完了') || t.includes('配達中')) return '#15803d'
  return '#64748b'
}

/* ===================== 配送依頼タブ ===================== */
function ShipmentTab() {
  const qc = useQueryClient()
  const [allProducts, setAllProducts] = useState([])
  const [uploading, setUploading] = useState(false)
  const [parsed, setParsed] = useState(null)
  const [matched, setMatched] = useState([])
  const [unmatched, setUnmatched] = useState([])
  const [saving, setSaving] = useState(false)
  const [note, setNote] = useState('')
  const [done, setDone] = useState(false)
  const [receiveResult, setReceiveResult] = useState(null)
  const [retrying, setRetrying] = useState(false)
  const [retryResult, setRetryResult] = useState(null)

  // 複数ファイルを選んだ場合、1件ずつ内容確認→保存してから次へ進むキュー
  const [fileQueue, setFileQueue] = useState([])
  const [queueTotal, setQueueTotal] = useState(0)

  // 配達は終わっているのに入荷が立っていない便。
  // 就労支援の作業所に届いたことは追跡で分かるので、先方の連絡を待たずに出す
  const [deliveredOrders, setDeliveredOrders] = useState([])
  // 自動入荷の入り切り。配達＝箱が着いただけなので、検品を先にしたい時期は切る
  const [autoReceive, setAutoReceive] = useState(null)
  // 入荷済みなのに在庫へ入っていない行（未照合・紐づけ間違いで弾かれた行）の復旧用
  const [pastOrders, setPastOrders] = useState([])
  const [openPastId, setOpenPastId] = useState(null)
  const [pastItems, setPastItems] = useState([])
  const [reimporting, setReimporting] = useState(false)
  const [reimportResult, setReimportResult] = useState(null)

  async function loadPastOrders() {
    try {
      const res = await api.get('/shipment-orders/')
      const all = res.data || []
      setPastOrders(all.filter(o => o.status === 'received' && (o.unreflected_count || 0) > 0))
    } catch { /* 一覧が取れなくても取込自体は継続できる */ }
    try {
      // 配達は終わったのに取り込んでいない便。こちらの配送依頼は
      // 「取り込み＝入荷」なので、待っているのはタオタロウ側にある
      const d = await api.get('/shipment-orders/delivered-waiting')
      setDeliveredOrders(d.data || [])
    } catch { /* 取れなくても一覧は出す */ }
    try {
      const r = await api.get('/shipment-orders/auto-receive')
      setAutoReceive(r.data)
    } catch { /* 設定が取れなくても一覧は出す */ }
  }

  async function openPast(order) {
    if (openPastId === order.id) { setOpenPastId(null); setPastItems([]); return }
    setOpenPastId(order.id)
    setReimportResult(null)
    try {
      const res = await api.get(`/shipment-orders/${order.id}/items`)
      setPastItems(res.data || [])
    } catch (e) {
      alert('明細の取得に失敗しました: ' + (e.response?.data?.detail || e.message))
    }
  }

  async function relinkPastItem(orderId, itemId, productId) {
    // URLが違う行を手で紐づけると取り違えが起きる。選んだ瞬間に見せて止める
    const item = pastItems.find(x => x.id === itemId)
    const product = allProducts.find(p => p.id === parseInt(productId))
    if (!confirmLinkMismatch(item, product)) return
    try {
      const r = await api.patch(`/shipment-orders/${orderId}/items/${itemId}/match`, { product_id: parseInt(productId) })
      const rev = r.data?.reverted
      if (rev) {
        alert(
          `この行はすでに在庫へ反映済みだったため、${rev.sku} の在庫から ${rev.qty} を戻しました`
          + `（${rev.stock_before} → ${rev.stock_after}）。\n`
          + '「未反映の行を取り込む」を押すと新しい紐づけ先へ加算されます。'
        )
      }
      const res = await api.get(`/shipment-orders/${orderId}/items`)
      setPastItems(res.data || [])
      await loadPastOrders()
      qc.invalidateQueries(['rakuten-stock'])
    } catch (e) {
      alert('紐づけエラー: ' + (e.response?.data?.detail || e.message))
    }
  }

  async function excludePastItem(orderId, itemId, excluded) {
    try {
      await api.patch(`/shipment-orders/${orderId}/items/${itemId}/exclude`, { excluded })
      const res = await api.get(`/shipment-orders/${orderId}/items`)
      setPastItems(res.data || [])
      await loadPastOrders()
    } catch (e) {
      alert('対象外の切り替えに失敗しました: ' + (e.response?.data?.detail || e.message))
    }
  }

  async function toggleAutoReceive(on) {
    setAutoReceive(p => ({ ...(p || {}), enabled: on }))
    try {
      const r = await api.put('/shipment-orders/auto-receive', { enabled: on })
      setAutoReceive(r.data)
    } catch (e) {
      alert('切り替えできませんでした: ' + (e.response?.data?.detail || e.message))
      await loadPastOrders()
    }
  }

  function deliveredDays(iso) {
    const t = new Date(iso)
    if (isNaN(t)) return null
    return Math.floor((Date.now() - t.getTime()) / 86400000)
  }

  async function receiveRemaining(orderId) {
    const targets = pastItems.filter(i => !i.is_reflected && !i.is_excluded && i.product_id)
    if (targets.length === 0) {
      alert('取り込める行がありません。先に正しいSKUを紐づけてください。')
      return
    }
    const list = targets.map(i => `・${i.sku || '(SKU不明)'} ${i.qty}`).join('\n')
    if (!confirm(`まだ在庫に入っていない次の行を取り込みます。\n\n${list}\n\nよろしいですか？`)) return
    setReimporting(true)
    setReimportResult(null)
    try {
      const res = await api.post(`/shipment-orders/${orderId}/receive-remaining`)
      setReimportResult(res.data)
      const r = await api.get(`/shipment-orders/${orderId}/items`)
      setPastItems(r.data || [])
      await loadPastOrders()
      qc.invalidateQueries(['rakuten-stock'])
      qc.invalidateQueries(['rakuten-all-products-order'])
    } catch (e) {
      setReimportResult({ error: e.response?.data?.detail || e.message })
    } finally {
      setReimporting(false)
    }
  }

  async function handleRetryPush() {
    setRetrying(true)
    setRetryResult(null)
    try {
      const res = await api.post('/rakuten/rms/push-failures/retry')
      setRetryResult(res.data)
      qc.invalidateQueries(['rakuten-stock'])
      qc.invalidateQueries(['rms-push-failures'])
    } catch (e) {
      setRetryResult({ error: e.response?.data?.detail || e.message })
    } finally {
      setRetrying(false)
    }
  }

  useEffect(() => {
    api.get('/rakuten/products/').then(r => setAllProducts(r.data)).catch(() => {})
    loadPastOrders()
  }, [])

  // ---- タオタロウのAPIから直接取り込む ----
  // Excelを介さないので、お客様管理番号がそのまま使えて色とサイズの
  // 取り違えが起きない。Excelの取り込みは繋がらないときの控えとして残す
  const [sendOrders, setSendOrders] = useState(null)
  const [loadingSendOrders, setLoadingSendOrders] = useState(false)

  async function loadSendOrders() {
    setLoadingSendOrders(true)
    try {
      const r = await api.get('/taotaro/send-orders', { params: { page: 1, limit: 20 } })
      setSendOrders(r.data.items || [])
    } catch (e) {
      alert('タオタロウから取得できませんでした: ' + (e.response?.data?.detail || e.message))
      setSendOrders(null)
    } finally {
      setLoadingSendOrders(false)
    }
  }

  async function processTaotaro(sid) {
    setUploading(true)
    setParsed(null); setMatched([]); setUnmatched([]); setDone(false); setReceiveResult(null); setNote('')
    setQueueTotal(0); setFileQueue([])
    try {
      const res = await api.post('/shipment-orders/parse-taotaro', { sid })
      setParsed(res.data)
      const matchRes = await api.post('/shipment-orders/match', res.data.items)
      // 元の数量を控えておく。直したときに「元 105」と出して、
      // 触ったことが一目で分かるようにするため
      setMatched((matchRes.data.matched || []).map(x => ({ ...x, qty_original: x.qty })))
      setUnmatched(matchRes.data.unmatched)
      setSendOrders(null)
    } catch (e) {
      alert('読み込みエラー: ' + (e.response?.data?.detail || e.message))
    } finally {
      setUploading(false)
    }
  }

  async function processFile(file) {
    setUploading(true)
    setParsed(null); setMatched([]); setUnmatched([]); setDone(false); setReceiveResult(null); setNote('')
    const fd = new FormData()
    fd.append('file', file)
    try {
      const res = await api.post('/shipment-orders/parse-excel', fd)
      setParsed(res.data)
      const matchRes = await api.post('/shipment-orders/match', res.data.items)
      // 元の数量を控えておく。直したときに「元 105」と出して、
      // 触ったことが一目で分かるようにするため
      setMatched((matchRes.data.matched || []).map(x => ({ ...x, qty_original: x.qty })))
      setUnmatched(matchRes.data.unmatched)
    } catch (e) {
      alert('読み込みエラー: ' + (e.response?.data?.detail || e.message))
    } finally {
      setUploading(false)
    }
  }

  function handleFile(e) {
    const files = Array.from(e.target.files || [])
    e.target.value = ''  // 同じファイルを選び直しても onChange が発火するように
    if (files.length === 0) return
    setQueueTotal(files.length)
    setFileQueue(files.slice(1))
    processFile(files[0])
  }

  // 「続けて取り込む」時、複数ファイルまとめて選んでいれば自動で次のファイルへ進む
  function advanceQueue() {
    if (fileQueue.length > 0) {
      const [next, ...rest] = fileQueue
      setFileQueue(rest)
      processFile(next)
    } else {
      setQueueTotal(0)
      resetImport()
    }
  }

  function handleUnmatchedSelect(index, productId, el) {
    const product = allProducts.find(p => p.id === parseInt(productId))
    // ここは保存前なので在庫はまだ動かないが、保存すると動く。選んだ時点で見せる
    if (!confirmLinkMismatch(unmatched[index], product)) {
      // やめたのに選んだSKUが残ると、紐づいたように見えてしまう
      if (el) el.value = ''
      return
    }
    setUnmatched(prev => prev.map((item, i) => {
      if (i !== index) return item
      return { ...item, product_id: product?.id || null, sku: product?.sku || '', name_jp: product?.name || '' }
    }))
  }

  // ---- 未照合行からの新規マスタ登録 ----
  const [regRow, setRegRow] = useState(null)
  const [regForm, setRegForm] = useState({ sku: '', name: '', set_size: 1, selling_price: '', is_material: false })
  const [registering, setRegistering] = useState(false)

  function openRegister(i) {
    setRegRow(i)
    setRegForm({ sku: '', name: '', set_size: 1, selling_price: '', is_material: false })
  }

  async function handleRegister() {
    const item = unmatched[regRow]
    if (!regForm.sku.trim()) { alert('SKUを入力してください'); return }
    setRegistering(true)
    try {
      const payload = {
        sku: regForm.sku.trim(),
        name: regForm.name.trim() || item.name_cn,
        buy_url: item.buy_url || '',
        supplier_spec: [item.color, item.size].filter(Boolean).join('、'),
        price: item.unit_price_cny || null,
        set_size: parseInt(regForm.set_size) || 1,
        selling_price: regForm.selling_price ? parseFloat(regForm.selling_price) : null,
        supplier: 'タオタロウ',
        // 宅配袋・OPP袋などの梱包材。売り物ではないので、ここを落とすと
        // 発注推奨や在庫一覧に並び、仕入れ値が商品原価に乗ってしまう
        is_material: !!regForm.is_material,
      }
      const res = await api.post('/rakuten/products', payload)
      const prod = res.data
      setAllProducts(prev => [...prev, prod])
      setUnmatched(prev => prev.map((it, idx) =>
        idx === regRow ? { ...it, product_id: prod.id, sku: prod.sku, name_jp: prod.name } : it))
      setRegRow(null)
      qc.invalidateQueries(['rakuten-products'])
    } catch (e) {
      alert('登録エラー: ' + (e.response?.data?.detail || e.message))
    } finally {
      setRegistering(false)
    }
  }

  async function handleSaveAndReceive() {
    if (!parsed) return
    setSaving(true)
    try {
      const saveRes = await api.post('/shipment-orders/save', {
        shipped_date: parsed.shipped_date,
        tracking_no: parsed.tracking_no,
        order_no: parsed.order_no,
        box_count: parsed.box_count,
        total_weight_kg: parsed.total_weight_kg,
        note,
        matched,
        unmatched,
      })
      const receiveRes = await api.post(`/shipment-orders/${saveRes.data.shipment_order_id}/receive`)
      // 入荷で発注済が閉じ切れないことがある（発注の記録をあとから入れた場合など）。
      // 当日中に気づけるよう、ここでタオタロウと突き合わせて結果を添える
      let sync = null
      try {
        sync = (await api.post('/rakuten/orders/sync-taotaro', { dry_run: true })).data
      } catch { /* 繋がらないときは入荷そのものは成功しているので黙って進む */ }
      setReceiveResult({ ...receiveRes.data, sync })
      setDone(true)
      qc.invalidateQueries(['rakuten-all-products-order'])
      qc.invalidateQueries(['rakuten-order-history'])
      qc.invalidateQueries(['rakuten-stock'])
      qc.invalidateQueries(['rakuten-products'])
    } catch (e) {
      alert('入荷反映エラー: ' + (e.response?.data?.detail || e.message))
    } finally {
      setSaving(false)
    }
  }

  function resetImport() {
    setParsed(null)
    setMatched([])
    setUnmatched([])
    setNote('')
    setDone(false)
    setReceiveResult(null)
  }

  return (
    <div>
      {done
          ? <div className="card">
              <p style={{ color: '#166534', fontWeight: 700 }}>入荷処理が完了しました。</p>
              {receiveResult && (
                <div style={{ fontSize: 13, color: '#475569', marginBottom: 12 }}>
                  在庫加算: {receiveResult.updated}件 / 未照合スキップ: {receiveResult.skipped}件
                  {receiveResult.duplicate_skipped > 0 && ` / 重複スキップ: ${receiveResult.duplicate_skipped}件`}
                  {' '}/ 発注済消化: {receiveResult.order_consumed}件
                  {' '} / RMS反映: ok {receiveResult.rms_push_ok || 0} / fail {receiveResult.rms_push_fail || 0}
                  {receiveResult.sync && receiveResult.sync.over_qty > 0 && (
                    <div style={{ marginTop: 6, color: '#b45309', fontWeight: 700 }}>
                      ⚠ 発注済がタオタロウより {receiveResult.sync.over_qty}個 多いままです
                      （{receiveResult.sync.over.map(o => o.sku).slice(0, 5).join('、')}）。
                      発注管理の画面から合わせてください。
                    </div>
                  )}

                  {receiveResult.skipped_rows?.length > 0 && (
                    <div style={{ marginTop: 12, border: '1px solid #fcd34d', background: '#fffbeb', borderRadius: 8, padding: 12 }}>
                      <div style={{ fontWeight: 700, color: '#92400e', marginBottom: 8 }}>
                        ⚠ 在庫に取り込めなかった行（{receiveResult.skipped_rows.length}件）
                      </div>
                      <div style={{ maxHeight: 240, overflowY: 'auto' }}>
                        <table style={{ width: '100%', fontSize: 12, borderCollapse: 'collapse' }}>
                          <thead>
                            <tr style={{ textAlign: 'left', color: '#92400e' }}>
                              <th style={{ padding: '4px 6px' }}>中国語名</th>
                              <th style={{ padding: '4px 6px' }}>色</th>
                              <th style={{ padding: '4px 6px' }}>サイズ</th>
                              <th style={{ padding: '4px 6px', textAlign: 'right' }}>数量</th>
                              <th style={{ padding: '4px 6px' }}>理由</th>
                            </tr>
                          </thead>
                          <tbody>
                            {receiveResult.skipped_rows.map((r, i) => (
                              <tr key={i} style={{ borderTop: '1px solid #fde68a' }}>
                                <td style={{ padding: '4px 6px' }}>
                                  {r.buy_url
                                    ? <a href={r.buy_url} target="_blank" rel="noreferrer">{r.name_cn || '(名称なし)'}</a>
                                    : (r.name_cn || '(名称なし)')}
                                </td>
                                <td style={{ padding: '4px 6px' }}>{r.color}</td>
                                <td style={{ padding: '4px 6px' }}>{r.size}</td>
                                <td style={{ padding: '4px 6px', textAlign: 'right' }}>{r.qty}</td>
                                <td style={{ padding: '4px 6px' }}>{r.reason}</td>
                              </tr>
                            ))}
                          </tbody>
                        </table>
                      </div>
                      <div style={{ fontSize: 11, color: '#92400e', marginTop: 6 }}>
                        ※ 商品マスタに登録・照合してから、この配送依頼を取り込み直してください。
                      </div>
                    </div>
                  )}

                  {receiveResult.rms_push_fail > 0 && (
                    <div style={{ marginTop: 12, border: '1px solid #fca5a5', background: '#fef2f2', borderRadius: 8, padding: 12 }}>
                      <div style={{ fontWeight: 700, color: '#dc2626', marginBottom: 8 }}>
                        ⚠ 楽天RMSへの在庫反映に失敗したSKU（{receiveResult.rms_push_fail}件）
                      </div>
                      <div style={{ maxHeight: 200, overflowY: 'auto' }}>
                        <table style={{ width: '100%', fontSize: 12, borderCollapse: 'collapse' }}>
                          <thead>
                            <tr style={{ textAlign: 'left', color: '#dc2626' }}>
                              <th style={{ padding: '4px 6px' }}>SKU</th>
                              <th style={{ padding: '4px 6px', textAlign: 'right' }}>在庫数</th>
                              <th style={{ padding: '4px 6px' }}>HTTP</th>
                              <th style={{ padding: '4px 6px' }}>理由</th>
                            </tr>
                          </thead>
                          <tbody>
                            {(receiveResult.rms_push_failed || []).map((d, i) => (
                              <tr key={i} style={{ borderTop: '1px solid #fecaca' }}>
                                <td style={{ padding: '4px 6px', fontFamily: 'monospace' }}>{d.sku}</td>
                                <td style={{ padding: '4px 6px', textAlign: 'right' }}>{d.qty}</td>
                                <td style={{ padding: '4px 6px' }}>{d.http ?? '-'}</td>
                                <td style={{ padding: '4px 6px', wordBreak: 'break-all' }}>{d.detail || '-'}</td>
                              </tr>
                            ))}
                          </tbody>
                        </table>
                      </div>
                      <div style={{ marginTop: 10, display: 'flex', alignItems: 'center', gap: 10, flexWrap: 'wrap' }}>
                        <button className="btn btn-primary" style={{ fontSize: 13 }} onClick={handleRetryPush} disabled={retrying}>
                          {retrying ? '補正push中...' : '🔁 補正push（今の在庫で再送）'}
                        </button>
                        {retryResult && (
                          <span style={{ fontSize: 12, color: retryResult.error || retryResult.push_fail > 0 ? '#dc2626' : '#16a34a' }}>
                            {retryResult.error
                              ? retryResult.error
                              : `再送${retryResult.retried}件 → 成功${retryResult.push_ok} / 失敗${retryResult.push_fail}`}
                          </span>
                        )}
                      </div>
                      {retryResult?.failed?.length > 0 && (
                        <div style={{ fontSize: 11, color: '#dc2626', marginTop: 6 }}>
                          まだ失敗: {retryResult.failed.map(f => `${f.sku}(${f.http ?? '-'})`).join(', ')}
                        </div>
                      )}
                      <div style={{ fontSize: 11, color: '#991b1b', marginTop: 6 }}>
                        ※ 失敗は記録されています。あとから「在庫・損益」ページの警告からも補正pushできます。
                      </div>
                    </div>
                  )}
                </div>
              )}
              <button className="btn btn-secondary" onClick={advanceQueue}>
                {fileQueue.length > 0 ? `次のファイルへ（残り${fileQueue.length}件）` : '続けて取り込む'}
              </button>
            </div>
          : <>
              {autoReceive && (
                <div className="card" style={{ marginBottom: 16, display: 'flex',
                  alignItems: 'center', gap: 10, flexWrap: 'wrap' }}>
                  <label style={{ display: 'inline-flex', alignItems: 'center', gap: 6,
                    fontWeight: 700, cursor: 'pointer' }}>
                    <input type="checkbox" checked={!!autoReceive.enabled}
                      onChange={e => toggleAutoReceive(e.target.checked)} />
                    配達完了で自動入荷する
                  </label>
                  <span style={{ fontSize: 12, color: '#64748b' }}>
                    タオタロウの追跡が「配達完了」になったら、10分以内に在庫へ入れてLINEで知らせます。
                    入らなかったときも理由をLINEで送ります。
                    {autoReceive.remind_days ? `配達から${autoReceive.remind_days}日たっても入荷が立たない便は催促します。` : ''}
                  </span>
                </div>
              )}
              {deliveredOrders.length > 0 && (
                <div className="card" style={{ marginBottom: 16, borderLeft: '4px solid #dc2626' }}>
                  <h3 style={{ marginBottom: 6, color: '#991b1b' }}>🚚 配達済なのに取り込んでいない便</h3>
                  <div style={{ fontSize: 12, color: '#991b1b', marginBottom: 10 }}>
                    タオタロウの追跡で「配達完了」になった便です。明細がすべて商品マスタと
                    照合できれば自動で入荷しますが、照合できない行があるなどで止まったものが
                    ここに残ります。「取り込む」で照合の画面に進めます。
                  </div>
                  {deliveredOrders.map(o => {
                    const days = deliveredDays(o.delivered_at)
                    return (
                      <div key={o.sid} style={{ borderTop: '1px solid #fecaca', paddingTop: 8, marginTop: 8,
                        display: 'flex', alignItems: 'center', gap: 10, flexWrap: 'wrap' }}>
                        <b style={{ fontFamily: 'monospace', fontSize: 13 }}>{o.sn}</b>
                        <span style={{ fontSize: 12, color: '#64748b' }}>{o.order_count}注文</span>
                        {o.consignee && (
                          <span style={{ fontSize: 11, color: '#64748b' }}>宛先：{o.consignee}</span>
                        )}
                        <span style={{ fontSize: 12, color: '#dc2626', fontWeight: 700 }}>
                          {new Date(o.delivered_at).toLocaleString('ja-JP', { month: '2-digit', day: '2-digit', hour: '2-digit', minute: '2-digit' })} 配達完了
                          {days != null && days > 0 && `（${days}日経過）`}
                        </span>
                        <button className="btn btn-primary" style={{ fontSize: 12, padding: '4px 12px' }}
                          onClick={() => processTaotaro(Number(o.sid))}>
                          取り込む
                        </button>
                        {o.reason && (
                          <div style={{ flexBasis: '100%', fontSize: 12, color: '#b45309' }}>
                            自動入荷が止まった理由：{o.reason}
                          </div>
                        )}
                      </div>
                    )
                  })}
                </div>
              )}
              {pastOrders.length > 0 && (
                <div className="card" style={{ marginBottom: 16, borderLeft: '4px solid #f59e0b' }}>
                  <h3 style={{ marginBottom: 6, color: '#92400e' }}>⚠ 在庫に入っていない行が残っている配送依頼</h3>
                  <div style={{ fontSize: 12, color: '#92400e', marginBottom: 10 }}>
                    未照合だった行や、同じ商品に複数行が紐づいて弾かれた行です。
                    正しいSKUを選び直してから「未反映の行を取り込む」を押すと在庫へ加算されます。
                  </div>
                  {pastOrders.map(o => (
                    <div key={o.id} style={{ borderTop: '1px solid #e2e8f0', paddingTop: 8, marginTop: 8 }}>
                      <div style={{ display: 'flex', alignItems: 'center', gap: 10, flexWrap: 'wrap' }}>
                        <b style={{ fontFamily: 'monospace', fontSize: 13 }}>{o.tracking_no}</b>
                        <span style={{ fontSize: 12, color: '#64748b' }}>{o.shipped_date}</span>
                        <span style={{ fontSize: 12, color: '#b45309', fontWeight: 700 }}>未反映 {o.unreflected_count}件</span>
                        {o.pending_reimport > 0 && (
                          <span style={{ fontSize: 12, color: '#16a34a', fontWeight: 700 }}>取込可 {o.pending_reimport}件</span>
                        )}
                        <button className="btn btn-secondary" style={{ fontSize: 12, padding: '4px 10px' }} onClick={() => openPast(o)}>
                          {openPastId === o.id ? '閉じる' : '明細を見る'}
                        </button>
                      </div>

                      {openPastId === o.id && (
                        <div style={{ marginTop: 10 }}>
                          <div style={{ overflowX: 'auto' }}>
                            <table style={{ width: '100%', fontSize: 12 }}>
                              <thead>
                                <tr>
                                  <th style={{ textAlign: 'left' }}>商品名(中)</th>
                                  <th style={{ textAlign: 'left' }}>色</th>
                                  <th style={{ textAlign: 'left' }}>サイズ</th>
                                  <th style={{ textAlign: 'right' }}>数量</th>
                                  <th style={{ textAlign: 'left' }}>紐づけ</th>
                                  <th>在庫反映</th>
                                  <th></th>
                                </tr>
                              </thead>
                              <tbody>
                                {pastItems.map(item => (
                                  <tr key={item.id} style={!item.is_reflected ? { background: '#fffbeb' } : undefined}>
                                    <td style={{ maxWidth: 220 }}>{item.name_cn}</td>
                                    <td>{item.color}</td>
                                    <td>{item.size}</td>
                                    <td style={{ textAlign: 'right' }}>{item.qty}</td>
                                    <td>
                                      <select
                                        style={{ fontSize: 12, maxWidth: 260 }}
                                        value={item.product_id || ''}
                                        onChange={e => e.target.value && relinkPastItem(o.id, item.id, e.target.value)}
                                      >
                                        <option value="">-- SKUを選択 --</option>
                                        {allProducts.map(p => (
                                          <option key={p.id} value={p.id}>{p.sku} {p.name}</option>
                                        ))}
                                      </select>
                                    </td>
                                    <td style={{ textAlign: 'center', whiteSpace: 'nowrap' }}>
                                      {item.is_excluded ? (
                                        <span style={{ fontWeight: 700, color: '#94a3b8' }}>対象外</span>
                                      ) : (
                                        <span style={{ fontWeight: 700, color: item.is_reflected ? '#22c55e' : '#f59e0b' }}>
                                          {item.is_reflected ? '反映済' : '未反映'}
                                        </span>
                                      )}
                                    </td>
                                    <td style={{ whiteSpace: 'nowrap' }}>
                                      {!item.is_reflected && (
                                        <button
                                          className="btn btn-secondary"
                                          style={{ fontSize: 11, padding: '2px 8px', color: item.is_excluded ? undefined : '#94a3b8' }}
                                          title="梱包材など、在庫に入れる必要がない行を未反映カウントから外します"
                                          onClick={() => excludePastItem(o.id, item.id, !item.is_excluded)}
                                        >
                                          {item.is_excluded ? '対象外を解除' : '対象外にする'}
                                        </button>
                                      )}
                                    </td>
                                  </tr>
                                ))}
                              </tbody>
                            </table>
                          </div>
                          <div style={{ marginTop: 10, display: 'flex', alignItems: 'center', gap: 10, flexWrap: 'wrap' }}>
                            <button className="btn btn-primary" style={{ fontSize: 13 }} disabled={reimporting} onClick={() => receiveRemaining(o.id)}>
                              {reimporting ? '取込中...' : `未反映の行を取り込む（${pastItems.filter(i => !i.is_reflected && !i.is_excluded && i.product_id).length}件）`}
                            </button>
                            {reimportResult && (
                              <span style={{ fontSize: 12, color: reimportResult.error ? '#dc2626' : '#16a34a' }}>
                                {reimportResult.error
                                  ? reimportResult.error
                                  : `在庫加算 ${reimportResult.updated}件 / RMS反映 ok ${reimportResult.rms_push_ok || 0} / fail ${reimportResult.rms_push_fail || 0}`}
                              </span>
                            )}
                          </div>
                        </div>
                      )}
                    </div>
                  ))}
                </div>
              )}

              <div className="card" style={{ marginBottom: 16 }}>
                <h3 style={{ marginBottom: 12 }}>配送依頼を取り込む</h3>
                <div style={{ display: 'flex', alignItems: 'center', gap: 10, flexWrap: 'wrap' }}>
                  {/* ふだんはAPIから取り込む。Excelは繋がらないときの控えなので目立たせない */}
                  <button className="btn btn-primary" onClick={loadSendOrders} disabled={loadingSendOrders || uploading}>
                    {loadingSendOrders ? '取得中…' : 'タオタロウから取込'}
                  </button>
                  <span style={{ fontSize: 12, color: '#94a3b8' }}>
                    Excel取込（控え）:
                  </span>
                  <input type="file" accept=".xlsx,.xls" multiple onChange={handleFile} disabled={uploading} />
                  {uploading && <span style={{ color: '#888' }}>読み込み・照合中...</span>}
                </div>
                <div style={{ fontSize: 12, color: '#94a3b8', marginTop: 6 }}>
                  Excelは複数ファイルをまとめて選択できます（1件ずつ内容確認・保存してから自動で次へ進みます）
                </div>
                {queueTotal > 1 && (
                  <div style={{ marginTop: 8, fontSize: 13, fontWeight: 700, color: '#2563eb' }}>
                    配送依頼 {queueTotal - fileQueue.length}/{queueTotal}件目
                  </div>
                )}
              </div>

              {sendOrders && (
                <div className="card" style={{ marginBottom: 16, padding: 12 }}>
                  <div style={{ display: 'flex', alignItems: 'center', gap: 10, marginBottom: 8 }}>
                    <b style={{ fontSize: 14 }}>タオタロウの配送依頼</b>
                    <span style={{ fontSize: 12, color: '#64748b' }}>
                      取り込む便を選んでください。Excelは不要です
                    </span>
                    <button className="btn btn-sm btn-secondary" style={{ marginLeft: 'auto', fontSize: 12 }}
                      onClick={() => setSendOrders(null)}>閉じる</button>
                  </div>
                  <div style={{ maxHeight: 320, overflowY: 'auto' }}>
                    <table style={{ width: '100%', fontSize: 13, borderCollapse: 'collapse' }}>
                      <thead><tr style={{ background: '#f8fafc' }}>
                        {['配送依頼No', '状態', '中身', '重量', '費用(元)', '更新', ''].map(h => (
                          <th key={h} style={{ padding: '6px 10px', textAlign: 'left', whiteSpace: 'nowrap' }}>{h}</th>
                        ))}
                      </tr></thead>
                      <tbody>
                        {sendOrders.map(x => (
                          <tr key={x.sid} style={{ borderBottom: '1px solid #f1f5f9' }}>
                            <td style={{ padding: '6px 10px' }}>
                              <div>{x.sn || x.sid}</div>
                              {/* 番号と金額だけではどの便か分からないので、
                                  いちばん新しい追跡を添える */}
                              {x.latest_trace && (
                                <div style={{ fontSize: 11, fontWeight: 600,
                                              color: shipTraceColor(x.latest_trace.location) }}>
                                  {x.latest_trace.location}
                                  <span style={{ color: '#94a3b8' }}>
                                    {' '}{String(x.latest_trace.time || '').slice(0, 16)}
                                  </span>
                                </div>
                              )}
                            </td>
                            <td style={{ padding: '6px 10px' }}>{x.state_label}</td>
                            <td style={{ padding: '6px 10px', maxWidth: 320 }}>
                              <div style={{ fontSize: 12 }}>{(x.titles || []).join('／')}</div>
                              {x.order_count > 0 && (
                                <div style={{ fontSize: 11, color: '#94a3b8' }}>{x.order_count}明細</div>
                              )}
                            </td>
                            <td style={{ padding: '6px 10px', textAlign: 'right' }}>
                              {x.count_weight ? `${x.count_weight}kg` : '—'}
                            </td>
                            <td style={{ padding: '6px 10px', textAlign: 'right' }}>{x.total_send_fee}</td>
                            <td style={{ padding: '6px 10px', whiteSpace: 'nowrap' }}>
                              {String(x.updated_at || '').slice(0, 10)}
                            </td>
                            <td style={{ padding: '6px 10px' }}>
                              <button className="btn btn-sm btn-primary" style={{ fontSize: 12 }}
                                disabled={uploading}
                                onClick={() => processTaotaro(x.sid)}>取り込む</button>
                            </td>
                          </tr>
                        ))}
                      </tbody>
                    </table>
                  </div>
                </div>
              )}

              {parsed && (
                <>
                  <div className="card" style={{ marginBottom: 16 }}>
                    <div style={{ display: 'grid', gridTemplateColumns: 'repeat(4,1fr)', gap: 8, fontSize: 13 }}>
                      <div><b>追跡番号:</b> {parsed.tracking_no || '—'}</div>
                      <div><b>出荷日:</b> {parsed.shipped_date || '—'}</div>
                      <div><b>配送依頼No:</b> {parsed.order_no || '—'}</div>
                      <div><b>重量:</b> {parsed.total_weight_kg}kg</div>
                    </div>
                    {/* 同じ便を二度入れると在庫が二重に増える。分納で番号が続くこともあるので
                        止めはせず、気づけるようにだけしておく */}
                    {parsed.duplicate_of && (
                      <div style={{ marginTop: 10, padding: '8px 10px', borderRadius: 6,
                                    background: '#fef3c7', color: '#92400e', fontSize: 13, fontWeight: 600 }}>
                        この配送依頼No（{parsed.order_no}）は取り込み済みです（
                        {parsed.duplicate_of.shipped_date || '日付なし'}／{parsed.duplicate_of.status}）。
                        分納で分かれて届いた場合を除き、そのまま進めると在庫が二重に増えます。
                      </div>
                    )}
                    <div className="form-group" style={{ marginTop: 12 }}>
                      <label>メモ</label>
                      <input value={note} onChange={e => setNote(e.target.value)} />
                    </div>
                  </div>

                  {matched.length > 0 && (
                    <div className="card" style={{ marginBottom: 16 }}>
                      <h3 style={{ color: '#166534', marginBottom: 12 }}>照合済み {matched.length}件</h3>
                      <table>
                        <thead><tr><th>SKU</th><th>商品名</th><th>色</th><th>サイズ</th><th style={{ textAlign: 'right' }}>数量(仕入)</th><th style={{ textAlign: 'right' }}>在庫加算</th></tr></thead>
                        <tbody>
                          {matched.map((item, i) => {
                            const prod = allProducts.find(p => p.id === item.product_id)
                            const setSize = prod?.set_size || 1
                            // 4色セットのような詰め合わせは、1セットが色ごとの行に
                            // 分かれて届く。行ごとに割ると端数が毎回切り捨てられるので
                            // （30個÷4＝7が4行で28組）、全行を足してから割る。
                            // 取り込みも同じ数え方をしている
                            const assorted = !!prod && !(prod.supplier_spec || '').trim()
                            const sameProduct = assorted
                              ? matched.filter(m => m.product_id === item.product_id)
                              : [item]
                            const isFirst = sameProduct[0] === item
                            const units = assorted
                              ? sameProduct.reduce((a, m) => a + (Number(m.qty) || 0), 0)
                              : (Number(item.qty) || 0)
                            const addQty = !assorted || isFirst
                              ? (setSize > 1 ? Math.floor(units / setSize) : units)
                              : null
                            return (
                            <tr key={i}>
                              <td style={{ fontFamily: 'monospace', fontSize: 12 }}>{item.sku}</td>
                              <td style={{ fontSize: 12 }}>{item.name_jp || item.name_cn}</td>
                              <td style={{ fontSize: 12 }}>{item.color}</td>
                              <td style={{ fontSize: 12 }}>{item.size}</td>
                              {/* 仕入先の数量が実際と違うことがある。タオタロウが誤って
                                  105個で注文を作り75個を返品したのに、配送依頼は105のまま、
                                  ということが2回起きた。保存前にここで直せば、在庫加算も
                                  発注済の消し込みも直したあとの数で動く */}
                              <td style={{ textAlign: 'right' }}>
                                <input type="number" min="0" value={item.qty}
                                  onChange={e => {
                                    const v = Math.max(0, Number(e.target.value) || 0)
                                    setMatched(rs => rs.map((r, n) => n === i ? { ...r, qty: v } : r))
                                  }}
                                  style={{
                                    width: 76, textAlign: 'right', padding: '2px 5px', fontSize: 13,
                                    borderColor: item.qty !== item.qty_original ? '#d97706' : undefined,
                                    background: item.qty !== item.qty_original ? '#fffbeb' : undefined,
                                  }} />
                                {item.qty !== item.qty_original && (
                                  <div style={{ fontSize: 10, color: '#b45309' }}>元 {item.qty_original}</div>
                                )}
                              </td>
                              <td style={{ textAlign: 'right', fontWeight: 700, color: '#166534' }}>
                                {addQty === null ? (
                                  <span style={{ fontSize: 11, color: '#94a3b8', fontWeight: 400 }}>
                                    上の行にまとめて計上
                                  </span>
                                ) : (
                                  <>
                                    {addQty}
                                    {setSize > 1 && (
                                      <span style={{ fontSize: 11, color: '#64748b', fontWeight: 400 }}>
                                        （{setSize}個で1セット
                                        {assorted && sameProduct.length > 1
                                          && `・${sameProduct.length}行で計${units}個`}）
                                      </span>
                                    )}
                                  </>
                                )}
                              </td>
                            </tr>
                            )
                          })}
                        </tbody>
                      </table>
                    </div>
                  )}

                  {unmatched.length > 0 && (
                    <div className="card" style={{ marginBottom: 16 }}>
                      <h3 style={{ color: '#e94560', marginBottom: 12 }}>
                        未照合 {unmatched.filter(it => !it.sku && !it.excluded).length}件
                        {unmatched.some(it => it.excluded) && (
                          <span style={{ fontSize: 13, color: '#94a3b8', fontWeight: 400, marginLeft: 8 }}>
                            ／ 対象外 {unmatched.filter(it => it.excluded).length}件
                          </span>
                        )}
                      </h3>
                      <table>
                        <thead><tr><th>商品名(中)</th><th>色</th><th>サイズ</th><th style={{ textAlign: 'right' }}>数量</th><th>SKU選択</th></tr></thead>
                        <tbody>
                          {unmatched.map((item, i) => (
                            <React.Fragment key={i}>
                            <tr style={item.excluded ? { opacity: 0.45, background: '#f8fafc' } : undefined}>
                              <td style={{ fontSize: 12 }}>
                                <div>{item.name_cn}</div>
                                {item.buy_url && <a href={item.buy_url} target="_blank" rel="noreferrer" style={{ fontSize: 11, color: '#3b82f6' }}>URL</a>}
                              </td>
                              <td style={{ fontSize: 12 }}>{item.color}</td>
                              <td style={{ fontSize: 12 }}>{item.size}</td>
                              <td style={{ textAlign: 'right' }}>{item.qty}</td>
                              <td>
                                {item.excluded
                                  ? <span style={{ fontSize: 12, color: '#94a3b8' }}>
                                      対象外（在庫反映しない）
                                      <button className="btn btn-secondary" style={{ fontSize: 11, padding: '2px 8px', marginLeft: 8 }}
                                        onClick={() => setUnmatched(prev => prev.map((it, idx) => idx === i ? { ...it, excluded: false } : it))}>
                                        戻す
                                      </button>
                                    </span>
                                  : item.sku
                                  ? (() => {
                                      const prod = allProducts.find(p => p.id === item.product_id)
                                      const s = prod?.set_size || 1
                                      return (
                                        <span style={{ fontSize: 12, color: '#166534', fontWeight: 700 }}>
                                          {item.sku}
                                          <span style={{ fontSize: 11, color: '#64748b', fontWeight: 400, marginLeft: 6 }}>
                                            在庫加算 {Math.floor(item.qty / s)}{s > 1 ? `（${item.qty}÷${s}）` : ''}
                                          </span>
                                        </span>
                                      )
                                    })()
                                  : <div style={{ display: 'flex', gap: 6, alignItems: 'center' }}>
                                      <select style={{ fontSize: 12 }} defaultValue="" onChange={e => handleUnmatchedSelect(i, e.target.value, e.target)}>
                                        <option value="">-- 選択 --</option>
                                        {allProducts.map(p => <option key={p.id} value={p.id}>{p.sku} {p.name}</option>)}
                                      </select>
                                      <button className="btn btn-secondary" style={{ fontSize: 11, padding: '3px 8px', whiteSpace: 'nowrap' }}
                                        onClick={() => openRegister(i)}>＋新規登録</button>
                                      <button className="btn btn-secondary" style={{ fontSize: 11, padding: '3px 8px', whiteSpace: 'nowrap', color: '#94a3b8' }}
                                        title="梱包材など、在庫にも商品マスタにも入れない行"
                                        onClick={() => setUnmatched(prev => prev.map((it, idx) => idx === i ? { ...it, excluded: true, product_id: null, sku: '' } : it))}>
                                        対象外
                                      </button>
                                    </div>
                                }
                              </td>
                            </tr>
                            {regRow === i && !item.sku && (
                              <tr>
                                <td colSpan={5} style={{ background: '#f8fafc', padding: '12px 16px' }}>
                                  <div style={{ display: 'flex', gap: 10, alignItems: 'flex-end', flexWrap: 'wrap' }}>
                                    <div>
                                      <label style={{ fontSize: 11, color: '#64748b', display: 'block' }}>SKU（必須）</label>
                                      <input value={regForm.sku} placeholder="例: y134_black" style={{ width: 140, fontSize: 12 }}
                                        onChange={e => setRegForm(f => ({
                                          ...f, sku: e.target.value,
                                          // 梱包材は z_ 始まりで揃えている。入れた時点で倒しておく。
                                          // 違うときは下のチェックで外せる
                                          is_material: e.target.value.startsWith('z_') ? true : f.is_material,
                                        }))} />
                                    </div>
                                    <div>
                                      <label style={{ fontSize: 11, color: '#64748b', display: 'block' }}>商品名（空欄なら中国語名）</label>
                                      <input value={regForm.name} placeholder={item.name_cn} style={{ width: 240, fontSize: 12 }}
                                        onChange={e => setRegForm(f => ({ ...f, name: e.target.value }))} />
                                    </div>
                                    <div>
                                      <label style={{ fontSize: 11, color: '#64748b', display: 'block' }}>セット入数</label>
                                      <input type="number" min="1" value={regForm.set_size} style={{ width: 70, fontSize: 12 }}
                                        onChange={e => setRegForm(f => ({ ...f, set_size: e.target.value }))} />
                                    </div>
                                    {!regForm.is_material && (
                                      <div>
                                        <label style={{ fontSize: 11, color: '#64748b', display: 'block' }}>販売価格（円・任意）</label>
                                        <input type="number" value={regForm.selling_price} style={{ width: 90, fontSize: 12 }}
                                          onChange={e => setRegForm(f => ({ ...f, selling_price: e.target.value }))} />
                                      </div>
                                    )}
                                    {/* 宅配袋・OPP袋など、商品を届けるために使うもの。売り物ではないので
                                        発注推奨・在庫一覧・RMSへの反映から外れ、仕入れ値は商品原価ではなく
                                        資材費になる。ここで入れ忘れると売り物として登録されてしまう */}
                                    <label style={{
                                      fontSize: 12, display: 'flex', alignItems: 'center', gap: 4,
                                      color: regForm.is_material ? '#0f766e' : '#64748b',
                                      fontWeight: regForm.is_material ? 700 : 400, cursor: 'pointer',
                                    }}>
                                      <input type="checkbox" checked={!!regForm.is_material}
                                        onChange={e => setRegForm(f => ({ ...f, is_material: e.target.checked }))} />
                                      梱包材
                                    </label>
                                    <div style={{ fontSize: 11, color: '#64748b' }}>
                                      入荷数: {item.qty} ÷ {parseInt(regForm.set_size) || 1} = <b>{Math.floor(item.qty / (parseInt(regForm.set_size) || 1))}</b>個
                                      ／ 仕入単価 {item.unit_price_cny}元・色/仕様は自動セット
                                      {regForm.is_material && (
                                        <div style={{ color: '#0f766e' }}>
                                          梱包材として登録します（発注推奨・在庫一覧には出さず、仕入れ値は資材費）
                                        </div>
                                      )}
                                    </div>
                                    <button className="btn btn-primary" style={{ fontSize: 12, padding: '4px 12px' }}
                                      onClick={handleRegister} disabled={registering}>
                                      {registering ? '登録中...' : '登録して照合'}
                                    </button>
                                    <button className="btn btn-secondary" style={{ fontSize: 12, padding: '4px 12px' }}
                                      onClick={() => setRegRow(null)}>キャンセル</button>
                                  </div>
                                </td>
                              </tr>
                            )}
                            </React.Fragment>
                          ))}
                        </tbody>
                      </table>
                    </div>
                  )}

                  <button className="btn btn-primary" onClick={handleSaveAndReceive} disabled={saving}>
                    {saving ? '反映中...' : '在庫に反映する'}
                  </button>
                </>
              )}
            </>
      }
    </div>
  )
}

// items の各要素に shipping（'air' | 'sea' | ''）を持たせると、
// 航空便の行だけ備考に「航空便予定」が入る（付与はバックエンド側）。
// Excelは航空・船が混ざっていても1つにまとめる。
async function downloadExcel(items, memo = '発注Excelから登録', suffix = '') {
  const res = await api.post('/rakuten/orders/excel', {
    items,
    record_history: true,
    memo,
  }, { responseType: 'blob' })
  const url = URL.createObjectURL(new Blob([res.data]))
  const a = document.createElement('a')
  a.href = url
  a.download = `${new Date().toISOString().slice(0,10).replace(/-/g,'')}_rakuten_order${suffix ? '_' + suffix : ''}.xlsx`
  a.click()
  URL.revokeObjectURL(url)
}

export default function RakutenOrderPage() {
  const qc = useQueryClient()
  const [tab, setTab] = useState('order')
  const [orderInputs, setOrderInputs] = useState({})
  // 航空便で頼む数。既定は0で、入力した分だけが航空便のExcelに回る。
  // 残り（発注数 − 航空便）が船便になるので、同じ商品を2便に分けられる
  const [airInputs, setAirInputs] = useState({})
  const [ordering, setOrdering] = useState(null)
  const [downloading, setDownloading] = useState(false)
  const [checkedSkus, setCheckedSkus] = useState(new Set())
  const [search, setSearch] = useState('')
  const [onlyRecommended, setOnlyRecommended] = useState(false)
  // タオタロウへ直接発注する確認画面に渡す商品。null＝閉じている
  const [taotaroItems, setTaotaroItems] = useState(null)

  const { data: allData, isLoading, isFetching, refetch } = useQuery({
    queryKey: ['rakuten-all-products-order'],
    queryFn: () => api.get('/rakuten/orders/all-products').then(r => r.data),
    enabled: tab === 'order',
    staleTime: 0,
  })

  const { data: history = [] } = useQuery({
    queryKey: ['rakuten-order-history'],
    queryFn: () => api.get('/rakuten/orders/history').then(r => r.data),
    enabled: tab === 'history',
  })

  const createOrder = useMutation({
    mutationFn: (body) => api.post('/rakuten/orders/history', body),
    onSuccess: () => {
      qc.invalidateQueries(['rakuten-all-products-order'])
      qc.invalidateQueries(['rakuten-order-history'])
    },
  })

  const deleteOrder = useMutation({
    mutationFn: (id) => api.delete(`/rakuten/orders/history/${id}`),
    onSuccess: () => qc.refetchQueries(['rakuten-order-history']),
  })

  const changeStage = useMutation({
    mutationFn: ({ id, stage }) => api.patch(`/rakuten/orders/history/${id}/stage`, { stage }),
    onSuccess: () => {
      qc.refetchQueries(['rakuten-order-history'])
      qc.invalidateQueries(['rakuten-all-products-order'])
    },
  })

  const changeQty = useMutation({
    mutationFn: ({ id, qty }) => api.patch(`/rakuten/orders/history/${id}/qty`, { qty }),
    onSuccess: () => {
      qc.refetchQueries(['rakuten-order-history'])
      qc.invalidateQueries(['rakuten-all-products-order'])
      qc.invalidateQueries(['rakuten-stock'])
    },
  })

  const settings = allData?.settings || {}
  const thresholdDays = settings.threshold_days ?? 40

  // SKUから商品を引く表。セット商品かどうかの確認に使う
  // 発注済とタオタロウの突き合わせ。画面を開いたときに一度だけ見る
  const [syncResult, setSyncResult] = useState(null)
  const [leadOpen, setLeadOpen] = useState(false)
  const [syncing, setSyncing] = useState(false)
  const runSync = async (dryRun) => {
    if (!dryRun) {
      const n = syncResult ? syncResult.over_qty : 0
      if (!confirm(`タオタロウ側に無い発注済 ${n}個ぶんを閉じます。

在庫は動きません。発注済から外れるだけです。
よろしいですか？`)) return
    }
    setSyncing(true)
    try {
      const r = await api.post('/rakuten/orders/sync-taotaro', { dry_run: dryRun })
      setSyncResult(r.data)
      if (!dryRun) {
        qc.invalidateQueries(['rakuten-all-products-order'])
        qc.invalidateQueries(['rakuten-order-history'])
      }
    } catch (e) {
      // 繋がらないときは黙って出さない。発注そのものは今までどおりできる
      if (!dryRun) alert('合わせられませんでした: ' + (e.response?.data?.detail || e.message))
    } finally {
      setSyncing(false)
    }
  }
  useEffect(() => { runSync(true) }, [])


  const bySku = new Map((allData?.items || []).map(x => [x.sku, x]))

  const handleOrder = async (item) => {
    const sea = Number(orderInputs[item.sku] ?? item.order_qty) || 0
    const air = Number(airInputs[item.sku]) || 0
    if (sea <= 0 && air <= 0) return
    setOrdering(item.sku)
    try {
      // 単品の発注Excelを生成し、同時に発注済みリストへ記録する。
      // 航空便に入れた数があれば、その行も一緒に出す
      const rows = []
      if (air > 0) rows.push({ sku: item.sku, qty: air, shipping: 'air' })
      if (sea > 0) rows.push({ sku: item.sku, qty: sea, shipping: 'sea' })
      await downloadExcel(rows, '単品発注', item.sku)
      qc.invalidateQueries(['rakuten-all-products-order'])
      qc.invalidateQueries(['rakuten-order-history'])
    } catch (e) {
      alert('発注エラー: ' + (e.response?.data?.detail || e.message))
    } finally {
      setOrdering(null)
    }
  }

  // チェックした商品を1つのリストにする。左の欄が船便の数、「空」が航空便の数で、
  // 合計は2つを足した数になる。同じ商品が航空・船の2行になることもある
  const splitTargets = () => {
    const rows = []
    displayItems.filter(item => checkedSkus.has(item.sku)).forEach(item => {
      const seaQty = Number(orderInputs[item.sku] ?? item.order_qty) || 0
      const airQty = Number(airInputs[item.sku]) || 0
      if (airQty > 0) rows.push({ sku: item.sku, qty: airQty, shipping: 'air' })
      if (seaQty > 0) rows.push({ sku: item.sku, qty: seaQty, shipping: 'sea' })
    })
    return rows
  }

  // タオタロウへ直接発注する。ここでは確認画面を開くだけで、まだ何も送らない。
  // 実際の発注はモーダルの中で、色・サイズを目視してから行う
  const handleTaotaroOrder = () => {
    const targets = splitTargets()
    if (targets.length === 0) {
      alert('チェックした商品（発注数1以上）がありません')
      return
    }
    // 航空便と船便は別の便として頼むので、まとめずに分けたまま渡す。
    // まとめると「どちらで何個頼んだか」がタオタロウに伝わらない
    setTaotaroItems(targets.map(t => ({ sku: t.sku, qty: t.qty, shipping: t.shipping })))
  }

  const handleTaotaroDone = () => {
    setCheckedSkus(new Set())
    setAirInputs({})
    qc.invalidateQueries(['rakuten-all-products-order'])
    qc.invalidateQueries(['rakuten-order-history'])
  }

  const handleExcelDownload = async () => {
    const targets = splitTargets()
    if (targets.length === 0) {
      alert('チェックした商品（発注数1以上）がありません')
      return
    }
    setDownloading(true)
    try {
      // 航空・船が混ざっていてもExcelは1つ。航空便の行だけ備考で区別する
      await downloadExcel(targets)
      setCheckedSkus(new Set())
      setAirInputs({})
      qc.invalidateQueries(['rakuten-all-products-order'])
      qc.invalidateQueries(['rakuten-order-history'])
    } finally {
      setDownloading(false)
    }
  }

  const allItems = allData?.items || []
  const displayItems = allItems.filter(item => {
    if (onlyRecommended && !item.needs_order) return false
    if (!search) return true
    const q = normalizeSearch(search)
    return normalizeSearch(item.sku).includes(q) || normalizeSearch(item.name).includes(q)
  })

  const recommendedCount = allItems.filter(i => i.needs_order).length

  if (isLoading && !allData && tab === 'order') return <div className="loading">読み込み中...</div>

  const toggleBtn = (
    <button
      onClick={() => setOnlyRecommended(v => !v)}
      style={{
        padding: '8px 18px', fontSize: 14, fontWeight: 700, borderRadius: 24, border: 'none', cursor: 'pointer',
        background: onlyRecommended ? '#ea580c' : '#e2e8f0',
        color: onlyRecommended ? '#fff' : '#374151',
        boxShadow: '0 2px 8px rgba(0,0,0,0.15)',
      }}
    >
      {onlyRecommended ? `発注推奨のみ（${recommendedCount}件）` : `全商品（${allItems.length}件）`}
    </button>
  )

  const holiday = allData?.china_holiday

  return (
    <div>
      {/* 春節のしめきりと季節商品。下の帯は「今増やしている」話、
          こちらは「いつまでに発注するか」話 */}
      <SeasonAlertBanner site="rakuten" />
      {/* 中国の長期休暇で入荷が遅れるぶん、発注数を多めに出していることを知らせる。
          何も出ていないと「急に数が増えた」と見えて混乱するため */}
      {allData?.super_sale_auto?.enabled && (
        <div style={{ background: '#fdf2f8', border: '2px solid #db2777', borderRadius: 8,
          padding: 14, marginBottom: 16 }}>
          <div style={{ fontWeight: 700, color: '#9d174d', marginBottom: 4 }}>
            🛍 スーパーセール（{allData.super_sale_auto.next_start}〜）まであと{allData.super_sale_auto.days_left}日。
            前回SSのぶんを自動で上乗せしています
          </div>
          <div style={{ fontSize: 13, color: '#9d174d' }}>
            前回（{allData.super_sale_auto.prev_key}）のSSで売れた数を、商品ごとに発注数へ足しています
            （{allData.super_sale_auto.items}商品・合計{allData.super_sale_auto.total}個）。
            設定は不要で、SSの30日前から始まり、SSが始まると自動で止まります。
            一度発注すれば「発注済」に入るので、毎日足され続けることはありません。
          </div>
        </div>
      )}
      {holiday?.enabled && (
        <div style={{ background: '#fff7ed', border: '2px solid #ea580c', borderRadius: 8,
          padding: 14, marginBottom: 16 }}>
          <div style={{ fontWeight: 700, color: '#9a3412', marginBottom: 4 }}>
            🏮 {holiday.reason}で工場が止まるため、発注数を多めに出しています
          </div>
          <div style={{ fontSize: 13, color: '#9a3412' }}>
            発注数の計算に使う日数を {holiday.base_lead_days}日 → <strong>{holiday.plan_lead_days}日</strong>
            （+{holiday.extra_days}日）に広げています。
            いま発注したぶんの入荷見込みは <strong>{holiday.arrival_date}</strong>
            （{holiday.effective_lead_days}日後）です。
            <div style={{ marginTop: 4 }}>
              ※ 休み明けの入荷が遅れるぶんも先に見込んでいます。
              休み前の最後の発注が通常数量だと、休み中に在庫が切れるためです。
              休暇が終われば自動で元に戻ります。
            </div>
          </div>
        </div>
      )}

      {/* 発注済とタオタロウの実際の注文を突き合わせる。発注済は
          「あと何個来るか」として発注数に効くので、ずれていると
          足りているように見えて次の発注が遅れる */}
      {syncResult && (syncResult.over.length > 0 || syncResult.short.length > 0) && (
        <div style={{ background: '#fffbeb', border: '2px solid #d97706', borderRadius: 8,
          padding: 14, marginBottom: 16 }}>
          <div style={{ fontWeight: 700, color: '#92400e', marginBottom: 6 }}>
            ⚠ 発注済がタオタロウと合っていません
            （多い {syncResult.over.length}件・{syncResult.over_qty}個
            {syncResult.short.length > 0 && ` ／ 足りない ${syncResult.short.length}件`}）
          </div>
          <table style={{ width: '100%', fontSize: 12, borderCollapse: 'collapse', marginBottom: 10 }}>
            <thead>
              <tr style={{ background: '#fef3c7' }}>
                {['SKU', 'ツールの発注済', 'タオタロウ', '差', '閉じる発注'].map(h => (
                  <th key={h} style={{ textAlign: 'left', padding: '4px 8px', whiteSpace: 'nowrap' }}>{h}</th>
                ))}
              </tr>
            </thead>
            <tbody>
              {syncResult.over.map(o => (
                <tr key={o.sku} style={{ borderTop: '1px solid #fde68a' }}>
                  <td style={{ padding: '4px 8px', fontWeight: 600 }}>{o.sku}</td>
                  <td style={{ padding: '4px 8px', textAlign: 'right' }}>{o.ours}</td>
                  <td style={{ padding: '4px 8px', textAlign: 'right' }}>{o.theirs}</td>
                  <td style={{ padding: '4px 8px', textAlign: 'right', fontWeight: 700, color: '#b45309' }}>
                    −{o.close}
                  </td>
                  <td style={{ padding: '4px 8px', color: '#92400e' }}>
                    {o.records.map(r => `${r.ordered_at} ${r.qty}個`).join('／')}
                  </td>
                </tr>
              ))}
              {syncResult.short.map(o => (
                <tr key={o.sku} style={{ borderTop: '1px solid #fde68a' }}>
                  <td style={{ padding: '4px 8px', fontWeight: 600 }}>{o.sku}</td>
                  <td style={{ padding: '4px 8px', textAlign: 'right' }}>{o.ours}</td>
                  <td style={{ padding: '4px 8px', textAlign: 'right' }}>{o.theirs}</td>
                  <td style={{ padding: '4px 8px', textAlign: 'right', fontWeight: 700, color: '#b91c1c' }}>
                    ＋{o.missing}
                  </td>
                  <td style={{ padding: '4px 8px', color: '#b91c1c' }}>
                    発注の記録が漏れています（自動では足しません）
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
          {syncResult.over.length > 0 && (
            <button className="btn btn-sm btn-secondary" style={{ fontSize: 12 }}
              disabled={syncing} onClick={() => runSync(false)}>
              多いぶんを閉じる（{syncResult.over_qty}個）
            </button>
          )}
          {syncResult.unknown.length > 0 && (
            <div style={{ fontSize: 11, color: '#92400e', marginTop: 8 }}>
              ※ {syncResult.unknown.length}件は判断できないので触っていません
              （{syncResult.unknown.slice(0, 4).map(u => u.sku).join('、')}
              {syncResult.unknown.length > 4 && ' ほか'}）。
              発注時に管理番号を入れていない古い注文です。
            </div>
          )}
        </div>
      )}

      {/* 入荷したのに閉じていない発注。発注済は「あと何個来るか」として
          発注数の計算に効くので、残っていると足りているように見えて
          次の発注が遅れる。自動では閉じない（別の発注ぶんの入荷を
          数えていることがあるため）*/}
      <div style={{ display: 'flex', alignItems: 'center', gap: 12, marginBottom: 20, flexWrap: 'wrap' }}>
        <h1>🛒 楽天 発注管理</h1>
        <button className="btn" onClick={() => refetch()} disabled={isFetching} style={{ fontSize: 13 }}>
          {isFetching ? '更新中...' : '🔄 更新'}
        </button>
        <button
          className="btn"
          style={{ fontSize: 13, background: checkedSkus.size > 0 ? '#22c55e' : '#cbd5e1', color: '#fff', border: 'none' }}
          disabled={downloading || checkedSkus.size === 0}
          onClick={handleExcelDownload}
          title="チェックした行だけがExcelに書き込まれます。航空便に数を入れた分は別ファイルになります"
        >
          {downloading ? '生成中...' : `📥 発注Excel（チェックした${checkedSkus.size}件）`}
        </button>
        {/* Excelを作って管理画面へ上げる代わりに、APIで直接発注する。
            色違いの発注は取り返しがつかないので、必ず確認画面を挟む */}
        <button
          className="btn"
          style={{ fontSize: 13, background: checkedSkus.size > 0 ? '#e11d48' : '#cbd5e1', color: '#fff', border: 'none' }}
          disabled={checkedSkus.size === 0}
          onClick={handleTaotaroOrder}
          title="チェックした行を、タオタロウのAPIで直接発注します（送る前に確認画面が出ます）"
        >
          {`🛒 タオタロウに発注（${checkedSkus.size}件）`}
        </button>
        {/* 航空便に振り分けた分があることを、押す前に分かるようにする */}
        {checkedSkus.size > 0 && (() => {
          const air = splitTargets().filter(r => r.shipping === 'air')
          if (!air.length) return null
          return (
            <span style={{ fontSize: 12, color: '#2563eb' }}>
              航空便 {air.length}行に「航空便予定」を付けます（船便は既定なので印なし）
            </span>
          )
        })()}
      </div>

      {/* タブ */}
      <div style={{ display: 'flex', gap: 8, marginBottom: 16 }}>
        <button className={`btn ${tab === 'order' ? 'btn-primary' : 'btn-secondary'}`} onClick={() => setTab('order')}>発注管理</button>
        <button className={`btn ${tab === 'history' ? 'btn-primary' : 'btn-secondary'}`} onClick={() => setTab('history')}>発注済みリスト</button>
        <button className={`btn ${tab === 'shipment' ? 'btn-primary' : 'btn-secondary'}`} onClick={() => setTab('shipment')}>配送依頼（在庫反映）</button>
      </div>

      {/* ===== 発注管理（全商品 + 発注推奨フィルター統合） ===== */}
      {tab === 'order' && (
        <>
          {/* 設定サマリー＋フィルタートグル */}
          <div style={{ display: 'flex', gap: 12, marginBottom: 16, flexWrap: 'wrap', alignItems: 'center' }}>
            {[
              ['目標販売日数', `${settings.target_days ?? 30}日`,   '#dbeafe', '#1e40af'],
              ['リードタイム', `${settings.lead_days ?? 20}日`,     '#dcfce7', '#166534'],
              ['安全在庫率',  `${((settings.safety_stock_rate ?? 0.10) * 100).toFixed(0)}%`, '#fef9c3', '#854d0e'],
              ['発注閾値',    `在庫${thresholdDays}日分以下`, '#fce7f3', '#9d174d'],
            ].map(([label, val, bg, color]) => (
              <div key={label} style={{ background: bg, borderRadius: 8, padding: '8px 16px', fontSize: 13 }}>
                <span style={{ color }}>{label}: </span>
                <span style={{ color, fontWeight: 800 }}>{val}</span>
              </div>
            ))}
            {toggleBtn}
            {/* リードタイムが実態と合っているかは発注数そのものに効く。
                集計でタオタロウのAPIを叩くので、開いたときだけ取る */}
            <button className="btn btn-sm btn-secondary" style={{ fontSize: 12 }}
              onClick={() => setLeadOpen(v => !v)}>
              {leadOpen ? '⏱ リードタイム実績を閉じる' : '⏱ リードタイム実績'}
            </button>
          </div>

          {leadOpen && (
            <LeadTimeCard onApplied={() => {
              qc.invalidateQueries(['rakuten-all-products-order'])
              qc.invalidateQueries(['rakuten-lead-time'])
            }} />
          )}

          {/* 検索 */}
          <div style={{ marginBottom: 12 }}>
            <input
              type="text" placeholder="SKU・商品名で絞り込み"
              className="search-input-ja"
              value={search} onChange={e => setSearch(e.target.value)}
              style={{ width: 280 }}
            />
          </div>

          <div className="card" style={{ padding: 0, overflow: 'auto' }}>
            <table style={{ width: '100%', borderCollapse: 'collapse', fontSize: 13 }}>
              <thead>
                <tr style={{ background: '#f0f2f8', borderBottom: '2px solid #e2e8f0' }}>
                  {['商品名 / SKU', '実在庫', '発注済1', '発注済2', '全在庫', '7日', '30日', '在庫日数', '成長率', '提案発注数', '内訳'].map(h => (
                    <th key={h} style={{ padding: '10px 12px', textAlign: 'center', whiteSpace: 'nowrap' }}>{h}</th>
                  ))}
                  <th style={{ padding: '10px 12px', textAlign: 'center', whiteSpace: 'nowrap' }}>
                    発注
                    <label style={{ marginLeft: 8, fontSize: 11, fontWeight: 400, color: '#64748b', cursor: 'pointer', userSelect: 'none' }}>
                      <input
                        type="checkbox"
                        checked={displayItems.length > 0 && displayItems.every(it => checkedSkus.has(it.sku))}
                        onChange={e => {
                          if (e.target.checked) {
                            setCheckedSkus(new Set(displayItems.map(it => it.sku)))
                          } else {
                            setCheckedSkus(new Set())
                          }
                        }}
                        style={{ verticalAlign: 'middle', marginRight: 2 }}
                      />
                      全選択
                    </label>
                  </th>
                </tr>
              </thead>
              <tbody>
                {displayItems.length === 0 && (
                  <tr><td colSpan={12} style={{ textAlign: 'center', padding: 32, color: '#999' }}>
                    {onlyRecommended ? '発注が必要な商品はありません' : '商品がありません'}
                  </td></tr>
                )}
                {displayItems.map(item => {
                  const needsOrder = item.needs_order
                  const isChecked = checkedSkus.has(item.sku)
                  const rowBg = isChecked ? '#eff6ff' : needsOrder ? '#fff7ed' : 'transparent'
                  const inputVal = orderInputs[item.sku] ?? (item.order_qty > 0 ? item.order_qty : 0)
                  const comps = item.set_components || []
                  return (
                    <tr key={item.sku} style={{ borderBottom: '1px solid #f0f2f8', background: rowBg }}>
                      <td style={{ padding: '10px 12px', minWidth: 140, maxWidth: 260 }}>
                        <div style={{ fontWeight: 400, color: '#1a1a2e' }}>{item.name || '—'}</div>
                        <div style={{ color: '#999', fontSize: 11 }}>{item.sku}</div>
                        {item.buy_url && (
                          <a href={item.buy_url} target="_blank" rel="noreferrer" style={{ fontSize: 11, color: '#e94560' }}>仕入れURL</a>
                        )}
                        {/* 季節商品。なぜ今これが出ているのか（去年の実績を使っている）が
                            分からないと、売れていない商品の発注に見えてしまう */}
                        {item.season_applied && item.season && (
                          <div style={{ marginTop: 4, fontSize: 11, fontWeight: 700, color: '#0369a1' }}>
                            🌸 {item.season.phase === 'pre' ? '季節前の先回り' : '季節中'}
                            （{item.season.season_start.slice(5).replace('-', '/')}〜{item.season.season_end.slice(5).replace('-', '/')}）
                            <span style={{ fontWeight: 400, color: '#64748b' }}>
                              {' '}日販 {item.season.daily_avg}
                              {item.season.source === 'manual'
                                ? '（見込み数から）'
                                : `（去年の同時期 ${item.season.last_year_qty}個から）`}
                            </span>
                          </div>
                        )}
                        {comps.length > 0 && (
                          /* この商品は中身のSKUで届く。親で発注すると発注済が
                             消えずに残るので、発注する前に目に入るようにしておく */
                          <div style={{ marginTop: 4, fontSize: 11, fontWeight: 700, color: '#b45309' }}>
                            ⚠ セット商品です。発注は中身のSKUで出してください
                          </div>
                        )}
                        {comps.length > 0 && (
                          <div style={{ marginTop: 4, paddingLeft: 8, borderLeft: '2px solid #e2e8f0' }}>
                            {comps.map((c, i) => (
                              <div key={i} style={{ fontSize: 11, color: '#666', lineHeight: 1.6 }}>
                                └ {c.supplier_spec || c.notes || c.sku}
                                {c.price ? <span style={{ color: '#999', marginLeft: 4 }}>{c.price}元</span> : null}
                                {c.buy_url && (
                                  <a href={c.buy_url} target="_blank" rel="noreferrer" style={{ color: '#e94560', marginLeft: 4 }}>URL</a>
                                )}
                              </div>
                            ))}
                          </div>
                        )}
                      </td>
                      <td style={{ padding: '10px 12px', textAlign: 'center', fontWeight: 600 }}>{item.stock}</td>
                      <td style={{ padding: '10px 12px', textAlign: 'center', color: '#666' }}>{item.ordered_1 ?? item.ordered}</td>
                      <td style={{ padding: '10px 12px', textAlign: 'center', color: '#666' }}>{item.ordered_2 ?? 0}</td>
                      <td style={{ padding: '10px 12px', textAlign: 'center', fontWeight: 600 }}>{item.total_stock}</td>
                      <td style={{ padding: '10px 12px', textAlign: 'center', color: '#666' }}>
                        {item.daily_avg_7 > 0 ? item.daily_avg_7.toFixed(1) : '—'}
                      </td>
                      <td style={{ padding: '10px 12px', textAlign: 'center', color: '#666' }}>
                        {item.daily_avg_30 > 0 ? item.daily_avg_30.toFixed(1) : '—'}
                      </td>
                      <td style={{ padding: '10px 12px', textAlign: 'center' }}>
                        <span className={`badge ${
                          item.days_left < thresholdDays ? 'badge-danger'
                          : item.days_left < 90 ? 'badge-warn' : 'badge-ok'
                        }`}>
                          {item.days_left >= 9999 ? '∞' : `${item.days_left}日`}
                        </span>
                      </td>
                      <td style={{ padding: '10px 12px', textAlign: 'center' }}>
                        <span style={{ color: item.growth_rate > 0 ? '#16a34a' : item.growth_rate < 0 ? '#dc2626' : '#666', fontWeight: 600 }}>
                          {item.growth_rate > 0 ? '+' : ''}{item.growth_rate}%
                        </span>
                      </td>
                      <td style={{ padding: '10px 12px', textAlign: 'center' }}>
                        {needsOrder ? (
                          <span className="badge badge-danger" style={{ fontSize: 14, padding: '4px 12px' }}>{item.order_qty}</span>
                        ) : (
                          <span style={{ color: item.order_qty > 0 ? '#16a34a' : '#999', fontWeight: 600 }}>
                            {item.order_qty > 0 ? item.order_qty : '—'}
                          </span>
                        )}
                        {/* 固定ロットの商品。計算どおりの数ではないので、
                            なぜこの数なのかが分かるように出しておく */}
                        {item.order_lot > 0 && (
                          <div style={{ fontSize: 10, color: '#64748b', marginTop: 2, whiteSpace: 'nowrap' }}>
                            ロット{item.order_lot}
                            {item.order_lot_group ? `（${item.order_lot_group} で合算）` : ''}
                          </div>
                        )}
                      </td>
                      {/* 何でいくつ増えているか。帯には合計しか出ていないので、
                          1商品ごとの内訳をここに出す。固定ロットの商品は
                          計算どおりの数にならないので出さない */}
                      <td style={{ padding: '10px 12px', textAlign: 'center', fontSize: 11,
                        color: '#64748b', whiteSpace: 'nowrap', lineHeight: 1.5 }}>
                        {(item.order_lot > 0 || (!(item.add_ss > 0) && !(item.add_cny > 0) && !(item.add_season > 0)))
                          ? '—'
                          : (<>
                              <div>通常 {item.qty_normal}</div>
                              {item.add_season > 0 && (
                                <div style={{ color: '#0369a1', fontWeight: 600 }}>季節 +{item.add_season}</div>
                              )}
                              {item.add_ss > 0 && (
                                <div style={{ color: '#be185d', fontWeight: 600 }}>SS +{item.add_ss}</div>
                              )}
                              {item.add_cny > 0 && (
                                <div style={{ color: '#c2410c', fontWeight: 600 }}>
                                  {holiday?.next_name || '長期休暇'} +{item.add_cny}
                                </div>
                              )}
                            </>)}
                      </td>
                      <td style={{ padding: '10px 12px', textAlign: 'center', whiteSpace: 'nowrap' }}>
                        <div style={{ display: 'flex', gap: 4, alignItems: 'center', justifyContent: 'center' }}>
                          <input
                            type="number" min={0}
                            value={inputVal}
                            onChange={e => setOrderInputs(p => ({ ...p, [item.sku]: e.target.value }))}
                            style={{ width: 60, textAlign: 'center', padding: '4px 6px', fontSize: 13 }}
                          />
                          {/* 航空便で頼む数。左の欄が船便の数なので、合計は2つを足した数。
                              チェックした行だけ出す（普段は船便だけなので邪魔にならないように） */}
                          {isChecked && (
                            <span style={{ display: 'flex', alignItems: 'center', gap: 3 }}>
                              <span style={{ fontSize: 11, color: '#64748b' }}>空</span>
                              <input
                                type="number" min={0}
                                value={airInputs[item.sku] ?? ''}
                                placeholder="0"
                                title="航空便で頼む数。左の欄（船便）に足されます"
                                onChange={e => setAirInputs(p => ({ ...p, [item.sku]: e.target.value }))}
                                style={{
                                  width: 52, textAlign: 'center', padding: '4px 6px', fontSize: 13,
                                  borderColor: Number(airInputs[item.sku]) > 0 ? '#2563eb' : undefined,
                                }}
                              />
                            </span>
                          )}
                          <button
                            className="btn btn-primary"
                            style={{ padding: '4px 10px', fontSize: 12 }}
                            disabled={ordering === item.sku || !inputVal || Number(inputVal) <= 0}
                            onClick={() => handleOrder(item)}
                            title="この1商品だけの発注Excelを作成し、発注済みリストに記録"
                          >
                            {ordering === item.sku ? '生成中' : '発注'}
                          </button>
                          <input
                            type="checkbox"
                            checked={isChecked}
                            title="チェックした行だけが一括の発注Excelに載ります"
                            onChange={e => {
                              setCheckedSkus(prev => {
                                const next = new Set(prev)
                                if (e.target.checked) next.add(item.sku)
                                else next.delete(item.sku)
                                return next
                              })
                            }}
                            style={{ width: 16, height: 16, cursor: 'pointer' }}
                          />
                        </div>
                        {/* 合計と内訳をその場で出す。左が船便か合計かを迷って
                            数を取り違えたことがあるので、必ず見えるようにする */}
                        {isChecked && Number(airInputs[item.sku]) > 0 && (
                          <div style={{ fontSize: 11, color: '#1d4ed8', marginTop: 3, whiteSpace: 'nowrap' }}>
                            船{Number(inputVal) || 0} ＋ 空{Number(airInputs[item.sku]) || 0}
                            ＝ 計{(Number(inputVal) || 0) + (Number(airInputs[item.sku]) || 0)}
                          </div>
                        )}
                      </td>
                    </tr>
                  )
                })}
              </tbody>
            </table>
          </div>
          <div style={{ fontSize: 12, color: '#999', marginTop: 8 }}>
            ※ <span style={{ color: '#ea580c', fontWeight: 700 }}>オレンジ行</span> = 全在庫が閾値（{thresholdDays}日分）以下 → 発注タイミング
          </div>

          {/* 右下フローティングトグルボタン */}
          <div style={{ position: 'fixed', bottom: 32, right: 32, zIndex: 1000 }}>
            {toggleBtn}
          </div>
        </>
      )}

      {/* ===== 配送依頼 ===== */}
      {tab === 'shipment' && <ShipmentTab />}

      {/* ===== 発注済みリスト ===== */}
      {tab === 'history' && (
        <div className="card">
          <h2>発注済みリスト（{history.length}件）</h2>
          {history.length === 0 ? (
            <div className="empty-state">
              <div style={{ fontSize: 40 }}>📋</div>
              <p>発注履歴がありません。</p>
            </div>
          ) : (
            <div style={{ overflowX: 'auto' }}>
              <table>
                <thead>
                  <tr>
                    <th>発注日</th>
                    <th>SKU</th>
                    <th>商品名</th>
                    <th>発注数</th>
                    <th style={{ textAlign: 'center' }}>ステージ</th>
                    <th>メモ</th>
                    <th></th>
                  </tr>
                </thead>
                <tbody>
                  {history.map(row => (
                    <tr key={row.id}>
                      <td style={{ fontSize: 12, whiteSpace: 'nowrap', color: '#666' }}>
                        {row.ordered_at || '—'}
                      </td>
                      <td style={{ fontFamily: 'monospace', fontSize: 12 }}>{row.sku}</td>
                      <td style={{ maxWidth: 200, overflow: 'hidden', textOverflow: 'ellipsis', whiteSpace: 'nowrap' }}>{row.name || '—'}</td>
                      {/* 最低発注数があって、いったん多めに頼んでから減らすことがある
                          （マウスピースケースを120で頼んで75に減らすなど）。
                          クリックで入力欄に変わる作りだと気づけないので、
                          最初から入力欄にしておく */}
                      <td style={{ textAlign: 'right' }}>
                        <input type="number" min="0" defaultValue={row.qty}
                          title="発注数を直す（この記録だけ。仕入先への注文は変わりません）"
                          onKeyDown={e => { if (e.key === 'Enter') e.currentTarget.blur() }}
                          onBlur={e => {
                            const v = Number(e.target.value)
                            if (!Number.isFinite(v) || v < 0) { e.target.value = row.qty; return }
                            if (v === row.qty) return
                            changeQty.mutate({ id: row.id, qty: v })
                          }}
                          style={{ width: 72, textAlign: 'right', padding: '2px 5px',
                            fontSize: 13, fontWeight: 600 }} />
                      </td>
                      <td style={{ textAlign: 'center', whiteSpace: 'nowrap' }}>
                        <span style={{
                          padding: '2px 8px', borderRadius: 4, fontSize: 11, fontWeight: 700,
                          background: (row.stage ?? 1) === 2 ? '#fef9c3' : '#dbeafe',
                          color: (row.stage ?? 1) === 2 ? '#854d0e' : '#1e40af',
                        }}>
                          発注済{row.stage ?? 1}
                        </span>
                        <button
                          className="btn btn-sm"
                          style={{ marginLeft: 6, fontSize: 11, padding: '2px 8px' }}
                          disabled={changeStage.isPending}
                          title={`発注済${(row.stage ?? 1) === 2 ? 1 : 2}に切り替えます`}
                          onClick={() => changeStage.mutate({ id: row.id, stage: (row.stage ?? 1) === 2 ? 1 : 2 })}
                        >⇄</button>
                      </td>
                      <td style={{ fontSize: 12, color: '#666' }}>{row.memo || '—'}</td>
                      <td>
                        <button
                          className="btn btn-sm"
                          style={{ background: '#fee2e2', color: '#991b1b', whiteSpace: 'nowrap' }}
                          onClick={() => {
                            if (confirm(`${row.sku} を発注済みリストから削除しますか？\n（納品済み・誤発注の場合に押してください）`))
                              deleteOrder.mutate(row.id)
                          }}
                        >削除</button>
                      </td>
                    </tr>
                  ))}
                </tbody>
                <tfoot>
                  <tr>
                    <td colSpan={3} style={{ textAlign: 'right', fontWeight: 700, paddingTop: 12 }}>合計</td>
                    <td style={{ textAlign: 'right', fontWeight: 700 }}>
                      {history.reduce((s, r) => s + r.qty, 0)} 個
                    </td>
                    <td colSpan={3}></td>
                  </tr>
                </tfoot>
              </table>
            </div>
          )}
        </div>
      )}

      {/* タオタロウへ直接発注する確認画面。閉じるまで何も送らない */}
      {taotaroItems && (
        <TaotaroOrderModal
          items={taotaroItems}
          previewUrl="/rakuten/orders/taotaro-preview"
          submitUrl="/rakuten/orders/taotaro-submit"
          onClose={() => setTaotaroItems(null)}
          onDone={handleTaotaroDone}
        />
      )}
    </div>
  )
}


// 発注から入荷までに実際どれだけかかっているか。
//
// 提案発注数は「入荷までに売れる数」を見込んで決めるので、設定の
// リードタイムが実態とずれていると在庫が足りないか余る。これまでは
// 手で入れた日数が合っているか確かめる手立てが無かった。
//
// 船便と航空便は輸送だけで3倍ちがうので、混ぜた平均では意味がない。
// 分けて出し、どちらを設定に使うか選べるようにする。
function LeadTimeCard({ onApplied }) {
  const [applying, setApplying] = useState(false)
  const { data, isFetching, refetch, error } = useQuery({
    queryKey: ['rakuten-lead-time'],
    queryFn: () => api.get('/rakuten/orders/lead-time').then(r => r.data),
    staleTime: 12 * 3600 * 1000,   // サーバー側も12時間持っている
    retry: false,
  })

  const C = { line: '#e2e8f0', sub: '#64748b', text: '#0f172a', key: '#1d4ed8' }
  const box = { background: '#f8fafc', border: `1px solid ${C.line}`,
    borderRadius: 8, padding: 14, marginBottom: 16 }

  if (error) {
    return (
      <div style={{ ...box, color: '#991b1b', background: '#fef2f2' }}>
        リードタイムの集計が取れませんでした：
        {error.response?.data?.detail || error.message}
      </div>
    )
  }
  if (!data) {
    return <div style={{ ...box, color: C.sub, fontSize: 13 }}>
      実績を集計しています…（配送依頼の明細を1件ずつ見るので少しかかります）
    </div>
  }

  // 設定に使うのは船便。航空便は例外的な手配なので、これを既定にすると
  // 足りなくなる。船便の実績が無いときだけ全体で代える
  const base = data.sea.shipments > 0 ? data.sea : data.all
  const baseLabel = data.sea.shipments > 0 ? '船便' : '全体'
  const suggest = base.total.median
  const cur = data.current_lead_days

  const apply = async (days) => {
    if (!window.confirm(
      `リードタイムを ${cur}日 → ${days}日 に変更します。\n`
      + '提案発注数が変わります。よろしいですか？')) return
    setApplying(true)
    try {
      // 省略PUTは他の項目を消してしまう。取り直して丸ごと送る
      const now = (await api.get('/rakuten/settings')).data
      await api.put('/rakuten/settings', { ...now, lead_days: days })
      if (onApplied) onApplied()
    } catch (e) {
      alert(e.response?.data?.detail || e.message)
    } finally {
      setApplying(false)
    }
  }

  const fmt = (s) => s.median == null ? '—'
    : `${s.median}日（${s.min}〜${s.max}）`

  return (
    <div style={box}>
      <div style={{ display: 'flex', alignItems: 'center', gap: 10, marginBottom: 10 }}>
        <b style={{ fontSize: 14, color: C.text }}>⏱ リードタイムの実績</b>
        <span style={{ fontSize: 11, color: C.sub }}>
          入荷済みの便 {data.all.shipments}件から。集計 {String(data.computed_at).slice(0, 10)}
        </span>
        <button className="btn btn-sm btn-secondary" style={{ fontSize: 11, marginLeft: 'auto' }}
          disabled={isFetching}
          onClick={() => api.get('/rakuten/orders/lead-time?refresh=1').then(() => refetch())}>
          {isFetching ? '集計中…' : '取り直す'}
        </button>
      </div>

      <table style={{ width: '100%', fontSize: 12, borderCollapse: 'collapse' }}>
        <thead>
          <tr style={{ background: '#eef2f7', color: C.sub }}>
            {['', '便数', '買付（発注→中国倉庫）', '滞留（倉庫→出荷）',
              '輸送（出荷→日本）', '合計（発注→入荷）'].map(h => (
              <th key={h} style={{ textAlign: 'left', padding: '5px 8px', whiteSpace: 'nowrap' }}>{h}</th>
            ))}
          </tr>
        </thead>
        <tbody>
          {[['全体', data.all], ['船便', data.sea], ['航空便', data.air]]
            .filter(([, s]) => s.shipments > 0).map(([label, s]) => (
            <tr key={label} style={{ borderTop: `1px solid ${C.line}`,
              fontWeight: label === baseLabel ? 700 : 400 }}>
              <td style={{ padding: '5px 8px' }}>{label}</td>
              <td style={{ padding: '5px 8px' }}>{s.shipments}便</td>
              <td style={{ padding: '5px 8px' }}>{fmt(s.buy)}</td>
              <td style={{ padding: '5px 8px' }}>{fmt(s.wait)}</td>
              <td style={{ padding: '5px 8px' }}>{fmt(s.transit)}</td>
              <td style={{ padding: '5px 8px' }}>{fmt(s.total)}</td>
            </tr>
          ))}
        </tbody>
      </table>

      <div style={{ marginTop: 10, fontSize: 12, color: C.text }}>
        いまの設定は <b>{cur}日</b>。
        {suggest != null && (suggest === cur
          ? ' 実績と合っています。'
          : <> {baseLabel}の実績は <b>{suggest}日</b>で、
              設定のほうが{Math.abs(cur - suggest)}日
              {cur > suggest ? '長め（安全側）' : '短め'}です。</>)}
      </div>
      {suggest != null && suggest !== cur && (
        <div style={{ marginTop: 8 }}>
          <button className="btn btn-sm btn-primary" style={{ fontSize: 12 }}
            disabled={applying} onClick={() => apply(suggest)}>
            {applying ? '反映中…' : `${baseLabel}の実測 ${suggest}日 を設定に反映`}
          </button>
          <span style={{ fontSize: 11, color: C.sub, marginLeft: 8 }}>
            提案発注数が変わります。航空便は{data.air.total.median ?? '—'}日ですが、
            例外的な手配なので既定にはしません
          </span>
        </div>
      )}

      {data.slow_products.length > 0 && (
        <div style={{ marginTop: 12 }}>
          <div style={{ fontSize: 12, color: C.sub, marginBottom: 4 }}>
            買付が長い商品（実績{data.slow_products[0].n >= 3 ? '3件以上' : ''}のもの。
            {data.slow_days}日以上は赤）
          </div>
          <table style={{ fontSize: 12, borderCollapse: 'collapse' }}>
            <tbody>
              {data.slow_products.slice(0, 8).map(p => (
                <tr key={p.sku} style={{ borderTop: `1px solid ${C.line}`,
                  color: p.is_slow ? '#b91c1c' : C.text }}>
                  <td style={{ padding: '4px 8px', fontWeight: 600 }}>{p.sku}</td>
                  <td style={{ padding: '4px 8px' }}>{p.name}</td>
                  <td style={{ padding: '4px 8px' }}>{p.n}件</td>
                  <td style={{ padding: '4px 8px' }}>中央 {p.median}日</td>
                  <td style={{ padding: '4px 8px', color: C.sub }}>最長 {p.max}日</td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}
    </div>
  )
}
