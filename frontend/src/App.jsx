import { useEffect, useState } from 'react'
import { Routes, Route, Navigate, NavLink, useLocation } from 'react-router-dom'
import api from './api/client'
import OrderPage from './pages/OrderPage'
import ProductsPage from './pages/ProductsPage'
import SettingsPage from './pages/SettingsPage'
import InvoicePage from './pages/InvoicePage'
import PriceAdjustPage from './pages/PriceAdjustPage'
import StockPage from './pages/StockPage'
import AnalyticsPage from './pages/AnalyticsPage'
import RakutenOrderPage from './pages/RakutenOrderPage'
import RakutenShipPage from './pages/RakutenShipPage'
import RakutenProductsPage from './pages/RakutenProductsPage'
import RakutenStockPage from './pages/RakutenStockPage'
import RakutenSettingsPage from './pages/RakutenSettingsPage'
import RakutenInvoicePage from './pages/RakutenInvoicePage'
import RakutenShippingPage from './pages/RakutenShippingPage'
import RakutenShippingDailyPage from './pages/RakutenShippingDailyPage'
import AmazonSalesPage from './pages/AmazonSalesPage'
import AmazonLivePage from './pages/AmazonLivePage'
import RakutenAdsPage from './pages/RakutenAdsPage'
import RakutenGrowthPage from './pages/RakutenGrowthPage'
import AmazonGrowthPage from './pages/AmazonGrowthPage'
import MercariConvertPage from './pages/MercariConvertPage'
import ImportPermitPage from './pages/ImportPermitPage'
import WholesalePage from './pages/WholesalePage'
import RakutenMaterialsPage from './pages/RakutenMaterialsPage'
import RakutenSalesPage from './pages/RakutenSalesPage'
import RakutenReviewPage from './pages/RakutenReviewPage'
import KeywordAnalysisPage from './pages/KeywordAnalysisPage'
import SeoPage from './pages/SeoPage'
import RakutenResearchPage from './pages/RakutenResearchPage'
import ResearchPage from './pages/ResearchPage'
import RakutenDailySalesPage from './pages/RakutenDailySalesPage'
import AdsPage from './pages/AdsPage'
import InventoryReflectionLogsPage from './pages/InventoryReflectionLogsPage'
import WelfareInventoryPage from './pages/WelfareInventoryPage'
import WelfareWorkPublicPage from './pages/WelfareWorkPublicPage'
import KeepClaimsPublicPage from './pages/KeepClaimsPublicPage'
import SecretaryPage from './pages/SecretaryPage'
import AutomationsPage from './pages/AutomationsPage'
import ImageRequestsPublicPage from './pages/ImageRequestsPublicPage'
import WorkStatusPublicPage from './pages/WorkStatusPublicPage'
import MonthlyAccountingDesignPage from './pages/MonthlyAccountingDesignPage'
import AccountingPublicPage from './pages/AccountingPublicPage'
import AccountingPage from './pages/AccountingPage'
import PlPrintPage from './pages/PlPrintPage'
import WorkStatusPage from './pages/WorkStatusPage'
import FbaPlanPage from './pages/FbaPlanPage'
import ListingGoPage from './pages/ListingGoPage'
import ImageInPage from './pages/ImageInPage'
import VideoInPage from './pages/VideoInPage'
import ImageBoxPage from './pages/ImageBoxPage'
import ShipGoPage from './pages/ShipGoPage'
import ShipTrackPage from './pages/ShipTrackPage'
import YamatoClaimPage from './pages/YamatoClaimPage'
import LoginPage from './pages/LoginPage'
import ActivityHistoryPanel from './components/ActivityHistoryPanel'
import './App.css'

// 外注さんには見せない（APIキー等が見える設定画面）。
// バックエンド側でもAPI自体を403で弾いているので、ここはUI上の導線を隠す・
// URL直打ちでの表示だけを防ぐための二重の壁。
// 秘書は自分の仕事の段取りなので、外注さんには出さない
const OWNER_ONLY_PATHS = ['/settings', '/rakuten/settings', '/secretary', '/automations', '/listing-go', '/image-in', '/video-in', '/image-box', '/ship-go']

function App() {
  const location = useLocation()

  const [authEnabled, setAuthEnabled] = useState(null) // null=判定中
  const [role, setRole] = useState(() => localStorage.getItem('auth_role'))
  const [historyOpen, setHistoryOpen] = useState(false)
  const [menuOpen, setMenuOpen] = useState(false)
  useEffect(() => { setMenuOpen(false) }, [location.pathname])
  // 初回発注数の答え待ちの件数。答えないと発注が始まらないので、どの画面からも見えるようにする
  const [waiting, setWaiting] = useState(0)
  useEffect(() => {
    if (role !== 'owner') return undefined
    const load = () => api.get('/qty-asks', { params: { open_only: 1 } })
      .then(r => setWaiting((r.data.items || []).length)).catch(() => {})
    load()
    const t = setInterval(load, 5 * 60 * 1000)
    return () => clearInterval(t)
  }, [role, location.pathname])

  // ブックマークされたマジックリンク（?auth=トークン）を検出したら、
  // ログイン画面を出さずにそのままトークンを保存してURLから消す。
  useEffect(() => {
    const params = new URLSearchParams(window.location.search)
    const token = params.get('auth')
    if (!token) return
    let tokenRole = null
    try {
      const payload = token.split('.')[0]
      const padded = payload + '='.repeat((4 - (payload.length % 4)) % 4)
      tokenRole = JSON.parse(atob(padded.replace(/-/g, '+').replace(/_/g, '/'))).role
    } catch {
      // デコードに失敗してもトークン自体はサーバー側で検証されるので保存だけしておく
    }
    localStorage.setItem('auth_token', token)
    if (tokenRole) localStorage.setItem('auth_role', tokenRole)
    setRole(tokenRole || localStorage.getItem('auth_role'))
    params.delete('auth')
    const newSearch = params.toString()
    window.history.replaceState({}, '', window.location.pathname + (newSearch ? `?${newSearch}` : ''))
  }, [])

  useEffect(() => {
    api.get('/auth/status')
      .then(r => setAuthEnabled(!!r.data.auth_enabled))
      .catch(() => setAuthEnabled(false)) // 判定できない場合は今までどおり無認証扱い
  }, [])

  // 就労支援の公開ページはログイン不要（施設の作業者が見るページ）
  if (location.pathname === '/welfare/work-public') {
    return (
      <Routes>
        <Route path="/welfare/work-public" element={<WelfareWorkPublicPage />} />
      </Routes>
    )
  }

  // 商品キープの共有ページ。相手にURLを渡して、被り防止だけを見てもらう。
  // HashRouterなので本来は #/keep-public だが、相手に渡すURLで # が
  // 落ちることがある。?share= が付いていればそちらでも開けるようにする
  // （合言葉が無ければ何も見せないので、これで漏れることはない）
  const rawSearch = new URLSearchParams(window.location.search)
  if (location.pathname === '/keep-public'
      || (window.location.pathname.endsWith('/keep-public')
          && rawSearch.get('share'))) {
    return (
      <Routes>
        <Route path="/keep-public" element={<KeepClaimsPublicPage />} />
      </Routes>
    )
  }

  // 画像作成の依頼一覧。外注さんに渡して、進み具合を書き換えてもらう
  if (location.pathname === '/image-public'
      || (window.location.pathname.endsWith('/image-public')
          && rawSearch.get('share'))) {
    return (
      <Routes>
        <Route path="/image-public" element={<ImageRequestsPublicPage />} />
      </Routes>
    )
  }

  // 状況確認シート。外注さんに渡して、誰待ちかを見てもらう
  if (location.pathname === '/work-public'
      || (window.location.pathname.endsWith('/work-public')
          && rawSearch.get('share'))) {
    return (
      <Routes>
        <Route path="/work-public" element={<WorkStatusPublicPage />} />
      </Routes>
    )
  }

  // 月次管理表そのもの。税理士にURLを渡して見てもらうためログイン不要。
  // 合言葉がURLに入っていないと、サーバーが数字を返さない
  if (location.pathname === '/accounting-public'
      || window.location.pathname.endsWith('/accounting-public')) {
    return <AccountingPublicPage />
  }

  // 月次管理表の設計。税理士にURLを渡して読んでもらうためログイン不要。
  // 出るのは設計の説明だけで、日々の数字は出さない
  if (location.pathname === '/accounting-design-public'
      || window.location.pathname.endsWith('/accounting-design-public')) {
    return <MonthlyAccountingDesignPage />
  }

  if (authEnabled === null) {
    return <div style={{ padding: 40, color: '#64748b' }}>読み込み中...</div>
  }

  const isLoggedIn = !!localStorage.getItem('auth_token')
  if (authEnabled && !isLoggedIn) {
    return <LoginPage onLoggedIn={(r) => { setRole(r); window.location.reload() }} />
  }

  const isContractor = authEnabled && role === 'contractor'
  if (isContractor && OWNER_ONLY_PATHS.includes(location.pathname)) {
    return <Navigate to="/" replace />
  }

  // 損益表の印刷用。紙に収めたいのでサイドバーを出さない。
  // ログインは要る（ここに来る前に判定している）
  if (location.pathname === '/pl-print') {
    return <PlPrintPage />
  }

  const handleLogout = () => {
    localStorage.removeItem('auth_token')
    localStorage.removeItem('auth_role')
    window.location.reload()
  }

  return (
    <div className={menuOpen ? 'app menu-open' : 'app'}>
      {/* スマホだけに出る帯。メニューはたたんでおき、押したら出す */}
      <div className="mobile-bar">
        <button type="button" aria-label="メニュー" onClick={() => setMenuOpen(v => !v)}>☰</button>
        <span>中国輸入管理</span>
      </div>
      <div className="menu-back" onClick={() => setMenuOpen(false)} />
      <nav className="sidebar">
        <div
          className="sidebar-title"
          style={{ cursor: 'pointer' }}
          title="クリックで更新履歴を表示"
          onClick={() => setHistoryOpen(true)}
        >
          🇨🇳 中国輸入管理
        </div>
        {/* Amazonも楽天も同じ便の話なので、共通としていちばん上に置く */}
        <NavLink to="/ship-track" className={({ isActive }) => isActive ? 'nav-item active' : 'nav-item'}>
          🚚 便の追跡
        </NavLink>
        {/* 毎日ここから始める。建設も物販も混ざるので一番上に置く。
            月次管理表はいちばん見る画面なので先頭に出す（外注も見る） */}
        <NavLink to="/accounting" className={({ isActive }) => isActive ? 'nav-item active' : 'nav-item'}>
          📊 月次管理表
        </NavLink>
        {!isContractor && (
          <>
            <NavLink to="/automations" className={({ isActive }) => isActive ? 'nav-item active' : 'nav-item'}>
              🤖 自動でやったこと
            </NavLink>
            <NavLink to="/secretary" className={({ isActive }) => isActive ? 'nav-item active' : 'nav-item'}>
              🗒️ 秘書
            </NavLink>
            <div style={{ borderTop: '1px solid #2d3748', margin: '8px 0 0' }} />
          </>
        )}
        {/* 楽天の見出しと同じ形。上が何の並びか分かるように */}
        <div style={{ margin: '8px 0 8px', fontSize: 11, color: '#475569',
          fontWeight: 700, letterSpacing: 1, paddingLeft: 16 }}>
          Amazon
        </div>
        <NavLink to="/" end className={({ isActive }) => isActive ? 'nav-item active' : 'nav-item'}>
          📦 発注管理
        </NavLink>
        <NavLink to="/fba-plan" className={({ isActive }) => isActive ? 'nav-item active' : 'nav-item'}>
          🚢 配送依頼・納品プラン
        </NavLink>
        <NavLink to="/stock" className={({ isActive }) => isActive ? 'nav-item active' : 'nav-item'}>
          📊 全在庫一覧
        </NavLink>
        <NavLink to="/amazon-live" className={({ isActive }) => isActive ? 'nav-item active' : 'nav-item'}>
          🛒 今日の売れ行き
        </NavLink>
        <NavLink to="/amazon-sales" className={({ isActive }) => isActive ? 'nav-item active' : 'nav-item'}>
          📈 売上管理
        </NavLink>
        <NavLink to="/analytics" className={({ isActive }) => isActive ? 'nav-item active' : 'nav-item'}>
          📈 商品分析
        </NavLink>
        <NavLink to="/research" className={({ isActive }) => isActive ? 'nav-item active' : 'nav-item'}>
          🔍 リサーチ・商品登録
        </NavLink>
        <NavLink to="/work-status" className={({ isActive }) => isActive ? 'nav-item active' : 'nav-item'}>
          📋 状況確認シート
          {waiting > 0 && <span className="nav-badge" title="初回発注数の答え待ち">{waiting}</span>}
        </NavLink>
        <NavLink to="/growth" className={({ isActive }) => isActive ? 'nav-item active' : 'nav-item'}>
          🚀 売上を伸ばす
        </NavLink>
        <NavLink to="/ads" className={({ isActive }) => isActive ? 'nav-item active' : 'nav-item'}>
          📢 広告管理
        </NavLink>
        <NavLink to="/products" className={({ isActive }) => isActive ? 'nav-item active' : 'nav-item'}>
          🏷️ 商品マスタ
        </NavLink>
        <NavLink to="/invoices" className={({ isActive }) => isActive ? 'nav-item active' : 'nav-item'}>
          📄 仕入管理
        </NavLink>
        <NavLink to="/price-adjust" className={({ isActive }) => isActive ? 'nav-item active' : 'nav-item'}>
          💹 価格調整
        </NavLink>
        {!isContractor && (
          <NavLink to="/settings" className={({ isActive }) => isActive ? 'nav-item active' : 'nav-item'}>
            ⚙️ Amazon設定
          </NavLink>
        )}

        {/* 楽天セクション */}
        <div style={{ borderTop: '1px solid #2d3748', margin: '16px 0 8px', paddingTop: 8, fontSize: 11, color: '#475569', fontWeight: 700, letterSpacing: 1, paddingLeft: 16 }}>
          楽天市場
        </div>
        <NavLink to="/rakuten/orders" className={({ isActive }) => isActive ? 'nav-item active' : 'nav-item'}>
          📦 発注管理
        </NavLink>
        <NavLink to="/rakuten/ship" className={({ isActive }) => isActive ? 'nav-item active' : 'nav-item'}>
          🚚 配送依頼
        </NavLink>
        <NavLink to="/wholesale" className={({ isActive }) => isActive ? 'nav-item active' : 'nav-item'}>
          🏭 卸発注
        </NavLink>
        <NavLink to="/rakuten/stock" className={({ isActive }) => isActive ? 'nav-item active' : 'nav-item'}>
          📊 在庫・損益
        </NavLink>
        <NavLink to="/rakuten/materials" className={({ isActive }) => isActive ? 'nav-item active' : 'nav-item'}>
          📦 資材・プレゼント
        </NavLink>
        <NavLink to="/rakuten/growth" className={({ isActive }) => isActive ? 'nav-item active' : 'nav-item'}>
          🚀 売上を伸ばす
        </NavLink>
        <NavLink to="/rakuten/ads" className={({ isActive }) => isActive ? 'nav-item active' : 'nav-item'}>
          📣 広告管理
        </NavLink>
        <NavLink to="/rakuten/products" className={({ isActive }) => isActive ? 'nav-item active' : 'nav-item'}>
          🏷️ 商品マスタ
        </NavLink>
        <NavLink to="/rakuten/sales" className={({ isActive }) => isActive ? 'nav-item active' : 'nav-item'}>
          📈 売上管理
        </NavLink>
        <NavLink to="/rakuten/daily-sales" className={({ isActive }) => isActive ? 'nav-item active' : 'nav-item'}>
          📊 日別販売数
        </NavLink>
        <NavLink to="/rakuten/shipping-daily" className={({ isActive }) => isActive ? 'nav-item active' : 'nav-item'}>
          📦 発送と売上（日ごと）
        </NavLink>
        <NavLink to="/rakuten/invoices" className={({ isActive }) => isActive ? 'nav-item active' : 'nav-item'}>
          📄 仕入管理
        </NavLink>
        <NavLink to="/import-permits" className={({ isActive }) => isActive ? 'nav-item active' : 'nav-item'}>
          📑 輸入許可書
        </NavLink>
        {/* 月次管理表はいちばん上へ移した */}
        <NavLink to="/rakuten/inventory-reflections" className={({ isActive }) => isActive ? 'nav-item active' : 'nav-item'}>
          📥 在庫反映履歴
        </NavLink>
        <NavLink to="/rakuten/review" className={({ isActive }) => isActive ? 'nav-item active' : 'nav-item'}>
          🎁 レビューキャンペーン
        </NavLink>
        <NavLink to="/rakuten/keyword-analysis" className={({ isActive }) => isActive ? 'nav-item active' : 'nav-item'}>
          🔍 キーワード分析
        </NavLink>
        <NavLink to="/rakuten/seo" className={({ isActive }) => isActive ? 'nav-item active' : 'nav-item'}>
          📊 SEO順位
        </NavLink>
        <NavLink to="/rakuten/shipping" className={({ isActive }) => isActive ? 'nav-item active' : 'nav-item'}>
          🚚 発送処理
        </NavLink>
        {!isContractor && (
          <NavLink to="/rakuten/yamato" className={({ isActive }) => isActive ? 'nav-item active' : 'nav-item'}>
            📮 ヤマトへの請求
          </NavLink>
        )}
        {!isContractor && (
          <NavLink to="/rakuten/settings" className={({ isActive }) => isActive ? 'nav-item active' : 'nav-item'}>
            ⚙️ 楽天設定
          </NavLink>
        )}
        <div style={{ borderTop: '1px solid #2d3748', margin: '16px 0 8px',
          paddingTop: 8 }} />
        <NavLink to="/welfare/inventory" className={({ isActive }) => isActive ? 'nav-item active' : 'nav-item'}>
          📦 就労支援在庫
        </NavLink>
        <NavLink to="/mercari-convert" className={({ isActive }) => isActive ? 'nav-item active' : 'nav-item'}>
          🛍️ メルカリShops変換
        </NavLink>

        {authEnabled && (
          <div style={{ marginTop: 'auto', paddingTop: 16, borderTop: '1px solid #2d3748' }}>
            <div style={{ fontSize: 11, color: '#64748b', padding: '4px 16px' }}>
              {role === 'contractor' ? '外注さんとしてログイン中' : 'オーナーとしてログイン中'}
            </div>
            <button
              onClick={handleLogout}
              className="nav-item"
              style={{ background: 'none', border: 'none', width: '100%', textAlign: 'left', cursor: 'pointer' }}
            >
              🚪 ログアウト
            </button>
          </div>
        )}
      </nav>
      <main className="main-content">
        <Routes>
          <Route path="/" element={<OrderPage />} />
          <Route path="/secretary" element={<SecretaryPage />} />
          <Route path="/automations" element={<AutomationsPage />} />
          <Route path="/stock" element={<StockPage />} />
          <Route path="/amazon-sales" element={<AmazonSalesPage />} />
          <Route path="/amazon-live" element={<AmazonLivePage />} />
          <Route path="/analytics" element={<AnalyticsPage />} />
          <Route path="/ads" element={<AdsPage />} />
          <Route path="/products" element={<ProductsPage />} />
          <Route path="/invoices" element={<InvoicePage />} />
          {/* 商品登録はリサーチの「🏷 商品登録」タブへ移した。
              以前のURLをブックマークしている人のために残してある */}
          <Route path="/amazon-listing" element={<Navigate to="/research" replace />} />
          <Route path="/fba-plan" element={<FbaPlanPage />} />
          <Route path="/price-adjust" element={<PriceAdjustPage />} />
          <Route path="/settings" element={<SettingsPage />} />
          <Route path="/rakuten/orders" element={<RakutenOrderPage />} />
          <Route path="/rakuten/ship" element={<RakutenShipPage />} />
          <Route path="/rakuten/stock" element={<RakutenStockPage />} />
          <Route path="/rakuten/shipping-daily" element={<RakutenShippingDailyPage />} />
          <Route path="/rakuten/sales" element={<RakutenSalesPage />} />
          <Route path="/rakuten/daily-sales" element={<RakutenDailySalesPage />} />
          <Route path="/rakuten/products" element={<RakutenProductsPage />} />
          <Route path="/rakuten/shipping" element={<RakutenShippingPage />} />
          <Route path="/rakuten/invoices" element={<RakutenInvoicePage />} />
          <Route path="/import-permits" element={<ImportPermitPage />} />
          <Route path="/wholesale" element={<WholesalePage />} />
          <Route path="/rakuten/materials" element={<RakutenMaterialsPage />} />
          <Route path="/rakuten/settings" element={<RakutenSettingsPage />} />
          <Route path="/accounting" element={<AccountingPage />} />
          {/* 前に案内したURL。1枚にまとめたので新しい場所へ送る */}
          <Route path="/accounting/deposit" element={<Navigate to="/accounting?tab=deposit" replace />} />
          <Route path="/accounting-design" element={<Navigate to="/accounting?tab=design" replace />} />
          <Route path="/rakuten/inventory-reflections" element={<InventoryReflectionLogsPage />} />
          <Route path="/rakuten/ads" element={<RakutenAdsPage />} />
          <Route path="/growth" element={<AmazonGrowthPage />} />
          <Route path="/rakuten/growth" element={<RakutenGrowthPage />} />
          <Route path="/rakuten/review" element={<RakutenReviewPage />} />
          <Route path="/rakuten/keyword-analysis" element={<KeywordAnalysisPage />} />
          <Route path="/rakuten/seo" element={<SeoPage />} />
          <Route path="/research" element={<ResearchPage />} />
          <Route path="/work-status" element={<WorkStatusPage />} />
          <Route path="/listing-go" element={<ListingGoPage />} />
          <Route path="/image-in" element={<ImageInPage />} />
          <Route path="/video-in" element={<VideoInPage />} />
          <Route path="/image-box" element={<ImageBoxPage />} />
          <Route path="/ship-go" element={<ShipGoPage />} />
          <Route path="/ship-track" element={<ShipTrackPage />} />
          <Route path="/rakuten/yamato" element={<YamatoClaimPage />} />
          <Route path="/rakuten/research" element={<RakutenResearchPage />} />
          <Route path="/welfare/inventory" element={<WelfareInventoryPage />} />
          <Route path="/mercari-convert" element={<MercariConvertPage />} />
          <Route path="/welfare/work-public" element={<WelfareWorkPublicPage />} />
        </Routes>
      </main>
      <ActivityHistoryPanel open={historyOpen} onClose={() => setHistoryOpen(false)} />
    </div>
  )
}

export default App
