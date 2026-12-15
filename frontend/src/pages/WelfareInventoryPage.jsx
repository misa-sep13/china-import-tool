import { Fragment, useEffect, useMemo, useRef, useState } from 'react'
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import api, { mediaUrl } from '../api/client'
import WelfarePackingAdmin from '../components/WelfarePackingAdmin'
import { matchesQuery as hit } from '../searchUtil'
import { arrivalLabel } from '../welfareReceipts'

const fmtDate = (v) => {
  if (!v) return '-'
  try { return new Date(v).toLocaleString('ja-JP') } catch { return '-' }
}

// 取り込んだ日（登録日時）をM/Dで返す。シート名から日付が取れないときのタブ名に使う。
const fmtImportDate = (row) => {
  const ts = row.created_at || row.updated_at
  if (!ts) return ''
  const d = new Date(ts)
  if (Number.isNaN(d.getTime())) return ''
  return `${d.getMonth() + 1}/${d.getDate()}`
}

const fmtWorkDate = (row) => {
  const sheet = String(row.source_sheet || '').trim()
  if (/^\d{2}$/.test(sheet)) return `${Number(sheet.slice(0, 1))}/${Number(sheet.slice(1))}`
  if (/^\d{3}$/.test(sheet)) return `${Number(sheet.slice(0, 1))}/${Number(sheet.slice(1))}`
  if (/^\d{4}$/.test(sheet)) return `${Number(sheet.slice(0, 2))}/${Number(sheet.slice(2))}`
  const mixed = sheet.match(/^(\d{1,2})[/-](\d{1,2})(.*)$/)
  // 「71/3983に同梱でお願いします。」のような配送依頼Noを日付と読んで
  // しまい、おかしなタブが増えていた。月日として有り得る値のときだけ使う
  if (mixed && Number(mixed[1]) >= 1 && Number(mixed[1]) <= 12
      && Number(mixed[2]) >= 1 && Number(mixed[2]) <= 31) {
    return `${Number(mixed[1])}/${Number(mixed[2])}${mixed[3] || ''}`
  }
  const dotted = sheet.match(/^(\d{1,2})・(\d{1,2})(.*)$/)
  if (dotted) return sheet
  const compact = sheet.match(/^(\d{3,4})(.+)$/)
  if (compact) {
    const d = compact[1]
    const month = d.length === 3 ? Number(d.slice(0, 1)) : Number(d.slice(0, 2))
    const day = d.length === 3 ? Number(d.slice(1)) : Number(d.slice(2))
    // 「723360に同梱してください」を「72/3360に同梱してください」と読んで
    // 別のタブを作っていた。月日として有り得る値のときだけ使う
    if (month >= 1 && month <= 12 && day >= 1 && day <= 31) {
      return `${month}/${day}${compact[2]}`
    }
  }
  // シート名が日付として読めない場合（例: 物流面单）は取り込んだ日をタブ名にする
  return fmtImportDate(row) || sheet || row.order_date || '-'
}

// タブは「月/日」だけで束ねていたため、別の取り込みが同じ月日になると
// 混ざっていた（昨年のシート名「1117」と、今日の便の取り込み日「11/17」が合流し、
// 今日入っていない31行が今日のタブに出ていた）。
// 取り込み元（source_file）までキーに含めて、別の荷受けは別タブにする
const workGroupKey = (row) => `${fmtWorkDate(row)}\u0000${row.source_file || ''}`

// 同じ月日のタブが並ぶとどちらが今日のものか分からないので、
// 今年でないものには年を添える
const workTabYear = (rows) => {
  const years = rows
    .map(r => Number(String(r.order_date || '').slice(0, 4)))
    .filter(y => y >= 2000)
  if (!years.length) return null
  const count = new Map()
  years.forEach(y => count.set(y, (count.get(y) || 0) + 1))
  return [...count.entries()].sort((a, b) => b[1] - a[1])[0][0]
}

const workDateSortValue = (date) => {
  const s = String(date || '')
  const today = new Date()
  const currentYear = today.getFullYear()
  const currentMonthDay = (today.getMonth() + 1) * 100 + today.getDate()
  const withDate = s.match(/^(\d{4})[-/](\d{1,2})[-/](\d{1,2})/)
  if (withDate) return Number(withDate[1]) * 10000 + Number(withDate[2]) * 100 + Number(withDate[3])
  const monthDay = s.match(/^(\d{1,2})[\/・](\d{1,2})/)
  if (monthDay) {
    const value = Number(monthDay[1]) * 100 + Number(monthDay[2])
    const year = value > currentMonthDay ? currentYear - 1 : currentYear
    return year * 10000 + value
  }
  return -1
}

// 画面の「残」は個数で書く（すぐ左の入荷数と並べて見るため）。
// 保存も個数で送り、セット数（◯個で1）への割り算はサーバーに任せる。
// 以前はここがセット数だったので、4個で1のタオルに「50」と入れると
// 50セット＝200個として在庫化されていた
const workRemainingUnits = (row) =>
  row.remaining_units ?? ((row.remaining_qty ?? 0) * (row.unit_per_set || 1))

const WORK_INSTRUCTION_OPTIONS = ['作業保管', '保管', '戻し', '一部戻し']

// 「⑨個戻し」の⑨を読む。数字が入っていれば一部戻し
const returnQtyOf = (v) => {
  const m = String(v || '').match(/(\d+)\s*個?\s*戻し/)
  return m ? Number(m[1]) : null
}
const isPartialReturn = (v) => returnQtyOf(v) != null

// 「全量こちらに戻す」指示か。戻しの行も残には返す個数を入れたままにするため、
// 在庫へ入れるかどうかは残ではなく指示で判定する（backendの_is_full_returnと同じ規則）。
// 「戻し」=在庫化しない / 「作業後戻し」=作業するので在庫化 / 「30戻し」=一部戻しなので残を在庫化
const isFullReturn = (instruction) => {
  const s = String(instruction || '').trim()
  if (!s.includes('戻し')) return false
  if (s.includes('作業')) return false
  if (/\d/.test(s)) return false
  return true
}
const DELETE_UNDO_MS = 8000
const JA_SORT_OPTIONS = { numeric: true, sensitivity: 'base' }

const workDisplayName = (row) => String(row.name_jp || row.source_product_name || row.sku || '').trim()

const compareWorkInstructions = (a, b) => {
  const name = workDisplayName(a).localeCompare(workDisplayName(b), 'ja', JA_SORT_OPTIONS)
  if (name) return name

  const specA = String(a.color || a.supplier_spec || '').trim()
  const specB = String(b.color || b.supplier_spec || '').trim()
  const spec = specA.localeCompare(specB, 'ja', JA_SORT_OPTIONS)
  if (spec) return spec

  const size = String(a.size || '').trim().localeCompare(String(b.size || '').trim(), 'ja', JA_SORT_OPTIONS)
  if (size) return size

  return (b.id || 0) - (a.id || 0)
}

const instructionCellStyle = (value) => {
  const v = String(value || '')
  if (v.includes('作業保管')) return { background: '#dbeafe' }
  if (v.includes('戻し')) return { background: '#fef3c7' }
  return { background: '#fff' }
}

// 追跡の色。「配達完了」と「配達中」はどちらも手元に来ている状態なので同じ色。
// それ以外は今までどおり控えめな灰色にする
const traceColor = (text) => {
  const t = String(text || '')
  if (t.includes('配達完了') || t.includes('配達中')) return '#15803d'
  return '#64748b'
}

const imageThumb = (src) => (
  src ? <img src={src} alt="" style={{ width: 42, height: 42, objectFit: 'cover', borderRadius: 4, display: 'block' }} /> : '-'
)

export default function WelfareInventoryPage() {
  const qc = useQueryClient()
  const fileRef = useRef(null)
  const deleteTimersRef = useRef(new Map())
  const pendingWorkDeleteRowsRef = useRef(new Map())
  const [search, setSearch] = useState('')
  const [activeTab, setActiveTab] = useState('inventory')
  const [importResult, setImportResult] = useState(null)
  const [editing, setEditing] = useState(null)
  const [withdrawing, setWithdrawing] = useState(null)
  const [withdrawQty, setWithdrawQty] = useState(1)
  const [withdrawNote, setWithdrawNote] = useState('')
  const [inventoryDrafts, setInventoryDrafts] = useState({})
  const [remainingDrafts, setRemainingDrafts] = useState({})
  const [workDrafts, setWorkDrafts] = useState({})
  const [checkedWorkIds, setCheckedWorkIds] = useState(new Set())
  const [activeWorkDate, setActiveWorkDate] = useState('')
  const [pendingWorkDeletes, setPendingWorkDeletes] = useState([])
  const [committingWorkDeleteIds, setCommittingWorkDeleteIds] = useState([])
  const [inventorySort, setInventorySort] = useState('sku')

  // 未照合行からの新規マスタ登録（レビューキャンペーン品等の販促品用）
  const [regRow, setRegRow] = useState(null)
  const [regForm, setRegForm] = useState({ sku: '', name: '', is_promo: true })
  const [registering, setRegistering] = useState(false)
  const [registeredKeys, setRegisteredKeys] = useState(new Set())

  function openRegister(i, item) {
    setRegRow(i)
    setRegForm({ sku: '', name: item.name_cn || '', is_promo: true })
  }

  async function handleRegisterWelfare(item, i) {
    if (!regForm.sku.trim()) { alert('SKUを入力してください'); return }
    setRegistering(true)
    try {
      await api.post('/rakuten/products', {
        sku: regForm.sku.trim(),
        name: regForm.name.trim() || item.name_cn,
        buy_url: item.buy_url || '',
        supplier_spec: item.supplier_spec || '',
        is_promo: regForm.is_promo,
      })
      // 登録済みマスタとbuy_urlで再照合し、この行（既存の未照合レコード）に
      // そのままSKUを埋める。再取込は不要（重複行を作らないため）。
      await api.post('/welfare/work-instructions/backfill-products')
      setRegisteredKeys(prev => new Set(prev).add(i))
      setRegRow(null)
      qc.invalidateQueries(['rakuten-products'])
      qc.invalidateQueries(['welfare-work-instructions'])
    } catch (e) {
      alert('登録エラー: ' + (e.response?.data?.detail || e.message))
    } finally {
      setRegistering(false)
    }
  }

  const getInventoryDraftValue = (item, draft = {}) => ({
    name_jp: draft.name_jp ?? item.name_jp ?? '',
  })

  const updateInventoryDraft = (item, patch) => {
    setInventoryDrafts(prev => {
      const current = getInventoryDraftValue(item, prev[item.id] || {})
      return { ...prev, [item.id]: { ...current, ...patch } }
    })
  }

  const getWorkDraftValue = (row, draft = {}) => {
    // name_jp（商品名）は空文字と未設定を区別しない。
    // 以前は ?? だけで繋いでいたため、一度でも空文字で保存されると
    // 以後ずっと「空文字が入っている」扱いになりsource_product_nameへフォールバックできず、
    // 指示だけを変更しても商品名欄が空になってしまっていた。
    const fallbackName = row.name_jp || row.source_product_name || ''
    return {
      name_jp: draft.name_jp ?? (row.name_jp || ''),
      source_product_name: draft.source_product_name ?? fallbackName,
      instruction: draft.instruction ?? row.instruction ?? '',
      remaining_units: draft.remaining_units ?? workRemainingUnits(row),
      note: draft.note ?? row.note ?? '',
    }
  }

  const updateWorkDraft = (row, patch) => {
    setWorkDrafts(prev => {
      const current = getWorkDraftValue(row, prev[row.id] || {})
      return { ...prev, [row.id]: { ...current, ...patch } }
    })
  }

  const { data: rawItems = [], isLoading } = useQuery({
    // 絞り込みはサーバーに投げない。1文字打つたびに全件を取り直すことになり、
    // 荷受け661KB＋在庫85KBが毎回流れていた（Supabaseの無料枠を使い切った原因のひとつ）。
    // どちらも全件が手元にあるので、絞り込みはここで行う
    queryKey: ['welfare-inventory'],
    queryFn: () => api.get('/welfare/inventory').then(r => r.data),
  })

  const items = useMemo(() => {
    const list = rawItems.filter(r =>
      hit(search, [r.sku, r.name_jp, r.name_cn, r.supplier_spec]))
    if (inventorySort === 'sku') {
      return [...list].sort((a, b) => (a.sku || '').localeCompare(b.sku || '', 'ja', JA_SORT_OPTIONS))
    }
    return list
  }, [rawItems, inventorySort, search])

  const { data: movements = [] } = useQuery({
    queryKey: ['welfare-movements'],
    queryFn: () => api.get('/welfare/movements').then(r => r.data),
  })

  const { data: workInstructions = [], isLoading: workLoading } = useQuery({
    queryKey: ['welfare-work-instructions'],
    queryFn: () => api.get('/welfare/work-instructions').then(r => r.data),
  })

  const pendingWorkDeleteIds = useMemo(
    () => new Set([...pendingWorkDeletes.map(item => item.id), ...committingWorkDeleteIds]),
    [committingWorkDeleteIds, pendingWorkDeletes]
  )

  const activeWorkInstructions = useMemo(
    () => workInstructions.filter(row =>
      !pendingWorkDeleteIds.has(row.id)
      && hit(search, [row.sku, row.name_jp, row.source_product_name,
                      row.color, row.size, row.supplier_spec, row.source_order_no])),
    [pendingWorkDeleteIds, workInstructions, search]
  )

  const workDateTabs = useMemo(() => {
    const groups = new Map()
    activeWorkInstructions.forEach(row => {
      const key = workGroupKey(row)
      if (!groups.has(key)) groups.set(key, { date: fmtWorkDate(row), rows: [], maxCreatedAt: '' })
      const g = groups.get(key)
      g.rows.push(row)
      const ts = row.created_at || ''
      if (ts > g.maxCreatedAt) g.maxCreatedAt = ts
    })
    const thisYear = new Date().getFullYear()
    return Array.from(groups, ([key, { date, rows, maxCreatedAt }]) => {
      const year = workTabYear(rows)
      return {
        key,
        date,
        label: year && year !== thisYear ? `${date}（${year}年）` : date,
        count: rows.length,
        maxCreatedAt,
      }
    }).sort((a, b) => {
      if (a.maxCreatedAt && b.maxCreatedAt) return b.maxCreatedAt.localeCompare(a.maxCreatedAt)
      return workDateSortValue(b.date) - workDateSortValue(a.date)
    })
  }, [activeWorkInstructions])

  const visibleWorkInstructions = useMemo(
    () => {
      const rows = activeWorkDate
        ? activeWorkInstructions.filter(row => workGroupKey(row) === activeWorkDate)
        : activeWorkInstructions
      return [...rows].sort(compareWorkInstructions)
    },
    [activeWorkDate, activeWorkInstructions]
  )

  useEffect(() => {
    if (activeTab !== 'work') return
    if (workDateTabs.length === 0) {
      if (activeWorkDate) setActiveWorkDate('')
      return
    }
    if (!activeWorkDate || !workDateTabs.some(tab => tab.key === activeWorkDate)) {
      setActiveWorkDate(workDateTabs[0].key)
    }
  }, [activeTab, activeWorkDate, workDateTabs])

  // タオタロウのAPIから直接取り込む。Excelを介さないので、
  // out_id（自社の管理番号）がそのまま使え、便も配送依頼IDで一意に決まる
  const [sendOrders, setSendOrders] = useState(null)
  const [loadingSendOrders, setLoadingSendOrders] = useState(false)

  const loadSendOrders = async () => {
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

  const taotaroImport = useMutation({
    mutationFn: (sid) => api.post('/welfare/import-taotaro', { sid }).then(r => r.data),
    onSuccess: async (data) => {
      setImportResult(data)
      await Promise.all([
        qc.invalidateQueries({ queryKey: ['welfare-inventory'] }),
        qc.invalidateQueries({ queryKey: ['welfare-movements'] }),
        qc.invalidateQueries({ queryKey: ['welfare-work-instructions'] }),
      ])
      setActiveWorkDate('')
      setSendOrders(null)
    },
    onError: (e) => alert('取り込めませんでした: ' + (e.response?.data?.detail || e.message)),
  })

  const importMutation = useMutation({
    mutationFn: async (files) => {
      const combined = { imported: 0, work_imported: 0, unmatched: 0, imported_items: [], skipped_items: [], unmatched_items: [], file_count: files.length }
      for (const file of files) {
        const fd = new FormData()
        fd.append('file', file)
        const data = await api.post('/welfare/import-excel', fd, { headers: { 'Content-Type': 'multipart/form-data' } }).then(r => r.data)
        combined.imported += data.imported || 0
        combined.work_imported += data.work_imported || 0
        combined.unmatched += data.unmatched || 0
        if (data.imported_items) combined.imported_items.push(...data.imported_items)
        if (data.skipped_items) combined.skipped_items.push(...data.skipped_items)
        if (data.unmatched_items) combined.unmatched_items.push(...data.unmatched_items)
      }
      return combined
    },
    onSuccess: async (data) => {
      setImportResult(data)
      // 取り込み直後は常に最新日のタブを開く。
      // 選択を空にするのは「再取得が終わったあと」でなければならない。
      // 先に空にすると、まだ古い一覧が入っている状態でタブ選択が走り、
      // 前回と同じ日付が選び直されて居座ってしまう（実際に起きた）。
      await Promise.all([
        qc.invalidateQueries({ queryKey: ['welfare-inventory'] }),
        qc.invalidateQueries({ queryKey: ['welfare-movements'] }),
        qc.invalidateQueries({ queryKey: ['welfare-work-instructions'] }),
      ])
      setActiveWorkDate('')
    },
  })

  const saveMutation = useMutation({
    mutationFn: ({ id, payload }) => api.patch(`/welfare/inventory/${id}`, payload).then(r => r.data),
    onSuccess: () => {
      setEditing(null)
      qc.invalidateQueries(['welfare-inventory'])
    },
  })

  const inventoryNameSaveMutation = useMutation({
    mutationFn: ({ id, payload }) => api.patch(`/welfare/inventory/${id}`, payload).then(r => r.data),
    onSuccess: (data, vars) => {
      // 荷受け側と同じく、再取得の間に入力が巻き戻って見えるのを防ぐためキャッシュを直接更新する
      if (data && data.id != null) {
        qc.setQueriesData({ queryKey: ['welfare-inventory'] }, old => {
          if (!Array.isArray(old)) return old
          return old.map(row => (row.id === data.id ? { ...row, ...data } : row))
        })
      }
      setInventoryDrafts(prev => {
        const current = prev[vars.id]
        if (current && current.name_jp !== vars.payload.name_jp) return prev
        const next = { ...prev }
        delete next[vars.id]
        return next
      })
    },
  })

  const withdrawMutation = useMutation({
    mutationFn: ({ id, qty, note }) => api.post(`/welfare/inventory/${id}/withdraw`, { qty, note }).then(r => r.data),
    onSuccess: () => {
      setWithdrawing(null)
      setWithdrawQty(1)
      setWithdrawNote('')
      qc.invalidateQueries(['welfare-inventory'])
      qc.invalidateQueries(['welfare-movements'])
    },
  })

  const workSaveMutation = useMutation({
    mutationFn: ({ id, payload }) => api.patch(`/welfare/work-instructions/${id}`, payload).then(r => r.data),
    onSuccess: (data, vars) => {
      // 保存後にinvalidateすると、全行の画像(base64)を含む巨大なリストを再取得する間だけ
      // 入力値が古い値へ巻き戻り「入力が消えた」ように見えるため、
      // サーバーが返した更新後の行でキャッシュを直接差し替える。
      if (data && data.id != null) {
        qc.setQueriesData({ queryKey: ['welfare-work-instructions'] }, old => {
          if (!Array.isArray(old)) return old
          return old.map(row => (row.id === data.id ? { ...row, ...data } : row))
        })
      }
      setWorkDrafts(prev => {
        const current = prev[vars.id]
        if (
          current &&
          (current.name_jp !== vars.payload.name_jp ||
            current.source_product_name !== vars.payload.source_product_name ||
            current.instruction !== vars.payload.instruction ||
            current.remaining_units !== vars.payload.remaining_units ||
            current.note !== vars.payload.note)
        ) {
          return prev
        }
        const next = { ...prev }
        delete next[vars.id]
        return next
      })
    },
  })

  const [reflectResult, setReflectResult] = useState(null)

  const reflectMutation = useMutation({
    mutationFn: (ids) => api.post('/welfare/work-instructions/reflect', ids ? { ids } : {}).then(r => r.data),
    onSuccess: (data) => {
      setReflectResult(data)
      qc.invalidateQueries(['welfare-work-instructions'])
      qc.invalidateQueries(['welfare-inventory'])
      qc.invalidateQueries(['welfare-movements'])
    },
    onError: (err) => {
      setReflectResult({ error: err.response?.data?.detail || '反映でエラーが発生しました' })
    },
  })

  const workDeleteMutation = useMutation({
    mutationFn: (id) => api.delete(`/welfare/work-instructions/${id}`).then(r => r.data),
    onSuccess: (_data, id) => {
      pendingWorkDeleteRowsRef.current.delete(id)
      setPendingWorkDeletes(prev => prev.filter(item => item.id !== id))
      setCommittingWorkDeleteIds(prev => prev.filter(itemId => itemId !== id))
      setWorkDrafts(prev => {
        const next = { ...prev }
        delete next[id]
        return next
      })
      qc.invalidateQueries(['welfare-work-instructions'])
    },
    onError: (_error, id) => {
      pendingWorkDeleteRowsRef.current.delete(id)
      setPendingWorkDeletes(prev => prev.filter(item => item.id !== id))
      setCommittingWorkDeleteIds(prev => prev.filter(itemId => itemId !== id))
      qc.invalidateQueries(['welfare-work-instructions'])
    },
  })

  const removeWorkInstructionFromCache = (id) => {
    qc.setQueriesData({ queryKey: ['welfare-work-instructions'] }, old => {
      if (!Array.isArray(old)) return old
      return old.filter(row => row.id !== id)
    })
  }

  const handleWorkDelete = (row) => {
    if (deleteTimersRef.current.has(row.id) || pendingWorkDeleteRowsRef.current.has(row.id)) return
    pendingWorkDeleteRowsRef.current.set(row.id, row)
    setPendingWorkDeletes(prev => [{ id: row.id, row }, ...prev.filter(item => item.id !== row.id)])
    setWorkDrafts(prev => {
      const next = { ...prev }
      delete next[row.id]
      return next
    })
    removeWorkInstructionFromCache(row.id)
    const timer = setTimeout(() => {
      deleteTimersRef.current.delete(row.id)
      setCommittingWorkDeleteIds(prev => (prev.includes(row.id) ? prev : [...prev, row.id]))
      setPendingWorkDeletes(prev => prev.filter(item => item.id !== row.id))
      workDeleteMutation.mutate(row.id)
    }, DELETE_UNDO_MS)
    deleteTimersRef.current.set(row.id, timer)
  }

  const undoWorkDelete = (id) => {
    const timer = deleteTimersRef.current.get(id)
    if (timer) clearTimeout(timer)
    deleteTimersRef.current.delete(id)
    pendingWorkDeleteRowsRef.current.delete(id)
    setPendingWorkDeletes(prev => prev.filter(item => item.id !== id))
    setCommittingWorkDeleteIds(prev => prev.filter(itemId => itemId !== id))
    qc.invalidateQueries(['welfare-work-instructions'])
  }

  useEffect(() => {
    return () => {
      deleteTimersRef.current.forEach((timer, id) => {
        clearTimeout(timer)
        api.delete(`/welfare/work-instructions/${id}`).catch(() => {})
      })
      deleteTimersRef.current.clear()
      pendingWorkDeleteRowsRef.current.clear()
    }
  }, [])

  useEffect(() => {
    const timers = []
    Object.entries(inventoryDrafts).forEach(([id, draft]) => {
      const item = items.find(row => String(row.id) === String(id))
      if (!item) return

      const value = getInventoryDraftValue(item, draft)
      const base = getInventoryDraftValue(item)
      if (value.name_jp === base.name_jp) return

      timers.push(setTimeout(() => {
        inventoryNameSaveMutation.mutate({
          id: item.id,
          payload: value,
        })
      }, 800))
    })
    return () => timers.forEach(clearTimeout)
  }, [inventoryDrafts, items])

  useEffect(() => {
    const timers = []
    Object.entries(workDrafts).forEach(([id, draft]) => {
      const row = workInstructions.find(item => String(item.id) === String(id))
      if (!row) return

      const value = getWorkDraftValue(row, draft)
      const base = getWorkDraftValue(row)
      const dirty =
        value.name_jp !== base.name_jp ||
        value.source_product_name !== base.source_product_name ||
        value.instruction !== base.instruction ||
        value.remaining_units !== base.remaining_units ||
        value.note !== base.note

      if (!dirty) return
      timers.push(setTimeout(() => {
        workSaveMutation.mutate({
          id: row.id,
          payload: value,
        })
      }, 800))
    })
    return () => timers.forEach(clearTimeout)
  }, [workDrafts, workInstructions])

  const adjustMutation = useMutation({
    mutationFn: ({ id, remaining_qty }) => api.post(`/welfare/inventory/${id}/adjust`, {
      remaining_qty,
      note: '画面から残量直接修正',
    }).then(r => r.data),
    onSuccess: (_data, vars) => {
      setRemainingDrafts(prev => {
        const next = { ...prev }
        delete next[vars.id]
        return next
      })
      qc.invalidateQueries(['welfare-inventory'])
      qc.invalidateQueries(['welfare-movements'])
    },
  })

  const handleFile = (e) => {
    const files = Array.from(e.target.files || [])
    if (!files.length) return
    setImportResult(null)
    importMutation.mutate(files)
    e.target.value = ''
  }

  const openEdit = (item) => {
    setEditing({ ...item, instruction: item.instruction || '', note: item.note || '' })
  }

  return (
    <div>
      {/* 自社宛の航空便は就労支援さんを経由しない。配送依頼には載るので、
          そのまま入荷処理をすると実在庫とズレる（実際に起きた） */}
      <div style={{ display: 'flex', alignItems: 'center', gap: 12, flexWrap: 'wrap' }}>
        <h1 style={{ margin: 0 }}>就労支援在庫</h1>
        <span style={{
          border: '1px solid #fca5a5', background: '#fef2f2', color: '#b91c1c',
          borderRadius: 6, padding: '4px 10px', fontSize: 13, fontWeight: 700,
        }}>
          ⚠ 自社宛の航空便は入荷処理をしないでください
        </span>
      </div>

      <div className="top-actions">
        <input
          className="search-input-ja"
          style={{ maxWidth: 320 }}
          value={search}
          onChange={e => setSearch(e.target.value)}
          placeholder="SKU・商品名・仕様で検索"
        />
        {/* ふだんはAPIから取り込む。Excelは繋がらないときの控えなので目立たせない */}
        <button className="btn btn-primary" onClick={loadSendOrders} disabled={loadingSendOrders}>
          {loadingSendOrders ? '取得中…' : 'タオタロウから取込'}
        </button>
        <button className="btn btn-secondary" onClick={() => fileRef.current?.click()} disabled={importMutation.isPending}>
          Excel取込
        </button>
        <div style={{ display: 'flex', alignItems: 'center', gap: 6, padding: '8px 12px', borderRadius: 8, background: '#fff', border: '1px solid #e2e8f0', fontSize: 13 }}>
          <span style={{ color: '#64748b' }}>登録商品</span>
          <strong style={{ fontSize: 18 }}>{items.length}</strong>
        </div>
        <input ref={fileRef} type="file" accept=".xlsx,.xls" multiple style={{ display: 'none' }} onChange={handleFile} />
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
            {/* 中身の品名が長いと表が右へ伸びきってしまうので、
                幅を決めて中身だけ折り返す */}
            <table style={{ width: '100%', fontSize: 13,
              borderCollapse: 'collapse', tableLayout: 'fixed' }}>
              <thead><tr style={{ background: '#f8fafc' }}>
                {[['配送依頼No', 180], ['状態', 110], ['中身', 'auto'],
                  ['重量', 70], ['費用(元)', 80], ['更新', 90]]
                  .map(([h, w]) => (
                    <th key={h} style={{ padding: '6px 10px', textAlign: 'left',
                      whiteSpace: 'nowrap',
                      width: w === 'auto' ? undefined : w }}>{h}</th>
                  ))}
              </tr></thead>
              <tbody>
                {sendOrders.map(x => (
                  <tr key={x.sid} style={{ borderBottom: '1px solid #f1f5f9' }}>
                    <td style={{ padding: '6px 10px', wordBreak: 'break-all' }}>
                      {/* 取り込むボタンは右端だと画面の外へ出て押せなかったので、番号の横に置く */}
                      <div style={{ display: 'flex', alignItems: 'center', gap: 8, flexWrap: 'wrap' }}>
                        <button className="btn btn-sm btn-primary" style={{ fontSize: 12 }}
                          disabled={taotaroImport.isPending}
                          onClick={() => taotaroImport.mutate(x.sid)}>取り込む</button>
                        <span>{x.sn || x.sid}</span>
                      </div>
                      {/* 「◯◯に同梱してください」の便。荷物は1つで届くので、
                          どちらを取り込んでも同梱分がまとめて入る */}
                      {x.bundle_with && (
                        <div style={{ fontSize: 11, fontWeight: 700, color: '#7c3aed' }}>
                          📦 {x.bundle_with} に同梱（一緒に取り込まれます）
                        </div>
                      )}
                      {sendOrders.some(y => y.bundle_with === x.sid) && (
                        <div style={{ fontSize: 11, fontWeight: 700, color: '#7c3aed' }}>
                          📦 同梱あり：{sendOrders.filter(y => y.bundle_with === x.sid).map(y => y.sid).join('、')}
                          （一緒に取り込みます）
                        </div>
                      )}
                      {/* 番号と金額だけではどの便か分からないので、
                          いちばん新しい追跡を添える */}
                      {x.latest_trace && (
                        <div style={{ fontSize: 11, fontWeight: 600,
                                      color: traceColor(x.latest_trace.location) }}>
                          {x.latest_trace.location}
                          <span style={{ color: '#94a3b8' }}>
                            {' '}{String(x.latest_trace.time || '').slice(0, 16)}
                          </span>
                        </div>
                      )}
                    </td>
                    <td style={{ padding: '6px 10px' }}>{x.state_label}</td>
                    <td style={{ padding: '6px 10px' }}>
                      {/* 2行で切る。全部はマウスを乗せれば読める */}
                      <div title={(x.titles || []).join('／')}
                        style={{ fontSize: 12, display: '-webkit-box',
                          WebkitLineClamp: 2, WebkitBoxOrient: 'vertical',
                          overflow: 'hidden', wordBreak: 'break-all' }}>
                        {(x.titles || []).join('／')}
                      </div>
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
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        </div>
      )}

      <div style={{ display: 'flex', gap: 8, marginBottom: 16 }}>
        <button
          className={`btn ${activeTab === 'inventory' ? 'btn-primary' : 'btn-secondary'}`}
          onClick={() => setActiveTab('inventory')}
        >
          就労支援在庫
        </button>
        <button
          className={`btn ${activeTab === 'work' ? 'btn-primary' : 'btn-secondary'}`}
          onClick={() => setActiveTab('work')}
        >
          就労支援荷受け
        </button>
        <button
          className={`btn ${activeTab === 'packing' ? 'btn-primary' : 'btn-secondary'}`}
          onClick={() => setActiveTab('packing')}
        >
          再梱包の作業依頼
        </button>
      </div>

      {importResult && (
        <div className="card" style={{ borderLeft: importResult.unmatched ? '4px solid #d97706' : '4px solid #16a34a' }}>
          <div style={{ fontWeight: 600, marginBottom: 8 }}>
            取込完了{importResult.file_count > 1 ? `（${importResult.file_count}ファイル）` : ''}: 就労支援荷受け {importResult.work_imported ?? importResult.imported}行
            {importResult.unmatched > 0 && <span style={{ color: '#d97706' }}> / 未照合 {importResult.unmatched}行</span>}
            {importResult.skipped_items?.length > 0 && <span style={{ color: '#64748b' }}> / 既取込済 {importResult.skipped_items.length}行</span>}
          </div>
          {importResult.bundle?.length > 1 && (
            <div style={{ fontSize: 13, color: '#5b21b6', background: '#f5f3ff', border: '1px solid #ddd6fe',
              borderRadius: 6, padding: '6px 10px', marginBottom: 8 }}>
              📦 同梱の配送依頼もまとめて取り込みました：
              {importResult.bundle.map(b => `${b.sid}（${b.rows}行${b.bundled ? '・同梱分' : ''}）`).join('、')}
            </div>
          )}
          <div style={{ fontSize: 12, color: '#92400e', background: '#fffbeb', border: '1px solid #fcd34d', borderRadius: 6, padding: '6px 10px', marginBottom: 8 }}>
            この時点では就労支援在庫には入っていません。「就労支援荷受け」タブで指示と残を確定してから「就労支援在庫に反映」を押してください。
          </div>

          {importResult.imported_items?.length > 0 && (
            <details open style={{ marginBottom: 8 }}>
              <summary style={{ cursor: 'pointer', color: '#16a34a', fontWeight: 600 }}>取込済み {importResult.imported_items.length}件</summary>
              <table style={{ marginTop: 6, fontSize: 12 }}>
                <thead><tr><th>SKU</th><th>商品名</th><th>数量</th><th>換算</th><th>残量変化</th><th>区分</th></tr></thead>
                <tbody>
                  {importResult.imported_items.map((item, i) => (
                    <tr key={i}>
                      <td style={{ fontWeight: 600 }}>{item.sku}</td>
                      <td>{item.name_jp}</td>
                      <td>{item.units}</td>
                      <td>{item.qty}</td>
                      <td>{item.before_qty} → <b>{item.after_qty}</b></td>
                      <td><span style={{
                        background: item.status === '新規' ? '#dcfce7' : '#e0f2fe',
                        padding: '2px 6px', borderRadius: 4, fontSize: 11, fontWeight: 600,
                        color: item.status === '新規' ? '#166534' : '#1e40af'
                      }}>{item.status}</span></td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </details>
          )}

          {importResult.skipped_items?.length > 0 && (
            <details style={{ marginBottom: 8 }}>
              <summary style={{ cursor: 'pointer', color: '#64748b', fontWeight: 600 }}>既取込済 {importResult.skipped_items.length}件</summary>
              <table style={{ marginTop: 6, fontSize: 12 }}>
                <thead><tr><th>SKU</th><th>商品名</th><th>数量</th><th>換算</th></tr></thead>
                <tbody>
                  {importResult.skipped_items.map((item, i) => (
                    <tr key={i} style={{ color: '#94a3b8' }}>
                      <td>{item.sku}</td>
                      <td>{item.name_jp}</td>
                      <td>{item.units}</td>
                      <td>{item.qty}</td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </details>
          )}

          {importResult.unmatched_items?.length > 0 && (
            <details open style={{ marginBottom: 8 }}>
              <summary style={{ cursor: 'pointer', color: '#d97706', fontWeight: 600 }}>未照合 {importResult.unmatched_items.length}件</summary>
              <div style={{ fontSize: 11, color: '#92400e', margin: '6px 0' }}>
                レビューキャンペーン品など楽天に出品していない商品は、「登録」から販促品としてマスタ登録できます
                （登録すると自動で照合し直すので、ファイルの再取込は不要です。下の「就労支援荷受け」タブに反映されます）。
              </div>
              <table style={{ marginTop: 6, fontSize: 12 }}>
                <thead><tr><th>シート</th><th>商品名</th><th>仕様</th><th>数量</th><th>URL</th><th></th></tr></thead>
                <tbody>
                  {importResult.unmatched_items.map((item, i) => (
                    <Fragment key={i}>
                      <tr>
                        <td>{item.sheet}</td>
                        <td>{item.name_cn}</td>
                        <td>{item.supplier_spec}</td>
                        <td>{item.units}</td>
                        <td>{item.buy_url ? <a href={item.buy_url} target="_blank" rel="noreferrer" style={{ fontSize: 11 }}>URL</a> : '-'}</td>
                        <td>
                          {registeredKeys.has(i) ? (
                            <span style={{ color: '#16a34a', fontWeight: 700 }}>登録済</span>
                          ) : (
                            <button
                              className="btn btn-secondary"
                              style={{ fontSize: 11, padding: '2px 8px' }}
                              onClick={() => openRegister(i, item)}
                            >
                              登録
                            </button>
                          )}
                        </td>
                      </tr>
                      {regRow === i && (
                        <tr>
                          <td colSpan={6} style={{ background: '#fffbeb', padding: 8 }}>
                            <div style={{ display: 'flex', gap: 8, alignItems: 'center', flexWrap: 'wrap' }}>
                              <input
                                placeholder="SKU（例: y99_fish）"
                                value={regForm.sku}
                                onChange={e => setRegForm(p => ({ ...p, sku: e.target.value }))}
                                style={{ fontSize: 12, width: 160 }}
                              />
                              <input
                                placeholder="商品名（日本語）"
                                value={regForm.name}
                                onChange={e => setRegForm(p => ({ ...p, name: e.target.value }))}
                                style={{ fontSize: 12, width: 220 }}
                              />
                              <label style={{ fontSize: 11, display: 'flex', alignItems: 'center', gap: 4 }}>
                                <input
                                  type="checkbox"
                                  checked={regForm.is_promo}
                                  onChange={e => setRegForm(p => ({ ...p, is_promo: e.target.checked }))}
                                  style={{ width: 'auto' }}
                                />
                                🎁 販促品（RMS push対象外）
                              </label>
                              <button className="btn btn-primary" style={{ fontSize: 12 }} disabled={registering} onClick={() => handleRegisterWelfare(item, i)}>
                                {registering ? '登録中...' : '登録する'}
                              </button>
                              <button className="btn btn-secondary" style={{ fontSize: 12 }} onClick={() => setRegRow(null)}>キャンセル</button>
                            </div>
                          </td>
                        </tr>
                      )}
                    </Fragment>
                  ))}
                </tbody>
              </table>
            </details>
          )}
        </div>
      )}

      {activeTab === 'packing' && <WelfarePackingAdmin />}

      {activeTab === 'inventory' && <div className="card">
        <div style={{ display: 'flex', gap: 8, marginBottom: 8 }}>
          <button
            className={inventorySort === 'qty' ? 'btn-primary' : 'btn-secondary'}
            onClick={() => setInventorySort('qty')}
            style={{ padding: '4px 10px', fontSize: 12 }}
          >残量順</button>
          <button
            className={inventorySort === 'sku' ? 'btn-primary' : 'btn-secondary'}
            onClick={() => setInventorySort('sku')}
            style={{ padding: '4px 10px', fontSize: 12 }}
          >SKU順</button>
        </div>
        {isLoading ? (
          <div className="loading">読み込み中...</div>
        ) : items.length === 0 ? (
          <div className="empty-state">
            <p>就労支援在庫がありません。</p>
          </div>
        ) : (
          <div style={{ overflowX: 'auto' }}>
            <table>
              <thead>
                <tr>
                  <th>SKU</th>
                  <th>写真</th>
                  <th>日本語名</th>
                  <th>URL / 仕様</th>
                  <th>単品数</th>
                  <th>換算</th>
                  <th>入荷数</th>
                  <th>残量</th>
                  <th>この1週間の入荷</th>
                  <th>実在庫</th>
                  <th>備考</th>
                  <th>更新</th>
                  <th></th>
                </tr>
              </thead>
              <tbody>
                {items.map(item => {
                  const draft = inventoryDrafts[item.id] || {}
                  const { name_jp: itemName } = getInventoryDraftValue(item, draft)
                  return (
                    <tr key={item.id}>
                      <td style={{ fontWeight: 700 }}>{item.sku || '-'}</td>
                      <td>{imageThumb(mediaUrl(item.image_url))}</td>
                      <td style={{ minWidth: 340 }}>
                        <input
                          value={itemName}
                          onChange={e => updateInventoryDraft(item, { name_jp: e.target.value })}
                          placeholder="日本語名"
                          style={{ width: '100%', minWidth: 300 }}
                        />
                      </td>
                      <td style={{ minWidth: 240 }}>
                        <div>{item.buy_url ? <a href={item.buy_url} target="_blank" rel="noreferrer">URL</a> : '-'}</div>
                        <div style={{ color: '#64748b', fontSize: 12 }}>{item.supplier_spec}</div>
                      </td>
                      <td>{item.total_received_units}</td>
                      <td style={item.unit_per_set !== item.product_unit_per_set ? { background: '#fef3c7', fontWeight: 700, borderRadius: 4 } : undefined}>
                        {item.unit_per_set}個で1
                        {item.unit_per_set !== item.product_unit_per_set && <span title={`商品マスタ: ${item.product_unit_per_set}個で1`}> ⚠</span>}
                      </td>
                      <td>{item.total_received_qty}</td>
                      <td style={{ minWidth: 120 }}>
                        <div style={{ display: 'flex', gap: 6, alignItems: 'center' }}>
                          <input
                            type="number"
                            min="0"
                            value={remainingDrafts[item.id] ?? item.remaining_qty}
                            onChange={e => setRemainingDrafts(prev => ({ ...prev, [item.id]: Number(e.target.value) }))}
                            onFocus={e => e.target.select()}
                            onKeyDown={e => {
                              if (e.key === 'Enter' && (remainingDrafts[item.id] ?? item.remaining_qty) !== item.remaining_qty) {
                                adjustMutation.mutate({ id: item.id, remaining_qty: remainingDrafts[item.id] })
                              }
                            }}
                            style={{ width: 72, fontSize: 16, fontWeight: 700, textAlign: 'right' }}
                          />
                          {(remainingDrafts[item.id] ?? item.remaining_qty) !== item.remaining_qty && (
                            <button
                              className="btn btn-primary btn-sm"
                              onClick={() => adjustMutation.mutate({ id: item.id, remaining_qty: remainingDrafts[item.id] })}
                              disabled={adjustMutation.isPending}
                            >
                              保存
                            </button>
                          )}
                        </div>
                      </td>
                      {/* この1週間に届いたぶん。作業は平均1週間かかるので、
                          ここに出ているぶんはまだ手つかずの可能性がある。
                          届いた数をそのまま出す（残量とは別の数字） */}
                      <td style={{ whiteSpace: 'nowrap', fontSize: 13 }}>
                        {(item.recent_receipts || []).length === 0
                          ? <span style={{ color: '#cbd5e1' }}>-</span>
                          : item.recent_receipts.map(b => (
                              <div key={b.date} style={{ lineHeight: 1.5 }}>
                                <b>{b.qty.toLocaleString()}個</b>
                                <span style={{ color: '#64748b', marginLeft: 6 }}>
                                  {arrivalLabel(b.date)}
                                </span>
                              </div>
                            ))}
                      </td>
                      {/* 楽天「在庫・損益」に登録されている実在庫。
                          就労支援の手元の残量とは別物なので青で見分けられるようにする */}
                      <td style={{ textAlign: 'right', fontWeight: 700, color: '#2563eb' }}>
                        {item.rakuten_stock == null ? '-' : item.rakuten_stock.toLocaleString()}
                      </td>
                      <td style={{ minWidth: 160 }}>{item.note || '-'}</td>
                      <td style={{ whiteSpace: 'nowrap', color: '#64748b', fontSize: 12 }}>{fmtDate(item.last_received_at)}</td>
                      <td style={{ whiteSpace: 'nowrap' }}>
                        <button className="btn btn-secondary btn-sm" onClick={() => openEdit(item)}>編集</button>
                        <button className="btn btn-primary btn-sm" style={{ marginLeft: 6 }} onClick={() => setWithdrawing(item)} disabled={!item.remaining_qty}>
                          減算
                        </button>
                      </td>
                    </tr>
                  )
                })}
              </tbody>
            </table>
          </div>
        )}
      </div>}

      {activeTab === 'work' && <div className="card" style={{ padding: 12 }}>
        {workLoading ? (
          <div className="loading">読み込み中...</div>
        ) : workInstructions.length === 0 ? (
          <div className="empty-state">
            <p>就労支援荷受けがありません。Excelを取り込むと表示されます。</p>
          </div>
        ) : (
          <div>
            <div style={{ display: 'flex', gap: 8, overflowX: 'auto', paddingBottom: 10, marginBottom: 12 }}>
              {workDateTabs.map(tab => (
                <button
                  key={tab.key}
                  className={`btn ${activeWorkDate === tab.key ? 'btn-primary' : 'btn-secondary'}`}
                  onClick={() => setActiveWorkDate(tab.key)}
                  style={{ whiteSpace: 'nowrap' }}
                >
                  {tab.label} ({tab.count})
                </button>
              ))}
            </div>
            {(() => {
              const unreflected = activeWorkInstructions.filter(r => !r.is_reflected && r.product_id)
              const returnRows = unreflected.filter(r => isFullReturn(getWorkDraftValue(r, workDrafts[r.id] || {}).instruction))
              const rest = unreflected.filter(r => !returnRows.includes(r))
              const keepRows = rest.filter(r => (getWorkDraftValue(r, workDrafts[r.id] || {}).remaining_units || 0) > 0)
              const zeroRows = rest.filter(r => (getWorkDraftValue(r, workDrafts[r.id] || {}).remaining_units || 0) <= 0)
              if (unreflected.length === 0) return null
              return (
                <div style={{ border: '1px solid #fcd34d', background: '#fffbeb', borderRadius: 8, padding: 12, marginBottom: 10 }}>
                  <div style={{ fontWeight: 700, color: '#92400e', marginBottom: 6 }}>
                    ⚠ まだ就労支援在庫に反映していない荷受けが {unreflected.length} 行あります
                  </div>
                  <div style={{ fontSize: 12, color: '#92400e', marginBottom: 8 }}>
                    指示と「残」を確定してから反映してください。
                    <b>指示が「戻し」の行は残の数字が入っていても在庫化しません</b>（返す個数を残したままにできます）。
                    <br />
                    反映すると 在庫化 <b>{keepRows.length}行</b>
                    ／ 戻しで在庫化しない <b>{returnRows.length}行</b>
                    {zeroRows.length > 0 && <> ／ 残0で在庫化しない {zeroRows.length}行</>}
                    になります。
                  </div>
                  <button
                    className="btn btn-primary"
                    disabled={reflectMutation.isPending}
                    onClick={() => {
                      const total = keepRows.reduce((s, r) => s + (getWorkDraftValue(r, workDrafts[r.id] || {}).remaining_units || 0), 0)
                      if (!window.confirm(
                        `就労支援在庫に反映します。\n\n`
                        + `在庫化する行: ${keepRows.length}件（合計 ${total}個）\n`
                        + `戻しで在庫化しない行: ${returnRows.length}件\n`
                        + (zeroRows.length > 0 ? `残0で在庫化しない行: ${zeroRows.length}件\n` : '')
                        + `\nよろしいですか？`
                      )) return
                      setReflectResult(null)
                      reflectMutation.mutate(null)
                    }}
                  >
                    {reflectMutation.isPending ? '反映中...' : '就労支援在庫に反映'}
                  </button>
                  {reflectResult && (
                    <span style={{ marginLeft: 10, fontSize: 12, color: reflectResult.error ? '#dc2626' : '#16a34a' }}>
                      {reflectResult.error
                        ? reflectResult.error
                        : `在庫化 ${reflectResult.reflected}件 / 戻し ${reflectResult.skipped_return ?? 0}件 / 残0 ${reflectResult.skipped_zero}件`}
                    </span>
                  )}
                </div>
              )
            })()}
            {checkedWorkIds.size > 0 && (
              <div style={{ display: 'flex', alignItems: 'center', gap: 10, padding: '8px 12px', background: '#eff6ff', borderRadius: 8, marginBottom: 10 }}>
                <span style={{ fontSize: 13, fontWeight: 600 }}>{checkedWorkIds.size}件選択中</span>
                {WORK_INSTRUCTION_OPTIONS.map(opt => (
                  <button key={opt} className="btn btn-sm" style={{ fontSize: 12 }} onClick={() => {
                    const next = { ...workDrafts }
                    // 「戻し」でも残の数字はそのまま残す（施設側が何個返すか分からなくなるため）。
                    // 在庫へ反映しない判定は指示で行う（isFullReturn）。
                    checkedWorkIds.forEach(id => { next[id] = { ...(next[id] || {}), instruction: opt } })
                    setWorkDrafts(next)
                    setCheckedWorkIds(new Set())
                  }}>{opt}</button>
                ))}
                <button className="btn btn-sm btn-secondary" style={{ fontSize: 12 }} onClick={() => setCheckedWorkIds(new Set())}>解除</button>
              </div>
            )}
            <div style={{ overflowX: 'auto' }}>
              <table className="welfare-work-table" style={{ width: 1272, minWidth: 1272 }}>
                <thead>
                  <tr>
                    <th style={{ width: 56 }}></th>
                    <th style={{ width: 58 }}>写真</th>
                    <th style={{ width: 240 }}>商品名</th>
                    <th style={{ width: 110 }}>色</th>
                    <th style={{ width: 80 }}>サイズ</th>
                    <th style={{ width: 52 }}>URL</th>
                    <th style={{ width: 64 }}>単品数</th>
                    <th style={{ width: 64 }}>換算</th>
                    <th style={{ width: 74 }}>残</th>
                    <th style={{ width: 36 }}>
                      <input type="checkbox"
                        checked={visibleWorkInstructions.length > 0 && visibleWorkInstructions.every(r => checkedWorkIds.has(r.id))}
                        onChange={e => {
                          if (e.target.checked) setCheckedWorkIds(new Set(visibleWorkInstructions.map(r => r.id)))
                          else setCheckedWorkIds(new Set())
                        }}
                      />
                    </th>
                    <th style={{ width: 126 }}>指示</th>
                    <th style={{ width: 180 }}>備考</th>
                    <th style={{ width: 72 }}>在庫反映</th>
                    <th style={{ width: 90 }}>発注時間</th>
                  </tr>
                </thead>
                <tbody>
                  {visibleWorkInstructions.map(row => {
                    const draft = workDrafts[row.id] || {}
                    const { source_product_name: productName, instruction, remaining_units: remaining, note } = getWorkDraftValue(row, draft)
                    return (
                      <tr key={row.id}>
                        <td style={{ whiteSpace: 'nowrap' }}>
                          <button
                            className="btn btn-secondary btn-sm"
                            style={{ color: '#e11d48', padding: '5px 8px' }}
                            disabled={workDeleteMutation.isPending}
                            onClick={() => handleWorkDelete(row)}
                          >
                            削除
                          </button>
                        </td>
                        <td>{imageThumb(mediaUrl(row.image_url))}</td>
                        <td style={{ padding: 6 }}>
                          <input
                            value={productName}
                            onChange={e => updateWorkDraft(row, { name_jp: e.target.value, source_product_name: e.target.value })}
                            placeholder="商品名"
                            style={{ width: '100%', minWidth: 0 }}
                          />
                        </td>
                        <td style={{ color: '#e11d48' }}>{row.color || row.supplier_spec || '-'}</td>
                        <td style={{ color: '#e11d48' }}>{row.size || '-'}</td>
                        <td>{row.buy_url ? <a href={row.buy_url} target="_blank" rel="noreferrer">URL</a> : '-'}</td>
                        <td style={{ color: '#e11d48', fontWeight: 700 }}>{row.units}</td>
                        <td>{row.unit_per_set || 1}個で1</td>
                        <td style={{ minWidth: 76 }}>
                          <input
                          type="number"
                          min="0"
                          value={remaining}
                            onChange={e => updateWorkDraft(row, { remaining_units: Number(e.target.value) })}
                            title={isPartialReturn(instruction)
                              && (returnQtyOf(instruction) ?? 0) + Number(remaining) !== row.units
                              ? `戻し${returnQtyOf(instruction)}個＋残${remaining}個が、入荷の${row.units}個と合いません`
                              : ''}
                            style={{ width: 58, textAlign: 'right', fontWeight: 700,
                              // 戻しの数と残の合計が入荷数と合わないと在庫がずれる。
                              // そのときだけ赤くして気づけるようにする
                              ...(isPartialReturn(instruction)
                                && (returnQtyOf(instruction) ?? 0) + Number(remaining) !== row.units
                                ? { background: '#fee2e2', border: '2px solid #dc2626' }
                                : {}) }}
                          />
                        </td>
                        <td>
                          <input type="checkbox" checked={checkedWorkIds.has(row.id)} onChange={e => {
                            const next = new Set(checkedWorkIds)
                            e.target.checked ? next.add(row.id) : next.delete(row.id)
                            setCheckedWorkIds(next)
                          }} />
                        </td>
                        <td style={{ ...instructionCellStyle(instruction), padding: 6 }}>
                          {/* datalistは入力中の文字で候補を絞る。何か入ったままだと
                              他の指示が候補に出ず、選べなくなる（「5個戻し」から
                              「保管」に変えられなかった）。触った瞬間に空にして
                              全候補を出し、選ばずに離れたら元へ戻す。
                              自由入力（「戻し3個」など）は今までどおりできる */}
                          <input
                            list="work-instruction-options"
                            value={instruction}
                            onFocus={e => {
                              if (instruction) {
                                e.target.dataset.prev = instruction
                                updateWorkDraft(row, { instruction: '' })
                              }
                            }}
                            onBlur={e => {
                              const prev = e.target.dataset.prev
                              if (prev && !e.target.value) updateWorkDraft(row, { instruction: prev })
                              delete e.target.dataset.prev
                            }}
                            onChange={e => {
                              const v = e.target.value
                              // 「一部戻し」を選んだだけでは数が決まらない。
                              // とりあえず全量を戻す形にして、数を直せるようにする
                              if (v === '一部戻し') {
                                updateWorkDraft(row, {
                                  instruction: `${row.units}個戻し`, remaining_units: 0 })
                                return
                              }
                              // 「5個戻し」から「保管」に変えると、残が戻す前の数（5）の
                              // ままになる。全部ここに置く指示なので入荷数に戻す。
                              // そのままだと施設に置く数が足りなくなる
                              if (isPartialReturn(e.target.dataset.prev || '')
                                  && (v === '保管' || v === '作業保管')) {
                                updateWorkDraft(row, { instruction: v, remaining_units: row.units })
                                return
                              }
                              updateWorkDraft(row, { instruction: v })
                            }}
                            style={{ width: 112, minWidth: 0, background: 'transparent', border: '1px solid #cbd5e1', borderRadius: 6 }}
                          />
                          {/* 一部戻しのときだけ、何個戻すかをここで直せる。
                              戻す数を変えたら残（施設に置く数）もそれに合わせる。
                              手で両方入れると合計が合わなくなる */}
                          {isPartialReturn(instruction) && (
                            <div style={{ display: 'flex', alignItems: 'center',
                              gap: 4, marginTop: 4 }}>
                              <input type="number" min="0" max={row.units}
                                value={returnQtyOf(instruction) ?? 0}
                                onChange={e => {
                                  const n = Math.max(0, Math.min(Number(e.target.value) || 0, row.units))
                                  updateWorkDraft(row, {
                                    instruction: `${n}個戻し`,
                                    remaining_units: row.units - n })
                                }}
                                style={{ width: 52, textAlign: 'right', fontWeight: 700 }} />
                              <span style={{ fontSize: 11, color: '#92400e' }}>
                                個戻し／残{row.units - (returnQtyOf(instruction) ?? 0)}
                              </span>
                            </div>
                          )}
                        </td>
                        <td>
                          <input
                            value={note}
                            onChange={e => updateWorkDraft(row, { note: e.target.value })}
                            placeholder="備考"
                          />
                        </td>
                        <td style={{ textAlign: 'center', whiteSpace: 'nowrap' }}>
                          {row.is_reflected
                            ? <span style={{ fontSize: 11, fontWeight: 700, color: '#22c55e' }}>反映済</span>
                            : isFullReturn(instruction)
                              ? <span style={{ fontSize: 11, fontWeight: 700, color: '#64748b' }} title="戻しなので在庫には入れません">対象外</span>
                              : <span style={{ fontSize: 11, fontWeight: 700, color: '#f59e0b' }}>未反映</span>}
                        </td>
                        <td style={{ whiteSpace: 'nowrap' }}>{row.order_date || fmtWorkDate(row)}</td>
                      </tr>
                    )
                  })}
                </tbody>
              </table>
              <datalist id="work-instruction-options">
                {WORK_INSTRUCTION_OPTIONS.map(opt => <option key={opt} value={opt} />)}
              </datalist>
            </div>
          </div>
        )}
      </div>}

      {pendingWorkDeletes.length > 0 && (
        <div style={{
          position: 'fixed',
          right: 24,
          bottom: 24,
          zIndex: 260,
          display: 'grid',
          gap: 8,
          width: 'min(360px, calc(100vw - 48px))',
        }}>
          {pendingWorkDeletes.map(({ id, row }) => (
            <div key={id} style={{
              display: 'flex',
              alignItems: 'center',
              justifyContent: 'space-between',
              gap: 12,
              background: '#1f2937',
              color: '#fff',
              padding: '10px 12px',
              borderRadius: 8,
              boxShadow: '0 8px 30px rgba(15, 23, 42, 0.25)',
            }}>
              <div style={{ minWidth: 0 }}>
                <div style={{ fontWeight: 700, fontSize: 13 }}>削除しました</div>
                <div style={{ fontSize: 12, color: '#cbd5e1', overflow: 'hidden', textOverflow: 'ellipsis', whiteSpace: 'nowrap' }}>
                  {row.name_jp || row.source_product_name || row.sku || '就労支援荷受け'}
                </div>
              </div>
              <button
                className="btn btn-sm"
                style={{ background: '#fff', color: '#111827', flex: '0 0 auto' }}
                onClick={() => undoWorkDelete(id)}
              >
                元に戻す
              </button>
            </div>
          ))}
        </div>
      )}

      {activeTab === 'inventory' && <div className="card">
        <h2>最近の入出庫</h2>
        {movements.length === 0 ? (
          <div style={{ color: '#64748b' }}>履歴はまだありません。</div>
        ) : (
          <table>
            <thead>
              <tr>
                <th>日時</th>
                <th>種別</th>
                <th>SKU</th>
                <th>数量</th>
                <th>単品数</th>
                <th>メモ</th>
              </tr>
            </thead>
            <tbody>
              {movements.slice(0, 20).map(m => (
                <tr key={m.id}>
                  <td>{fmtDate(m.created_at)}</td>
                  <td>{m.movement_type === 'withdraw' ? '減算' : m.movement_type === 'adjust' ? '修正' : '取込'}</td>
                  <td>{m.sku || '-'}</td>
                  <td>{m.qty}</td>
                  <td>{m.units}</td>
                  <td>{m.note || '-'}</td>
                </tr>
              ))}
            </tbody>
          </table>
        )}
      </div>}

      {editing && (
        <div className="modal-overlay">
          <div className="modal">
            <div className="modal-header">
              <h2>指示・備考</h2>
              <button className="modal-close" onClick={() => setEditing(null)}>×</button>
            </div>
            <div className="form-grid">
              <div className="form-group">
                <label>指示</label>
                <textarea rows={4} value={editing.instruction} onChange={e => setEditing(prev => ({ ...prev, instruction: e.target.value }))} />
              </div>
              <div className="form-group">
                <label>備考</label>
                <textarea rows={4} value={editing.note} onChange={e => setEditing(prev => ({ ...prev, note: e.target.value }))} />
              </div>
            </div>
            <div style={{ display: 'flex', justifyContent: 'flex-end', gap: 8 }}>
              <button className="btn btn-secondary" onClick={() => setEditing(null)}>キャンセル</button>
              <button className="btn btn-primary" onClick={() => saveMutation.mutate({ id: editing.id, payload: { instruction: editing.instruction, note: editing.note } })}>
                保存
              </button>
            </div>
          </div>
        </div>
      )}

      {withdrawing && (
        <div className="modal-overlay">
          <div className="modal">
            <div className="modal-header">
              <h2>在庫を引き上げ</h2>
              <button className="modal-close" onClick={() => setWithdrawing(null)}>×</button>
            </div>
            <div style={{ marginBottom: 16 }}>
              <div style={{ fontWeight: 700 }}>{withdrawing.sku} / {withdrawing.name_jp}</div>
              <div style={{ color: '#64748b', fontSize: 13 }}>現在の残量: {withdrawing.remaining_qty}</div>
            </div>
            <div className="form-grid">
              <div className="form-group">
                <label>減算数</label>
                <input type="number" min="1" max={withdrawing.remaining_qty} value={withdrawQty} onChange={e => setWithdrawQty(Number(e.target.value))} />
              </div>
              <div className="form-group">
                <label>メモ</label>
                <input value={withdrawNote} onChange={e => setWithdrawNote(e.target.value)} placeholder="こちらに引き上げ 等" />
              </div>
            </div>
            <div style={{ display: 'flex', justifyContent: 'flex-end', gap: 8 }}>
              <button className="btn btn-secondary" onClick={() => setWithdrawing(null)}>キャンセル</button>
              <button className="btn btn-primary" onClick={() => withdrawMutation.mutate({ id: withdrawing.id, qty: withdrawQty, note: withdrawNote })}>
                減算する
              </button>
            </div>
          </div>
        </div>
      )}
    </div>
  )
}
