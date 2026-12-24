import axios from 'axios'
import { shareToken } from '../lib/publicView'

const api = axios.create({
  baseURL: import.meta.env.VITE_API_URL || 'http://localhost:8000/api',
})

// 商品写真などをそのまま <img src> に入れるための絶対URL。
// APIと同じサーバーを見る（baseURL の末尾の /api を外して繋ぐ）。
// 写真をJSONに混ぜると一覧が数MBになり、60秒ごとの更新で
// 通信量が無料枠を大きく超えていたため、URLで渡してブラウザに任せる。
const apiOrigin = (import.meta.env.VITE_API_URL || 'http://localhost:8000/api')
  .replace(/\/api\/?$/, '')
export const mediaUrl = (path) => (path ? apiOrigin + path : '')

// ログインが有効な間だけトークンを付与する。未設定時は何もしない
// （認証が無効化されている今までどおりの運用のときはヘッダーなしで通る）。
api.interceptors.request.use(config => {
  const token = localStorage.getItem('auth_token')
  if (token) config.headers.Authorization = `Bearer ${token}`
  // 税理士向けの公開ページ。ログインの代わりに合言葉を足す。
  // 書き込みはサーバーが通さないので、ここでも送らない
  const share = shareToken()
  if (share) {
    const m = (config.method || 'get').toLowerCase()
    if (m !== 'get') return Promise.reject(new Error('この画面では変更できません'))
    config.params = { ...(config.params || {}), share }
  }
  return config
})

// 401が返ってきたらトークンが無効（未ログイン/期限切れ）なのでログイン画面へ。
// 就労支援の公開ページ(/welfare/work-public)はログイン不要のページなので対象外。
api.interceptors.response.use(
  res => res,
  err => {
    const isLoginCall = err.config?.url?.includes('/auth/login')
    // 合言葉で開く公開ページは、そもそもログインしていない。ここで
    // ログイン画面へ飛ばすと、合言葉が違うだけなのに真っ白な404になり、
    // 何が起きたのか分からなくなる。画面に理由を出させるため素通りさせる。
    // ハッシュルーターなので、経路はパスではなくハッシュ側に入る
    const PUBLIC = ['/welfare/work-public', '/keep-public', '/image-public', '/accounting-public']
    const isPublic = PUBLIC.some(p => window.location.pathname.includes(p)
      || (window.location.hash || '').includes(p))
    if (err.response?.status === 401 && !isLoginCall && !isPublic) {
      const had = !!localStorage.getItem('auth_token')
      localStorage.removeItem('auth_token')
      localStorage.removeItem('auth_role')
      // 開き直すとログイン画面が出る。別のURLへ飛ばすと、LINEの知らせから
      // 開いた行き先が消えるうえ、そのURLはこのサイトに無く404になっていた。
      // 印が元から無いとき（ログイン画面にいるとき）は、くり返しになるので何もしない
      if (had) window.location.reload()
    }
    return Promise.reject(err)
  }
)

export default api
