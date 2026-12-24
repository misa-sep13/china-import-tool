import { useEffect, useRef, useState } from 'react'
import { useSearchParams } from 'react-router-dom'
import api from '../api/client'
import ListingTab from './ListingTab'
import KeepClaimsPage from './KeepClaimsPage'
import ImageRequestsPage from './ImageRequestsPage'
import RepackPage from './RepackPage'

/**
 * リサーチ（競合リサーチシート ／ セラースカウト ／ 商品登録）。
 *
 * 競合リサーチシートは、もらったHTML1枚をそのまま iframe で表示している。
 * 見た目も機能も配布版と完全に同じにするため作り直していない。
 * 保存先だけ localStorage から一元管理のサーバーへ差し替えてあり、
 * APIのURLとトークンを window.__ARS_API__ / __ARS_TOKEN__ で渡している。
 *
 * 商品登録だけはHTMLではなくReactで作ってある。シートのリサーチを元に
 * 出品内容を仕上げる画面で、リサーチから登録まで画面を移らずに済ませたい
 * ため、同じタブの並びに置いている。
 */
// このタブを開いている間だけ変わらない値。モジュールの読み込み時に1回だけ作る
// （コンポーネントの中で作ると、再描画のたびにiframeが読み直されてしまう）
const SESSION_ID = Date.now().toString(36)

export default function ResearchPage() {
  const [tab, setTab] = useState('sheet')
  // LINEの知らせから、1商品だけを開くとき（?r=商品&p=開く所）
  const [sp, setSp] = useSearchParams()
  const only = sp.get('r') || ''
  const frameRef = useRef(null)
  const [ready, setReady] = useState(false)

  // 商品登録はシートそのもの。採用したものだけを開く。
  // 別の画面を作ると同じ中身を二重に持つことになるため
  // iframeで配布版のHTMLを出すタブだけを並べる。除外する側で書くと、
  // タブを足したときに入れ忘れて、中身のかわりにシートが出てしまう
  const isFrame = ['sheet', 'scout'].includes(tab)

  // iframeの中へ、APIのURLとログイン済みトークンを渡す。
  // 中のスクリプトはこれを見て保存先とAPIの向き先を決める。
  //
  // onLoadでは遅い（中のスクリプトが先に走ってしまう）ので、
  // srcを付ける前の空のiframeに書き込んでおく。about:blank の段階なら
  // 同一オリジンとして触れるため、この順番なら確実に間に合う。
  const injectConfig = () => {
    // 親側にも置く。iframeへ直接書いた値は、srcを入れた瞬間の
    // ナビゲーションで消えてしまうため、中のスクリプトは親を見に来る。
    window.__ARS_API__ = api.defaults.baseURL || ''
    window.__ARS_TOKEN__ = localStorage.getItem('auth_token') || ''
    const win = frameRef.current?.contentWindow
    if (!win) return
    try {
      win.__ARS_API__ = window.__ARS_API__
      win.__ARS_TOKEN__ = window.__ARS_TOKEN__
    } catch {
      /* 別オリジンなら触れないが、同じサイトから配信しているので通常は通る */
    }
  }

  // ビルドIDだけだと、アプリ本体（index-*.js）が古いキャッシュのままのとき
  // 古い ?v= を出し続け、シートを直したのに中身が変わらない。
  // 画面を開くたびに変わる値も足して、iframeには必ず取り直させる。
  // （シートはビルドの成果物ではなくハッシュが付かないため）
  const V = `${__BUILD_ID__}-${SESSION_ID}`
  const sheetUrl = `${import.meta.env.BASE_URL}research/sheet.html?v=${V}`
  const scoutUrl = `${import.meta.env.BASE_URL}research/scout.html?v=${V}`
  const url = tab === 'scout' ? scoutUrl
    : tab === 'listing' ? `${sheetUrl}&filter=adopted`
      : only ? `${sheetUrl}&only=${encodeURIComponent(only)}&p=${encodeURIComponent(sp.get('p') || 'draft')}`
        : sheetUrl

  // srcを空にしておき、設定を書き込んでから読み込ませる
  useEffect(() => {
    if (!isFrame) return
    const f = frameRef.current
    if (!f) return
    setReady(false)
    injectConfig()
    f.src = url
  }, [url, isFrame])

  return (
    <div className="research-page" style={{ display: 'flex', flexDirection: 'column',
      minWidth: 0 }}>
      {only && tab === 'sheet' ? (
        <div style={{ marginBottom: 8, flexShrink: 0 }}>
          <button className="btn btn-secondary btn-sm" onClick={() => setSp({})}>← 全部の商品を見る</button>
        </div>
      ) : (
      <div className="tab-scroll" style={{ display: 'flex', gap: 8, marginBottom: 10, flexShrink: 0 }}>
        {[
          { k: 'sheet', l: '📋 競合リサーチシート' },
          { k: 'scout', l: '🔎 セラースカウト' },
          { k: 'keep', l: '🤝 商品キープ' },
          { k: 'images', l: '🎨 画像依頼' },
          { k: 'old', l: '🏷 採用商品' },
          { k: 'repack', l: '📦 再梱包指示' },
        ].map(t => (
          <button key={t.k} onClick={() => setTab(t.k)}
            className={`btn ${tab === t.k ? 'btn-primary' : 'btn-secondary'}`}>
            {t.l}
          </button>
        ))}
        {isFrame && (
          <a className="btn btn-secondary" href={url} target="_blank" rel="noreferrer"
            style={{ marginLeft: 'auto', textDecoration: 'none' }}>
            新しいタブで開く
          </a>
        )}
      </div>
      )}

      {/* シートとスカウトは配布版のHTMLをそのまま使う。作り直すと見た目も
          機能も変わるため。保存先とAPIの向き先だけ差し替えている。
          商品登録はReactなので、iframeは外して直接描く */}
      {isFrame ? (
        <div style={{
          flex: 1, minHeight: 0, border: '1px solid #e5e7eb',
          borderRadius: 8, overflow: 'hidden', background: '#fff',
        }}>
          <iframe
            key={tab}
            ref={frameRef}
            title={tab === 'scout' ? 'セラースカウト' : '競合リサーチシート'}
            style={{ width: '100%', height: '100%', border: 'none', display: 'block' }}
            onLoad={() => { injectConfig(); setReady(true) }}
          />
        </div>
      ) : tab === 'keep' ? (
        <div style={{ flex: 1, minHeight: 0, minWidth: 0 }}>
          <KeepClaimsPage />
        </div>
      ) : tab === 'images' ? (
        <div style={{ flex: 1, minHeight: 0, minWidth: 0 }}>
          <ImageRequestsPage />
        </div>
      ) : tab === 'repack' ? (
        <div style={{ flex: 1, minHeight: 0, minWidth: 0 }}>
          <RepackPage />
        </div>
      ) : (
        <div style={{ flex: 1, minHeight: 0, minWidth: 0 }}>
          <ListingTab />
        </div>
      )}
    </div>
  )
}
