from pydantic_settings import BaseSettings
from typing import Optional

class Settings(BaseSettings):
    APP_NAME: str = "中国輸入管理ツール"
    DATABASE_URL: str = "sqlite:///./china_import.db"
    SECRET_KEY: str = "change-me-in-production"

    # Amazon SP-API
    SP_API_REFRESH_TOKEN: Optional[str] = None
    SP_API_LWA_APP_ID: Optional[str] = None
    SP_API_LWA_CLIENT_SECRET: Optional[str] = None
    SP_API_AWS_ACCESS_KEY: Optional[str] = None
    SP_API_AWS_SECRET_KEY: Optional[str] = None
    SP_API_ROLE_ARN: Optional[str] = None
    SP_API_MARKETPLACE: str = "JP"
    # タオタロウ（代理購入）のAPI。トークンは "ID|シークレット" の形で、
    # 縦棒を含めた全体で1つ。発注権限そのものなのでサーバー側だけで持つ
    TAOTARO_API_TOKEN: Optional[str] = None
    # 商品キープの共有ページを開くための合言葉。相手に渡すURLに入れる。
    # 空なら共有ページは開けない（既定で閉じておく）
    KEEP_SHARE_TOKEN: Optional[str] = None
    # 携帯に届いた1688の認証SMSを、携帯の自動化から受け取るための合言葉。
    # 空なら受け取らない（既定で閉じておく）
    LOGIN_CODE_SMS_TOKEN: Optional[str] = None
    TAOTARO_API_BASE: str = "https://api.yiwutaro.com"
    # 出品に使う。セラーセントラルの「出品用アカウント情報」に出ている出品者ID
    SP_API_SELLER_ID: Optional[str] = None

    # Tool4Seller
    TOOL4SELLER_EMAIL: Optional[str] = None
    TOOL4SELLER_PASSWORD: Optional[str] = None
    TOOL4SELLER_SHOP_ID: Optional[str] = None

    # マネーフォワード クラウド会計 API（読み取り専用で使う）。
    # アプリポータルで発行したAPIキー（mf_api_pro_...）。これ自体が
    # 会計を書き換えられる権限なので、サーバー側だけで持つ
    MF_API_KEY: Optional[str] = None

    # Amazon Ads API
    ADS_API_CLIENT_ID: Optional[str] = None
    ADS_API_CLIENT_SECRET: Optional[str] = None
    ADS_API_REFRESH_TOKEN: Optional[str] = None

    # Chatwork。画像作成指示書を外注さんへそのまま送るのに使う。
    # トークンはそのアカウントとして書き込める権限そのものなのでサーバー側だけで持つ
    CHATWORK_API_TOKEN: Optional[str] = None
    CHATWORK_API_BASE: str = "https://api.chatwork.com/v2"
    # よく使う送り先。画面で選んだものが優先される
    CHATWORK_DEFAULT_ROOM_ID: Optional[str] = None

    # LINE（Messaging API）。秘書の毎朝の知らせに使う。
    # トークンはそのアカウントとして送れる権限そのものなので、
    # ブラウザには渡さずサーバーで持つ（Chatworkと同じ扱い）
    LINE_CHANNEL_TOKEN: Optional[str] = None
    LINE_TO: Optional[str] = None            # 送り先のユーザーID（Uから始まる）
    # 予備のアカウント。上の無料枠（月200通）を使い切ったら、2→5の順に送る。
    # 送り先IDは、同じプロバイダーのアカウントなら上と同じなので空でよい
    LINE_CHANNEL_TOKEN_2: Optional[str] = None
    LINE_TO_2: Optional[str] = None
    LINE_CHANNEL_TOKEN_3: Optional[str] = None
    LINE_TO_3: Optional[str] = None
    LINE_CHANNEL_TOKEN_4: Optional[str] = None
    LINE_TO_4: Optional[str] = None
    LINE_CHANNEL_TOKEN_5: Optional[str] = None
    LINE_TO_5: Optional[str] = None
    # LINEで話しかけてもらうとき、本当にLINEから届いたかを確かめる鍵。
    # いつものアカウントのチャネルシークレット。空なら受け取らない
    LINE_CHANNEL_SECRET: Optional[str] = None
    # LINEの文章をクロコに渡すときに起こす、クラウドの定期タスクの番号と合言葉
    CROCO_TALK_TRIGGER: Optional[str] = None
    CROCO_TALK_TOKEN: Optional[str] = None

    # Gemini（Google AI Studio）。A+やサムネの画像を作るのに使う。
    # キーはそのまま課金につながるのでサーバー側だけで持つ
    GEMINI_API_KEY: Optional[str] = None

    # 楽天ウェブサービス（IchibaItem/Search、SEO順位チェック用）
    RAKUTEN_APP_ID: Optional[str] = None
    RAKUTEN_ACCESS_KEY: Optional[str] = None

    class Config:
        env_file = ".env"
        # .env はバックエンドだけでなくローカルのバッチスクリプトとも共用しており、
        # ここに定義していないキー（AUTH_SERVICE_TOKEN等）が入ることがある。
        # 既定のforbidだと起動自体が落ちるので、知らないキーは無視する
        extra = "ignore"

settings = Settings()
