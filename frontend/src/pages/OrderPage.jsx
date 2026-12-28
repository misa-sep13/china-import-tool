import { useState, useEffect, useRef } from 'react'
import { useQuery, useMutation, useQueryClient } from '@tanstack/react-query'
import api from '../api/client'
import { normalizeSearch } from '../searchUtil'
import { shortName } from '../shortName'

const SORT_OPTIONS = { numeric: true, sensitivity: 'base' }
import TaotaroOrderModal from './TaotaroOrderModal'
import SeasonAlertBanner from '../components/SeasonAlertBanner'

const POLL_INTERVAL = 3000 // 3秒ごとにポーリング



export default function OrderPage() {
  const qc = useQueryClient()
  // LINEの知らせから「発注済みリスト」を直接開けるようにする（#/?tab=history）
  const [tab, setTab] = useState(() => (
    /[?&]tab=history/.test(window.location.hash) ? 'history' : 'order'))
  // 人が手で付けた・外した✔（product_id → true/false）。無い行は計算どおりの自動の✔。
  // ✔は保存しない（取り直すたびに計算から作り直す）
  const [manual, setManual] = useState({})
  // 発注した直後は、自動の✔を全部外した状態にする（同じものを続けて頼まないように）
  const [autoOff, setAutoOff] = useState(false)
  const [exporting, setExporting] = useState(false)
  const [error, setError] = useState('')
  const [qtyOverrides, setQtyOverrides] = useState({})
  // 航空便に回す数。既定はサーバーの振り分け（船便が届くまでに足りない分）。
  // 手で直したいこともあるので、入力欄にしてある
  const [airOverrides, setAirOverrides] = useState({})
  const [ordering, setOrdering] = useState(null)
  const [justOrdered, setJustOrdered] = useState(new Set())
  const [search, setSearch] = useState('')
  const [onlyRecommended, setOnlyRecommended] = useState(true)
  // タオタロウへ直接発注する確認画面に渡す商品。null＝閉じている
  const [taotaroItems, setTaotaroItems] = useState(null)

  // バックグラウンドジョブ管理
  const [jobId, setJobId] = useState(null)
  const [jobStatus, setJobStatus] = useState('idle') // idle | running | done | error
  const [jobElapsed, setJobElapsed] = useState(0)
  const [rawItems, setRawItems] = useState([])
  const pollRef = useRef(null)

  const stopPolling = () => {
    if (pollRef.current) {
      clearInterval(pollRef.current)
      pollRef.current = null
    }
  }

  const startFetch = async (force = false) => {
    if (force) sessionStorage.removeItem('order_items')
    setJobStatus('running')
    setError('')
    setRawItems([])
    setManual({})
    setAutoOff(false)
    setQtyOverrides({})
    try {
      const res = await api.post(`/orders/preview/start?force=${force}`)
      const id = res.data.job_id
      setJobId(id)
      pollRef.current = setInterval(async () => {
        try {
          const status = await api.get(`/orders/preview/status/${id}`)
          setJobElapsed(status.data.elapsed)
          if (status.data.status === 'done') {
            stopPolling()
            const items = status.data.result || []
            setRawItems(items)
            // 取得時刻も残す。古い在庫を表示し続けないよう次回に判定する
            sessionStorage.setItem('order_items', JSON.stringify({ items, savedAt: Date.now() }))
            setJobStatus('done')
          } else if (status.data.status === 'error') {
            stopPolling()
            setError(status.data.error || 'SP-APIデータ取得に失敗しました')
            setJobStatus('error')
          }
        } catch {
          stopPolling()
          setError('ステータス取得に失敗しました')
          setJobStatus('error')
        }
      }, POLL_INTERVAL)
    } catch {
      setJobStatus('error')
      setError('データ取得の開始に失敗しました')
    }
  }

  // 機能追加でitemの項目が増えたら、古い形のキャッシュは捨てて取り直す。
  // sessionStorageはハードリロードでも残るため、これが無いと再計算を押すまで
  // 新しい列（成長率・作業中など）が空のままになる。
  const REQUIRED_FIELDS = ['growth_rate', 'processing', 'needs_order', 'auto_check', 'order_lot_each', 'profit_check']
  // 在庫は売れたり納品されたりで変わるので、これより古い表示は作り直す
  const CACHE_MAX_AGE_MS = 10 * 60 * 1000

  // マウント時：sessionStorageに新しいキャッシュがあれば即表示、なければ取得
  useEffect(() => {
    const cached = sessionStorage.getItem('order_items')
    if (cached) {
      try {
        const parsed = JSON.parse(cached)
        const items = Array.isArray(parsed) ? parsed : parsed.items
        const savedAt = Array.isArray(parsed) ? 0 : parsed.savedAt
        const hasFields = items.length === 0 || REQUIRED_FIELDS.every(f => f in items[0])
        const isRecent = savedAt && (Date.now() - savedAt) < CACHE_MAX_AGE_MS
        if (hasFields && isRecent) {
          setRawItems(items)
          setJobStatus('done')
          return () => {}
        }
        sessionStorage.removeItem('order_items')
      } catch {
        sessionStorage.removeItem('order_items')
      }
    }
    startFetch()
    return () => stopPolling()
  }, [])

  // 「今後✔しない」を付ける・外す。これだけは保存される
  const toggleNoAuto = async (item) => {
    const value = !item.no_auto_check
    try {
      await api.patch(`/orders/no-auto-check/${item.product_id}`, { value })
    } catch {
      setError('「今後✔しない」の保存に失敗しました')
      return
    }
    setRawItems(prev => prev.map(it => {
      if (it.product_id !== item.product_id) return it
      const loss = it.profit_check && it.profit_check.profit < 0
      const reason = !it.needs_order ? null : value ? 'never' : loss ? 'loss' : null
      return { ...it, no_auto_check: value, skip_reason: reason,
        auto_check: !!it.needs_order && reason === null }
    }))
    // 手で触った✔は消して、計算どおりの自動の✔に戻す
    setManual(prev => { const n = { ...prev }; delete n[item.product_id]; return n })
    sessionStorage.removeItem('order_items')
  }

  // 発注数の欄は「船便ぶん」。航空便は別の欄に足す（楽天の発注と同じ数え方）。
  // サーバーの提案は合計なので、航空便に回す分を引いたものを船便の既定にする
  const allItems = rawItems.map((item) => ({
    ...item,
    qty: qtyOverrides[item.product_id]
      ?? Math.max(0, Number(item.qty || 0) - Number(item.air_qty || 0)),
  }))

  /** 航空便に回す数。手で直していればその値、無ければサーバーの振り分け */
  const airOf = (item) => {
    const v = airOverrides[item.product_id]
    return Math.max(0, (v === undefined || v === '' ? Number(item.air_qty || 0) : Number(v)) || 0)
  }
  /** 実際に頼む数＝船便ぶん＋航空便ぶん */
  const totalOf = (item) => (Number(item.qty) || 0) + airOf(item)

  // ── 最小ロット ──
  // 同じ仕入れ先ページ（仕入URL）で✔が入っている行の個数を合計し、商品マスタの
  // 最小ロット（全在庫一覧の「ロット設定」）と比べる。色違い・サイズ違い・セット数違いも
  // 個数で合算する。「色ごと」の商品はその行だけで比べる。
  // 届かなければ自動の✔を外す（手で付けた✔はそのまま）。合計が届けば自動で戻る
  const wantChecked = (it) => manual[it.product_id] ?? (!autoOff && !!it.auto_check)
  const lotKey = (it) => it.order_lot_each
    ? `row:${it.product_id}`
    : (String(it.buy_url || '').trim().split('?')[0] || `row:${it.product_id}`)
  const pieces = (it) => totalOf(it) * Math.max(1, Number(it.set_size || 1))
  const lotTotal = {}
  const lotNeed = {}
  allItems.forEach(it => {
    const k = lotKey(it)
    if (wantChecked(it) && totalOf(it) > 0) lotTotal[k] = (lotTotal[k] || 0) + pieces(it)
    if (it.order_lot > 0) lotNeed[k] = Math.max(lotNeed[k] || 0, Number(it.order_lot))
  })
  // 行ごとのロットの状態。{ lot, total, short, auto }。届いていれば null
  const lotShort = {}
  allItems.forEach(it => {
    const k = lotKey(it)
    const lot = lotNeed[k]
    if (!lot || !(totalOf(it) > 0)) return
    const total = lotTotal[k] || 0
    if (total < lot) {
      lotShort[it.product_id] = { lot, total, short: lot - total,
        auto: manual[it.product_id] === undefined }
    }
  })
  const currentSelected = new Set(allItems
    .filter(it => wantChecked(it)
      && !(lotShort[it.product_id] && lotShort[it.product_id].auto))
    .map(it => it.product_id))

  // 発注推奨のみ / 全商品 の切替 ＋ SKU・商品名での絞り込み
  const items = allItems.filter(item => {
    // 🌱季節入りで「今日頼む分」が10個以上の商品も出す（伸び始めに遅れないため）
    if (onlyRecommended && !item.needs_order && !(item.season && item.season.show)) return false
    if (!search) return true
    const q = normalizeSearch(search)
    return normalizeSearch(item.sku || '').includes(q) || normalizeSearch(item.name || '').includes(q)
  })
    // SKU順に並べる。並びが毎回変わると、どこまで見たか分からなくなる。
    // numeric を付けて y48 → y91 → y114 の順にする（文字だけで比べると
    // y114 が y48 より前に来て、探すときに見つけられない）
    .sort((a, b) => (a.sku || '').localeCompare(b.sku || '', 'ja', SORT_OPTIONS))

  const recommendedCount = allItems.filter(i => i.needs_order).length
  // 自動の✔の件数と、外した理由ごとの件数
  const autoCount = allItems.filter(i => i.auto_check).length
  const lossCount = allItems.filter(i => i.skip_reason === 'loss').length
  const neverCount = allItems.filter(i => i.skip_reason === 'never').length
  const lotCount = Object.values(lotShort).filter(v => v.auto).length
  const seasonDownCount = allItems.filter(i => i.season && i.season.original_qty != null).length
  const seasonUpCount = allItems.filter(i => i.season && (i.season.label || '').startsWith('🌱')).length

  // タオタロウの残高。足りないまま発注すると失敗するので先に見せる。
  // 繋がらないときは黙って出さない（発注そのものは今までどおりできる）
  const { data: balance } = useQuery({
    queryKey: ['taotaro-balance'],
    queryFn: () => api.get('/taotaro/balance').then(r => r.data),
    retry: false,
    staleTime: 5 * 60 * 1000,
  })

  const { data: history = [] } = useQuery({
    queryKey: ['orderHistory'],
    queryFn: () => api.get('/orders/history').then(r => r.data),
    enabled: tab === 'history',
  })

  const { data: exchangeRate = 21.0 } = useQuery({
    queryKey: ['settingsExchangeRate'],
    queryFn: () => api.get('/settings/').then(r => r.data.exchange_rate ?? 21.0),
    enabled: tab === 'history',
  })

  // 発注数を直す。数え間違いや、仕入先が数を変えてきたときのため。
  // 発注済は「あと何個来るか」として発注数の計算に効くので、
  // 直したら発注推奨リストも取り直させる
  const updateHistoryQty = useMutation({
    mutationFn: ({ id, qty }) => api.patch(`/orders/history/${id}/qty`, { qty }),
    onSuccess: () => {
      qc.invalidateQueries(['orderHistory'])
      sessionStorage.removeItem('order_items')
      setRawItems([])
      startFetch()
    },
    onError: (e) => alert(e.response?.data?.detail || e.message),
  })

  const deleteHistory = useMutation({
    mutationFn: (id) => api.delete(`/orders/history/${id}`),
    onSuccess: () => {
      qc.invalidateQueries(['orderHistory'])
      // 発注済の数が変わるので、発注推奨リストのキャッシュも捨てて取り直させる
      sessionStorage.removeItem('order_items')
      setRawItems([])
      startFetch()
    },
  })

  // FBA納品プランと突合した「納品済みとみなせる発注」の候補
  const [checking, setChecking] = useState(false)
  const [candidates, setCandidates] = useState(null)
  const [pickedIds, setPickedIds] = useState(new Set())
  const [marking, setMarking] = useState(false)

  const checkDelivered = async () => {
    setChecking(true)
    setError('')
    try {
      const res = await api.get('/orders/delivery-candidates')
      if (res.data.error) { setError(res.data.error); setCandidates(null) }
      else {
        setCandidates(res.data)
        // 発注数を満たしている分だけ初期チェック。部分一致は手動判断に委ねる
        setPickedIds(new Set(res.data.candidates.filter(c => c.full_match).map(c => c.id)))
      }
    } catch {
      setError('納品状況の確認に失敗しました')
    } finally {
      setChecking(false)
    }
  }

  const markShipped = async () => {
    if (!pickedIds.size) return
    setMarking(true)
    try {
      await api.post('/orders/mark-shipped', { ids: [...pickedIds] })
      setCandidates(null)
      setPickedIds(new Set())
      qc.invalidateQueries(['orderHistory'])
      // 発注済の数が変わるので、キャッシュを捨てて発注推奨リストを取り直す
      sessionStorage.removeItem('order_items')
      setRawItems([])
      startFetch()
    } catch {
      setError('納品済みの記録に失敗しました')
    } finally {
      setMarking(false)
    }
  }

  const updateQty = (productId, val) => {
    const n = Number(val)
    setQtyOverrides(prev => ({ ...prev, [productId]: n }))
    // 数を入れたら、その行を発注の対象にする。
    // チェック欄は表の一番右にあって、横に長い表では画面の外に出ている。
    // 数だけ入れて「発注できない」（0件のまま）ということが起きていた
    setManual(prev => ({ ...prev, [productId]: n > 0 }))
  }

  const toggleSelect = (productId) => {
    const now = currentSelected.has(productId)
    setManual(prev => ({ ...prev, [productId]: !now }))
  }

  // 全選択は「今表示されている行」に対して働く
  const allDisplayedChecked = items.length > 0 && items.every(it => currentSelected.has(it.product_id))

  const toggleAll = () => {
    const v = !allDisplayedChecked
    setManual(prev => {
      const n = { ...prev }
      items.forEach(it => { n[it.product_id] = v })
      return n
    })
  }

  // 発注した分を画面の「発注済」に反映する。
  // サーバーは正しい値を返すが、次に取り直すまで表示が古いままになるのを防ぐ。
  // 併せてsessionStorageを捨て、次回開いたときに必ず取り直させる。
  const applyOrderedLocally = (updates) => {
    // updates: [{product_id, qty}, ...]
    const byId = new Map(updates.map(u => [u.product_id, u.qty]))
    setRawItems(prev => prev.map(it => {
      const add = byId.get(it.product_id)
      if (!add) return it
      const ordered = (it.ordered || 0) + add
      const stock = (it.stock || 0) + add
      return {
        ...it,
        ordered,
        stock,
        days_left: it.daily > 0 ? Math.floor(stock / it.daily) : it.days_left,
      }
    }))
    sessionStorage.removeItem('order_items')
  }

  /** 1商品を航空便ぶんと船便ぶんの2行に分ける。0の便は作らない。
      発注数の欄が船便ぶん、航空便の欄がそれに足す分（楽天と同じ） */
  const splitByShipping = (list) => {
    const out = []
    list.forEach(item => {
      const air = airOf(item)
      const sea = Number(item.qty) || 0
      if (air > 0) out.push({ ...item, qty: air, shipping: 'air' })
      if (sea > 0) out.push({ ...item, qty: sea, shipping: 'sea' })
    })
    return out
  }

  const handleExport = async () => {
    // フィルタ・検索で今は隠れている行も、チェック済みなら出力対象に含める
    const picked = allItems.filter(item => currentSelected.has(item.product_id) && totalOf(item) > 0)
    const targets = splitByShipping(picked)
    if (!targets.length) { setError('選択された商品がないか、発注数が0です'); return }
    setExporting(true)
    try {
      const res = await api.post('/orders/export', { items: targets }, { responseType: 'blob' })
      const url = window.URL.createObjectURL(new Blob([res.data]))
      const a = document.createElement('a')
      a.href = url
      a.download = `${new Date().toISOString().slice(0,10).replace(/-/g,'')}_order.xlsx`
      a.click()
      window.URL.revokeObjectURL(url)
      qc.invalidateQueries(['orderHistory'])
      // Excel出力＝発注済みリストに記録されるので、画面の発注済にも反映する
      applyOrderedLocally(picked.map(t => ({ product_id: t.product_id, qty: totalOf(t) })))
      setQtyOverrides({})
      setManual({})
    setAutoOff(true)
    } catch {
      setError('Excelの出力に失敗しました')
    } finally {
      setExporting(false)
    }
  }

  // タオタロウへ直接発注する。ここでは確認画面を開くだけで、まだ何も送らない。
  // 実際の発注はモーダルの中で、色・サイズを目視してから行う
  const handleTaotaroOrder = () => {
    const picked = allItems.filter(item => currentSelected.has(item.product_id) && totalOf(item) > 0)
    // Excelに出すときと同じように、航空便ぶんと船便ぶんの2行に分ける。
    // 分けずに渡すと、航空便の印が付いたまま全部が航空便で送られていた
    const targets = splitByShipping(picked)
    if (!targets.length) { setError('選択された商品がないか、発注数が0です'); return }
    setError('')
    setTaotaroItems(targets)
  }

  // 発注できた分を、Excel出力のときと同じように画面へ反映する
  const handleTaotaroDone = (done) => {
    // 船便と航空便で同じSKUが2行になるので、足してから反映する
    const bySku = new Map()
    done.forEach(d => bySku.set(d.sku, (bySku.get(d.sku) || 0) + Number(d.qty || 0)))
    const updates = allItems
      .filter(it => bySku.has(it.sku))
      .map(it => ({ product_id: it.product_id, qty: bySku.get(it.sku) }))
    qc.invalidateQueries(['orderHistory'])
    applyOrderedLocally(updates)
    setQtyOverrides({})
    setManual({})
    setAutoOff(true)
  }

  const recordOrder = async (item) => {
    const total = totalOf(item)
    if (total <= 0) { setError('発注数が0です'); return }
    setOrdering(item.product_id)
    setError('')
    try {
      await api.post('/orders/order', { items: [{
        sku: item.sku, name: item.name, color: item.color, size: item.size,
        qty: total, price: item.price, buy_url: item.buy_url,
        photo_url: item.photo_url, asin: item.asin, fnsku: item.fnsku, note: item.note,
      }] })
      setJustOrdered(prev => new Set(prev).add(item.product_id))
      qc.invalidateQueries(['orderHistory'])
      // 発注済の数が変わるので、画面の値をその場で反映しつつキャッシュは捨てる。
      // ここで再取得（7分）を走らせると続けて発注できなくなるため、
      // 表示だけ先に更新し、次に開いたときに取り直させる。
      applyOrderedLocally([{ product_id: item.product_id, qty: total }])
    } catch {
      setError('発注の記録に失敗しました')
    } finally {
      setOrdering(null)
    }
  }

  const handleRefetch = () => {
    stopPolling()
    startFetch(true)  // 再計算ボタンはキャッシュを強制クリア
  }

  const daysBadge = (days) => {
    if (days < 30) return <span className="badge badge-danger">{days}日</span>
    if (days < 60) return <span className="badge badge-warn">{days}日</span>
    return <span className="badge badge-ok">{days}日</span>
  }

  // 件数・合計も「表示中か否か」ではなくチェック状態を基準にする
  const selectedItems = allItems.filter(item => currentSelected.has(item.product_id) && totalOf(item) > 0)
  // 選んだぶんの仕入額（元）。price は「単価（元）」で、
  // 仕入原価（円）の cost_jpy とは別物。中国国内送料や手数料は
  // 含まないので、ぴったりではなく「明らかに足りない」ときの目安
  const selectedCny = selectedItems.reduce(
    (a, i) => a + (Number(i.price || i.unit_price_cny || 0) * totalOf(i)), 0)
  // 単価が入っていない商品は合計に乗らない。気づかないまま
  // 「足りている」と読んでしまうので、件数を出して分かるようにする
  const noPriceCount = selectedItems.filter(
    i => !Number(i.price || i.unit_price_cny || 0)).length
  const lowBalance = balance?.money != null && selectedCny > 0
    && Number(balance.money) < selectedCny
  const isLoading = jobStatus === 'running' || jobStatus === 'idle'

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

  return (
    <div>
      <h1>📦 発注管理</h1>

      {/* 春節のしめきり。発注数が増えた理由をここで言う */}
      <SeasonAlertBanner site="amazon" />

      <div style={{ display: 'flex', gap: 8, marginBottom: 16 }}>
        <button
          className={`btn ${tab === 'order' ? 'btn-primary' : 'btn-secondary'}`}
          onClick={() => setTab('order')}
        >発注推奨リスト</button>
        <button
          className={`btn ${tab === 'history' ? 'btn-primary' : 'btn-secondary'}`}
          onClick={() => setTab('history')}
        >発注済みリスト</button>
        {/* 配送依頼は発注ではなく「倉庫に届いたものを送る」作業なので、
            納品プランの画面（配送依頼・納品プラン）へ移した */}
        <a href="#/fba-plan" className="btn btn-secondary"
          style={{ textDecoration: 'none', marginLeft: 'auto', fontSize: 13 }}>
          🚢 配送依頼は「配送依頼・納品プラン」へ →
        </a>
      </div>

      {tab === 'order' && (
        <>
          <div className="card">
            <p style={{ marginBottom: 14, color: '#555', fontSize: 13 }}>
              Amazon SP-APIから在庫・売上データを取得し、推奨発注数を自動計算します。<br />
              チェックを入れた商品だけExcelに出力され、発注済みリストに記録されます。発注数が出た商品には自動で✔が付きます。<br />
              個別に発注する場合は各行の「<b>発注</b>」ボタンを押すと、その商品だけが発注済みリストに記録されます。
            </p>
            <div className="top-actions">
              <button className="btn btn-secondary" onClick={handleRefetch} disabled={isLoading}>
                {isLoading ? '取得中...' : '🔄 再計算'}
              </button>
              {items.length > 0 && (
                <button className="btn btn-success" onClick={handleExport} disabled={exporting}>
                  {exporting ? '生成中...' : `📥 Excelダウンロード（${selectedItems.length}件）`}
                </button>
              )}
              {/* Excelを作って管理画面へ上げる代わりに、APIで直接発注する。
                  色違いの発注は取り返しがつかないので、必ず確認画面を挟む */}
              {items.length > 0 && (
                <button className="btn btn-primary" onClick={handleTaotaroOrder}
                  disabled={exporting || !selectedItems.length}>
                  {`🛒 タオタロウに発注（${selectedItems.length}件）`}
                </button>
              )}
              {/* 残高が足りないと発注そのものが通らない。押す前に見えるようにする */}
              {balance?.money != null && (
                <span style={{ fontSize: 13, padding: '6px 10px', borderRadius: 6,
                  background: '#f8fafc', border: '1px solid #e2e8f0',
                  color: lowBalance ? '#b91c1c' : '#475569',
                  fontWeight: lowBalance ? 700 : 400 }}>
                  残高 {Number(balance.money).toLocaleString('ja-JP')} 元
                  {/* 「足りない」とだけ出ても確かめようがないので、
                      いくらと見比べたのかを併せて出す。単価が入っていない
                      商品があると、ここが実際より小さく出る */}
                  {selectedCny > 0 && (
                    <span style={{ fontWeight: 400 }}>
                      　／ 選択 {Math.round(selectedCny).toLocaleString('ja-JP')} 元
                      {noPriceCount > 0 && (
                        <span style={{ color: '#b45309' }}>
                          （単価未入力 {noPriceCount}件を除く）
                        </span>
                      )}
                    </span>
                  )}
                  {lowBalance && '　※発注額に足りません'}
                </span>
              )}
            </div>
            {error && <p className="error-msg">{error}</p>}
          </div>

          {/* 表示切替＋検索 */}
          {!isLoading && jobStatus === 'done' && (
            <div style={{ display: 'flex', gap: 12, marginBottom: 12, flexWrap: 'wrap', alignItems: 'center' }}>
              {toggleBtn}
              <input
                type="text" placeholder="SKU・商品名で絞り込み"
                className="search-input-ja"
                value={search} onChange={e => setSearch(e.target.value)}
                style={{ width: 280 }}
              />
              {recommendedCount > 0 && (
                <span style={{ fontSize: 13, color: '#334155' }}>
                  自動で✔ <b>{autoCount}</b>件
                  {lossCount > 0 && (
                    <span style={{ color: '#b91c1c', marginLeft: 10 }}
                      title="商品利益（広告費・保管料込み）が直近30日でマイナス。30日に売れていなければ90日で判定">
                      赤字で✔を外した <b>{lossCount}</b>件
                    </span>
                  )}
                  {lotCount > 0 && (
                    <span style={{ color: '#b91c1c', marginLeft: 10 }}
                      title="同じ仕入れ先ページの✔の合計が最小ロットに届かないので、自動の✔を外しました">
                      ロット未達で✔を外した <b>{lotCount}</b>件
                    </span>
                  )}
                  {seasonDownCount > 0 && (
                    <span style={{ color: '#b45309', marginLeft: 10 }}
                      title="去年の同じ時期の検索数から、これから売れにくくなる商品。発注数を季節の目安に減らしました（戻せます）">
                      🍂季節で減らした <b>{seasonDownCount}</b>件
                    </span>
                  )}
                  {seasonUpCount > 0 && (
                    <span style={{ color: '#15803d', marginLeft: 10 }}
                      title="去年の同じ時期の検索数から、これから売れ始める商品。発注数は変えていません">
                      🌱季節入り <b>{seasonUpCount}</b>件
                    </span>
                  )}
                  {neverCount > 0 && (
                    <span style={{ color: '#64748b', marginLeft: 10 }}>
                      🚫 今後✔しない <b>{neverCount}</b>件
                    </span>
                  )}
                </span>
              )}
            </div>
          )}

          {isLoading && (
            <div className="card" style={{ textAlign: 'center', color: '#555', padding: 40 }}>
              <div style={{ fontSize: 32, marginBottom: 12 }}>⏳</div>
              <p style={{ fontWeight: 600, marginBottom: 8 }}>SP-APIからデータを取得中...</p>
              <p style={{ fontSize: 13, color: '#888' }}>
                Amazon SP-APIから全商品の在庫・売上データを取得しています。<br />
                キャッシュがあれば数秒で終わりますが、期限切れの場合は<br />
                Amazon側のレート制限のため<b>7〜8分</b>かかります。このまま開いてお待ちください。
              </p>
              {jobElapsed > 0 && (
                <p style={{ fontSize: 13, color: '#aaa', marginTop: 8 }}>経過時間: {jobElapsed}秒</p>
              )}
            </div>
          )}

          {jobStatus === 'error' && !isLoading && (
            <div className="card" style={{ textAlign: 'center', color: '#c00', padding: 40 }}>
              <div style={{ fontSize: 32, marginBottom: 8 }}>⚠️</div>
              <p>データ取得に失敗しました。再計算ボタンで再試行してください。</p>
            </div>
          )}

          {!isLoading && jobStatus === 'done' && items.length > 0 && (
            <div className="card">
              <h2>{onlyRecommended ? '発注推奨リスト' : '全商品リスト'}（{items.length}件）</h2>
              {/* スクロールしても見出し行が残るよう、楽天(在庫・損益)と同じsticky-tableを使う */}
              <div className="sticky-table-wrap">
                <table className="sticky-table">
                  <thead>
                    <tr>
                      {/* SKUは商品名の下に小さく出す。列を分けると、ただでさえ
                          横に長い表がもう1列ぶん広がって数字が見えなくなる。
                          楽天の発注画面と同じ形にしてある */}
                      <th style={{ width: 230, minWidth: 230 }}>商品名</th>
                      <th style={{ width: 110 }}>色/サイズ</th>
                      <th>残日数</th>
                      <th>販売可能</th>
                      <th>納品中</th>
                      <th title="Amazon倉庫で入出荷作業中。まだ販売可能になっていない在庫">作業中</th>
                      <th>全在庫</th>
                      <th>発注済</th>
                      <th>日販</th>
                      <th>成長率</th>
                      <th title="船便で頼む数。航空便はこの数に足されます（楽天の発注と同じ）">
                        発注数<span style={{ fontSize: 10, color: '#888' }}>（船）</span>
                      </th>
                      {/* 航空便に回す数。発注数（船便）に足す分。
                          Amazon設定の「航空便判断」以下の商品だけ数が入る */}
                      <th title="航空便で頼む数。発注数（船便）に足した数が、実際に頼む数です">
                        航空便<span style={{ fontSize: 10, color: '#888' }}>（＋）</span>
                      </th>
                      {/* チェックは発注ボタンの右。楽天の発注画面と同じ並びにしてある */}
                      <th style={{ whiteSpace: 'nowrap' }}>
                        発注
                        <label style={{ marginLeft: 8, fontSize: 11, fontWeight: 400,
                          color: '#64748b', cursor: 'pointer', userSelect: 'none' }}>
                          <input type="checkbox"
                            checked={allDisplayedChecked}
                            onChange={toggleAll}
                            style={{ verticalAlign: 'middle', marginRight: 2 }} />
                          全選択
                        </label>
                      </th>
                    </tr>
                  </thead>
                  <tbody>
                    {items.map((item) => {
                      const isChecked = currentSelected.has(item.product_id)
                      const rowBg = isChecked ? '#eff6ff' : item.needs_order ? '#fff7ed' : undefined
                      return (
                      <tr key={item.product_id} style={{ background: rowBg }}>
                        <td style={{ width: 230, maxWidth: 230 }} title={item.name}>
                          {/* 商品画像。名前が似た商品を取り違えないよう出す
                              （読めなければ枠ごと消す） */}
                          <div style={{ display: 'flex', alignItems: 'center', gap: 6, minWidth: 0 }}>
                            {item.photo_url ? (
                              <img src={item.photo_url} alt="" loading="lazy"
                                referrerPolicy="no-referrer"
                                onError={e => { e.currentTarget.style.display = 'none' }}
                                style={{ width: 28, height: 28, objectFit: 'contain', flexShrink: 0,
                                  border: '1px solid #e5e7eb', borderRadius: 3 }} />
                            ) : null}
                            <div style={{ minWidth: 0 }}>
                              <div style={{ overflow: 'hidden', textOverflow: 'ellipsis',
                                whiteSpace: 'nowrap' }}>
                                {shortName(item.name)}
                              </div>
                              <div style={{ fontFamily: 'monospace', fontSize: 11, color: '#999' }}>
                                {item.sku}
                              </div>
                              {item.season && item.season.label && (
                                <div style={{ fontSize: 11, fontWeight: 700,
                                  color: item.season.label.startsWith('🌱') ? '#15803d' : '#b45309' }}
                                  title={`検索キーワード「${item.season.keyword}」の去年の同じ時期の検索数から出した比 ${item.season.r}`
                                    + '（届いてから売る期間 ÷ 直近60日）'}>
                                  {item.season.label}（{item.season.r}倍）
                                  {item.season.original_qty != null && (
                                    <span style={{ fontWeight: 400 }}>
                                      　計算どおり{item.season.original_qty} → 目安{item.season.zero ? 0 : (rawItems.find(r => r.product_id === item.product_id) || {}).qty}
                                      <button type="button"
                                        onClick={() => updateQty(item.product_id, item.season.original_qty)}
                                        style={{ marginLeft: 6, fontSize: 10, padding: '0 6px', cursor: 'pointer',
                                          border: '1px solid #b45309', color: '#b45309', background: '#fff', borderRadius: 3 }}>
                                        計算どおりに戻す
                                      </button>
                                    </span>
                                  )}
                                  {item.season.today_need != null && (
                                    <span style={{ fontWeight: 400 }}>　今日頼む分 {item.season.today_need}</span>
                                  )}
                                </div>
                              )}
                            </div>
                          </div>
                        </td>
                        <td style={{ fontSize: 12, color: '#666', width: 110, maxWidth: 110,
                          overflow: 'hidden', textOverflow: 'ellipsis', whiteSpace: 'nowrap' }}
                          title={[item.color, item.size].filter(Boolean).join(' / ')}>
                          {[item.color, item.size].filter(Boolean).join(' / ')}
                        </td>
                        <td>{daysBadge(item.days_left)}</td>
                        <td style={{ textAlign: 'right', fontWeight: 600 }}>{item.available}</td>
                        <td style={{ textAlign: 'right', color: item.inbound > 0 ? '#2563eb' : '#bbb' }}>{item.inbound || '-'}</td>
                        <td
                          style={{ textAlign: 'right', color: item.processing > 0 ? '#d97706' : '#bbb' }}
                          title={item.processing > 0 ? 'Amazon倉庫で入出荷作業中。まだ販売できません' : undefined}
                        >{item.processing || '-'}</td>
                        <td style={{ textAlign: 'right', color: '#666' }}>{item.stock}</td>
                        <td style={{ textAlign: 'right', color: item.ordered > 0 ? '#e94560' : '#bbb', fontWeight: item.ordered > 0 ? 600 : 400 }}>
                          {item.ordered > 0 ? item.ordered : '-'}
                        </td>
                        <td style={{ textAlign: 'right' }}>{item.daily}</td>
                        <td style={{ textAlign: 'right' }}>
                          <span style={{
                            color: item.growth_rate > 0 ? '#16a34a' : item.growth_rate < 0 ? '#dc2626' : '#999',
                            fontWeight: 600,
                          }}>
                            {item.growth_rate ? `${item.growth_rate > 0 ? '+' : ''}${item.growth_rate}%` : '—'}
                          </span>
                        </td>
                        <td>
                          <input
                            type="number"
                            className="qty-input"
                            min={0}
                            value={item.qty}
                            onChange={e => updateQty(item.product_id, e.target.value)}
                          />
                        </td>
                        <td style={{ textAlign: 'center', whiteSpace: 'nowrap' }}>
                          {item.ship_method === 'hold' ? (
                            <span style={{ fontSize: 11, color: '#94a3b8' }}
                              title="日販が保留判断を下回っています">—</span>
                          ) : (
                            <input
                              type="number" min={0}
                              className="qty-input"
                              value={airOverrides[item.product_id] ?? (item.air_qty || 0)}
                              title={item.ship_method === 'air'
                                ? `残${item.pipeline_days}日 ≦ 航空便判断${item.air_threshold_days}日。`
                                  + `船便（${item.sea_lead_days}日）が届くまでに足りない分です`
                                : `残${item.pipeline_days}日。航空便判断（${item.air_threshold_days}日）より長いので船便だけです`}
                              onChange={e => setAirOverrides(p => ({
                                ...p, [item.product_id]: e.target.value }))}
                              style={{
                                width: 56,
                                borderColor: airOf(item) > 0 ? '#2563eb' : undefined,
                                color: airOf(item) > 0 ? '#2563eb' : undefined,
                              }}
                            />
                          )}
                          {/* 左が船便か合計かを迷って数を取り違えないよう、
                              航空便を入れたら内訳と合計をその場で出す（楽天と同じ） */}
                          {airOf(item) > 0 && (
                            <div style={{ fontSize: 11, color: '#1d4ed8', marginTop: 3, whiteSpace: 'nowrap' }}>
                              船{Number(item.qty) || 0} ＋ 空{airOf(item)} ＝ 計{totalOf(item)}
                            </div>
                          )}
                        </td>
                        <td style={{ textAlign: 'center', whiteSpace: 'nowrap' }}>
                          <div style={{ display: 'flex', alignItems: 'center',
                            gap: 6, justifyContent: 'center' }}>
                            {justOrdered.has(item.product_id) ? (
                              <span style={{ color: '#16a34a', fontWeight: 700, fontSize: 12 }}>✓ 発注済</span>
                            ) : (
                              <button
                                className="btn btn-primary"
                                style={{ padding: '4px 12px', fontSize: 12 }}
                                disabled={ordering === item.product_id || totalOf(item) <= 0}
                                onClick={() => recordOrder(item)}
                              >
                                {ordering === item.product_id ? '...' : '発注'}
                              </button>
                            )}
                            <input type="checkbox"
                              checked={isChecked}
                              title="チェックした行がまとめての発注・Excelの対象になります"
                              onChange={() => toggleSelect(item.product_id)}
                              style={{ width: 16, height: 16, cursor: 'pointer' }} />
                            <button type="button" onClick={() => toggleNoAuto(item)}
                              title={item.no_auto_check
                                ? '「今後✔しない」を外す（次から自動で✔が付きます）'
                                : '今後この商品に自動で✔を付けない（廃盤予定など）。保存されます'}
                              style={{ border: 'none', background: 'none', cursor: 'pointer',
                                fontSize: 13, padding: 0,
                                opacity: item.no_auto_check ? 1 : 0.25 }}>🚫</button>
                          </div>
                          {item.skip_reason === 'loss' && (
                            <div style={{ fontSize: 11, color: '#b91c1c', fontWeight: 700 }}
                              title="商品利益（広告費・保管料込み。Vine・ブランド割引は別）がマイナスなので自動の✔を外しました">
                              赤字 −¥{Math.abs(item.profit_check.profit).toLocaleString('ja-JP')}
                              （{item.profit_check.days}日）
                            </div>
                          )}
                          {lotShort[item.product_id] && (
                            <div style={{ fontSize: 11, fontWeight: 700,
                              color: lotShort[item.product_id].auto ? '#b91c1c' : '#b45309' }}
                              title={item.order_lot_each
                                ? 'この行だけで最小ロットと比べています（色ごと）'
                                : '同じ仕入れ先ページの✔の行を合計して比べています'}>
                              ⚠ロット{lotShort[item.product_id].lot}まで あと{lotShort[item.product_id].short}個
                            </div>
                          )}
                          {item.skip_reason === 'never' && (
                            <div style={{ fontSize: 11, color: '#64748b' }}>🚫 今後✔しない</div>
                          )}
                        </td>
                      </tr>
                      )
                    })}
                  </tbody>
                  <tfoot>
                    <tr>
                      {/* 合計行は「発注数」列に数を出す。前10列＋発注数＋航空便＋発注で計13列 */}
                      <td colSpan={10} style={{ textAlign: 'right', fontWeight: 700, paddingTop: 12 }}>
                        選択中
                      </td>
                      <td style={{ textAlign: 'right', fontWeight: 700 }}>
                        {selectedItems.reduce((s, i) => s + totalOf(i), 0)} 個
                      </td>
                      <td style={{ textAlign: 'center', fontWeight: 700, color: '#2563eb' }}>
                        {selectedItems.reduce((s, i) => s + airOf(i), 0) || ''}
                      </td>
                      <td></td>
                    </tr>
                  </tfoot>
                </table>
              </div>
            </div>
          )}

          {!isLoading && jobStatus === 'done' && items.length === 0 && (
            <div className="card empty-state">
              <div style={{ fontSize: 40 }}>{search ? '🔍' : '✅'}</div>
              <p>
                {search
                  ? '検索条件に一致する商品はありません。'
                  : onlyRecommended
                  ? '現在、発注が必要な商品はありません。'
                  : '商品がありません。'}
              </p>
            </div>
          )}

          {!isLoading && jobStatus === 'done' && (
            <div style={{ fontSize: 12, color: '#999', marginTop: 8 }}>
              ※ <span style={{ color: '#ea580c', fontWeight: 700 }}>オレンジ行</span> = 推奨発注数が1以上 → 発注タイミング。
              発注数が出た商品には自動で✔が付きます。赤字の商品、「🚫 今後✔しない」の商品、
              最小ロット（同じ仕入れ先ページの✔の合計）に届かない商品は✔を付けません（手で付ければ発注できます）
            </div>
          )}
        </>
      )}

      {tab === 'history' && (
        <>
        <div className="card" style={{ marginBottom: 16 }}>
          <p style={{ marginBottom: 12, color: '#555', fontSize: 13 }}>
            FBAへの発送実績と照合し、すでに納品済みとみられる発注を探します。<br />
            納品済みにすると発注管理の「発注済」から外れ、在庫の二重計上がなくなります。<br />
            <b>数がぴったり合うものは1日1回、自動で納品済みになります。</b>
            ここに残るのは、納品数が発注数に足りない行（欠品・破損の可能性）です。
          </p>
          <button className="btn btn-secondary" onClick={checkDelivered} disabled={checking}>
            {checking ? '確認中...' : '🔍 納品済みの発注を確認'}
          </button>
          {error && <p className="error-msg">{error}</p>}

          {candidates && candidates.candidates.length === 0 && (
            <p style={{ marginTop: 12, color: '#666', fontSize: 13 }}>
              納品プランと一致する発注はありませんでした。
            </p>
          )}

          {candidates && candidates.candidates.length > 0 && (
            <div style={{ marginTop: 14 }}>
              <div style={{ fontWeight: 700, marginBottom: 8 }}>
                納品済みとみられる発注（{candidates.candidates.length}件）
              </div>
              <table style={{ fontSize: 13 }}>
                <thead>
                  <tr>
                    <th style={{ width: 36 }}></th>
                    <th>SKU</th>
                    <th>発注日</th>
                    <th style={{ textAlign: 'right' }}>発注数</th>
                    <th style={{ textAlign: 'right' }}>充当数</th>
                    <th>対応する納品</th>
                    <th>判定</th>
                  </tr>
                </thead>
                <tbody>
                  {candidates.candidates.map(c => (
                    <tr key={c.id} style={{ background: pickedIds.has(c.id) ? '#eff6ff' : undefined }}>
                      <td style={{ textAlign: 'center' }}>
                        <input type="checkbox"
                          checked={pickedIds.has(c.id)}
                          onChange={() => setPickedIds(prev => {
                            const next = new Set(prev)
                            next.has(c.id) ? next.delete(c.id) : next.add(c.id)
                            return next
                          })}
                        />
                      </td>
                      <td style={{ fontFamily: 'monospace', fontSize: 12 }}>{c.sku}</td>
                      <td style={{ fontSize: 12, color: '#666' }}>{(c.ordered_at || '').slice(0, 10)}</td>
                      <td style={{ textAlign: 'right' }}>{c.qty}</td>
                      <td style={{ textAlign: 'right', fontWeight: 600 }}>{c.covered_qty}</td>
                      <td style={{ fontSize: 12, color: '#666' }}>
                        {(c.shipments || []).map((s, i) => (
                          <div key={i}>
                            {s.date} {s.qty}個
                            {s.received >= s.shipment_qty
                              ? <span style={{ color: '#16a34a', marginLeft: 4 }}>受領済</span>
                              : <span style={{ color: '#ea580c', marginLeft: 4 }}>受領待ち</span>}
                          </div>
                        ))}
                      </td>
                      <td style={{ fontSize: 12 }}>
                        {c.full_match
                          ? <span style={{ color: '#16a34a', fontWeight: 700 }}>一致</span>
                          : <span style={{ color: '#ea580c', fontWeight: 700 }}>一部のみ（{c.covered_qty}/{c.qty}）</span>}
                      </td>
                    </tr>
                  ))}
                </tbody>
              </table>

              <div style={{ marginTop: 8, fontSize: 12, color: '#888' }}>
                ※ {candidates.match_since} 以降の納品のみを対象に、古い発注から順に割り当てています。<br />
                ※ <span style={{ color: '#ea580c' }}>受領待ち</span>はFBAへ発送済みですがAmazon側の受領がまだの分です。
                発注済から外すと、受領されるまでの間はどちらにも計上されません。
              </div>

              <div style={{ marginTop: 12 }}>
                <button className="btn btn-primary" onClick={markShipped} disabled={marking || pickedIds.size === 0}>
                  {marking ? '記録中...' : `チェックした${pickedIds.size}件を納品済みにする`}
                </button>
                <span style={{ marginLeft: 10, fontSize: 12, color: '#888' }}>
                  発注済みリストからは消えず、発注数の集計から外れます
                </span>
              </div>
            </div>
          )}
        </div>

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
                    <th>発注日時</th>
                    <th>SKU</th>
                    <th>商品名</th>
                    <th>色/サイズ</th>
                    <th>発注数</th>
                    <th>単価(円)</th>
                    <th>小計(円)</th>
                    <th>状態</th>
                    <th>仕入URL</th>
                    <th></th>
                  </tr>
                </thead>
                <tbody>
                  {history.map(row => (
                    <tr key={row.id} style={{ opacity: row.status === 'shipped' ? 0.55 : 1 }}>
                      <td style={{ fontSize: 12, whiteSpace: 'nowrap', color: '#666' }}>
                        {new Date(row.ordered_at).toLocaleString('ja-JP', { month: '2-digit', day: '2-digit', hour: '2-digit', minute: '2-digit' })}
                        {/* どこから・誰のログインで頼んだか。二重発注の原因を追えるように */}
                        {row.placed_via && (
                          <div style={{ fontSize: 10, color: '#94a3b8' }}>
                            {row.placed_via}
                            {{ owner: '・社長', contractor: '・外注', service: '・自動' }[row.placed_by] || ''}
                          </div>
                        )}
                      </td>
                      <td style={{ fontFamily: 'monospace', fontSize: 12 }}>{row.sku}</td>
                      <td style={{ maxWidth: 200, overflow: 'hidden', textOverflow: 'ellipsis', whiteSpace: 'nowrap' }} title={row.name}>{shortName(row.name)}</td>
                      <td style={{ fontSize: 12, color: '#666' }}>{[row.color, row.size].filter(Boolean).join(' / ')}</td>
                      {/* 数え間違いや、仕入先が数を変えてきたときに直せるように。
                          直すのはこちらの記録だけで、仕入先への注文は変わらない */}
                      <td style={{ textAlign: 'right' }}>
                        <input type="number" min="1" defaultValue={row.qty}
                          title="発注数を直す（この記録だけ。仕入先への注文は変わりません）"
                          onKeyDown={e => { if (e.key === 'Enter') e.currentTarget.blur() }}
                          onBlur={e => {
                            const v = Number(e.target.value) || 0
                            if (v === row.qty) return
                            if (v <= 0) { e.target.value = row.qty; return }
                            updateHistoryQty.mutate({ id: row.id, qty: v })
                          }}
                          style={{ width: 70, textAlign: 'right', padding: '2px 5px',
                            fontSize: 13, fontWeight: 600 }} />
                      </td>
                      {/* 単価を整数に丸めると、単価×数量が小計と合わなくなる。
                          7335.9円を7336と出すと50個で5円ずれ、「小計がおかしい」
                          と見える。小計が実額なので、単価のほうを小数まで出す */}
                      {/* 発注数は販売単位、単価は1個あたり。入数を掛けないと
                          金額が入数のぶん少なく出る（2個セット50セットが
                          50個ぶんの金額になっていた） */}
                      <td style={{ textAlign: 'right' }}
                        title={`${row.price} 元/個 × ${row.set_size || 1}個 × ${exchangeRate} 円/元`}>
                        {(() => {
                          const y = Math.round(row.price * (row.set_size || 1) * exchangeRate * 10) / 10
                          return Number.isInteger(y) ? y : y.toFixed(1)
                        })()}
                        {(row.set_size || 1) > 1 && (
                          <div style={{ fontSize: 10, color: '#64748b' }}>1セット{row.set_size}個</div>
                        )}
                      </td>
                      <td style={{ textAlign: 'right', fontWeight: 600 }}>{Math.round(row.qty * row.price * (row.set_size || 1) * exchangeRate)}</td>
                      <td style={{ whiteSpace: 'nowrap', fontSize: 12 }}>
                        {row.status === 'shipped' ? (
                          <span style={{ color: '#16a34a', fontWeight: 700 }} title="発注数の集計から外れています">✓ 納品済</span>
                        ) : (
                          <span style={{ color: '#888' }}>未納品</span>
                        )}
                      </td>
                      <td>
                        {row.buy_url && (
                          <a href={row.buy_url} target="_blank" rel="noreferrer" style={{ color: '#e94560', fontSize: 12 }}>リンク</a>
                        )}
                      </td>
                      <td style={{ whiteSpace: 'nowrap' }}>
                        <button
                          className="btn btn-sm"
                          style={{ background: '#fee2e2', color: '#991b1b', whiteSpace: 'nowrap' }}
                          onClick={() => {
                            if (confirm(`${row.sku} ${row.qty}個 の発注記録を削除します。\n\n`
                              + '発注をキャンセルした、誤って記録した場合に使ってください。\n'
                              + '入荷して納品が済んだ場合は、削除せず「納品済」にしてください。\n'
                              + '（履歴が残り、何がいつ入ったかを後から追えます）\n\n'
                              + '削除すると元に戻せません。よろしいですか？'))
                              deleteHistory.mutate(row.id)
                          }}
                        >削除</button>
                      </td>
                    </tr>
                  ))}
                </tbody>
                <tfoot>
                  <tr>
                    <td colSpan={6} style={{ textAlign: 'right', fontWeight: 700, paddingTop: 12 }}>合計</td>
                    <td style={{ textAlign: 'right', fontWeight: 700 }}>
                      {Math.round(history.reduce((s, r) => s + r.qty * r.price * (r.set_size || 1), 0) * exchangeRate)} 円
                    </td>
                    <td></td>
                    <td></td>
                    <td></td>
                  </tr>
                </tfoot>
              </table>
            </div>
          )}
        </div>
        </>
      )}

      {/* タオタロウへ直接発注する確認画面。閉じるまで何も送らない */}
      {taotaroItems && (
        <TaotaroOrderModal
          items={taotaroItems}
          onClose={() => setTaotaroItems(null)}
          onDone={handleTaotaroDone}
        />
      )}
    </div>
  )
}
