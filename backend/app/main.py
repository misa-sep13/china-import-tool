import ctypes
import gc

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from app.core.database import Base, engine
from app.api.routes import products, orders, settings, fba, invoices, price_adjustments, analytics, shipment_orders, fba_plan, taotaro
from app.api.routes import order_logic_routes
from app.api.routes import keep_claims
from app.api.routes import image_requests
from app.api.routes import work_status
from app.api.routes import mercari
from app.api.routes import materials
from app.api.routes import accounting
from app.api.routes import card_expense
from app.api.routes import rakuten_shipping_daily
from app.api.routes import amazon_sales
from app.api.routes import season as season_routes
from app.api.routes import amazon_serp as amazon_serp_routes
from app.api.routes import scout_sift
from app.api.routes import rakuten_ads
from app.api.routes import inventory_snapshots
from app.api.routes import material_costs
from app.api.routes import cost_histories
from app.api.routes import amazon_research
from app.api.routes import amazon_candidates
from app.api.routes import repack
from app.api.routes import amazon_listings
from app.api.routes import scout
from app.api.routes import welfare
from app.api.routes import wholesale
from app.api.routes import rakuten
from app.api.routes import ads
from app.api.routes import review as review_routes
from app.api.routes import keyword_analysis as keyword_analysis_routes
from app.api.routes import seo as seo_routes
from app.api.routes import auth as auth_routes
from app.api.routes import activity_log as activity_log_routes
from app.api.routes import research as research_routes
from app.api.routes import product_drafts as product_draft_routes
from app.api.routes import import_permits as import_permit_routes
from app.api.routes import automations as automation_routes
from app.api.routes import image_intake as image_intake_routes
from app.api.routes import ship_go as ship_go_routes
from app.api.routes import ship_track as ship_track_routes
from app.api.routes import yamato_claims as yamato_claims_routes
from app.api.routes import chatwork as chatwork_routes
from app.api.routes import qty_asks as qty_ask_routes
from app.api.routes import product_plans as product_plan_routes
from app.api.routes import draft_jobs as draft_job_routes
from app.api.routes import secretary as secretary_routes
from app.api.routes import line_talk as line_talk_routes
from app.models import automation_run as automation_run_models
from app.models import invoice as invoice_models
from app.models import order_history as order_history_models
from app.models import daily_sales as daily_sales_models
from app.models import keep_claim as keep_claim_models
from app.models import warehouse_left as warehouse_left_models
from app.models import image_request as image_request_models
from app.models import image_delivery as image_delivery_models
from app.models import price_log as price_log_models
from app.models import repack_instruction as repack_instruction_models
from app.models import rakuten_product as rakuten_product_models
from app.models import rakuten_order as rakuten_order_models
from app.models import rakuten_settings as rakuten_settings_models
from app.models import shipment_order as shipment_order_models
from app.models import inventory_reflection_log as inventory_reflection_log_models
from app.models import rakuten_ss_sales as rakuten_ss_sales_models
from app.models import rakuten_sales as rakuten_sales_models
from app.models import processed_order as processed_order_models
from app.models import welfare as welfare_models
from app.models import ads as ads_models
from app.models import ads_auto as ads_auto_models
from app.models import ads_ops as ads_ops_models
from app.models import rakuten_item_analysis as rakuten_item_analysis_models
from app.models import amazon_action as amazon_action_models
from app.models import review as review_models
from app.models import keyword_analysis as keyword_analysis_models
from app.models import seo as seo_models
from app.models import rakuten_daily_sales as rakuten_daily_sales_models
from app.models import rms_push_failure as rms_push_failure_models
from app.models import inventory_snapshot as inventory_snapshot_models
from app.models import material_cost as material_cost_models
from app.models import cost_history as cost_history_models
from app.models import amazon_research as amazon_research_models
from app.models import scout as scout_models
from app.models import activity_log as activity_log_models
from app.models import research as research_models
from app.models import wholesale as wholesale_models
from app.models import product_draft as product_draft_models
from app.models import amazon_listing as amazon_listing_models
from app.models import amazon_research_page as amazon_research_page_models
from app.models import amazon_product_type_memo as amazon_product_type_memo_models
from app.models import import_permit as import_permit_models
from app.models import work_status as work_status_models
from app.models import rakuten_shipping_daily as rakuten_shipping_daily_models
from app.models import rakuten_ad as rakuten_ad_models
from app.models import page_snapshot as page_snapshot_models
from app.models import secretary as secretary_models
from app.models import amazon_money as amazon_money_models
from app.models import amazon_storage_fee as amazon_storage_fee_models
from app.models import market_trend as market_trend_models
from app.models import amazon_serp as amazon_serp_models
from app.models import qty_ask as qty_ask_models  # noqa: F401
from app.models import yamato_claim as yamato_claim_models  # noqa: F401
from app.models import product_plan as product_plan_models  # noqa: F401
from app.models import draft_job as draft_job_models  # noqa: F401
from app.models import line_talk as line_talk_models  # noqa: F401

def _migrate():
    from sqlalchemy import text, inspect
    import logging
    logger = logging.getLogger("migrate")

    import app.models.inventory_event  # noqa: F401
    import app.models.material_order   # noqa: F401
    import app.models.taotaro_transaction  # noqa: F401
    import app.models.wholesale_receipt  # noqa: F401
    import app.models.billing_line  # noqa: F401
    import app.models.wholesale_invoice  # noqa: F401
    import app.models.wholesale_cost_change  # noqa: F401
    import app.models.amazon_candidate  # noqa: F401
    import app.models.taotaro_send_order  # noqa: F401
    import app.models.bank_payment  # noqa: F401
    import app.models.taotaro_order_channel  # noqa: F401
    import app.models.card_expense  # noqa: F401
    Base.metadata.create_all(bind=engine)

    migrations = [
        ("rakuten_products","amazon_sku",   "ALTER TABLE rakuten_products ADD COLUMN amazon_sku VARCHAR"),
        ("amazon_listing_images","archived",  "ALTER TABLE amazon_listing_images ADD COLUMN archived BOOLEAN DEFAULT FALSE"),
        ("rakuten_products","orphan_ok",      "ALTER TABLE rakuten_products ADD COLUMN orphan_ok BOOLEAN DEFAULT FALSE"),
        ("rakuten_products","photo_url",      "ALTER TABLE rakuten_products ADD COLUMN photo_url VARCHAR"),
        ("draft_jobs","chain",                  "ALTER TABLE draft_jobs ADD COLUMN chain TEXT"),
        ("draft_jobs","note",                   "ALTER TABLE draft_jobs ADD COLUMN note TEXT"),
        ("import_permits","kind",                "ALTER TABLE import_permits ADD COLUMN kind VARCHAR DEFAULT 'permit'"),
        ("products",      "delivery_note",       "ALTER TABLE products ADD COLUMN delivery_note TEXT"),
        ("amazon_listings", "delivery_note",     "ALTER TABLE amazon_listings ADD COLUMN delivery_note TEXT"),
        ("amazon_listings", "taotaro_inspect",   "ALTER TABLE amazon_listings ADD COLUMN taotaro_inspect TEXT"),
        ("products",      "selling_price",       "ALTER TABLE products ADD COLUMN selling_price FLOAT"),
        ("products",      "fba_fee",             "ALTER TABLE products ADD COLUMN fba_fee FLOAT"),
        ("products",      "amazon_fee_rate",     "ALTER TABLE products ADD COLUMN amazon_fee_rate FLOAT DEFAULT 0.1"),
        ("products",      "fba_ship_fee",        "ALTER TABLE products ADD COLUMN fba_ship_fee FLOAT"),
        ("products",      "fees_updated_at",     "ALTER TABLE products ADD COLUMN fees_updated_at TIMESTAMP"),
        ("products",      "price_auto_adjust",   "ALTER TABLE products ADD COLUMN price_auto_adjust BOOLEAN DEFAULT TRUE"),
        ("products",      "price_max",           "ALTER TABLE products ADD COLUMN price_max FLOAT"),
        ("products",      "spec",                "ALTER TABLE products ADD COLUMN spec VARCHAR"),
        ("products",      "customer_memo",       "ALTER TABLE products ADD COLUMN customer_memo TEXT"),
        ("products",      "supplier",            "ALTER TABLE products ADD COLUMN supplier VARCHAR DEFAULT 'タオタロウ'"),
        ("order_settings","taotaro_web_cookie",  "ALTER TABLE order_settings ADD COLUMN taotaro_web_cookie TEXT"),
        ("order_settings","accounting_share_token", "ALTER TABLE order_settings ADD COLUMN accounting_share_token VARCHAR"),
        ("billing_lines","taxable", "ALTER TABLE billing_lines ADD COLUMN taxable BOOLEAN DEFAULT TRUE"),
        # 配達の見回り。配達完了の日時と、催促・自動入荷の結果を持つ
        ("shipment_orders","delivered_at", "ALTER TABLE shipment_orders ADD COLUMN delivered_at TIMESTAMP WITH TIME ZONE"),
        ("shipment_orders","reminded_at", "ALTER TABLE shipment_orders ADD COLUMN reminded_at TIMESTAMP WITH TIME ZONE"),
        ("shipment_orders","auto_receive_note", "ALTER TABLE shipment_orders ADD COLUMN auto_receive_note TEXT"),
        ("order_settings","delivery_watch", "ALTER TABLE order_settings ADD COLUMN delivery_watch TEXT"),
        ("order_settings","order_method", "ALTER TABLE order_settings ADD COLUMN order_method VARCHAR DEFAULT 'daily'"),
        ("order_settings","daily_target_days", "ALTER TABLE order_settings ADD COLUMN daily_target_days INTEGER DEFAULT 70"),
        ("manual_expenses","taxable",       "ALTER TABLE manual_expenses ADD COLUMN taxable BOOLEAN DEFAULT TRUE"),
        ("order_settings","cost_watch", "ALTER TABLE order_settings ADD COLUMN cost_watch TEXT"),
        ("order_settings","auto_cost_from_permit", "ALTER TABLE order_settings ADD COLUMN auto_cost_from_permit BOOLEAN DEFAULT TRUE"),
        ("order_settings","auto_receive_on_delivery", "ALTER TABLE order_settings ADD COLUMN auto_receive_on_delivery BOOLEAN DEFAULT TRUE"),
        ("order_settings","auto_bank_from_mf", "ALTER TABLE order_settings ADD COLUMN auto_bank_from_mf BOOLEAN DEFAULT TRUE"),
        ("order_settings","auto_card_from_mf", "ALTER TABLE order_settings ADD COLUMN auto_card_from_mf BOOLEAN DEFAULT TRUE"),
        ("order_settings","auto_t4s_cost", "ALTER TABLE order_settings ADD COLUMN auto_t4s_cost BOOLEAN DEFAULT TRUE"),
        ("sale_windows","ads_participate", "ALTER TABLE sale_windows ADD COLUMN ads_participate BOOLEAN DEFAULT TRUE"),
        ("card_transactions","source", "ALTER TABLE card_transactions ADD COLUMN source VARCHAR DEFAULT 'csv'"),
        ("card_transactions","non_taxable", "ALTER TABLE card_transactions ADD COLUMN non_taxable BOOLEAN DEFAULT FALSE"),
        ("manual_expenses","source", "ALTER TABLE manual_expenses ADD COLUMN source VARCHAR DEFAULT 'manual'"),
        ("manual_expenses","ref", "ALTER TABLE manual_expenses ADD COLUMN ref VARCHAR"),
        ("manual_expenses","channel", "ALTER TABLE manual_expenses ADD COLUMN channel VARCHAR DEFAULT 'rakuten'"),
        ("order_settings","receive_remind_days", "ALTER TABLE order_settings ADD COLUMN receive_remind_days INTEGER DEFAULT 2"),
        ("amazon_listing_children","attrs", "ALTER TABLE amazon_listing_children ADD COLUMN attrs TEXT"),
        ("order_settings","cny_closed_before",   "ALTER TABLE order_settings ADD COLUMN cny_closed_before INTEGER DEFAULT 7"),
        ("order_settings","cny_closed_after",    "ALTER TABLE order_settings ADD COLUMN cny_closed_after INTEGER DEFAULT 15"),
        ("order_settings","national_closed_days","ALTER TABLE order_settings ADD COLUMN national_closed_days INTEGER DEFAULT 7"),
        ("order_settings","send_order_states",  "ALTER TABLE order_settings ADD COLUMN send_order_states TEXT"),
        ("order_settings","fba_target_days",   "ALTER TABLE order_settings ADD COLUMN fba_target_days INTEGER DEFAULT 0"),
        ("products",      "discontinued",        "ALTER TABLE products ADD COLUMN discontinued BOOLEAN DEFAULT FALSE"),
        ("products",      "no_auto_check",       "ALTER TABLE products ADD COLUMN no_auto_check BOOLEAN DEFAULT FALSE"),
        ("products",      "order_lot",           "ALTER TABLE products ADD COLUMN order_lot INTEGER"),
        ("products",      "order_lot_each",      "ALTER TABLE products ADD COLUMN order_lot_each BOOLEAN DEFAULT FALSE"),
        ("products",      "season_keyword",      "ALTER TABLE products ADD COLUMN season_keyword VARCHAR"),
        ("amazon_serps",  "debug",               "ALTER TABLE amazon_serps ADD COLUMN debug TEXT"),
        ("amazon_serps",  "seen_at",             "ALTER TABLE amazon_serps ADD COLUMN seen_at TIMESTAMP WITH TIME ZONE"),
        ("amazon_research_reviews", "photos",    "ALTER TABLE amazon_research_reviews ADD COLUMN photos TEXT"),
        ("order_settings","exchange_rate",        "ALTER TABLE order_settings ADD COLUMN exchange_rate FLOAT DEFAULT 21.0"),
        ("order_settings","price_adjust_enabled", "ALTER TABLE order_settings ADD COLUMN price_adjust_enabled BOOLEAN DEFAULT FALSE"),
        ("order_settings","price_drop_threshold", "ALTER TABLE order_settings ADD COLUMN price_drop_threshold FLOAT DEFAULT 0.20"),
        ("order_settings","price_change_pct",     "ALTER TABLE order_settings ADD COLUMN price_change_pct FLOAT DEFAULT 0.03"),
        ("order_settings","min_profit_rate",      "ALTER TABLE order_settings ADD COLUMN min_profit_rate FLOAT DEFAULT 0.10"),
        ("order_settings","new_product_exclude_vine",  "ALTER TABLE order_settings ADD COLUMN new_product_exclude_vine BOOLEAN DEFAULT TRUE"),
        ("order_settings","lead_days",        "ALTER TABLE order_settings ADD COLUMN lead_days INTEGER DEFAULT 75"),
        ("order_settings","weight_d90",       "ALTER TABLE order_settings ADD COLUMN weight_d90 FLOAT DEFAULT 0.30"),
        ("order_settings","sale_multiplier",  "ALTER TABLE order_settings ADD COLUMN sale_multiplier FLOAT DEFAULT 3.0"),
        # 楽天商品マスタ 追加フィールド
        ("rakuten_products","spec",             "ALTER TABLE rakuten_products ADD COLUMN spec VARCHAR"),
        ("rakuten_products","rakuten_item_url", "ALTER TABLE rakuten_products ADD COLUMN rakuten_item_url VARCHAR"),
        ("rakuten_products","rakuten_sku_id",   "ALTER TABLE rakuten_products ADD COLUMN rakuten_sku_id VARCHAR"),
        ("rakuten_products","supplier",         "ALTER TABLE rakuten_products ADD COLUMN supplier VARCHAR"),
        ("rakuten_products","standard_stock",   "ALTER TABLE rakuten_products ADD COLUMN standard_stock INTEGER DEFAULT 0"),
        ("rakuten_products","customer_memo",    "ALTER TABLE rakuten_products ADD COLUMN customer_memo TEXT"),
        ("rakuten_products","notes",            "ALTER TABLE rakuten_products ADD COLUMN notes TEXT"),
        ("rakuten_products","set_components",   "ALTER TABLE rakuten_products ADD COLUMN set_components TEXT"),
        ("rakuten_products","is_component",       "ALTER TABLE rakuten_products ADD COLUMN is_component BOOLEAN DEFAULT FALSE"),
        ("rakuten_settings","rms_service_secret", "ALTER TABLE rakuten_settings ADD COLUMN rms_service_secret VARCHAR"),
        ("rakuten_settings","rms_license_key",    "ALTER TABLE rakuten_settings ADD COLUMN rms_license_key VARCHAR"),
        ("rakuten_settings","rms_key_expires_at",  "ALTER TABLE rakuten_settings ADD COLUMN rms_key_expires_at DATE"),
        ("rakuten_settings","sub_status_names",   "ALTER TABLE rakuten_settings ADD COLUMN sub_status_names TEXT"),
        ("rakuten_products","sales_90",            "ALTER TABLE rakuten_products ADD COLUMN sales_90 INTEGER DEFAULT 0"),
        ("rakuten_products","stockout_days_90",    "ALTER TABLE rakuten_products ADD COLUMN stockout_days_90 INTEGER DEFAULT 0"),
        ("rakuten_products","selling_price",       "ALTER TABLE rakuten_products ADD COLUMN selling_price FLOAT"),
        ("rakuten_products","cost_jpy",            "ALTER TABLE rakuten_products ADD COLUMN cost_jpy FLOAT"),
        ("rakuten_settings","commission_rate",     "ALTER TABLE rakuten_settings ADD COLUMN commission_rate FLOAT DEFAULT 0.12"),
        ("rakuten_products","shipping_fee",        "ALTER TABLE rakuten_products ADD COLUMN shipping_fee INTEGER DEFAULT 180"),
        ("rakuten_settings","default_shipping_fee", "ALTER TABLE rakuten_settings ADD COLUMN default_shipping_fee INTEGER DEFAULT 180"),
        ("rakuten_products","supplier_spec",       "ALTER TABLE rakuten_products ADD COLUMN supplier_spec VARCHAR"),
        ("rakuten_products","invoice_note",        "ALTER TABLE rakuten_products ADD COLUMN invoice_note TEXT"),
        ("rakuten_products","purchase_components", "ALTER TABLE rakuten_products ADD COLUMN purchase_components TEXT"),
        ("rakuten_order_history","stage",          "ALTER TABLE rakuten_order_history ADD COLUMN stage INTEGER DEFAULT 1"),
        # 就労支援在庫 追加フィールド
        ("welfare_inventory_items","product_id",             "ALTER TABLE welfare_inventory_items ADD COLUMN product_id INTEGER"),
        ("welfare_inventory_items","sku",                    "ALTER TABLE welfare_inventory_items ADD COLUMN sku VARCHAR"),
        ("welfare_inventory_items","name_jp",                "ALTER TABLE welfare_inventory_items ADD COLUMN name_jp VARCHAR"),
        ("welfare_inventory_items","name_cn",                "ALTER TABLE welfare_inventory_items ADD COLUMN name_cn TEXT"),
        ("welfare_inventory_items","supplier_spec",          "ALTER TABLE welfare_inventory_items ADD COLUMN supplier_spec VARCHAR"),
        ("welfare_inventory_items","buy_url",                "ALTER TABLE welfare_inventory_items ADD COLUMN buy_url TEXT"),
        ("welfare_inventory_items","image_data_url",         "ALTER TABLE welfare_inventory_items ADD COLUMN image_data_url TEXT"),
        ("welfare_inventory_items","unit_per_set",           "ALTER TABLE welfare_inventory_items ADD COLUMN unit_per_set INTEGER DEFAULT 1"),
        ("welfare_inventory_items","total_received_units",   "ALTER TABLE welfare_inventory_items ADD COLUMN total_received_units INTEGER DEFAULT 0"),
        ("welfare_inventory_items","total_received_qty",     "ALTER TABLE welfare_inventory_items ADD COLUMN total_received_qty INTEGER DEFAULT 0"),
        ("welfare_inventory_items","withdrawn_qty",          "ALTER TABLE welfare_inventory_items ADD COLUMN withdrawn_qty INTEGER DEFAULT 0"),
        ("welfare_inventory_items","remaining_qty",          "ALTER TABLE welfare_inventory_items ADD COLUMN remaining_qty INTEGER DEFAULT 0"),
        ("welfare_inventory_items","instruction",            "ALTER TABLE welfare_inventory_items ADD COLUMN instruction TEXT"),
        ("welfare_inventory_items","note",                   "ALTER TABLE welfare_inventory_items ADD COLUMN note TEXT"),
        ("welfare_inventory_items","last_received_at",       "ALTER TABLE welfare_inventory_items ADD COLUMN last_received_at TIMESTAMP"),
        ("welfare_inventory_items","created_at",             "ALTER TABLE welfare_inventory_items ADD COLUMN created_at TIMESTAMP"),
        ("welfare_inventory_items","updated_at",             "ALTER TABLE welfare_inventory_items ADD COLUMN updated_at TIMESTAMP"),
        ("welfare_inventory_movements","item_id",            "ALTER TABLE welfare_inventory_movements ADD COLUMN item_id INTEGER"),
        ("welfare_inventory_movements","product_id",         "ALTER TABLE welfare_inventory_movements ADD COLUMN product_id INTEGER"),
        ("welfare_inventory_movements","sku",                "ALTER TABLE welfare_inventory_movements ADD COLUMN sku VARCHAR"),
        ("welfare_inventory_movements","movement_type",      "ALTER TABLE welfare_inventory_movements ADD COLUMN movement_type VARCHAR"),
        ("welfare_inventory_movements","source_file",        "ALTER TABLE welfare_inventory_movements ADD COLUMN source_file VARCHAR"),
        ("welfare_inventory_movements","source_sheet",       "ALTER TABLE welfare_inventory_movements ADD COLUMN source_sheet VARCHAR"),
        ("welfare_inventory_movements","source_order_no",    "ALTER TABLE welfare_inventory_movements ADD COLUMN source_order_no VARCHAR"),
        ("welfare_inventory_movements","name_cn",            "ALTER TABLE welfare_inventory_movements ADD COLUMN name_cn TEXT"),
        ("welfare_inventory_movements","supplier_spec",      "ALTER TABLE welfare_inventory_movements ADD COLUMN supplier_spec VARCHAR"),
        ("welfare_inventory_movements","buy_url",            "ALTER TABLE welfare_inventory_movements ADD COLUMN buy_url TEXT"),
        ("welfare_inventory_movements","units",              "ALTER TABLE welfare_inventory_movements ADD COLUMN units INTEGER DEFAULT 0"),
        ("welfare_inventory_movements","qty",                "ALTER TABLE welfare_inventory_movements ADD COLUMN qty INTEGER DEFAULT 0"),
        ("welfare_inventory_movements","note",               "ALTER TABLE welfare_inventory_movements ADD COLUMN note TEXT"),
        ("welfare_inventory_movements","created_at",         "ALTER TABLE welfare_inventory_movements ADD COLUMN created_at TIMESTAMP"),
        ("welfare_work_instructions","product_id",           "ALTER TABLE welfare_work_instructions ADD COLUMN product_id INTEGER"),
        ("welfare_work_instructions","sku",                  "ALTER TABLE welfare_work_instructions ADD COLUMN sku VARCHAR"),
        ("welfare_work_instructions","order_date",           "ALTER TABLE welfare_work_instructions ADD COLUMN order_date VARCHAR"),
        ("welfare_work_instructions","source_file",          "ALTER TABLE welfare_work_instructions ADD COLUMN source_file VARCHAR"),
        ("welfare_work_instructions","source_sheet",         "ALTER TABLE welfare_work_instructions ADD COLUMN source_sheet VARCHAR"),
        ("welfare_work_instructions","source_order_no",      "ALTER TABLE welfare_work_instructions ADD COLUMN source_order_no VARCHAR"),
        ("welfare_work_instructions","name_jp",              "ALTER TABLE welfare_work_instructions ADD COLUMN name_jp VARCHAR"),
        ("welfare_work_instructions","source_product_name",  "ALTER TABLE welfare_work_instructions ADD COLUMN source_product_name TEXT"),
        ("welfare_work_instructions","color",                "ALTER TABLE welfare_work_instructions ADD COLUMN color VARCHAR"),
        ("welfare_work_instructions","size",                 "ALTER TABLE welfare_work_instructions ADD COLUMN size VARCHAR"),
        ("welfare_work_instructions","supplier_spec",        "ALTER TABLE welfare_work_instructions ADD COLUMN supplier_spec VARCHAR"),
        ("welfare_work_instructions","buy_url",              "ALTER TABLE welfare_work_instructions ADD COLUMN buy_url TEXT"),
        ("welfare_work_instructions","image_data_url",       "ALTER TABLE welfare_work_instructions ADD COLUMN image_data_url TEXT"),
        ("welfare_work_instructions","unit_price",           "ALTER TABLE welfare_work_instructions ADD COLUMN unit_price VARCHAR"),
        ("welfare_work_instructions","units",                "ALTER TABLE welfare_work_instructions ADD COLUMN units INTEGER DEFAULT 0"),
        ("welfare_work_instructions","unit_per_set",         "ALTER TABLE welfare_work_instructions ADD COLUMN unit_per_set INTEGER DEFAULT 1"),
        ("welfare_work_instructions","qty",                  "ALTER TABLE welfare_work_instructions ADD COLUMN qty INTEGER DEFAULT 0"),
        ("welfare_work_instructions","instruction",          "ALTER TABLE welfare_work_instructions ADD COLUMN instruction TEXT"),
        ("welfare_work_instructions","remaining_units",      "ALTER TABLE welfare_work_instructions ADD COLUMN remaining_units INTEGER DEFAULT 0"),
        ("welfare_work_instructions","remaining_qty",        "ALTER TABLE welfare_work_instructions ADD COLUMN remaining_qty INTEGER DEFAULT 0"),
        ("welfare_work_instructions","note",                 "ALTER TABLE welfare_work_instructions ADD COLUMN note TEXT"),
        ("welfare_work_instructions","created_at",           "ALTER TABLE welfare_work_instructions ADD COLUMN created_at TIMESTAMP"),
        ("welfare_work_instructions","updated_at",           "ALTER TABLE welfare_work_instructions ADD COLUMN updated_at TIMESTAMP"),
        # インボイス：輸入許可書情報
        # Amazon商品マスタ：区分
        ("products",      "category",            "ALTER TABLE products ADD COLUMN category VARCHAR DEFAULT '標準'"),
        ("invoices","customs_duty",          "ALTER TABLE invoices ADD COLUMN customs_duty INTEGER DEFAULT 0"),
        ("invoices","consumption_tax",       "ALTER TABLE invoices ADD COLUMN consumption_tax INTEGER DEFAULT 0"),
        ("invoices","local_consumption_tax", "ALTER TABLE invoices ADD COLUMN local_consumption_tax INTEGER DEFAULT 0"),
        ("invoices","total_tax",             "ALTER TABLE invoices ADD COLUMN total_tax INTEGER DEFAULT 0"),
        ("invoices","bl_number",             "ALTER TABLE invoices ADD COLUMN bl_number VARCHAR"),
        ("invoices","declaration_no",        "ALTER TABLE invoices ADD COLUMN declaration_no VARCHAR"),
        ("invoices","import_tax_jpy",        "ALTER TABLE invoices ADD COLUMN import_tax_jpy FLOAT DEFAULT 0"),
        # インボイス明細：申告欄ごとの税率で計算した内訳
        ("invoice_items","tax_alloc_jpy",    "ALTER TABLE invoice_items ADD COLUMN tax_alloc_jpy FLOAT DEFAULT 0"),
        ("invoice_items","duty_jpy",         "ALTER TABLE invoice_items ADD COLUMN duty_jpy FLOAT DEFAULT 0"),
        ("invoice_items","col_no",           "ALTER TABLE invoice_items ADD COLUMN col_no INTEGER"),
        ("invoice_items","tariff_rate",      "ALTER TABLE invoice_items ADD COLUMN tariff_rate FLOAT DEFAULT 0"),
        # Amazon商品マスタ：円建て原価（priceは元単価のまま残す）
        ("products","cost_jpy",              "ALTER TABLE products ADD COLUMN cost_jpy FLOAT"),
        # Amazon商品マスタ：発注用付属品（楽天のpurchase_componentsと同じ役割）
        ("products","purchase_components",   "ALTER TABLE products ADD COLUMN purchase_components TEXT"),
        # 画像依頼：仕入元（1688）のページ。デザイナーが素材を見るのに要る
        ("image_requests","main_url",        "ALTER TABLE image_requests ADD COLUMN main_url TEXT"),
        # リサーチシートの認証チェックの結果（JSON文字列）
        ("amazon_research_pages","cert", "ALTER TABLE amazon_research_pages ADD COLUMN cert TEXT"),
        # 状況確認シートの工程。プルダウン1つから、3つのチェックに変えた
        ("work_statuses","step_order",   "ALTER TABLE work_statuses ADD COLUMN step_order BOOLEAN DEFAULT FALSE"),
        ("work_statuses","step_image",   "ALTER TABLE work_statuses ADD COLUMN step_image BOOLEAN DEFAULT FALSE"),
        ("work_statuses","step_listing", "ALTER TABLE work_statuses ADD COLUMN step_listing BOOLEAN DEFAULT FALSE"),
        ("image_requests","sort_order",        "ALTER TABLE image_requests ADD COLUMN sort_order INTEGER"),
        # 画像依頼：実物の情報と、届いた画像を見比べた印
        ("image_requests","facts",             "ALTER TABLE image_requests ADD COLUMN facts TEXT"),
        ("image_requests","checks",            "ALTER TABLE image_requests ADD COLUMN checks TEXT"),
        ("products","is_component",          "ALTER TABLE products ADD COLUMN is_component BOOLEAN DEFAULT FALSE"),
        # 発送用の梱包資材フラグ（宅配袋等）。商品原価には計上せず資材費として集計する
        ("products","is_material",           "ALTER TABLE products ADD COLUMN is_material BOOLEAN DEFAULT FALSE"),
        ("rakuten_products","is_material",   "ALTER TABLE rakuten_products ADD COLUMN is_material BOOLEAN DEFAULT FALSE"),
        # 前回スーパーセールの販売数（反映モードで発注数に上乗せする）
        ("rakuten_products","super_sale_qty", "ALTER TABLE rakuten_products ADD COLUMN super_sale_qty INTEGER DEFAULT 0"),
        # 通関料（船便のみ一律2000円）。輸入許可書には載らないので別枠で持つ
        ("material_costs","customs_fee_alloc_jpy",
         "ALTER TABLE material_costs ADD COLUMN customs_fee_alloc_jpy FLOAT DEFAULT 0"),
        ("invoice_items","customs_fee_alloc_jpy",
         "ALTER TABLE invoice_items ADD COLUMN customs_fee_alloc_jpy FLOAT DEFAULT 0"),
        ("invoices","customs_fee_jpy",
         "ALTER TABLE invoices ADD COLUMN customs_fee_jpy FLOAT DEFAULT 0"),
        # 売上管理：広告比率カラム
        ("rakuten_sales_summaries","ad_rate", "ALTER TABLE rakuten_sales_summaries ADD COLUMN ad_rate FLOAT"),
        # 売上管理：原価率（原価÷売上高）
        ("rakuten_sales_summaries","cost_rate", "ALTER TABLE rakuten_sales_summaries ADD COLUMN cost_rate FLOAT"),
        # レビューキャンペーン：判定キーワード
        ("review_campaigns","keywords", "ALTER TABLE review_campaigns ADD COLUMN keywords TEXT"),
        # キーワード分析：商品管理番号
        ("title_optimizations","manage_number", "ALTER TABLE title_optimizations ADD COLUMN manage_number VARCHAR"),
        # まとめ買い除外キャップ
        ("amazon_listing_images","role",
         "ALTER TABLE amazon_listing_images ADD COLUMN role VARCHAR"),
        # 出品原稿：商品のハイライト
        ("amazon_listings","highlight",
         "ALTER TABLE amazon_listings ADD COLUMN highlight TEXT"),
        # 推奨されるブラウズノードの手動指定
        ("amazon_listings","browse_node",
         "ALTER TABLE amazon_listings ADD COLUMN browse_node VARCHAR"),
        # 子ごとの入数（1冊と2冊セットが同じ商品にあるとき）
        ("amazon_listing_children","set_size",
         "ALTER TABLE amazon_listing_children ADD COLUMN set_size INTEGER"),
        # 再梱包指示書を代行会社へ見せるURLの鍵
        ("amazon_research_settings","repack_token",
         "ALTER TABLE amazon_research_settings ADD COLUMN repack_token VARCHAR"),
        ("rakuten_settings","order_qty_cap", "ALTER TABLE rakuten_settings ADD COLUMN order_qty_cap INTEGER DEFAULT 3"),
        # 中国の長期休暇（春節・国慶節）でリードタイムを自動延長する設定
        ("rakuten_settings","cny_closed_before",     "ALTER TABLE rakuten_settings ADD COLUMN cny_closed_before INTEGER DEFAULT 7"),
        ("rakuten_settings","cny_closed_after",      "ALTER TABLE rakuten_settings ADD COLUMN cny_closed_after INTEGER DEFAULT 15"),
        ("rakuten_settings","national_closed_days",  "ALTER TABLE rakuten_settings ADD COLUMN national_closed_days INTEGER DEFAULT 7"),
        # 在庫切れフラグ
        ("rakuten_daily_sales","is_stockout", "ALTER TABLE rakuten_daily_sales ADD COLUMN is_stockout BOOLEAN DEFAULT FALSE"),
        ("order_settings","order_qty_cap", "ALTER TABLE order_settings ADD COLUMN order_qty_cap INTEGER DEFAULT 3"),
        # リサーチ候補：前回バッチ時点のレビュー数（伸びを出すために引き継ぐ）
        ("research_candidates","prev_review_count",
         "ALTER TABLE research_candidates ADD COLUMN prev_review_count INTEGER"),
        ("research_candidates","prev_fetched_at",
         "ALTER TABLE research_candidates ADD COLUMN prev_fetched_at TIMESTAMP"),
        # Nintの売上データと突き合わせるキー（商品URL由来の "ショップ名/商品コード"）
        ("research_candidates","url_key",
         "ALTER TABLE research_candidates ADD COLUMN url_key VARCHAR"),
        ("research_watchlist_items","url_key",
         "ALTER TABLE research_watchlist_items ADD COLUMN url_key VARCHAR"),
        # FBA納品プラン用リードタイム詳細
        ("order_settings","lt_order_to_warehouse", "ALTER TABLE order_settings ADD COLUMN lt_order_to_warehouse INTEGER DEFAULT 7"),
        ("order_settings","lt_shipping_request", "ALTER TABLE order_settings ADD COLUMN lt_shipping_request INTEGER DEFAULT 7"),
        ("order_settings","lt_sea_to_fba", "ALTER TABLE order_settings ADD COLUMN lt_sea_to_fba INTEGER DEFAULT 18"),
        ("order_settings","lt_air_to_fba", "ALTER TABLE order_settings ADD COLUMN lt_air_to_fba INTEGER DEFAULT 10"),
        ("order_settings","free_storage_days", "ALTER TABLE order_settings ADD COLUMN free_storage_days INTEGER DEFAULT 90"),
        ("order_settings","air_threshold_days", "ALTER TABLE order_settings ADD COLUMN air_threshold_days INTEGER DEFAULT 18"),
        ("order_settings","hold_daily_threshold", "ALTER TABLE order_settings ADD COLUMN hold_daily_threshold FLOAT DEFAULT 0.1"),
        ("order_settings","china_calendar", "ALTER TABLE order_settings ADD COLUMN china_calendar TEXT"),
        # 配送依頼明細の在庫反映済みフラグ（未反映分だけ再取込するため）
        ("shipment_order_items","is_reflected", "ALTER TABLE shipment_order_items ADD COLUMN is_reflected BOOLEAN DEFAULT FALSE"),
        # 配送依頼明細の対象外フラグ（梱包材など在庫に入れる必要がない行を未反映カウントから除外）
        ("shipment_order_items","is_excluded", "ALTER TABLE shipment_order_items ADD COLUMN is_excluded BOOLEAN DEFAULT FALSE"),
        # 発注履歴ステータス管理
        ("order_history","status",            "ALTER TABLE order_history ADD COLUMN status VARCHAR DEFAULT 'ordered'"),
        ("order_history","arrived_at",        "ALTER TABLE order_history ADD COLUMN arrived_at TIMESTAMP"),
        ("order_history","taotaro_order_id",  "ALTER TABLE order_history ADD COLUMN taotaro_order_id VARCHAR"),
        # どこから・誰のログインで発注したか（二重発注の原因を追えるように）
        ("order_history","placed_via",        "ALTER TABLE order_history ADD COLUMN placed_via VARCHAR"),
        ("order_history","placed_by",         "ALTER TABLE order_history ADD COLUMN placed_by VARCHAR"),
        # タオタロウAPI発注。検品オプションと、一度確認できたSKUを商品ごとに覚える
        ("products","taotaro_inspect",    "ALTER TABLE products ADD COLUMN taotaro_inspect TEXT"),
        ("products","taotaro_product_id", "ALTER TABLE products ADD COLUMN taotaro_product_id INTEGER"),
        ("products","taotaro_sku_id",     "ALTER TABLE products ADD COLUMN taotaro_sku_id VARCHAR"),
        ("products","unit_weight_kg",     "ALTER TABLE products ADD COLUMN unit_weight_kg FLOAT"),
        ("products","pkg_l_cm",           "ALTER TABLE products ADD COLUMN pkg_l_cm FLOAT"),
        ("products","pkg_w_cm",           "ALTER TABLE products ADD COLUMN pkg_w_cm FLOAT"),
        ("products","pkg_h_cm",           "ALTER TABLE products ADD COLUMN pkg_h_cm FLOAT"),
        ("products","dims_updated_at",    "ALTER TABLE products ADD COLUMN dims_updated_at VARCHAR"),
        ("rakuten_products","taotaro_inspect",    "ALTER TABLE rakuten_products ADD COLUMN taotaro_inspect TEXT"),
        ("rakuten_products","taotaro_product_id", "ALTER TABLE rakuten_products ADD COLUMN taotaro_product_id INTEGER"),
        ("rakuten_products","taotaro_sku_id",     "ALTER TABLE rakuten_products ADD COLUMN taotaro_sku_id VARCHAR"),
        # 就労支援荷受けの在庫反映済みフラグ（荷受け処理後に残の数量だけ在庫化するため）
        ("welfare_work_instructions","is_reflected", "ALTER TABLE welfare_work_instructions ADD COLUMN is_reflected BOOLEAN DEFAULT FALSE"),
        ("welfare_work_instructions","reflected_at", "ALTER TABLE welfare_work_instructions ADD COLUMN reflected_at TIMESTAMP WITH TIME ZONE"),
        ("welfare_work_instructions","shipment_no", "ALTER TABLE welfare_work_instructions ADD COLUMN shipment_no VARCHAR"),
        ("welfare_inventory_movements","shipment_no", "ALTER TABLE welfare_inventory_movements ADD COLUMN shipment_no VARCHAR"),
        ("scout_baskets","register_requested_at", "ALTER TABLE scout_baskets ADD COLUMN register_requested_at TIMESTAMP WITH TIME ZONE"),
        ("scout_crawl_requests","kind", "ALTER TABLE scout_crawl_requests ADD COLUMN kind VARCHAR DEFAULT 'crawl'"),
        ("scout_crawl_requests","progress", "ALTER TABLE scout_crawl_requests ADD COLUMN progress TEXT"),
        ("amazon_research_settings","gs1_prefix", "ALTER TABLE amazon_research_settings ADD COLUMN gs1_prefix VARCHAR"),
        ("amazon_research_settings","brand_name", "ALTER TABLE amazon_research_settings ADD COLUMN brand_name VARCHAR"),
        # 販促品／レビュー特典フラグ。楽天に出品していないのでRMS push・発注推奨・
        # 在庫一覧の対象外にするが、就労支援在庫の数量把握のためマスタ登録は可能にする
        ("rakuten_products","is_promo", "ALTER TABLE rakuten_products ADD COLUMN is_promo BOOLEAN DEFAULT FALSE"),
        # 再梱包の作業依頼が、どの作業マスタから作られたか
        ("welfare_packing_orders","task_id",
         "ALTER TABLE welfare_packing_orders ADD COLUMN task_id INTEGER"),
        # 作業マスタの出所（seed=一括取り込み / manual=手で追加）
        ("welfare_packing_tasks","source",
         "ALTER TABLE welfare_packing_tasks ADD COLUMN source VARCHAR DEFAULT 'manual'"),
        # どの便の荷受けから作った依頼か（同じ便からの二重作成を防ぐ）
        ("welfare_packing_orders","source_batch",
         "ALTER TABLE welfare_packing_orders ADD COLUMN source_batch VARCHAR"),

        # 輸入許可書の、便を見分けるための値（重量・箱数・入港日・船/空）
        ("import_permits","cargo_weight",
         "ALTER TABLE import_permits ADD COLUMN cargo_weight FLOAT DEFAULT 0"),
        ("import_permits","package_count",
         "ALTER TABLE import_permits ADD COLUMN package_count INTEGER DEFAULT 0"),
        ("import_permits","arrival_date",
         "ALTER TABLE import_permits ADD COLUMN arrival_date VARCHAR"),
        ("import_permits","transport",
         "ALTER TABLE import_permits ADD COLUMN transport VARCHAR"),

        # 広告の除外一覧。「再開する」の予約をここに置く
        ("rakuten_ad_excluded","resume_requested",
         "ALTER TABLE rakuten_ad_excluded ADD COLUMN resume_requested BOOLEAN DEFAULT FALSE"),
        ("rakuten_ad_excluded","resume_error",
         "ALTER TABLE rakuten_ad_excluded ADD COLUMN resume_error VARCHAR"),

        # 状況確認シートに、タオタロウの注文IDを残す欄
        ("work_statuses","taotaro_oid",
         "ALTER TABLE work_statuses ADD COLUMN taotaro_oid VARCHAR"),

        # 状況確認シートの「発注後の問い合わせ・確認対応」
        ("work_statuses","step_followup",
         "ALTER TABLE work_statuses ADD COLUMN step_followup BOOLEAN DEFAULT FALSE"),

        # 楽天：クーポンと商品名を連動させるか
        ("daily_sales","vine_enrollment",
         "ALTER TABLE daily_sales ADD COLUMN vine_enrollment VARCHAR"),
        ("ads_launch","vine_enrollment",
         "ALTER TABLE ads_launch ADD COLUMN vine_enrollment VARCHAR"),
        ("ads_launch","vine_reviews",
         "ALTER TABLE ads_launch ADD COLUMN vine_reviews INTEGER"),
        ("ads_launch","vine_reviews_at",
         "ALTER TABLE ads_launch ADD COLUMN vine_reviews_at TIMESTAMP"),
        # Vineに出すかどうかの判断が済んだ印（vine_watch.py）
        ("products","vine_done_at",
         "ALTER TABLE products ADD COLUMN vine_done_at TIMESTAMP"),
        ("rakuten_growth_settings","coupon_caps",
         "ALTER TABLE rakuten_growth_settings ADD COLUMN coupon_caps TEXT"),
        ("rakuten_growth_settings","coupon_exclude_suppliers",
         "ALTER TABLE rakuten_growth_settings ADD COLUMN coupon_exclude_suppliers TEXT"),
        ("rakuten_growth_settings","title_link",
         "ALTER TABLE rakuten_growth_settings ADD COLUMN title_link BOOLEAN DEFAULT TRUE"),

        # 卸発注の入荷。create_all は既にある表に列を足さないので、ここで足す
        ("wholesale_orders","received_at",
         "ALTER TABLE wholesale_orders ADD COLUMN received_at TIMESTAMP"),
        ("wholesale_orders","received_mode",
         "ALTER TABLE wholesale_orders ADD COLUMN received_mode VARCHAR"),
        ("wholesale_orders","inbound_applied",
         "ALTER TABLE wholesale_orders ADD COLUMN inbound_applied BOOLEAN DEFAULT FALSE"),
        ("wholesale_order_items","received_qty",
         "ALTER TABLE wholesale_order_items ADD COLUMN received_qty INTEGER DEFAULT 0"),
        ("wholesale_suppliers","order_method",
         "ALTER TABLE wholesale_suppliers ADD COLUMN order_method VARCHAR DEFAULT 'excel_mail'"),
        ("wholesale_suppliers","prepay",
         "ALTER TABLE wholesale_suppliers ADD COLUMN prepay BOOLEAN DEFAULT FALSE"),
        ("wholesale_suppliers","payment_note",
         "ALTER TABLE wholesale_suppliers ADD COLUMN payment_note TEXT"),
        ("wholesale_items","case_qty",
         "ALTER TABLE wholesale_items ADD COLUMN case_qty INTEGER"),
        ("wholesale_items","lead_days",
         "ALTER TABLE wholesale_items ADD COLUMN lead_days INTEGER"),
        ("wholesale_suppliers","lead_days",
         "ALTER TABLE wholesale_suppliers ADD COLUMN lead_days INTEGER"),
        ("wholesale_orders","message_text",
         "ALTER TABLE wholesale_orders ADD COLUMN message_text TEXT"),
        ("wholesale_orders","canceled_at",
         "ALTER TABLE wholesale_orders ADD COLUMN canceled_at TIMESTAMP"),
        ("wholesale_orders","cancel_note",
         "ALTER TABLE wholesale_orders ADD COLUMN cancel_note VARCHAR"),
        ("product_drafts","registered_at",
         "ALTER TABLE product_drafts ADD COLUMN registered_at TIMESTAMP"),
        ("product_drafts","register_error",
         "ALTER TABLE product_drafts ADD COLUMN register_error TEXT"),
        ("product_drafts","register_log",
         "ALTER TABLE product_drafts ADD COLUMN register_log TEXT"),
        ("product_drafts","variant_axis",
         "ALTER TABLE product_drafts ADD COLUMN variant_axis VARCHAR"),
        ("product_drafts","variants",
         "ALTER TABLE product_drafts ADD COLUMN variants TEXT"),
        ("product_drafts","image_urls",
         "ALTER TABLE product_drafts ADD COLUMN image_urls TEXT"),
        ("product_drafts","features",
         "ALTER TABLE product_drafts ADD COLUMN features TEXT"),
        ("product_drafts","spec_rows",
         "ALTER TABLE product_drafts ADD COLUMN spec_rows TEXT"),
        ("product_drafts","seo_words",
         "ALTER TABLE product_drafts ADD COLUMN seo_words TEXT"),
        ("product_drafts","product_notes",
         "ALTER TABLE product_drafts ADD COLUMN product_notes TEXT"),
        ("product_drafts","template_sku",
         "ALTER TABLE product_drafts ADD COLUMN template_sku VARCHAR"),
        ("product_drafts","variant_axis2",
         "ALTER TABLE product_drafts ADD COLUMN variant_axis2 VARCHAR"),
        ("product_drafts","amazon_product_type",
         "ALTER TABLE product_drafts ADD COLUMN amazon_product_type VARCHAR"),
        ("product_drafts","amazon_jan",
         "ALTER TABLE product_drafts ADD COLUMN amazon_jan VARCHAR"),
        ("product_drafts","amazon_bullets",
         "ALTER TABLE product_drafts ADD COLUMN amazon_bullets TEXT"),
        ("product_drafts","amazon_attrs",
         "ALTER TABLE product_drafts ADD COLUMN amazon_attrs TEXT"),
        ("product_drafts","amazon_sku",
         "ALTER TABLE product_drafts ADD COLUMN amazon_sku VARCHAR"),
        ("product_drafts","amazon_status",
         "ALTER TABLE product_drafts ADD COLUMN amazon_status VARCHAR DEFAULT 'draft'"),
        ("product_drafts","amazon_submitted_at",
         "ALTER TABLE product_drafts ADD COLUMN amazon_submitted_at TIMESTAMP"),
        ("product_drafts","amazon_asin",
         "ALTER TABLE product_drafts ADD COLUMN amazon_asin VARCHAR"),
        ("product_drafts","amazon_error",
         "ALTER TABLE product_drafts ADD COLUMN amazon_error TEXT"),
        ("product_draft_images","public_token",
         "ALTER TABLE product_draft_images ADD COLUMN public_token VARCHAR"),
        ("product_drafts","series_name",
         "ALTER TABLE product_drafts ADD COLUMN series_name VARCHAR"),
        ("product_drafts","item_specs",
         "ALTER TABLE product_drafts ADD COLUMN item_specs TEXT"),
        ("product_drafts","shipping_set",
         "ALTER TABLE product_drafts ADD COLUMN shipping_set VARCHAR"),
        # Amazonは単品でも親子で作るのが推奨。親のSKUを持たせる
        ("amazon_listings","parent_sku",
         "ALTER TABLE amazon_listings ADD COLUMN parent_sku VARCHAR"),
        # 発番したJANをGS1へ届け出たか
        ("jan_codes","gs1_registered_at",
         "ALTER TABLE jan_codes ADD COLUMN gs1_registered_at TIMESTAMP"),
        # ブランド登録が済むまでは「ノーブランド」で出す
        ("amazon_research_settings","brand_ready",
         "ALTER TABLE amazon_research_settings ADD COLUMN brand_ready BOOLEAN DEFAULT FALSE"),
        # 動作確認のための出品。JANを本番ぶんとして数えない
        ("amazon_listings","is_test",
         "ALTER TABLE amazon_listings ADD COLUMN is_test BOOLEAN DEFAULT FALSE"),
        # どのカテゴリでもだいたい聞かれる項目の既定値
        ("amazon_research_settings","common_attrs",
         "ALTER TABLE amazon_research_settings ADD COLUMN common_attrs TEXT"),
        # FBAか自己発送か。既定のDEFAULTだと自己発送になってしまう
        ("amazon_listings","fulfillment",
         "ALTER TABLE amazon_listings ADD COLUMN fulfillment VARCHAR"),
        # 商品マスタの備考に持っていきたいこと（出品には送らない）
        ("amazon_listings","master_note",
         "ALTER TABLE amazon_listings ADD COLUMN master_note TEXT"),
        # 商品ごとの発注の取り決め（仕入先が変わって条件が違う商品のため）
        ("rakuten_products","lead_days_override",
         "ALTER TABLE rakuten_products ADD COLUMN lead_days_override INTEGER"),
        ("rakuten_products","order_lot",
         "ALTER TABLE rakuten_products ADD COLUMN order_lot INTEGER"),
        ("rakuten_products","order_lot_group",
         "ALTER TABLE rakuten_products ADD COLUMN order_lot_group VARCHAR"),
        ("rakuten_products","discontinued",
         "ALTER TABLE rakuten_products ADD COLUMN discontinued BOOLEAN DEFAULT FALSE"),
        # 季節商品。時期外は日販が0になるので、季節が近づいたら去年の
        # 同じ時期の実績を日販の代わりに使う
        ("rakuten_products","seasonal",
         "ALTER TABLE rakuten_products ADD COLUMN seasonal BOOLEAN DEFAULT FALSE"),
        ("rakuten_products","season_start_month",
         "ALTER TABLE rakuten_products ADD COLUMN season_start_month INTEGER"),
        ("rakuten_products","season_end_month",
         "ALTER TABLE rakuten_products ADD COLUMN season_end_month INTEGER"),
        ("rakuten_products","season_qty",
         "ALTER TABLE rakuten_products ADD COLUMN season_qty INTEGER"),

        # 秘書。メールから拾った請求を二度立てないための鍵と、原本への紐付け
        ("secretary_runs","source_key",
         "ALTER TABLE secretary_runs ADD COLUMN source_key VARCHAR"),
        ("secretary_runs","permit_id",
         "ALTER TABLE secretary_runs ADD COLUMN permit_id INTEGER"),
        # 大きい動画はドライブに置いてリンクを送る。その控え
        ("secretary_forwards","drive_url",
         "ALTER TABLE secretary_forwards ADD COLUMN drive_url VARCHAR"),
        ("secretary_forwards","drive_file_id",
         "ALTER TABLE secretary_forwards ADD COLUMN drive_file_id VARCHAR"),
        # 1688のログイン認証番号の受け渡し
        ("order_settings","login_code_state",
         "ALTER TABLE order_settings ADD COLUMN login_code_state TEXT"),
        # 初回発注数の答えから、そのまま発注まで進める
        ("qty_asks","order_state",
         "ALTER TABLE qty_asks ADD COLUMN order_state VARCHAR DEFAULT ''"),
        ("qty_asks","order_note",
         "ALTER TABLE qty_asks ADD COLUMN order_note TEXT"),
        ("secretary_videos","skus",
         "ALTER TABLE secretary_videos ADD COLUMN skus VARCHAR"),
        ("secretary_videos","state",
         "ALTER TABLE secretary_videos ADD COLUMN state VARCHAR"),
        ("qty_asks","ordered_at",
         "ALTER TABLE qty_asks ADD COLUMN ordered_at TIMESTAMP WITH TIME ZONE"),
    ]

    inspector = inspect(engine)
    for table, col, sql in migrations:
        try:
            existing = [c["name"] for c in inspector.get_columns(table)]
        except Exception as e:
            logger.warning(f"migrate: get_columns failed for {table}: {e}")
            existing = []
        if col not in existing:
            try:
                with engine.begin() as conn:
                    conn.execute(text(sql))
                logger.info(f"migrate: added {table}.{col}")
                # 既存の入荷済み配送依頼は反映済みとして埋める。
                # （どの行が実際に反映されたかは遡れないため、二重加算しない側に倒す）
                # 既存の荷受け行は取込時に在庫加算済みなので反映済みとして埋める
                # （新しい取込分だけが「未反映」になり、反映ボタンの対象になる）
                if table == "welfare_work_instructions" and col == "is_reflected":
                    with engine.begin() as conn:
                        conn.execute(text("UPDATE welfare_work_instructions SET is_reflected = TRUE"))
                    logger.info("migrate: backfilled welfare_work_instructions.is_reflected")
                # これまでの工程（プルダウン）から、3つのチェックを埋める。
                # 空のまま出すと、発注済みの商品が未着手に見えてしまう
                if table == "work_statuses" and col.startswith("step_"):
                    done_stages = {
                        "step_order":   "('ordered','imaged','listed','selling','done')",
                        "step_image":   "('imaged','listed','selling','done')",
                        "step_listing": "('listed','selling','done')",
                    }[col]
                    with engine.begin() as conn:
                        conn.execute(text(
                            f"UPDATE work_statuses SET {col} = TRUE "
                            f"WHERE stage IN {done_stages}"))
                    logger.info(f"migrate: backfilled work_statuses.{col}")
                if table == "shipment_order_items" and col == "is_reflected":
                    with engine.begin() as conn:
                        conn.execute(text(
                            "UPDATE shipment_order_items SET is_reflected = TRUE "
                            "WHERE product_id IS NOT NULL AND shipment_order_id IN "
                            "(SELECT id FROM shipment_orders WHERE status = 'received')"
                        ))
                    logger.info("migrate: backfilled shipment_order_items.is_reflected for received orders")
            except Exception as e:
                logger.warning(f"migrate: {table}.{col} -> {e}")

    # 配送依頼明細のproduct_idは楽天商品マスタ(rakuten_products.id)を指す。
    # 初期実装でAmazon商品マスタ(products.id)へのFKとして作られたDBでは、
    # 入荷反映時に楽天product_idを保存できず500になるため、PostgreSQLでは制約を修正する。
    try:
        fks = inspector.get_foreign_keys("shipment_order_items")
        wrong_fks = [
            fk for fk in fks
            if "product_id" in (fk.get("constrained_columns") or [])
            and fk.get("referred_table") == "products"
        ]
        has_rakuten_fk = any(
            "product_id" in (fk.get("constrained_columns") or [])
            and fk.get("referred_table") == "rakuten_products"
            for fk in fks
        )
        if wrong_fks and engine.dialect.name == "postgresql":
            preparer = engine.dialect.identifier_preparer
            with engine.begin() as conn:
                for fk in wrong_fks:
                    name = fk.get("name")
                    if name:
                        conn.execute(text(
                            f"ALTER TABLE shipment_order_items DROP CONSTRAINT IF EXISTS {preparer.quote(name)}"
                        ))
                if not has_rakuten_fk:
                    conn.execute(text(
                        "ALTER TABLE shipment_order_items "
                        "ADD CONSTRAINT shipment_order_items_product_id_rakuten_fkey "
                        "FOREIGN KEY (product_id) REFERENCES rakuten_products(id)"
                    ))
            logger.info("migrate: fixed shipment_order_items.product_id FK to rakuten_products.id")
    except Exception as e:
        logger.warning(f"migrate: shipment_order_items.product_id FK fix -> {e}")

    # 出品用の商品画像を、長辺1600pxまで縮める。
    # 大きいままだとAmazonが取りに来たときに配信が間に合わず
    # 「Media Download Timed Out from Server」で出品が弾かれる。
    # 入れ直してもらわずに済むよう、起動のたびに少しずつ縮める。
    # 1回あたりの枚数を区切って、起動が長引かないようにする。
    try:
        if "amazon_listing_images" in inspector.get_table_names():
            from app.api.routes.amazon_listings import _shrink_for_amazon
            import base64 as _b64
            from app.core.database import SessionLocal
            from app.models.amazon_listing import AmazonListingImage
            sess = SessionLocal()
            try:
                # 大きいものから手を付ける（効きが大きい順）
                rows = (sess.query(AmazonListingImage)
                        .filter(AmazonListingImage.size > 600 * 1024)
                        .order_by(AmazonListingImage.size.desc())
                        .limit(20).all())
                n = saved = 0
                for img in rows:
                    if not img.data:
                        continue
                    try:
                        raw = _b64.b64decode(img.data)
                    except Exception:
                        continue
                    out, mime = _shrink_for_amazon(raw, img.mime or "image/jpeg")
                    if len(out) >= len(raw):
                        # これ以上小さくならない。次の起動で拾い直さないよう
                        # 実際の大きさを入れ直しておく
                        img.size = len(raw)
                        continue
                    img.data = _b64.b64encode(out).decode()
                    img.mime = mime
                    img.size = len(out)
                    n += 1
                    saved += len(raw) - len(out)
                if rows:
                    sess.commit()
                if n:
                    logger.info(f"migrate: 商品画像を縮小 ({n}枚 / "
                                f"{saved/1024/1024:.1f}MB減)")
            finally:
                sess.close()
    except Exception as e:
        logger.warning(f"migrate: image shrink -> {e}")

    # すでに「完了」になっている画像依頼に、参考画像が残っている。
    # 完了時に消す仕組みを入れる前のぶんで、1枚ずつは小さくても
    # 依頼の数だけ積もる（データベースの容量を圧迫していた）。
    # 納品データは以前から完了時に消しているので、ここでは写真だけ。
    # 起動を止めないよう、少しずつ消して時間も区切る。まとめて消すと
    # データベースが重いときに起動が終わらず、アプリが落ち続ける
    try:
        names = inspector.get_table_names()
        if {"image_requests", "image_request_photos"} <= set(names):
            gone = 0
            for _ in range(10):                   # 1回の起動で最大500枚
                with engine.begin() as conn:
                    if engine.dialect.name == "postgresql":
                        conn.execute(text("SET LOCAL statement_timeout = '15s'"))
                    r = conn.execute(text(
                        "DELETE FROM image_request_photos WHERE id IN ("
                        "  SELECT p.id FROM image_request_photos p"
                        "  JOIN image_requests r ON r.id = p.request_id"
                        "  WHERE r.status = 'done' LIMIT 50)"))
                if not r.rowcount:
                    break
                gone += r.rowcount
            if gone:
                logger.info(f"migrate: 完了済み依頼の参考画像を削除 ({gone}枚)")
    except Exception as e:
        logger.warning(f"migrate: done photos cleanup -> {e}")

    # ブランド登録が通ったので、入れていなければ自社ブランドを入れておく。
    # 空のままだと、何のブランドで出るのか画面から分からない
    try:
        if "amazon_research_settings" in inspector.get_table_names():
            with engine.begin() as conn:
                if engine.dialect.name == "postgresql":
                    conn.execute(text("SET LOCAL statement_timeout = '10s'"))
                r = conn.execute(text(
                    "UPDATE amazon_research_settings SET brand_name = 'Aqualiora' "
                    "WHERE brand_name IS NULL OR brand_name = ''"))
            if r.rowcount:
                logger.info(f"migrate: backfilled brand_name ({r.rowcount}件)")
    except Exception as e:
        logger.warning(f"migrate: brand_name backfill -> {e}")

    drop_migrations = [
        ("order_settings", "new_product_required_days"),
        ("order_settings", "sale_extra_days"),
    ]
    for table, col in drop_migrations:
        try:
            existing = [c["name"] for c in inspector.get_columns(table)]
        except Exception:
            existing = []
        if col in existing:
            try:
                with engine.begin() as conn:
                    conn.execute(text(f"ALTER TABLE {table} DROP COLUMN {col}"))
                logger.info(f"migrate: dropped {table}.{col}")
            except Exception as e:
                logger.warning(f"migrate: drop {table}.{col} -> {e}")

from contextlib import asynccontextmanager
import asyncio
import logging
import re
from datetime import datetime as dt, timezone, timedelta

JST = timezone(timedelta(hours=9))
from collections import deque

logger = logging.getLogger("scheduler")

# 在庫同期ログ履歴（直近100件）
_sync_logs: deque = deque(maxlen=100)


def _save_inventory_event(db, *, event_type: str, event_time,
                          order_numbers=None, sold=None, changed=None,
                          recalculated=None, pushed=None, push_ok=None,
                          push_fail=None, errors=None,
                          stock_before=None, stock_after=None):
    import json as _j
    from app.models.inventory_event import InventoryEvent
    try:
        if hasattr(event_time, 'tzinfo') and event_time.tzinfo is not None:
            event_time = event_time.replace(tzinfo=None)
        db.add(InventoryEvent(
            event_time=event_time,
            event_type=event_type,
            order_numbers=_j.dumps(order_numbers, ensure_ascii=False) if order_numbers else None,
            sold=_j.dumps(sold, ensure_ascii=False) if sold else None,
            changed=_j.dumps(changed, ensure_ascii=False) if changed else None,
            recalculated=_j.dumps(recalculated, ensure_ascii=False) if recalculated else None,
            pushed=_j.dumps(pushed, ensure_ascii=False) if pushed else None,
            push_ok=push_ok,
            push_fail=push_fail,
            errors=_j.dumps(errors, ensure_ascii=False) if errors else None,
            stock_before=_j.dumps(stock_before, ensure_ascii=False) if stock_before else None,
            stock_after=_j.dumps(stock_after, ensure_ascii=False) if stock_after else None,
        ))
        db.commit()
    except Exception as e:
        logger.warning(f"[inventory_event] DB保存失敗: {e}")
        try:
            db.rollback()
        except Exception:
            pass


def _load_processed_orders(db) -> dict[str, str]:
    """DBから処理済み注文を読み込む"""
    from app.models.processed_order import ProcessedOrder
    rows = db.query(ProcessedOrder).all()
    return {r.order_number: r.state for r in rows}


def _save_processed_order(db, order_number: str, state: str):
    """DBに処理済み注文を保存/更新"""
    from app.models.processed_order import ProcessedOrder
    existing = db.query(ProcessedOrder).filter(ProcessedOrder.order_number == order_number).first()
    if existing:
        existing.state = state
    else:
        db.add(ProcessedOrder(order_number=order_number, state=state))


def _cleanup_old_processed_orders(db, keep_days=7):
    """古い処理済み注文を削除。active注文はkeep_days日間保持、cancelledは30日超で削除"""
    from app.models.processed_order import ProcessedOrder
    cutoff_cancelled = dt.now(JST) - timedelta(days=30)
    cutoff_active = dt.now(JST) - timedelta(days=keep_days)
    db.query(ProcessedOrder).filter(
        ProcessedOrder.state == "cancelled",
        ProcessedOrder.updated_at < cutoff_cancelled,
    ).delete(synchronize_session=False)
    db.query(ProcessedOrder).filter(
        ProcessedOrder.state == "active",
        ProcessedOrder.updated_at < cutoff_active,
    ).delete(synchronize_session=False)

def _get_component_parent_skus(products) -> set:
    """セット商品（set_components有り）の構成品SKUを全て収集して返す"""
    import json as _json
    parent_skus = set()
    for p in products:
        if not p.set_components:
            continue
        try:
            comps = _json.loads(p.set_components)
        except Exception:
            continue
        for c in comps:
            c_sku = c.get("sku")
            if c_sku:
                parent_skus.add(c_sku)
    return parent_skus

def _minutes_since_last_order() -> int:
    """最後に注文を処理してから何分たったか（15分〜5日）。

    ふだんは直近15分の注文しか見ない。サーバーや巡回がそれより長く止まると、
    その間の注文が在庫から引かれないままになる（2026-12-30の13時から約22時間）。
    処理済みの印は7日で消えるので、二重に引かないよう5日より前へは戻らない。
    """
    from sqlalchemy import func as F
    from app.core.database import SessionLocal
    from app.models.processed_order import ProcessedOrder
    db = SessionLocal()
    try:
        last = db.query(F.max(ProcessedOrder.created_at)).scalar()
    finally:
        db.close()
    if last is None:
        return 15
    if last.tzinfo is None:
        last = last.replace(tzinfo=timezone.utc)
    gap = int((dt.now(timezone.utc) - last).total_seconds() // 60) + 30
    return max(15, min(gap, 5 * 24 * 60))


async def _sync_rakuten_stock(catch_up: bool = False):
    """1分ごと: 受注を検知し、単品在庫を減算（キャンセルは戻す）、セット在庫を再計算する。
    処理済み注文はDBに永続化（再起動時の二重減算を防止）。
    RMS_PUSH_ENABLED=trueの場合、在庫変更をRMSにpushする。

    catch_up=True は起動時の1回だけ。止まっていた間の注文までさかのぼる。
    セットの中身でない単品は楽天の在庫が正しい（このあとの取得で上書きされる）ので、
    ここでは引かず、古い数を楽天へ送ることもしない。"""
    from app.core.database import SessionLocal
    from app.models.rakuten_settings import RakutenSettings
    from app.models.rakuten_product import RakutenProduct
    from app.services.rakuten_rms import fetch_recent_orders, push_inventory_to_rms, calc_set_avail, build_component_share_counts
    import json as _json

    db = SessionLocal()
    try:
        settings = db.query(RakutenSettings).first()
        if not settings or not settings.rms_service_secret or not settings.rms_license_key:
            return

        orders_by_num, order_nums, cancelled_nums = await fetch_recent_orders(
            settings.rms_service_secret, settings.rms_license_key,
            minutes=_minutes_since_last_order() if catch_up else 15
        )
        from app.services import stock_sync_watch
        stock_sync_watch.beat()
        if not order_nums:
            return

        pooled = None
        if catch_up:
            _ps = db.query(RakutenProduct).filter(RakutenProduct.is_active == True).all()
            pooled = (_get_component_parent_skus(_ps)
                      | {p.sku for p in _ps if p.set_components or p.is_component})

        processed_orders = _load_processed_orders(db)

        new_sold: dict[str, int] = {}
        new_cancelled: dict[str, int] = {}
        processed_new = 0
        skipped_processed = 0

        for n in order_nums:
            prev_state = processed_orders.get(n)
            is_cancelled = n in cancelled_nums
            cur_state = "cancelled" if is_cancelled else "active"

            if prev_state == cur_state:
                skipped_processed += 1
                continue

            skus = orders_by_num.get(n) or {}
            if not skus:
                continue

            if prev_state is None and cur_state == "active":
                for sku, qty in skus.items():
                    if pooled is not None and sku not in pooled:
                        continue
                    new_sold[sku] = new_sold.get(sku, 0) + qty
            elif prev_state is None and cur_state == "cancelled":
                pass
            elif prev_state == "active" and cur_state == "cancelled":
                if catch_up:
                    continue        # 30分ごとのキャンセル再チェックに任せる
                for sku, qty in skus.items():
                    new_cancelled[sku] = new_cancelled.get(sku, 0) + qty

            _save_processed_order(db, n, cur_state)
            processed_new += 1

        _cleanup_old_processed_orders(db)

        if not new_sold and not new_cancelled:
            if processed_new > 0:
                db.commit()
            _sync_logs.appendleft({
                "time": dt.now(JST).strftime("%Y-%m-%d %H:%M:%S"),
                "type": "sync",
                "searched_orders": len(order_nums),
                "skipped_processed": skipped_processed,
                "processed_new": processed_new,
                "note": "在庫変動なし" if processed_new == 0 else f"受注{processed_new}件処理（在庫変動なし）",
            })
            return

        all_products = db.query(RakutenProduct).filter(RakutenProduct.is_active == True).all()
        sku_to_product = {p.sku: p for p in all_products}
        sku_stock = {p.sku: (p.stock or 0) for p in all_products}
        sku_stock_before = dict(sku_stock)

        def parse_comps(p):
            try:
                return _json.loads(p.set_components or "[]")
            except Exception:
                return []

        updated_skus = set()
        oversold: dict[str, int] = {}  # 在庫が足りず0で頭打ちになった不足数（売り越し）
        for sku, qty in new_sold.items():
            p = sku_to_product.get(sku)
            if not p:
                continue
            comps = parse_comps(p)
            if comps:
                for c in comps:
                    c_sku = c.get("sku")
                    c_qty = (c.get("qty") or 1) * qty
                    cp = sku_to_product.get(c_sku)
                    if cp and cp.stock is not None:
                        if cp.stock < c_qty:
                            oversold[c_sku] = oversold.get(c_sku, 0) + (c_qty - cp.stock)
                        cp.stock = max(0, cp.stock - c_qty)
                        sku_stock[c_sku] = cp.stock
                        updated_skus.add(c_sku)
            else:
                if p.stock is not None:
                    if p.stock < qty:
                        oversold[sku] = oversold.get(sku, 0) + (qty - p.stock)
                    p.stock = max(0, p.stock - qty)
                    sku_stock[sku] = p.stock
                    updated_skus.add(sku)

        cancel_skipped = {}
        for sku, qty in new_cancelled.items():
            p = sku_to_product.get(sku)
            if not p:
                continue
            comps = parse_comps(p)
            if comps:
                all_zero = all(
                    (sku_to_product.get(c.get("sku")) or p).stock in (None, 0)
                    for c in comps
                )
                if all_zero:
                    cancel_skipped[sku] = qty
                    continue
                for c in comps:
                    c_sku = c.get("sku")
                    c_qty = (c.get("qty") or 1) * qty
                    cp = sku_to_product.get(c_sku)
                    if cp and cp.stock is not None:
                        if cp.stock == 0:
                            cancel_skipped[c_sku] = cancel_skipped.get(c_sku, 0) + c_qty
                            continue
                        cp.stock = cp.stock + c_qty
                        sku_stock[c_sku] = cp.stock
                        updated_skus.add(c_sku)
            else:
                if p.stock is not None:
                    if p.stock == 0:
                        cancel_skipped[sku] = qty
                        continue
                    p.stock = p.stock + qty
                    sku_stock[sku] = p.stock
                    updated_skus.add(sku)
        if cancel_skipped:
            logger.info(f"[scheduler] キャンセル戻しスキップ(在庫0): {cancel_skipped}")

        share_counts = build_component_share_counts(all_products)
        updated_set_skus = set()
        for p in all_products:
            comps = parse_comps(p)
            if not comps:
                continue
            if not any(c.get("sku") in updated_skus for c in comps):
                continue
            req: dict[str, int] = {}
            for c in comps:
                c_sku = c.get("sku")
                c_qty = c.get("qty") or 1
                if c_sku:
                    req[c_sku] = req.get(c_sku, 0) + c_qty
            set_qty = None
            for c_sku, c_qty in req.items():
                avail = calc_set_avail(sku_stock.get(c_sku, 0), c_qty, share_counts.get(c_sku, 0))
                set_qty = avail if set_qty is None else min(set_qty, avail)
            if set_qty is not None:
                p.stock = set_qty
                sku_stock[p.sku] = set_qty
                updated_set_skus.add(p.sku)

        db.commit()

        # RMS_PUSH_ENABLED=trueの場合、変更されたSKUの在庫をRMSにpush
        push_result = None
        all_changed = updated_skus | updated_set_skus
        if all_changed:
            import re as _re
            push_items = []
            for sku in all_changed:
                p = sku_to_product.get(sku)
                if not p:
                    continue
                if p.is_component and not p.rakuten_item_url:
                    continue
                s = (p.sku or "").strip()
                if not s or not _re.match(r'^[a-zA-Z0-9_\-]+$', s):
                    continue
                manage_number = (p.rakuten_item_url or s.split("_")[0]).strip()
                if not manage_number:
                    continue
                push_items.append({
                    "manage_number": manage_number,
                    "variant_id": s,
                    "quantity": p.stock or 0,
                })
            if push_items:
                try:
                    push_result = await push_inventory_to_rms(
                        settings.rms_service_secret, settings.rms_license_key, push_items
                    )
                    logger.info(f"[scheduler] push結果: {push_result}")
                except Exception as pe:
                    push_result = {"ok": 0, "fail": len(push_items), "errors": [{"sku": "all", "detail": str(pe)}], "details": []}
                    logger.warning(f"[scheduler] push失敗: {pe}")

        log_entry = {
            "time": dt.now(JST).strftime("%Y-%m-%d %H:%M:%S"),
            "type": "sync",
            "searched_orders": len(order_nums),
            "skipped_processed": skipped_processed,
            "processed_new": processed_new,
            "sold": new_sold if new_sold else None,
            "cancelled": new_cancelled if new_cancelled else None,
            "updated_skus": list(updated_skus),
            "updated_sets": list(updated_set_skus),
        }
        if oversold:
            log_entry["oversold"] = oversold
            logger.warning(f"[scheduler] 売り越し検知: 在庫不足のまま受注 {oversold}")
        if push_result:
            log_entry["push"] = {
                "ok": push_result.get("ok", 0),
                "fail": push_result.get("fail", 0),
                "targets": push_result.get("details", []),
                "errors": push_result.get("errors", []),
            }
        if not new_sold and not new_cancelled and not updated_skus:
            log_entry["note"] = "在庫変動なし"
        _sync_logs.appendleft(log_entry)
        logger.info(f"[scheduler] 在庫更新: sold={new_sold} cancelled={new_cancelled} updated={updated_skus} sets={updated_set_skus}")

        if new_sold or new_cancelled:
            ev_time = dt.now(JST)
            sold_order_nums = [n for n in order_nums if n not in cancelled_nums and processed_orders.get(n) is None]
            cancel_order_nums = [n for n in order_nums if n in cancelled_nums and processed_orders.get(n) == "active"]
            order_nums_list = sold_order_nums + cancel_order_nums
            changed = {}
            if new_sold:
                for s, q in new_sold.items():
                    changed[s] = changed.get(s, 0) - q
            if new_cancelled:
                for s, q in new_cancelled.items():
                    changed[s] = changed.get(s, 0) + q
            recalc = {s: sku_stock.get(s, 0) for s in updated_set_skus} if updated_set_skus else None
            pushed_list = None
            push_errors = None
            p_ok = None
            p_fail = None
            if push_result:
                pushed_list = push_result.get("details", [])
                push_errors = push_result.get("errors", []) or None
                p_ok = push_result.get("ok", 0)
                p_fail = push_result.get("fail", 0)
            if oversold:
                push_errors = (push_errors or []) + [
                    {"sku": s, "detail": f"売り越し: 在庫不足{q}個分の受注（0で頭打ち）"}
                    for s, q in oversold.items()
                ]
            sb = {s: sku_stock_before[s] for s in all_changed if s in sku_stock_before}
            sa = {s: sku_stock.get(s, 0) for s in all_changed}
            evt = "order_sold" if new_sold else "cancel_restore"
            _save_inventory_event(
                db, event_type=evt, event_time=ev_time,
                order_numbers=order_nums_list or None,
                sold=new_sold or None, changed=changed or None,
                recalculated=recalc, pushed=pushed_list,
                push_ok=p_ok, push_fail=p_fail, errors=push_errors,
                stock_before=sb or None, stock_after=sa or None,
            )
    except Exception as e:
        _sync_logs.appendleft({"time": dt.now(JST).strftime("%Y-%m-%d %H:%M:%S"), "error": str(e)})
        logger.warning(f"[scheduler] 在庫同期エラー: {e}")
    finally:
        db.close()


async def _check_delayed_cancellations():
    """30分ごと: DB内のactive注文をRMSで再確認し、遅延キャンセルを検出して在庫を戻す"""
    from app.core.database import SessionLocal
    from app.models.rakuten_settings import RakutenSettings
    from app.models.rakuten_product import RakutenProduct
    from app.models.processed_order import ProcessedOrder
    from app.services.rakuten_rms import push_inventory_to_rms, calc_set_avail, build_component_share_counts
    import json as _json
    import httpx

    db = SessionLocal()
    try:
        settings = db.query(RakutenSettings).first()
        if not settings or not settings.rms_service_secret or not settings.rms_license_key:
            return

        active_orders = db.query(ProcessedOrder).filter(ProcessedOrder.state == "active").all()
        if not active_orders:
            return

        from app.services.rakuten_rms import _auth_header, RMS_BASE
        import json
        headers = {**_auth_header(settings.rms_service_secret, settings.rms_license_key),
                   "Content-Type": "application/json; charset=utf-8"}

        order_numbers = [o.order_number for o in active_orders]
        BATCH = 100
        newly_cancelled: dict[str, dict[str, int]] = {}

        for i in range(0, len(order_numbers), BATCH):
            batch = order_numbers[i:i + BATCH]
            try:
                async with httpx.AsyncClient(timeout=30) as client:
                    res = await client.post(
                        f"{RMS_BASE}/2.0/order/getOrder",
                        headers=headers,
                        content=json.dumps({"orderNumberList": batch, "version": 10}, ensure_ascii=False).encode("utf-8"),
                    )
                    if not res.is_success:
                        continue
                    detail = res.json()
                for order in detail.get("OrderModelList", []):
                    order_num = str(order.get("orderNumber") or "")
                    if order.get("orderProgress", 0) != 900:
                        continue
                    sku_map: dict[str, int] = {}
                    for package in order.get("PackageModelList", []):
                        for item in package.get("ItemModelList", []):
                            qty = item.get("units", 1) or 1
                            sku_list = item.get("SkuModelList") or []
                            skus = [s.get("variantId", "") for s in sku_list if s.get("variantId")]
                            if not skus:
                                skus = [item.get("manageNumber", "") or item.get("itemNumber", "")]
                            for sku in skus:
                                if sku:
                                    sku_map[sku] = sku_map.get(sku, 0) + qty
                    if order_num and sku_map:
                        newly_cancelled[order_num] = sku_map
            except Exception as e:
                logger.warning(f"[scheduler] キャンセル再チェックAPI失敗: {e}")
                continue

        if not newly_cancelled:
            return

        all_products = db.query(RakutenProduct).filter(RakutenProduct.is_active == True).all()
        sku_to_product = {p.sku: p for p in all_products}
        sku_stock = {p.sku: (p.stock or 0) for p in all_products}
        sku_stock_before = dict(sku_stock)

        def parse_comps(p):
            try:
                return _json.loads(p.set_components or "[]")
            except Exception:
                return []

        updated_skus = set()
        cancel_skipped = {}
        for order_num, sku_map in newly_cancelled.items():
            for sku, qty in sku_map.items():
                p = sku_to_product.get(sku)
                if not p:
                    continue
                comps = parse_comps(p)
                if comps:
                    all_zero = all(
                        (sku_to_product.get(c.get("sku")) or p).stock in (None, 0)
                        for c in comps
                    )
                    if all_zero:
                        cancel_skipped[sku] = cancel_skipped.get(sku, 0) + qty
                    else:
                        for c in comps:
                            c_sku = c.get("sku")
                            c_qty = (c.get("qty") or 1) * qty
                            cp = sku_to_product.get(c_sku)
                            if cp and cp.stock is not None:
                                if cp.stock == 0:
                                    cancel_skipped[c_sku] = cancel_skipped.get(c_sku, 0) + c_qty
                                    continue
                                cp.stock = cp.stock + c_qty
                                sku_stock[c_sku] = cp.stock
                                updated_skus.add(c_sku)
                else:
                    if p.stock is not None:
                        if p.stock == 0:
                            cancel_skipped[sku] = cancel_skipped.get(sku, 0) + qty
                        else:
                            p.stock = p.stock + qty
                            sku_stock[sku] = p.stock
                            updated_skus.add(sku)

            _save_processed_order(db, order_num, "cancelled")
        if cancel_skipped:
            logger.info(f"[scheduler] 遅延キャンセル戻しスキップ(在庫0): {cancel_skipped}")

        share_counts = build_component_share_counts(all_products)
        updated_set_skus = set()
        for p in all_products:
            comps = parse_comps(p)
            if not comps:
                continue
            if not any(c.get("sku") in updated_skus for c in comps):
                continue
            req: dict[str, int] = {}
            for c in comps:
                c_sku = c.get("sku")
                c_qty = c.get("qty") or 1
                if c_sku:
                    req[c_sku] = req.get(c_sku, 0) + c_qty
            set_qty = None
            for c_sku, c_qty in req.items():
                avail = calc_set_avail(sku_stock.get(c_sku, 0), c_qty, share_counts.get(c_sku, 0))
                set_qty = avail if set_qty is None else min(set_qty, avail)
            if set_qty is not None:
                p.stock = set_qty
                sku_stock[p.sku] = set_qty
                updated_set_skus.add(p.sku)

        db.commit()

        push_result = None
        all_changed = updated_skus | updated_set_skus
        if all_changed:
            import re as _re
            push_items = []
            for sku in all_changed:
                p = sku_to_product.get(sku)
                if not p:
                    continue
                if p.is_component and not p.rakuten_item_url:
                    continue
                s = (p.sku or "").strip()
                if not s or not _re.match(r'^[a-zA-Z0-9_\-]+$', s):
                    continue
                manage_number = (p.rakuten_item_url or s.split("_")[0]).strip()
                if not manage_number:
                    continue
                push_items.append({
                    "manage_number": manage_number,
                    "variant_id": s,
                    "quantity": p.stock or 0,
                })
            if push_items:
                try:
                    push_result = await push_inventory_to_rms(
                        settings.rms_service_secret, settings.rms_license_key, push_items
                    )
                    logger.info(f"[scheduler] キャンセル戻しpush結果: {push_result}")
                except Exception as pe:
                    push_result = {"ok": 0, "fail": len(push_items), "errors": [{"sku": "all", "detail": str(pe)}], "details": []}
                    logger.warning(f"[scheduler] キャンセル戻しpush失敗: {pe}")

        cancelled_nums = list(newly_cancelled.keys())
        log_entry = {
            "time": dt.now(JST).strftime("%Y-%m-%d %H:%M:%S"),
            "type": "delayed_cancellation",
            "cancelled_orders": cancelled_nums,
            "updated_skus": list(updated_skus),
        }
        if push_result:
            log_entry["push"] = {
                "ok": push_result.get("ok", 0),
                "fail": push_result.get("fail", 0),
                "targets": push_result.get("details", []),
                "errors": push_result.get("errors", []),
            }
        _sync_logs.appendleft(log_entry)
        logger.info(f"[scheduler] 遅延キャンセル検出: {len(cancelled_nums)}件 updated={updated_skus}")

        cancel_changed = {}
        for order_num, sku_map in newly_cancelled.items():
            for sku, qty in sku_map.items():
                cancel_changed[sku] = cancel_changed.get(sku, 0) + qty
        recalc = {s: sku_stock.get(s, 0) for s in updated_set_skus} if updated_set_skus else None
        pushed_list = None
        push_errors = None
        p_ok = None
        p_fail = None
        if push_result:
            pushed_list = push_result.get("details", [])
            push_errors = push_result.get("errors", []) or None
            p_ok = push_result.get("ok", 0)
            p_fail = push_result.get("fail", 0)
        sb = {s: sku_stock_before[s] for s in all_changed if s in sku_stock_before}
        sa = {s: sku_stock.get(s, 0) for s in all_changed}
        _save_inventory_event(
            db, event_type="cancel_restore", event_time=dt.now(JST),
            order_numbers=cancelled_nums,
            changed=cancel_changed or None,
            recalculated=recalc, pushed=pushed_list,
            push_ok=p_ok, push_fail=p_fail, errors=push_errors,
            stock_before=sb or None, stock_after=sa or None,
        )
    except Exception as e:
        logger.warning(f"[scheduler] キャンセル再チェックエラー: {e}")
    finally:
        db.close()


async def _pull_rms_stock():
    """RMSから在庫数を取得してDBに上書き。
    ただし「セットの構成品になっている単品SKU」はpullで上書きしない。
    単品在庫はツールが受注減算で管理し、セット在庫は楽天から取得する。"""
    from app.core.database import SessionLocal
    from app.models.rakuten_settings import RakutenSettings
    from app.models.rakuten_product import RakutenProduct
    from app.services.rakuten_rms import fetch_inventory_from_rms, calc_set_avail, build_component_share_counts

    db = SessionLocal()
    try:
        settings = db.query(RakutenSettings).first()
        if not settings or not settings.rms_service_secret or not settings.rms_license_key:
            return

        products = db.query(RakutenProduct).filter(
            RakutenProduct.is_active == True,
        ).all()
        sku_to_product = {p.sku: p for p in products}

        # セットの構成品になっているSKUを特定（pullで上書きしない対象）
        component_parent_skus = _get_component_parent_skus(products)

        import re as _re
        items = []
        for p in products:
            sku = (p.sku or "").strip()
            if not sku or p.is_component:
                continue
            if not _re.match(r'^[a-zA-Z0-9_\-]+$', sku):
                continue
            manage_number = (p.rakuten_item_url or sku.split("_")[0]).strip()
            items.append({"manage_number": manage_number, "variant_id": sku})

        rms_stock = await fetch_inventory_from_rms(
            settings.rms_service_secret, settings.rms_license_key, items
        )

        # セット商品ごとに「単品プール在庫から計算した上限値」を求める。
        # push失敗(429等)でRMSに古い大きな在庫が残ると、その分だけ実在庫以上に
        # 売れてしまう（売り越し）。pullのたびに上限超過を検出して矯正pushする。
        import json as _json2
        share_counts = build_component_share_counts(products)
        pool_expected: dict[str, int] = {}
        for p in products:
            try:
                comps = _json2.loads(p.set_components or "[]")
            except Exception:
                comps = []
            if not comps:
                continue
            req: dict[str, int] = {}
            for c in comps:
                c_sku = c.get("sku")
                c_qty = c.get("qty") or 1
                if c_sku:
                    req[c_sku] = req.get(c_sku, 0) + c_qty
            expected = None
            for c_sku, c_qty in req.items():
                cp = sku_to_product.get(c_sku)
                if cp is None:
                    expected = None
                    break
                avail = calc_set_avail(cp.stock or 0, c_qty, share_counts.get(c_sku, 0))
                expected = avail if expected is None else min(expected, avail)
            if expected is not None:
                pool_expected[p.sku] = expected

        updated = 0
        skipped = 0
        corrections: dict[str, dict] = {}
        for sku, qty in rms_stock.items():
            p = sku_to_product.get(sku)
            if not p:
                continue
            # セットの構成品になっている単品はpullで上書きしない（受注減算で管理）
            if sku in component_parent_skus:
                skipped += 1
                continue
            expected = pool_expected.get(sku)
            if expected is not None and qty > expected:
                # RMSが単品プールの上限を超えている → DBは上限値にし、RMSへ矯正push
                p.stock = expected
                corrections[sku] = {"rms": qty, "corrected_to": expected}
            else:
                p.stock = qty
            updated += 1

        db.commit()

        push_result = None
        if corrections:
            from app.services.rakuten_rms import push_inventory_to_rms
            push_items = []
            for sku in corrections:
                p = sku_to_product.get(sku)
                manage_number = (p.rakuten_item_url or sku.split("_")[0]).strip()
                push_items.append({
                    "manage_number": manage_number,
                    "variant_id": sku,
                    "quantity": p.stock or 0,
                })
            try:
                push_result = await push_inventory_to_rms(
                    settings.rms_service_secret, settings.rms_license_key, push_items
                )
                logger.warning(f"[scheduler] RMS在庫の上限超過を矯正push: {corrections} 結果={push_result}")
            except Exception as pe:
                push_result = {"ok": 0, "fail": len(push_items), "errors": [{"sku": "all", "detail": str(pe)}]}
                logger.warning(f"[scheduler] 矯正push失敗: {pe}")
            _save_inventory_event(
                db, event_type="reconcile_push", event_time=dt.now(JST),
                changed={s: v["corrected_to"] - v["rms"] for s, v in corrections.items()},
                recalculated={s: v["corrected_to"] for s, v in corrections.items()},
                pushed=push_result.get("details") if push_result else None,
                push_ok=push_result.get("ok") if push_result else None,
                push_fail=push_result.get("fail") if push_result else None,
                errors=push_result.get("errors") or None if push_result else None,
                stock_before={s: v["rms"] for s, v in corrections.items()},
                stock_after={s: v["corrected_to"] for s, v in corrections.items()},
            )

        logger.info(f"[scheduler] RMS在庫取得完了: {updated}件更新, {skipped}件スキップ(単品管理)")
        log_entry = {
            "time": dt.now(JST).strftime("%Y-%m-%d %H:%M:%S"),
            "type": "rms_stock",
            "updated": updated,
            "sent": len(items),
            "skipped_component_parents": skipped,
        }
        if corrections:
            log_entry["reconciled"] = corrections
            if push_result:
                log_entry["push"] = {"ok": push_result.get("ok", 0), "fail": push_result.get("fail", 0)}
        _sync_logs.appendleft(log_entry)
    except Exception as e:
        logger.warning(f"[scheduler] RMS在庫取得エラー: {e}")
        _sync_logs.appendleft({
            "time": dt.now(JST).strftime("%Y-%m-%d %H:%M:%S"),
            "type": "rms_stock",
            "error": str(e),
        })
    finally:
        db.close()


async def _seed_processed_orders():
    """初回起動時: processed_ordersが空なら過去7日分の注文を在庫操作なしでseedする。
    これにより既に旧プロセスで処理済みの注文を二重減算しない。"""
    from app.core.database import SessionLocal
    from app.models.rakuten_settings import RakutenSettings
    from app.models.processed_order import ProcessedOrder
    from app.services.rakuten_rms import _auth_header, RMS_BASE
    import httpx, json

    db = SessionLocal()
    try:
        existing_count = db.query(ProcessedOrder).count()
        if existing_count > 0:
            logger.info(f"[scheduler] seed不要: processed_orders={existing_count}件")
            return

        settings = db.query(RakutenSettings).first()
        if not settings or not settings.rms_service_secret or not settings.rms_license_key:
            return

        headers = {**_auth_header(settings.rms_service_secret, settings.rms_license_key),
                   "Content-Type": "application/json; charset=utf-8"}
        now = dt.now(JST)
        seed_end = now - timedelta(minutes=5)

        seen: set[str] = set()
        all_order_numbers: list[str] = []
        for days_ago in range(7):
            start = (now - timedelta(days=days_ago + 1)).replace(hour=0, minute=0, second=0, microsecond=0)
            if days_ago == 0:
                end = seed_end
            else:
                end = (now - timedelta(days=days_ago)).replace(hour=0, minute=0, second=0, microsecond=0)

            if start >= end:
                continue

            page = 1
            while True:
                body = {
                    "dateType": 1,
                    "startDatetime": start.strftime("%Y-%m-%dT%H:%M:%S+0900"),
                    "endDatetime": end.strftime("%Y-%m-%dT%H:%M:%S+0900"),
                    "PaginationRequestModel": {"requestRecordsAmount": 100, "requestPage": page},
                }
                try:
                    async with httpx.AsyncClient(timeout=30) as client:
                        res = await client.post(
                            f"{RMS_BASE}/2.0/order/searchOrder",
                            headers=headers,
                            content=json.dumps(body, ensure_ascii=False).encode("utf-8"),
                        )
                        if not res.is_success:
                            break
                        data = res.json()
                except Exception:
                    break

                page_orders = []
                for item in (data.get("orderNumberList") or []):
                    num = item if isinstance(item, str) else (
                        item.get("orderNumber") or item.get("order_number") or ""
                    )
                    if num and str(num) not in seen:
                        seen.add(str(num))
                        page_orders.append(str(num))

                all_order_numbers.extend(page_orders)
                if len(page_orders) < 100 or page >= 10:
                    break
                page += 1

        if not all_order_numbers:
            logger.info("[scheduler] seed: 過去7日の注文なし")
            return

        BATCH = 100
        seeded = 0
        for i in range(0, len(all_order_numbers), BATCH):
            batch = all_order_numbers[i:i + BATCH]
            try:
                async with httpx.AsyncClient(timeout=30) as client:
                    res = await client.post(
                        f"{RMS_BASE}/2.0/order/getOrder",
                        headers=headers,
                        content=json.dumps({"orderNumberList": batch, "version": 10}, ensure_ascii=False).encode("utf-8"),
                    )
                    if not res.is_success:
                        continue
                    detail = res.json()
                for order in detail.get("OrderModelList", []):
                    order_num = str(order.get("orderNumber") or "")
                    if not order_num:
                        continue
                    is_cancelled = order.get("orderProgress", 0) == 900
                    state = "cancelled" if is_cancelled else "active"
                    _save_processed_order(db, order_num, state)
                    seeded += 1
            except Exception as e:
                logger.warning(f"[scheduler] seed getOrder失敗: {e}")
                continue

        db.commit()
        _sync_logs.appendleft({
            "time": dt.now(JST).strftime("%Y-%m-%d %H:%M:%S"),
            "type": "seed",
            "seeded": seeded,
            "total_searched": len(all_order_numbers),
        })
        logger.info(f"[scheduler] 初回seed完了: {seeded}件（在庫操作なし）")
    except Exception as e:
        logger.warning(f"[scheduler] seedエラー: {e}")
    finally:
        db.close()


def _capture_month_end_inventory():
    """月末の在庫を、その月の期末在庫として自動で確定する。

    在庫数はマスタに「いまの値」しか無いので、月をまたぐと遡れない。
    これまでは画面のボタンを押してもらっていたが、押し忘れると
    その月の棚卸高が残らない。月末の23:50〜23:59に自動で取る。

    同じ月の確定は入れ替わるので、何度走っても二重にならない。
    月初に手で押し直すこともできる（そちらが新しい値で上書きされる）。
    """
    from datetime import datetime as _dt, timedelta as _td, timezone as _tz
    from app.api.routes.inventory_snapshots import (
        _collect_rakuten, _collect_amazon, _save)
    from app.core.database import SessionLocal

    now = _dt.now(_tz(_td(hours=9)))
    # 月末の日かどうか。翌日が1日なら月末
    if (now + _td(days=1)).day != 1:
        return
    if not (now.hour == 23 and now.minute >= 50):
        return

    period = now.strftime("%Y-%m")
    global _last_captured_period
    if _last_captured_period == period:
        return

    db = SessionLocal()
    try:
        for platform, collect in (("rakuten", _collect_rakuten),
                                  ("amazon", _collect_amazon)):
            try:
                rows = collect(db)
                if not rows:
                    logger.warning(f"[scheduler] 期末在庫の自動確定: {platform} は在庫のある商品がありません")
                    continue
                out = _save(db, period, platform, rows)
                logger.info(
                    f"[scheduler] 期末在庫を自動確定: {period} {platform} "
                    f"{out['items']}件 {out['total_amount']}円")
                _log_auto("month_end_inventory",
                          "rakuten" if platform == "rakuten" else "amazon",
                          f"{period} の期末在庫を確定しました"
                          f"（{out['items']}件 {out['total_amount']:,}円）")
            except Exception as e:
                logger.warning(f"[scheduler] 期末在庫の自動確定に失敗: {platform} {e}")
        _last_captured_period = period
    finally:
        db.close()


# 同じ月に何度も走らせないための印。再起動すると消えるが、確定は
# 入れ替えなので二重にはならない
_last_captured_period = None


async def _fill_amazon_ids(limit: int = 40):
    """出品済みでASIN・FNSKUが空のSKUを、Amazonから読んで埋める。

    ⑤「登録結果を確かめる」を押せば入るが、押さなければ永久に空のまま。
    再梱包指示や商品マスタはこの2つを見るので、気づかないうちに
    空欄が並ぶ。押し忘れても埋まるように、裏で少しずつ拾う。

    ASINは出品が通ってから、FNSKUはFBAに在庫が入ってから付くので、
    取れないものは次の回にまた試す。1回で全部やるとSP-APIの
    呼び出し制限に当たるため、空いているものから少しずつ。
    """
    from app.core.database import SessionLocal
    from app.models.amazon_listing import AmazonListingChild
    from app.models.product import Product
    from app.services import amazon_api

    db = SessionLocal()
    try:
        kids = (db.query(AmazonListingChild)
                .filter(AmazonListingChild.sku.isnot(None),
                        AmazonListingChild.status.in_(("submitted", "live")))
                .all())
        done = 0
        for c in kids:
            sku = (c.sku or "").strip()
            if not sku:
                continue
            p = db.query(Product).filter(Product.sku == sku).first()
            need_asin = not (c.asin or "").strip() or (
                p is not None and not (p.asin or "").strip())
            need_fnsku = p is not None and not (p.fnsku or "").strip()
            if not (need_asin or need_fnsku):
                continue
            if done >= limit:
                break
            try:
                got = await asyncio.to_thread(amazon_api.fetch_listing, sku)
            except Exception as e:
                logger.warning(f"[scheduler] ASIN取得に失敗 {sku}: {e}")
                continue
            done += 1
            asin = (got.get("asin") or "").strip()
            fnsku = (got.get("fnsku") or "").strip()
            if asin and not (c.asin or "").strip():
                c.asin = asin
            if p is not None:
                if asin and not (p.asin or "").strip():
                    p.asin = asin
                if fnsku and not (p.fnsku or "").strip():
                    p.fnsku = fnsku

        # スプレッドシートで登録した商品は出品レコードが無いので、
        # 上のループに出てこない。商品マスタ側からも拾う
        if done < limit:
            have = {(k.sku or "").strip() for k in kids}
            rows = (db.query(Product)
                    .filter(Product.is_active == True,
                            Product.sku.isnot(None),
                            (Product.asin.is_(None)) | (Product.asin == ""))
                    .all())
            for p in rows:
                sku = (p.sku or "").strip()
                if not sku or sku in have:
                    continue
                if done >= limit:
                    break
                try:
                    got = await asyncio.to_thread(amazon_api.fetch_listing, sku)
                except Exception as e:
                    logger.warning(f"[scheduler] ASIN取得に失敗 {sku}: {e}")
                    continue
                done += 1
                asin = (got.get("asin") or "").strip()
                fnsku = (got.get("fnsku") or "").strip()
                if asin:
                    p.asin = asin
                if fnsku and not (p.fnsku or "").strip():
                    p.fnsku = fnsku
        if done:
            db.commit()
            logger.info(f"[scheduler] ASIN・FNSKUを調べた: {done}件")
            _log_auto("fill_amazon_ids", "amazon",
                      f"ASIN・FNSKUが空だった{done}件をAmazonから読んで入れました")
    except Exception as e:
        logger.warning(f"[scheduler] ASIN・FNSKUの取り込みでエラー: {e}")
    finally:
        db.close()


async def _qty_order_retry():
    """初回発注数の答えで、登録待ちになっているものを発注まで進める。"""
    def _run():
        from app.core.database import SessionLocal
        from app.services.qty_order import retry_waiting
        from app.services import auto_attrs, auto_master
        db = SessionLocal()
        try:
            # 先に❷の止まっているものを見直す。済めば続けて発注まで進む
            n = auto_master.retry(db)
            if n:
                _log_auto("auto_master", "amazon", f"止まっていた商品マスタ登録を{n}件済ませました")
            # 手で頼んであるものは質問を閉じる。発注と催促より先に見る
            try:
                from app.services import qty_manual
                n = qty_manual.step(db)
                if n:
                    _log_auto("qty_manual", "amazon", f"手動で発注済みの質問を{n}件閉じました")
            except Exception as e:
                db.rollback()
                logger.warning(f"[scheduler] 手動発注の確認でエラー: {e}")
            out = retry_waiting(db)
            try:
                from app.services import croco_notice
                croco_notice.flush(db)      # 夜中にためたクロコの知らせ
            except Exception as e:
                db.rollback()
                logger.warning(f"[scheduler] 夜の知らせのまとめ送りでエラー: {e}")
            try:
                from app.services import secretary_line
                secretary_line.flush_held(db)   # LINEの上限で送れなかった知らせ
            except Exception as e:
                db.rollback()
                logger.warning(f"[scheduler] 上限で送れなかった知らせの送り直しでエラー: {e}")
            try:
                from app.services import qty_remind
                n = qty_remind.step(db)
                if n:
                    _log_auto("qty_remind", "amazon", f"初回発注数の答え待ち{n}件をLINEで知らせました")
            except Exception as e:
                db.rollback()
                logger.warning(f"[scheduler] 初回発注数の催促でエラー: {e}")
            try:
                if auto_attrs.run_queue(db):
                    _log_auto("auto_attrs", "amazon", "Amazonの必須項目を確かめて、分かる分を入れました")
            except Exception as e:
                db.rollback()
                logger.warning(f"[scheduler] Amazonの必須項目の確認でエラー: {e}")
            try:
                from app.services import image_intake
                n = image_intake.scan(db)
                if n:
                    _log_auto("image_intake", "amazon", f"チャットワークに届いた画像を{n}件取り込みました")
            except Exception as e:
                db.rollback()
                logger.warning(f"[scheduler] 届いた画像の取り込みでエラー: {e}")
            try:
                from app.services import ready_notice
                n = ready_notice.step(db)
                if n:
                    _log_auto("ready_notice", "amazon", f"出品前の確認を{n}件進めました")
            except Exception as e:
                db.rollback()
                logger.warning(f"[scheduler] 出品前の知らせでエラー: {e}")
            try:
                from app.services import auto_submit
                n = auto_submit.step(db)
                if n:
                    _log_auto("auto_submit", "amazon", f"Amazon出品の続きを{n}件進めました")
            except Exception as e:
                db.rollback()
                logger.warning(f"[scheduler] Amazon出品の続きでエラー: {e}")
            return out
        finally:
            db.close()
    try:
        out = await asyncio.to_thread(_run)
        if out and out.get("ordered"):
            _log_auto("qty_order", "amazon",
                      f"登録待ちだった初回発注を{out['ordered']}件発注しました")
    except Exception as e:
        logger.warning(f"[scheduler] 初回発注の登録待ちでエラー: {e}")


async def _watch_send_orders():
    """配送依頼の状態を見に行き、変わっていたら知らせる。"""
    def _run():
        from app.core.database import SessionLocal
        from app.services.send_order_watch import check_once
        db = SessionLocal()
        try:
            return check_once(db)
        finally:
            db.close()
    try:
        out = await asyncio.to_thread(_run)
        if out and out.get("notified"):
            _log_auto("send_order_watch", "rakuten",
                      f"配送依頼{out['notified']}件の状態が変わったので"
                      "チャットワークへ送りました"
                      + (f"（うちFBA{out['lined']}件はLINEにも）"
                         if out.get("lined") else ""))
    except Exception as e:
        logger.warning(f"[scheduler] 配送依頼の見回りでエラー: {e}")


def _log_auto(job: str, area: str, summary: str, status: str = "ok") -> None:
    """自動で動いたものを1行残す。画面の「自動でやったこと」に出る。"""
    try:
        from app.services.automation_log import record_new_session
        record_new_session(job, area, summary, status)
    except Exception as e:
        logger.warning(f"[scheduler] 記録に失敗 {job}: {e}")


async def _watch_deliveries():
    """配達が終わった便を見つけて、入荷まで進める。

    _apply_receive が async（楽天への在庫反映を待つ）なので、
    ほかの見回りと違って to_thread には出さずそのまま呼ぶ。
    """
    from app.core.database import SessionLocal
    from app.services import delivery_watch
    db = SessionLocal()
    try:
        out = await delivery_watch.tick(db)
        if out and (out.get("found") or out.get("reminded")):
            logger.info(f"[scheduler] 配達の見回り: {out}")
            if out.get("received"):
                _log_auto("delivery_watch", "rakuten",
                          f"配達が終わった便を{out['received']}件、入荷して在庫に入れました")
            if out.get("failed"):
                _log_auto("delivery_watch", "rakuten",
                          f"配達済だが自動で入荷できなかった便が{out['failed']}件あります"
                          "（配送依頼タブで続きができます）", "stopped")
            if out.get("reminded"):
                _log_auto("delivery_watch", "rakuten",
                          f"入荷がまだの便{out['reminded']}件に催促を送りました", "stopped")
    except Exception as e:
        logger.warning(f"[scheduler] 配達の見回りでエラー: {e}")
    finally:
        db.close()


async def _watch_permits():
    """輸入許可書を拾い、原価の計算まで進める。

    許可書は通関業者のメールで届く。拾うのは手動のボタンしか無かったので、
    1日1回（深夜2〜4時台）こちらから見に行く。拾えたら、その許可書の便を当てて
    原価を出す。動かす前に今日の印を付けるので、途中で固まっても、再起動の
    たびに同じところで固まることはない。
    """
    def _due():
        from app.core.database import SessionLocal
        from app.services.reconcile_watch import _get, _set
        now = dt.now(JST)
        if not 2 <= now.hour < 5:
            return False
        db = SessionLocal()
        try:
            if _get(db, "permit_watch_day") == now.date().isoformat():
                return False
            _set(db, "permit_watch_day", now.date().isoformat())
            return True
        finally:
            db.close()

    if not await asyncio.to_thread(_due):
        return

    def _fetch():
        from app.core.database import SessionLocal
        from app.api.routes.import_permits import fetch_mail, FetchIn
        db = SessionLocal()
        try:
            return fetch_mail(FetchIn(days=14), db)
        finally:
            db.close()

    def _cost():
        from app.core.database import SessionLocal
        from app.services import rakuten_cost_watch
        db = SessionLocal()
        try:
            return rakuten_cost_watch.tick(db)
        finally:
            db.close()

    try:
        got = await asyncio.to_thread(_fetch)
        if got and got.get("added"):
            logger.info(f"[scheduler] 輸入許可書を取り込み: {got.get('added')}件")
            names = "／".join((i.get("permit_no") or i.get("filename") or "")
                              for i in (got.get("items") or [])[:3])
            _log_auto("permit_cost", "rakuten",
                      f"輸入許可書を{got['added']}件取り込みました"
                      + (f"（{names}）" if names else ""))
    except Exception as e:
        logger.warning(f"[scheduler] 輸入許可書の取り込みでエラー: {e}")
    try:
        out = await asyncio.to_thread(_cost)
        if out and (out.get("done") or out.get("failed")):
            logger.info(f"[scheduler] 原価の自動計算: {out}")
            if out.get("done"):
                _log_auto("permit_cost", "rakuten",
                          f"許可書{out['done']}枚ぶんの原価を計算して保存しました")
            if out.get("failed"):
                _log_auto("permit_cost", "rakuten",
                          f"原価を出せなかった許可書が{out['failed']}枚あります"
                          "（仕入管理の画面で続きができます）", "stopped")
    except Exception as e:
        logger.warning(f"[scheduler] 原価の自動計算でエラー: {e}")


async def _amazon_image_watch():
    """登録した画像が商品ページに出ているかを見る。1日1回。

    セラーセントラルにエラーが出ていなくても、Amazonが画像を黙って
    落とすことがある。9枚入れたのに6枚しか出ない、差し替えたのに
    前の絵のまま、といった取りこぼしに気づけるようにする。
    """
    def _run():
        from app.core.database import SessionLocal
        from app.services import amazon_image_watch
        db = SessionLocal()
        try:
            return amazon_image_watch.tick(db)
        finally:
            db.close()
    try:
        out = await asyncio.to_thread(_run)
        if out and not out.get("skipped"):
            gaps = out.get("gaps") or []
            logger.info(f"[scheduler] 画像の見張り: {len(gaps)}件")
            if gaps:
                _log_auto("amazon_image_gaps", "amazon",
                          "登録した画像が出ていない商品がありました："
                          + "／".join(f"{g['name']}（登録{g['listed']}→表示{g['live']}）"
                                      for g in gaps[:3]))
    except Exception as e:
        logger.warning(f"[scheduler] 画像の見張りでエラー: {e}")


async def _china_calendar_sync():
    """タオタロウの営業日カレンダーを取り込む。週1回。

    春節に工場が何日止まるかは年ごとに違う。旧暦の表からの見当ではなく、
    実際の休みの日付で発注のリードタイムを延ばすために取っておく。
    """
    def _run():
        from app.core.database import SessionLocal
        from app.services import china_calendar
        db = SessionLocal()
        try:
            return china_calendar.tick(db, min_hours=24 * 7)
        finally:
            db.close()
    try:
        out = await asyncio.to_thread(_run)
        if out and not out.get("skipped"):
            logger.info(f"[scheduler] 中国の休み: {out}")
            names = "／".join(
                f"{b['name']} {b['start']}〜{b['end']}（{b['days']}日）"
                for b in (out.get("blocks") or [])[:2])
            _log_auto("china_calendar", "amazon",
                      f"タオタロウの営業日カレンダーを取り込みました"
                      f"（休み{out.get('off_days', 0)}日）"
                      + (f"：{names}" if names else ""))
    except Exception as e:
        logger.warning(f"[scheduler] 中国の休みの取り込みでエラー: {e}")


async def _order_shipped_watch():
    """発注済を自動で消し込む。1日1回。

    Amazonへ発送した荷物はその時点でFBA在庫の「納品中」に入る。発注済に
    残すと二重に数え、全在庫が多く見えて発注が出なくなる。数がぴったり
    合うものだけ消し、足りない行は画面の候補に残す。
    """
    def _run():
        from app.core.database import SessionLocal
        from app.services import order_shipped_watch
        db = SessionLocal()
        try:
            return order_shipped_watch.tick(db)
        finally:
            db.close()
    try:
        out = await asyncio.to_thread(_run)
        if out and not out.get("skipped"):
            logger.info(f"[scheduler] 発注済の消し込み: {out}")
            if out.get("marked"):
                skus = "／".join((out.get("skus") or [])[:3])
                _log_auto("order_shipped_watch", "amazon",
                          f"FBAに納品済みの発注{out['marked']}件"
                          f"（{out.get('qty', 0)}個）を発注済から外しました"
                          + (f"（{skus} など）" if skus else ""))
            # 足りない行は毎日同じ知らせが出ると埋もれるので、
            # 何かを消した日だけ添える（受領差異そのものは別の見張りが出す）
            if out.get("marked") and out.get("pending"):
                _log_auto("order_shipped_watch", "amazon",
                          f"納品数が発注数に足りない発注が{out['pending']}件あります"
                          "（発注画面の納品済みの消し込みで確認できます）", "stopped")
    except Exception as e:
        logger.warning(f"[scheduler] 発注済の消し込みでエラー: {e}")


async def _sync_amazon_daily_sales():
    """Amazonの日別販売数をためる。1日に1回だけ走る。

    季節商品の判定は去年の同じ時期と比べる。過去に遡って
    取れるのは売れていた分だけなので、今日から残していく。
    """
    def _run():
        from app.core.database import SessionLocal
        from app.services.daily_sales_sync import daily_tick
        db = SessionLocal()
        try:
            out = daily_tick(db)
            # 商品利益に使うお金の記録（手数料・返金・ポイント）と広告費も一緒に取る
            if out and not out.get("skipped"):
                from app.services.amazon_money import daily_sync
                out["money"] = daily_sync(db)
            return out
        finally:
            db.close()
    try:
        out = await asyncio.to_thread(_run)
        if out and not out.get("skipped"):
            logger.info(f"[scheduler] Amazonの日別実績: {out}")
    except Exception as e:
        logger.warning(f"[scheduler] Amazonの日別実績でエラー: {e}")


async def _bank_from_mf():
    """卸への出金を、マネーフォワードが集めた明細から取り込む。1日1回。

    これまで月初に楽天銀行のCSVを手で入れていたぶん。
    何度流しても同じ出金は増えないので、毎日呼んでよい。
    """
    def _run():
        from app.core.database import SessionLocal
        from app.services.bank_mf_sync import daily_tick
        db = SessionLocal()
        try:
            return daily_tick(db)
        finally:
            db.close()
    try:
        out = await asyncio.to_thread(_run)
        if out and not out.get("skipped"):
            logger.info(f"[scheduler] 卸の出金をMFから: {out}")
            if out.get("added"):
                detail = "・".join(f"{k}{v}件"
                                   for k, v in (out.get("suppliers") or {}).items())
                _log_auto("bank_mf_sync", "both",
                          f"卸への出金を{out['added']}件入れました"
                          + (f"（{detail}）" if detail else ""))
    except Exception as e:
        logger.warning(f"[scheduler] 卸の出金の取り込みでエラー: {e}")
        _log_auto("bank_mf_sync", "both",
                  f"卸への出金を取り込めませんでした：{e}", status="error")


async def _freight_sync():
    """便ごとの費用をタオタロウから取り込む。1日1回。

    画面のボタンからしか取り込めず、2026-11-18で止まって11月下旬と
    12月の送料・通関手数料が損益表から抜けた。何度流しても同じ便は
    増えないので、毎日呼んでよい。
    """
    def _run():
        from app.core.database import SessionLocal
        from app.services.freight_watch import sync_tick
        db = SessionLocal()
        try:
            return sync_tick(db)
        finally:
            db.close()
    try:
        out = await asyncio.to_thread(_run)
        if out and not out.get("skipped"):
            logger.info(f"[scheduler] 便の費用を取り込み: {out}")
            if out.get("added") or out.get("updated"):
                _log_auto("freight_sync", "both",
                          f"便の費用を{out.get('added') or 0}件追加・"
                          f"{out.get('updated') or 0}件更新しました")
    except Exception as e:
        logger.warning(f"[scheduler] 便の費用の取り込みでエラー: {e}")
        _log_auto("freight_sync", "both",
                  f"便の費用を取り込めませんでした：{e}", status="error")


async def _t4s_cost_sync():
    """ツールの原価を tool4seller のコストセンターへ入れる。1時間ごと。

    違うものだけ送るので、毎回呼んでも同じ値は送らない。
    便が届いて原価が変わったら、次の1時間で tool4seller に入る。
    """
    def _run():
        from app.core.database import SessionLocal
        from app.services.t4s_cost_sync import tick
        db = SessionLocal()
        try:
            return tick(db)
        finally:
            db.close()
    try:
        out = await asyncio.to_thread(_run)
        if out and not out.get("skipped") and out.get("sent"):
            names = "・".join(c["sku"] for c in out["changes"][:5])
            more = f" ほか{out['sent'] - 5}件" if out["sent"] > 5 else ""
            _log_auto("t4s_cost", "amazon",
                      f"tool4sellerの原価を{out['sent']}件入れました（{names}{more}）")
    except Exception as e:
        logger.warning(f"[scheduler] tool4sellerの原価でエラー: {e}")
        _log_auto("t4s_cost", "amazon",
                  f"tool4sellerに原価を入れられませんでした：{e}", status="error")


_ads_ops_thread = None


async def _ads_ops():
    """Amazon広告の自動運用。5分ごとに呼び、時刻が来ている処理だけ動く（中で判断）。"""
    def _run():
        from app.core.database import SessionLocal
        from app.services import ads_ops
        db = SessionLocal()
        try:
            out = ads_ops.tick(db)
            try:
                out["hourly"] = ads_ops.hourly(db)
            except Exception as e:
                out["hourly"] = {"error": str(e)[:200]}
            return out
        finally:
            db.close()
    # レポートの取り込みは数分かかることがある。待つと在庫同期（1分ごと）が
    # 止まるので、別の糸で動かして待たない。前の回が動いている間は重ねない
    import threading
    global _ads_ops_thread
    if _ads_ops_thread is not None and _ads_ops_thread.is_alive():
        return

    def _bg():
        try:
            out = _run()
            if out:
                logger.info(f"[scheduler] Amazon広告の自動運用: {out}")
        except Exception as e:
            logger.warning(f"[scheduler] Amazon広告の自動運用でエラー: {e}")
    _ads_ops_thread = threading.Thread(target=_bg, daemon=True)
    _ads_ops_thread.start()


async def _freight_watch():
    """商品ごとの原価に配れていない便を、やることへ立てる。1日1回。"""
    def _run():
        from app.core.database import SessionLocal
        from app.services.freight_watch import watch_tick
        db = SessionLocal()
        try:
            return watch_tick(db)
        finally:
            db.close()
    try:
        out = await asyncio.to_thread(_run)
        if out and (out.get("opened") or out.get("closed")):
            logger.info(f"[scheduler] 未取込の便の見張り: {out}")
            if out.get("opened"):
                _log_auto("freight_watch", "both",
                          f"仕入管理に入れる月 {out['opened']}件を立てました")
    except Exception as e:
        logger.warning(f"[scheduler] 未取込の便の見張りでエラー: {e}")


async def _fba_receipt_watch():
    """FBA納品の経過と受領差異をLINEで知らせる。調査には期限があるので見張る。"""
    def _run():
        from app.core.database import SessionLocal
        from app.services.fba_receipt_watch import watch_tick
        db = SessionLocal()
        try:
            return watch_tick(db)
        finally:
            db.close()
    try:
        out = await asyncio.to_thread(_run)
        if out and (out.get("new") or out.get("moves")):
            logger.info(f"[scheduler] FBA納品の知らせ: {out}")
            said = []
            if out.get("new"):
                said.append(f"受領差異 {out['new']}件")
            if out.get("moves"):
                said.append(f"納品の経過 {out['moves']}件")
            _log_auto("fba_receipt_watch", "amazon",
                      "・".join(said) + "を知らせました")
    except Exception as e:
        logger.warning(f"[scheduler] FBAの受領差異の見張りでエラー: {e}")


async def _ship_track():
    """配送依頼が今どこにあるか（「便の追跡」の画面）を集め直す。"""
    from app.services import ship_track
    out = await asyncio.to_thread(ship_track.refresh)
    if out.get("error"):
        logger.warning(f"[scheduler] 便の追跡: {out['error']}")


async def _listing_health_watch():
    """Amazonの出品が検索対象外や差し止めになっていないか見張る。

    セラーセントラルを開かないと気づけない。検索対象外になると
    検索に出ず広告も出せないので、売れているのに止まったままになる。
    """
    def _run():
        from app.core.database import SessionLocal
        from app.services.listing_health_watch import watch_tick
        db = SessionLocal()
        try:
            return watch_tick(db)
        finally:
            db.close()
    try:
        out = await asyncio.to_thread(_run)
        if out and out.get("new"):
            logger.info(f"[scheduler] 止まっている出品: {out}")
            names = "／".join(f"{x['name']}（{x['kind']}）"
                              for x in (out.get("items") or [])[:3])
            _log_auto("listing_health_watch", "amazon",
                      f"止まっているAmazonの出品が{out['new']}件あります"
                      + (f"：{names}" if names else ""), "stopped")
    except Exception as e:
        logger.warning(f"[scheduler] 出品の見張りでエラー: {e}")


async def _fba_tracking_watch():
    """出荷済みになった便の追跡番号を、FBA納品の箱に自動で入れる。"""
    def _run():
        from app.core.database import SessionLocal
        from app.services.fba_tracking_watch import watch_tick
        db = SessionLocal()
        try:
            return watch_tick(db)
        finally:
            db.close()
    try:
        out = await asyncio.to_thread(_run)
        if out and out.get("new"):
            logger.info(f"[scheduler] 追跡番号を入れました: {out}")
            names = "／".join(f"{x['fba']}（{x['tracking']}）"
                              for x in (out.get("put") or [])[:3])
            _log_auto("fba_tracking_watch", "amazon",
                      f"出荷済みの便の追跡番号を{out['new']}件入れました"
                      + (f"：{names}" if names else ""), "done")
    except Exception as e:
        logger.warning(f"[scheduler] 追跡番号の見張りでエラー: {e}")


async def _taotaro_qty_watch():
    """タオタロウの注文数と、ツールの発注済が合っているか見張る。

    タオタロウ側で最低ロットに合わせて数を増やされることがある。
    こちらからは見えないので、付属品だけ足りないまま気づけなかった。
    """
    def _run():
        from app.core.database import SessionLocal
        from app.services.taotaro_qty_watch import watch_tick
        db = SessionLocal()
        try:
            return watch_tick(db)
        finally:
            db.close()
    try:
        out = await asyncio.to_thread(_run)
        if out and out.get("new"):
            logger.info(f"[scheduler] タオタロウの数の違い: {out}")
            skus = "／".join(f"{x['sku']}（{x['gap']:+d}）"
                             for x in (out.get("items") or [])[:3])
            _log_auto("taotaro_qty_watch", "both",
                      f"タオタロウの数と発注済が違う発注が{out['new']}件あります"
                      + (f"：{skus}" if skus else ""), "stopped")
    except Exception as e:
        logger.warning(f"[scheduler] タオタロウの数の見張りでエラー: {e}")


async def _reconcile_watch():
    """記録と実物の突き合わせ（画像依頼・タオタロウの注文・商品マスタ・ASIN）。

    外注さんが目で見て気づいていたずれを、外注さんがリサーチ専任になっても拾う。
    """
    def _run():
        from app.core.database import SessionLocal
        from app.services.reconcile_watch import tick
        db = SessionLocal()
        try:
            return tick(db)
        finally:
            db.close()
    try:
        out = await asyncio.to_thread(_run)
        if out and out.get("new"):
            logger.info(f"[scheduler] 突き合わせ: 新しく{out['new']}件")
            _log_auto("reconcile_watch", "amazon",
                      f"記録と実物のずれが新しく{out['new']}件見つかりました（LINEで知らせました）",
                      "stopped")
    except Exception as e:
        logger.warning(f"[scheduler] 突き合わせでエラー: {e}")


async def _vine_watch():
    """新商品がFBAに届いたら「Vineに出す」をやることへ立てる。"""
    def _run():
        from app.core.database import SessionLocal
        from app.services.vine_watch import daily_tick
        db = SessionLocal()
        try:
            return daily_tick(db)
        finally:
            db.close()
    try:
        out = await asyncio.to_thread(_run)
        if out and out.get("opened"):
            logger.info(f"[scheduler] Vineの出し忘れ見張り: {out}")
            _log_auto("vine_watch", "amazon",
                      f"Vineに出すか決める {out['opened']}件を立てました")
    except Exception as e:
        logger.warning(f"[scheduler] Vineの出し忘れ見張りでエラー: {e}")


async def _ads_after_vine():
    """Vineでレビューが付いた新商品に、オートの広告を始める（または知らせる）。"""
    def _run():
        from app.core.database import SessionLocal
        from app.services.ads_auto_launch import daily_tick
        db = SessionLocal()
        try:
            return daily_tick(db)
        finally:
            db.close()
    try:
        out = await asyncio.to_thread(_run)
        if out and not out.get("skipped"):
            logger.info(f"[scheduler] Vineのあとの広告: {out}")
            if out.get("launched") or out.get("proposed") or out.get("errors"):
                _log_auto("ads_after_vine", "amazon",
                          f"レビュー付き{out.get('reviewed', 0)}件・広告開始{out.get('launched', 0)}件"
                          f"・知らせ{out.get('proposed', 0)}件",
                          status="error" if out.get("errors") else "ok")
    except Exception as e:
        logger.warning(f"[scheduler] Vineのあとの広告でエラー: {e}")
        _log_auto("ads_after_vine", "amazon", f"見回れませんでした：{e}", status="error")


async def _rakuten_growth_hourly():
    """楽天：SSクーポンの自動作成と、RPPの見張り（在庫0は止める・暴走はLINE）。"""
    def _run():
        from app.core.database import SessionLocal
        from app.services.rakuten_growth_auto import hourly_tick
        db = SessionLocal()
        try:
            return hourly_tick(db)
        finally:
            db.close()
    try:
        out = await asyncio.to_thread(_run)
        rpp = (out or {}).get("rpp") or {}
        made = ((out or {}).get("coupon") or {}).get("made") or []
        if rpp.get("stop") or rpp.get("resume") or made or out.get("coupon_error"):
            _log_auto("rakuten_growth", "rakuten",
                      f"クーポン作成{len(made)}枚・広告を止める{rpp.get('stop', 0)}件"
                      f"・再開{rpp.get('resume', 0)}件",
                      status="error" if out.get("coupon_error") else "ok")
    except Exception as e:
        logger.warning(f"[scheduler] 楽天RPPの見張りでエラー: {e}")
        _log_auto("rakuten_growth", "rakuten", f"見回れませんでした：{e}", status="error")


async def _card_from_mf():
    """UPSIDERの利用明細を、マネーフォワードが集めた明細から取り込む。1日1回。

    これまで月ごとにCSV（ZIP）を手で落として入れていたぶん。落とし忘れると
    その月がまるごと損益表から抜ける（2026年11月が実際に抜けていた）。
    CSVを入れた月は触らないので、あとからCSVを入れても二重にならない。
    """
    def _run():
        from app.core.database import SessionLocal
        from app.services.card_mf import daily_tick
        db = SessionLocal()
        try:
            return daily_tick(db)
        finally:
            db.close()
    try:
        out = await asyncio.to_thread(_run)
        if out and not out.get("skipped"):
            logger.info(f"[scheduler] カード明細をMFから: {out}")
            if out.get("added"):
                months = "・".join(out.get("months") or [])
                _log_auto("card_mf_sync", "both",
                          f"カードの利用を{out['added']}件入れました"
                          + (f"（{months}）" if months else ""))
    except Exception as e:
        logger.warning(f"[scheduler] カード明細の取り込みでエラー: {e}")
        _log_auto("card_mf_sync", "both",
                  f"カードの利用を取り込めませんでした：{e}", status="error")


async def _billing_parse_tick():
    """書類タブの請求書を読み直す。週1回。

    楽天の内訳書もヤマトの請求書も、書類タブに入れるだけでは
    計上されない。読み込みのボタンが画面に無かったため、誰も
    走らせていなかった（2026年11月のヤマト送料668,972円が抜けていた）。
    """
    def _run():
        from app.core.database import SessionLocal
        from app.services.accounting_tick import billing_tick
        db = SessionLocal()
        try:
            return billing_tick(db)
        finally:
            db.close()
    try:
        out = await asyncio.to_thread(_run)
        if out and not out.get("skipped"):
            logger.info(f"[scheduler] 請求書の読み込み: {out}")
            _log_auto("billing_parse", "both",
                      f"請求書を読み直しました（楽天・ヤマト {out.get('billing_lines', 0)}行／"
                      f"卸 {out.get('wholesale_lines', 0)}行）")
    except Exception as e:
        logger.warning(f"[scheduler] 請求書の読み込みでエラー: {e}")
        _log_auto("billing_parse", "both",
                  f"請求書を読めませんでした：{e}", status="error")


async def _manual_carry_tick():
    """「毎月」印を付けた固定費を、前月から写す。1日1回。

    家賃・人件費・法定福利費は毎月同じ額なので手で入れ直す意味がない。
    金額が変わるもの（KANATA外注費・切手代）は印が付いていないので写らない。
    """
    def _run():
        from app.core.database import SessionLocal
        from app.services.accounting_tick import carry_tick
        db = SessionLocal()
        try:
            return carry_tick(db)
        finally:
            db.close()
    try:
        out = await asyncio.to_thread(_run)
        if out and out.get("copied"):
            logger.info(f"[scheduler] 固定費の写し: {out}")
            _log_auto("manual_carry", "both",
                      f"「毎月」の固定費を{out['copied']}行入れました")
    except Exception as e:
        logger.warning(f"[scheduler] 固定費の写しでエラー: {e}")
        _log_auto("manual_carry", "both",
                  f"固定費を写せませんでした：{e}", status="error")


async def _taotaro_videos():
    """タオタロウから届いた動画を、チャットワークの北田しずくさんへ流す。

    同じ動画は二度送らない。見たメールのMessage-IDを控えてあるので、
    何分おきに呼んでも増えない。
    """
    def _run():
        from app.core.database import SessionLocal
        from app.services.taotaro_video import tick
        db = SessionLocal()
        try:
            return tick(db)
        finally:
            db.close()
    try:
        out = await asyncio.to_thread(_run)
        if out and out.get("sent"):
            logger.info(f"[scheduler] タオタロウの動画を転送: {out.get('sent')}件")
            _log_auto("taotaro_video", "both",
                      f"タオタロウの動画を{out['sent']}件チャットワークへ送りました")
        if out and out.get("failed"):
            logger.warning(f"[scheduler] 動画の転送に失敗: {out.get('errors')}")
    except Exception as e:
        logger.warning(f"[scheduler] 動画の転送でエラー: {e}")


async def _taotaro_inquiries():
    """タオタロウの問い合わせ（未読2時間で届くメール）をLINEで知らせる。"""
    def _run():
        from app.core.database import SessionLocal
        from app.services.taotaro_inquiry import tick
        db = SessionLocal()
        try:
            return tick(db)
        finally:
            db.close()
    out = await asyncio.to_thread(_run)
    if out and out.get("new"):
        _log_auto("taotaro_inquiry", "both",
                  f"タオタロウの問い合わせを{out['new']}件LINEで知らせました"
                  f"（返事が要るもの{out.get('need', 0)}件）")


async def _line_talk_retry():
    """LINEの言葉にクロコの返事が無いとき、もう一度起こす。"""
    def _run():
        from app.core.database import SessionLocal
        from app.services.line_talk import tick
        db = SessionLocal()
        try:
            return tick(db)
        finally:
            db.close()
    await asyncio.to_thread(_run)


async def _secretary_notify():
    """秘書の毎朝の知らせ。送る時刻になっていれば1通だけ送る。

    中で日本時間と「今日もう送ったか」を見ているので、何分おきに呼んでも
    1日1通に収まる。
    """
    def _run():
        from app.core.database import SessionLocal
        from app.services.secretary_line import daily_tick
        db = SessionLocal()
        try:
            return daily_tick(db)
        finally:
            db.close()
    try:
        out = await asyncio.to_thread(_run)
        if out and out.get("sent"):
            logger.info(f"[scheduler] 秘書のLINE: {out}")
            _log_auto("secretary_line", "both", "秘書の毎朝の知らせをLINEで送りました")
        elif out and out.get("error"):
            logger.warning(f"[scheduler] 秘書のLINEで失敗: {out['error']}")
    except Exception as e:
        logger.warning(f"[scheduler] 秘書のLINEでエラー: {e}")


def _rss_mb() -> float:
    """このプロセスがいま使っているメモリ(MB)。Linux以外では0を返す。"""
    try:
        with open("/proc/self/status") as f:
            for line in f:
                if line.startswith("VmRSS:"):
                    return int(line.split()[1]) / 1024
    except Exception:
        pass
    return 0.0


_libc = None


def _trim_memory() -> float:
    """使い終わったメモリをOSへ返す。返せた量(MB)を返す。

    Pythonが解放したメモリは、glibcの中（アリーナ）に溜まったままで
    OSからは「使っている」ように見える。Renderはこの見かけの量で
    512MBを判定して落とすので、重い巡回のあとに明示的に返させる。
    居座りが415MB/512MBと高いまま下がらないのはこれが大きい。
    Linux以外・libcが無いときは何もしない。
    """
    global _libc
    before = _rss_mb()
    gc.collect()
    try:
        if _libc is None:
            _libc = ctypes.CDLL("libc.so.6")
        _libc.malloc_trim(0)
    except Exception:
        return 0.0
    return before - _rss_mb()


# Renderは512MB。ここを超えたら、どの巡回でも記録に残す。
# 普段の居座りが415MB前後あるので、閾値をそれより上に置かないと
# 全部の呼び出しがログに出て、1時間ぶんのログが2分で流れてしまう
_MEM_WARN_MB = 460.0
_mem_peak = 0.0

# 1本の巡回にかけてよい時間（分）。返事を待ったまま固まると、後ろの巡回が全部
# 止まる（2026-12-30の13:10に固まり、在庫同期・広告・売上の取り込みが翌日まで
# 止まった）。レポートを待つものだけ長くする
_JOB_LIMIT_MIN = 30
_JOB_LIMITS = {"Amazon日別実績": 90, "Amazon広告の自動運用": 60, "輸入許可書の取り込み": 12}
# 固まった巡回。裏の糸は止められず残るので、再起動するまで同じものは呼ばない
# （呼ぶたびに糸が埋まり、結局ぜんぶ止まるため）。_NEVER_SKIP は糸を使わない
_stuck_jobs: set = set()
_NEVER_SKIP = {"在庫同期", "RMS在庫取得", "止まっていた間の注文"}


def _where_stuck() -> str:
    """裏の糸がいまどこで止まっているか。自分たちのコードの行だけ拾う。"""
    import sys
    import traceback
    out = []
    for frame in list(sys._current_frames().values()):
        fs = traceback.extract_stack(frame)
        if any(f.name == "_where_stuck" for f in fs):
            continue
        ours = [f"{os.path.basename(f.filename)}:{f.lineno} {f.name}"
                for f in fs if f"{os.sep}app{os.sep}" in f.filename
                and not f.filename.endswith("main.py")]
        if ours:
            out.append(" > ".join(ours[-3:]) + f"（{fs[-1].name}）")
    return " ／ ".join(out)[:600]


async def _job(name: str, coro):
    """巡回を1本走らせて、増えたメモリを記録する。

    512MBを超えて落ちたとき「そのとき何が動いていたか」が分からないと
    直しようがない。1本ごとに前後のRSSを見て、大きく増えたものだけ出す。
    例外はここで止める（1本の失敗で巡回全体が止まらないように）。
    """
    global _mem_peak
    if name in _stuck_jobs:
        coro.close()
        return
    from app.services import stock_sync_watch
    stock_sync_watch.running(name)
    before = _rss_mb()
    limit = _JOB_LIMITS.get(name, _JOB_LIMIT_MIN)
    try:
        await asyncio.wait_for(coro, timeout=limit * 60)
    except asyncio.TimeoutError:
        where = _where_stuck()
        logger.error(f"[scheduler] {name} が{limit}分たっても終わらないので飛ばします: {where}")
        if name not in _NEVER_SKIP:
            _stuck_jobs.add(name)
        _log_auto("scheduler_stuck", "both",
                  f"「{name}」が固まったので飛ばしました（次の再起動まで休み）：{where}", "error")
    except Exception as e:
        logger.warning(f"[scheduler] {name} でエラー: {e}")
    finally:
        peak = _rss_mb()
        # 巡回のたびに使い終わったぶんをOSへ返す。これをしないと
        # 1本ごとの増分は小さくても、居座りがじりじり上がって落ちる
        freed = _trim_memory()
        after = _rss_mb()
        _mem_peak = max(_mem_peak, peak)
        if peak - before >= 10 or peak >= _MEM_WARN_MB:
            logger.warning(
                f"[mem] {name}: {before:.0f}MB → {peak:.0f}MB "
                f"(+{peak - before:.0f}) 返却後 {after:.0f}MB(-{freed:.0f}) "
                f"これまでの最大 {_mem_peak:.0f}MB")


async def _scheduler_loop():
    """1分ごとに受注差分の在庫同期＋RMS在庫取得、30分ごとにキャンセル再チェックを実行。

    販売数同期（60日分の受注取得）はメモリを大量に使いRender(512MB)がOOMするため、
    ここでは実行しない。GitHub Actionsの日次ワークフロー(rakuten-sales-sync.yml)が
    毎日JST3:00に実行し、集計結果だけを /rms/sales/apply で受け取る。"""
    await _seed_processed_orders()
    # 止まっていた間の注文を先に引く。先に楽天の在庫を取ると、単品の数がずれる
    await _job("止まっていた間の注文", _sync_rakuten_stock(catch_up=True))
    await _job("RMS在庫取得", _pull_rms_stock())
    tick = 0
    while True:
        await asyncio.sleep(60)
        tick += 1
        # 30分ごとに、何も起きていなくても今のメモリを残す。
        # 落ちる前にじわじわ増えているのか、特定の巡回で跳ねるのかを見分けるため
        if tick % 10 == 0:
            freed = _trim_memory()
            logger.warning(f"[mem] 定時: {_rss_mb():.0f}MB / 512MB "
                           f"（OSへ返した {freed:.0f}MB・"
                           f"これまでの最大 {_mem_peak:.0f}MB）")
        # ふだんは直近15分の注文だけ見る。前の巡回が長引いて間が空いたときは、
        # その間の注文が漏れるので、止まっていたところまでさかのぼる
        from app.services import stock_sync_watch
        await _job("在庫同期", _sync_rakuten_stock(catch_up=stock_sync_watch.gap_min() >= 10))
        await _job("RMS在庫取得", _pull_rms_stock())
        # 月末の在庫を自動で確定する。押し忘れるとその月の棚卸高が残らない
        try:
            _capture_month_end_inventory()
        except Exception as e:
            logger.warning(f"[scheduler] 期末在庫の自動確定でエラー: {e}")
        if tick % 30 == 0:
            await _job("キャンセル再チェック", _check_delayed_cancellations())
        # 6時間ごと: 出品済みでASIN・FNSKUが空のSKUをAmazonから埋める。
        # 自己発送はFBA在庫の取り込みに出てこないので、ここが唯一の入り口
        if tick % 360 == 0:
            await _job("Amazon ID埋め", _fill_amazon_ids())
        # 10分ごと: 配送依頼が「お支払い待ち」になったらChatworkへ。
        # 支払いのお願いはメールで来るので、気づくのが遅れて出荷が遅れていた
        if tick % 10 == 0:
            await _job("配送依頼の見回り", _watch_send_orders())
        # 10分ごと: 配達が終わった便を見つけて入荷まで進める。
        # 就労支援から「届いた」と言われるまで入荷が立たず、遅れていた。
        # 配送依頼の見回りと重ならないよう、5分ずらして呼ぶ
        if tick % 10 == 5:
            await _job("配達の見回り", _watch_deliveries())
        # 10分ごと: 初回発注数の答えが出ているのに、商品マスタ登録が
        # まだで発注できなかったものを見直す。揃っていれば発注する
        if tick % 10 == 3:
            await _job("初回発注の登録待ち", _qty_order_retry())
        # 1日1回（夕方5時以降）: 輸入許可書をメールから拾い、原価の計算まで進める。
        # 1時間ごとに見に来て、今日の分が済んでいれば何もしない
        if tick % 60 == 20:
            await _job("輸入許可書の取り込み", _watch_permits())
        # 1時間ごとに見に行き、前回から20時間経っていたら走る。
        # 再起動で tick が戻っても、何度も走らないようにするため
        # 起動から早めに呼ぶ。60分目だと、反映の多い日は毎回その前に
        # 再起動して、いつまでも番が来なかった
        if tick % 60 == 8:
            await _job("Amazon日別実績", _sync_amazon_daily_sales())
        # 1時間ごとに見に行き、前回から20時間経っていたら走る。
        # FBAに納品済みの発注を発注済から外す（二重計上で発注が止まるため）
        if tick % 60 == 5:
            await _job("発注済の消し込み", _order_shipped_watch())
        # 5分ごと: 秘書の毎朝の知らせ。送る時刻かどうかは中で見る
        if tick % 5 == 0:
            await _job("秘書の知らせ", _secretary_notify())
            await _job("LINEの返事待ち", _line_talk_retry())
        # 20分ごと: タオタロウの動画をチャットワークへ。
        # 動画は1通数MBあるので、見出しだけ見て新しいものだけ落とす
        if tick % 20 == 0:
            await _job("タオタロウの動画", _taotaro_videos())
        # 10分ごと: タオタロウの問い合わせをLINEへ（検品の色違いなど）。
        # 動画と重ならないよう、ずらして呼ぶ
        if tick % 10 == 7:
            await _job("タオタロウの問い合わせ", _taotaro_inquiries())
        # 1時間ごとに見に行き、前回から20時間経っていたら走る。
        # 卸への出金をMFから取り込む（月初のCSV入れを無くすため）。
        # ほかの1日1回の巡回と重ならないよう、ずらして呼ぶ
        if tick % 60 == 40:
            await _job("MFから銀行取込", _bank_from_mf())
        # 1時間ごとに見に行き、前回から20時間経っていたら走る。
        # UPSIDERの利用明細をMFから取り込む（月ごとのCSV入れを無くすため）。
        # 銀行の取込と重ならないよう、5分ずらして呼ぶ
        if tick % 60 == 45:
            await _job("MFからカード取込", _card_from_mf())
        # 1時間ごとに見に行き、前回から20時間経っていたら走る（9時以降）。
        # Vineでレビューが付いた新商品に、オートの広告を始める
        if tick % 60 == 50:
            await _job("Vineのあとの広告", _ads_after_vine())
            await _job("Vineの出し忘れ見張り", _vine_watch())
        # 1時間ごとに見に行き、前回から160時間（約1週間）経っていたら走る。
        # 書類タブの請求書を読み直す。請求書は月1回しか来ないので週1で足りる
        if tick % 60 == 25:
            await _job("請求書の読み込み", _billing_parse_tick())
        # 1時間ごとに見に行き、前回から20時間経っていたら走る。
        # 「毎月」印の固定費を前月から写す
        if tick % 60 == 30:
            await _job("固定費の写し", _manual_carry_tick())
        # 1時間ごとに見に行き、前回から20時間経っていたら走る。
        # 便ごとの費用をタオタロウから取り込み、商品原価に配れていない
        # 便をやることへ立てる。押し忘れで損益表の送料が止まっていた
        if tick % 60 == 35:
            await _job("便の費用の取り込み", _freight_sync())
            await _job("未取込の便の見張り", _freight_watch())
        # 1時間ごと: 楽天のSSクーポン自動作成と、RPPの見張り。
        # RPPは日予算が無いので、在庫0の商品に広告が当たり続けないようにする
        if tick % 60 == 55:
            await _job("楽天RPPの見張り", _rakuten_growth_hourly())
        # 1時間ごとに見に行き、前回から20時間経っていたら走る。
        # FBAの受領差異。調査には期限があるので、画面を見に行かなくても
        # 気づけるようにする（差異に気づいたのは納品から1か月後だった）
        if tick % 60 == 50:
            await _job("FBA納品の経過と受領差異", _fba_receipt_watch())
        # 1時間ごと: 配送依頼が今どこにあるか（便の追跡の画面）
        if tick % 60 == 42:
            await _job("便の追跡", _ship_track())
        # 1時間ごとに見に行き、前回から20時間経っていたら走る。
        # タオタロウ側で数を増やされると発注済がずれ、付属品だけ足りなくなる
        if tick % 60 == 52:
            await _job("タオタロウの数の見張り", _taotaro_qty_watch())
        # 1時間ごとに見に行き、前回から20時間経っていたら走る。
        # 検索対象外は画面を開かないと気づけず、売れているのに止まる
        if tick % 60 == 53:
            await _job("出品の見張り", _listing_health_watch())
        # 1時間ごとに見に行き、前回から20時間経っていたら走る。
        # 記録と実物のずれ（画像依頼の出し忘れ・タオタロウに無い発注など）
        if tick % 60 == 57:
            await _job("記録と実物の突き合わせ", _reconcile_watch())
        # 1時間ごとに見に行き、前回から7日経っていたら走る。休みの予定は
        # めったに変わらないので、週1回で足りる。
        # タオタロウの営業日カレンダーを取り込む。春節に工場が何日止まるかを
        # 見当ではなく実際の日付で持ち、発注のリードタイムに足すため
        if tick % 60 == 54:
            await _job("中国の休みの取り込み", _china_calendar_sync())
        # 1日1回: 登録した画像が商品ページに出ているかを見る。
        # エラーを出さずに落とされることがあるので、枚数で気づく
        if tick % 60 == 36:
            await _job("画像が出ているかの見張り", _amazon_image_watch())
        # 1時間ごとに見に行き、前回から4時間経っていたら走る。
        # 出荷済みになった便の追跡番号を、FBA納品の箱に自動で入れる
        if tick % 60 == 38:
            await _job("追跡番号の見張り", _fba_tracking_watch())
        # 1時間ごと: ツールの原価を tool4seller のコストセンターへ。
        # 違うものだけ送る。0円のままだと tool4seller の粗利が売上と同じになる
        if tick % 60 == 15:
            await _job("tool4sellerの原価", _t4s_cost_sync())
        # 5分ごと: Amazon広告の自動運用（レポート7時・各処理8:45〜9:45・毎時の見張り）。
        # 時刻と「今日もう動いたか」は中で見る
        if tick % 5 == 2:
            await _job("Amazon広告の自動運用", _ads_ops())


@asynccontextmanager
async def lifespan(app):
    _migrate()
    from app.services import stock_sync_watch
    stock_sync_watch.start()      # 在庫同期が止まったらLINEへ。列とは別の糸で見る
    task = asyncio.create_task(_scheduler_loop())
    yield
    task.cancel()
    try:
        await task
    except asyncio.CancelledError:
        pass

app = FastAPI(title="中国輸入管理ツール", version="0.1.0", lifespan=lifespan)

import os
ALLOWED_ORIGINS = os.environ.get("ALLOWED_ORIGINS", "http://localhost:5173,http://localhost:3000,https://misa-sep13.github.io").split(",")

# 応答を圧縮して送る。Render の送信量は月5GBまでで、シートは1回1MBある
from fastapi.middleware.gzip import GZipMiddleware
app.add_middleware(GZipMiddleware, minimum_size=1000, compresslevel=6)

app.add_middleware(
    CORSMiddleware,
    allow_origins=ALLOWED_ORIGINS,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
    # ZIPやExcelのファイル名は Content-Disposition に入っている。
    # 既定では JavaScript から読めないため、名前が取れず「保存」にできず、
    # 新しいタブを開こうとしてポップアップブロックで止まっていた
    expose_headers=["Content-Disposition", "X-Fill-Report"],
)


# ============================================================
# 簡易ログイン（オーナー／外注さん1名）
# ============================================================
# AUTH_OWNER_PASSWORD が未設定の間は何もしない（今までどおり無認証で動く）。
# 設定して初めて有効になるので、コードのデプロイだけでは誰もロックアウトされない。
from starlette.requests import Request as _StarletteRequest
from starlette.responses import JSONResponse as _JSONResponse
from app.core.auth import auth_enabled, verify_token, check_service_token
from app.core.config import settings as app_config

# ログイン不要で通す経路。
# ・/api/auth/* はログイン自体に使うので当然除外
# ・就労支援の公開ページ（work-public）が使う一覧取得は、施設の作業者が
#   ログインなしで見るためのものなので除外
_AUTH_EXEMPT_PREFIXES = ("/api/auth/", "/docs", "/openapi.json", "/redoc")
# 就労支援さん用の公開ページ(/welfare/work-public)はログイン不要で開くので、
# そこが読むGETだけを公開する。書き込み(POST/PATCH/DELETE)は対象外なので、
# 公開ページから依頼を作ったり金額を変えたりはできない。
# 作業マスタ(packing-tasks)は公開ページで使わないため、あえて入れていない。
_AUTH_PUBLIC_GET_PATHS = {
    "/api/welfare/work-instructions",
    "/api/welfare/inventory",
    "/api/welfare/packing-orders",
    "/api/welfare/packing-orders/months",
    # 中身が変わったかどうかだけを返す軽い問い合わせ。公開ページはまずこれを見て、
    # 変わっていなければ一覧を取り直さない（通信量が桁で変わる）
    "/api/welfare/version",
    # Amazon広告の許可画面から戻ってくるところ。合言葉(state)で照合する
    "/api/ads/callback",
}
# 外注さんには見せない（APIキー等が見える設定画面）。変更だけ止める
_AUTH_OWNER_ONLY_PREFIXES = ("/api/settings", "/api/rakuten/settings",
                            # 原価履歴の削除は取り返しがつかない
                            "/api/cost-histories")
# 外注さんには読ませない。秘書には支払い・給与・税理士とのやり取りまで
# 並ぶので、画面を隠すだけでなくAPIごと止める
_AUTH_OWNER_ONLY_READ = ("/api/secretary", "/api/line-talk", "/api/image-intake", "/api/ship-go", "/api/automations",
                         # 会計は帳簿がまるごと見える
                         "/api/accounting",
                         # 振込先と角印つきの請求書が出る。送信もここから
                         "/api/yamato-claims")


def _cors_headers_for(request: _StarletteRequest) -> dict:
    origin = request.headers.get("origin")
    if origin and origin in ALLOWED_ORIGINS:
        return {"Access-Control-Allow-Origin": origin, "Access-Control-Allow-Credentials": "true"}
    return {}


def _share_ok(request: _StarletteRequest, header_name: str) -> bool:
    """合言葉つきのURLで来ているか。

    合言葉に + が入っていると、URLの?以降では空白として解釈される。
    手で組み立てたURLではこれが起きやすく、合っているのに弾かれて
    「開かない」ことになる。空白を + に戻したものでも照らし合わせる。
    """
    want = (app_config.KEEP_SHARE_TOKEN or "")
    if not want:
        return False
    got = (request.query_params.get("share")
           or request.headers.get(header_name) or "")
    if not got:
        return False
    return got == want or got.replace(" ", "+") == want


def _accounting_share_ok(request: _StarletteRequest) -> bool:
    """月次管理表の公開URLの合言葉が合っているか。

    合言葉はDBに持っている（環境変数を足さずに、画面から作り直せる
    ようにするため）。毎回DBを引かないよう、少しの間だけ覚えておく。
    """
    got = (request.query_params.get("share")
           or request.headers.get("x-accounting-share") or "")
    if not got:
        return False
    import time
    now = time.time()
    cached = getattr(_accounting_share_ok, "_cache", None)
    if not cached or now - cached[0] > 30:
        want = ""
        try:
            from app.core.database import SessionLocal
            from app.models.settings import OrderSettings
            db = SessionLocal()
            try:
                st = db.query(OrderSettings).first()
                want = (getattr(st, "accounting_share_token", "") or "") if st else ""
            finally:
                db.close()
        except Exception:
            want = ""
        cached = (now, want)
        _accounting_share_ok._cache = cached
    want = cached[1]
    return bool(want) and got == want


@app.middleware("http")
async def _memory_watch(request: _StarletteRequest, call_next):
    """画面からの呼び出しで、メモリが大きく増えたものを記録する。

    落ちるのは巡回のときとは限らない。どの口が重いのかが分からないと
    512MBのまま収める直しようがないので、増えた分が大きいものだけ出す。
    """
    global _mem_peak
    before = _rss_mb()
    res = await call_next(request)
    after = _rss_mb()
    _mem_peak = max(_mem_peak, after)
    heavy = after - before >= 10 or after >= _MEM_WARN_MB
    freed = 0.0
    # 重かった呼び出しのあとだけ、使い終わったぶんをOSへ返す。
    # 毎回やると軽い呼び出しまで遅くなるので、増えたときだけ
    if heavy:
        freed = _trim_memory()
        logger.warning(
            f"[mem] {request.method} {request.url.path}: "
            f"{before:.0f}MB → {after:.0f}MB (+{after - before:.0f}) "
            f"返却後 {_rss_mb():.0f}MB(-{freed:.0f}) "
            f"これまでの最大 {_mem_peak:.0f}MB")
    return res


@app.middleware("http")
async def auth_middleware(request: _StarletteRequest, call_next):
    if request.method == "OPTIONS" or not auth_enabled():
        return await call_next(request)

    path = request.url.path
    if not path.startswith("/api/") or path.startswith(_AUTH_EXEMPT_PREFIXES):
        return await call_next(request)
    if request.method == "GET" and path in _AUTH_PUBLIC_GET_PATHS:
        return await call_next(request)
    # Amazonが出品時に画像を取りに来る。認証を付けられないので、
    # 合言葉つきのURLだけ通す（合言葉は32文字のランダム）
    if request.method == "GET" and (
            path.startswith("/api/product-drafts/public-image/")
            or path.startswith("/api/amazon-listings/public-image/")):
        return await call_next(request)
    # 再梱包指示書を代行会社が見る口。ログインを渡せない相手なので、
    # 合言葉つきのURLだけ通す。読み取り専用で、渡してよい項目しか返さない
    if (request.method == "GET"
            and path.startswith("/api/repack/public/")):
        return await call_next(request)
    # 携帯に届いた1688の認証SMSを受け取る口。携帯の自動化からはログイン
    # できないので通す。合言葉（LOGIN_CODE_SMS_TOKEN）はルートの側で
    # 照らし合わせ、合わなければ何もしない。POSTのこの1本だけ
    if (request.method == "POST"
            and path == "/api/work-status/login-code/sms"):
        return await call_next(request)
    # LINEで話しかけられたものを受け取る口。LINEからはログインできないので通す。
    # 本当にLINEからかは、ルートの側で署名を確かめる。POSTのこの1本だけ
    if request.method == "POST" and path == "/api/line-talk/webhook":
        return await call_next(request)
    # 動画を外注さんに見てもらう口。ログインを渡せない相手なので、
    # URLに入れた合言葉だけで開けるようにする。GETだけで、その1本だけ。
    # 合言葉は動画ごとに違う長いランダム文字列
    if request.method == "GET" and re.fullmatch(
            r"/api/secretary/video/[A-Za-z0-9_\-]{20,}", path):
        return await call_next(request)
    # 月次管理表を税理士に見せる口。相手にログインは渡せないので、
    # 合言葉つきのURLでだけ通す。GETだけなので、見るしかできない
    # （取り込みや書き換えは一切できない）。合言葉はDBに持っていて、
    # 作り直せばその時点で前のURLは開かなくなる
    # ただし /api/accounting/mf/ は通さない。こちらはマネーフォワードの
    # 帳簿をそのまま読む口で、月次管理表に出していない明細まで見えてしまう
    if (request.method == "GET" and path.startswith("/api/accounting/")
            and not path.startswith("/api/accounting/mf/")):
        if _accounting_share_ok(request):
            return await call_next(request)
    # 同じURLから、その月の書類（輸入許可書・内訳書・請求書）も渡す。
    # 数字だけ見せても裏づけが無いと確かめようがないため。
    # 一覧・原本・月ごとのZIPだけ。メールを読む口（scan-candidates・folders）は
    # 通さない
    if request.method == "GET" and (
            path == "/api/import-permits/"
            or path == "/api/import-permits/zip"
            or re.fullmatch(r"/api/import-permits/\d+/pdf", path)):
        if _accounting_share_ok(request):
            return await call_next(request)
    # 在庫金額のタブが読む口。月次管理表の一部なのに別の道にあったので
    # 401になり、税理士の画面では在庫だけ出ていなかった。
    # 読むだけ（確定＝POSTは通さない）
    if request.method == "GET" and path in (
            "/api/inventory-snapshots/summary",
            "/api/inventory-snapshots/detail"):
        if _accounting_share_ok(request):
            return await call_next(request)

    # 商品キープの共有ページ。相手（別の会社の人）がログインなしで
    # 開いて、自分のキープを登録できるようにする。合言葉つきのURLでだけ
    # 通す。読むだけでなく書き込みも通すのは、相手も登録する必要があるため。
    # 触れるのは keep-claims だけで、他のAPIには一切届かない
    if path.startswith("/api/keep-claims"):
        if _share_ok(request, "x-keep-share"):
            return await call_next(request)

    # 画像作成の依頼一覧。外注さんが自分の進み具合を書き換えられるように、
    # 同じ合言葉で通す。触れるのは進み具合・納品先・連絡だけで、
    # 依頼の中身を書き換えたり消したりはできない（APIの側で弾いている）
    if path.startswith("/api/image-requests"):
        if _share_ok(request, "x-image-share"):
            return await call_next(request)

    # 画像依頼の参考画像。<img src> で読むのでヘッダーを付けられない。
    # 中身は競合や1688の商品写真で、もともと外注さんに共有URLで
    # 渡しているものなので、画像そのものは通す（一覧や中身のAPIは
    # 今までどおり合言葉か、ログインが要る）
    if request.method == "GET" and (
            path.startswith("/api/image-requests/photo/")
            or path.endswith("/cover") and path.startswith("/api/image-requests/")):
        return await call_next(request)

    # 就労支援の公開ページに出す商品写真。一覧そのものが公開なので、
    # 写真だけを隠しても意味がない。ブラウザに任せて取り直させないためのもの
    if (request.method == "GET" and path.startswith("/api/welfare/")
            and path.endswith("/image")):
        return await call_next(request)

    # 資材・販促品の画像も同じ（imgタグからは認証ヘッダを付けられない）
    if (request.method == "GET" and path.startswith("/api/materials/")
            and path.endswith("/image")):
        return await call_next(request)

    auth_header = request.headers.get("authorization", "")
    token = auth_header[7:] if auth_header.lower().startswith("bearer ") else ""

    role = None
    if token and check_service_token(token):
        role = "service"
    elif token:
        payload = verify_token(token)
        if payload:
            role = payload.get("role")

    if not role:
        return _JSONResponse(status_code=401, content={"detail": "ログインが必要です"}, headers=_cors_headers_for(request))
    # 設定の「変更」は外注さんにはさせない。「閲覧」は手数料率など他画面の計算に
    # 使う値もあるため一律には止めず、APIキーなど本当に機密な項目だけ
    # ルート側（get_rakuten_settings）でマスクする。
    if role == "contractor" and request.method != "GET" and path.startswith(_AUTH_OWNER_ONLY_PREFIXES):
        return _JSONResponse(status_code=403, content={"detail": "この機能は利用できません"}, headers=_cors_headers_for(request))
    if role == "contractor" and path.startswith(_AUTH_OWNER_ONLY_READ):
        return _JSONResponse(status_code=403, content={"detail": "この機能は利用できません"}, headers=_cors_headers_for(request))

    request.state.actor_role = role
    return await call_next(request)


app.include_router(auth_routes.router, prefix="/api")
app.include_router(activity_log_routes.router, prefix="/api")
app.include_router(automation_routes.router, prefix="/api")
app.include_router(image_intake_routes.router, prefix="/api")
app.include_router(ship_go_routes.router, prefix="/api")
app.include_router(ship_track_routes.router, prefix="/api")
app.include_router(yamato_claims_routes.router, prefix="/api")
app.include_router(products.router, prefix="/api")
app.include_router(orders.router, prefix="/api")
app.include_router(settings.router, prefix="/api")
app.include_router(fba.router, prefix="/api")
app.include_router(invoices.router, prefix="/api")
app.include_router(price_adjustments.router, prefix="/api")
app.include_router(analytics.router, prefix="/api")
app.include_router(rakuten.router, prefix="/api")
app.include_router(shipment_orders.router, prefix="/api")
app.include_router(welfare.router, prefix="/api")
app.include_router(ads.router, prefix="/api")
app.include_router(review_routes.router, prefix="/api")
app.include_router(keyword_analysis_routes.router, prefix="/api")
app.include_router(seo_routes.router, prefix="/api")
app.include_router(fba_plan.router, prefix="/api")
app.include_router(inventory_snapshots.router, prefix="/api")
app.include_router(material_costs.router, prefix="/api")
app.include_router(cost_histories.router, prefix="/api")
app.include_router(scout_sift.router, prefix="/api")
app.include_router(amazon_candidates.router, prefix="/api")   # /candidates を先に（amazon_research の /{id} 系に食われないように）
app.include_router(amazon_research.router, prefix="/api")
app.include_router(repack.router, prefix="/api")
app.include_router(amazon_listings.router, prefix="/api")
app.include_router(scout.router, prefix="/api")
app.include_router(taotaro.router, prefix="/api")
app.include_router(order_logic_routes.router, prefix="/api")
app.include_router(keep_claims.router, prefix="/api")
app.include_router(image_requests.router, prefix="/api")
app.include_router(work_status.router, prefix="/api")
app.include_router(mercari.router, prefix="/api")
app.include_router(materials.router, prefix="/api")
app.include_router(accounting.router, prefix="/api")
app.include_router(card_expense.router, prefix="/api")
app.include_router(rakuten_shipping_daily.router, prefix="/api")
app.include_router(amazon_sales.router, prefix="/api")
app.include_router(season_routes.router, prefix="/api")
app.include_router(amazon_serp_routes.router, prefix="/api")
app.include_router(rakuten_ads.router, prefix="/api")
from app.api.routes import rakuten_growth
app.include_router(rakuten_growth.router, prefix="/api")

from app.api.routes import amazon_growth
app.include_router(amazon_growth.router, prefix="/api")
app.include_router(import_permit_routes.router, prefix="/api")
app.include_router(chatwork_routes.router, prefix="/api")
app.include_router(qty_ask_routes.router, prefix="/api")
app.include_router(product_plan_routes.router, prefix="/api")
app.include_router(draft_job_routes.router, prefix="/api")
app.include_router(secretary_routes.router, prefix="/api")
app.include_router(line_talk_routes.router, prefix="/api")
app.include_router(research_routes.router, prefix="/api")
app.include_router(wholesale.router, prefix="/api")
app.include_router(product_draft_routes.router, prefix="/api")

@app.get("/")
def root():
    return {"message": "中国輸入管理ツール API"}

@app.get("/api/sync-logs")
def get_sync_logs():
    """在庫同期ログ履歴（直近100件）"""
    return {"logs": list(_sync_logs)}


@app.get("/api/inventory-events")
def get_inventory_events(sku: str = None, limit: int = 100):
    """inventory_events テーブルから最新limit件を返す。sku指定でそのSKUを含むイベントのみ"""
    import json as _j
    from app.core.database import SessionLocal
    from app.models.inventory_event import InventoryEvent
    limit = max(1, min(limit, 1000))
    db = SessionLocal()
    try:
        q = db.query(InventoryEvent).order_by(InventoryEvent.id.desc())
        if sku:
            like = f'%"{sku}%'
            q = q.filter(
                InventoryEvent.sold.like(like)
                | InventoryEvent.changed.like(like)
                | InventoryEvent.recalculated.like(like)
                | InventoryEvent.stock_before.like(like)
            )
        rows = q.limit(limit).all()
        def _parse(v):
            if v is None:
                return None
            try:
                return _j.loads(v)
            except Exception:
                return v
        result = []
        for r in rows:
            result.append({
                "id": r.id,
                "event_time": r.event_time.strftime("%Y-%m-%d %H:%M:%S") if r.event_time else None,
                "event_type": r.event_type,
                "order_numbers": _parse(r.order_numbers),
                "sold": _parse(r.sold),
                "changed": _parse(r.changed),
                "recalculated": _parse(r.recalculated),
                "pushed": _parse(r.pushed),
                "push_ok": r.push_ok,
                "push_fail": r.push_fail,
                "errors": _parse(r.errors),
                "stock_before": _parse(r.stock_before),
                "stock_after": _parse(r.stock_after),
                "created_at": r.created_at.strftime("%Y-%m-%d %H:%M:%S") if r.created_at else None,
            })
        return {"events": result}
    finally:
        db.close()



# ============================================================
# 想定外の例外を、中身の分かる形で返す
# ============================================================
# FastAPI の既定では、拾い損ねた例外は本文 "Internal Server Error" の
# 500 になる。この応答には CORS のヘッダーが付かないため、ブラウザは
# 応答ごと捨ててしまい、画面には「Network Error」としか出ない。
# 実際、楽天の発注下調べが毎回500で落ちていたのに、原因にたどり着くまで
# 遠回りした。
#
# この middleware は最後に足しているので、認証も含めた外側を包む。
# CORSMiddleware はこれより内側にいて素通りされるため、401 と同じく
# ヘッダーを自分で付ける。
@app.middleware("http")
async def surface_errors(request: _StarletteRequest, call_next):
    try:
        return await call_next(request)
    except Exception as e:
        import logging
        import traceback
        logging.error("未処理の例外 %s %s\n%s", request.method,
                      request.url.path, traceback.format_exc())
        return _JSONResponse(
            status_code=500,
            # 画面にそのまま出る。何が起きたか分からないと直せないので、
            # 例外の種類と本文を入れる
            content={"detail": f"サーバー側でエラーが出ました: "
                               f"{type(e).__name__}: {e}"},
            headers=_cors_headers_for(request),
        )
