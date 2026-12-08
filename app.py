import streamlit as st
import pandas as pd
from urllib.parse import quote
from decimal import Decimal
import re

# ==========================================
# 1. 画面基本設定
# ==========================================
st.set_page_config(
    page_title="梱包・送料・資材費 一括シミュレーションシステム",
    page_icon="📦",
    layout="wide"
)
st.title("📦 梱包・送料・資材費 一括シミュレーションシステム")

# GoogleスプレッドシートID（変更なし）
SHEET_ID = "13ijkSncdvliXRxUVKVl_xglaxPHTgOD8_hdQFXgE0pc"


# ==========================================
# 2. 汎用ユーティリティ関数
# ==========================================
def clean_decimal(val) -> Decimal:
    """入力値をクリーニングして安全にDecimal型へ変換する"""
    if pd.isna(val):
        return Decimal('0')
    val_str = str(val).strip()
    val_str = val_str.translate(str.maketrans('０１２３４５６７８９．', '0123456789.'))
    val_str = val_str.replace(',', '')
    val_str = re.sub(r'[^0-9.]', '', val_str)
    if not val_str:
        return Decimal('0')
    try:
        return Decimal(val_str)
    except Exception:
        return Decimal('0')


def get_sheet_url(sheet_name: str) -> str:
    """シート名からCSVエクスポート用URLを生成する"""
    encoded_name = quote(sheet_name)
    return f"https://docs.google.com/spreadsheets/d/{SHEET_ID}/gviz/tq?tqx=out:csv&sheet={encoded_name}"


# ==========================================
# 3. 配送ルール別・カスタム制限チェック関数
# ==========================================
def check_small_packet_limits(dims, total_3sum, total_weight_kg):
    """小形包装物規格チェック（最長辺60cm・3辺合計90cm・重量2kg以内）"""
    if dims[0] > 60.0:
        return False, "規格外(最長辺60cm超)"
    if total_3sum > 90.0:
        return False, "規格外(3辺合計90cm超)"
    if total_weight_kg > 2.0:
        return False, "規格外(重量2kg超)"
    return True, ""


def check_speedpak_limits(dims, total_3sum, total_weight_kg):
    """eBay SpeedPAK Economy 規格チェック（最長辺66cm・胴回り274cm以内）"""
    length, width, height = dims[0], dims[1], dims[2]
    if length > 66.0:
        return False, "規格外(長さ66cm超)"
    girth = length + 2 * (width + height)
    if girth > 274.0:
        return False, "規格外(胴回り274cm超)"
    return True, ""


# ==========================================
# 4. スプレッドシート読み込み処理（キャッシュ対応）
# ==========================================
@st.cache_data(ttl=600)
def load_all_masters():
    """商品・箱・各送料マスタを一括読み込みして整形する"""

    # --- 1. 商品マスタ ---
    df_items = pd.read_csv(get_sheet_url("商品マスタ")).dropna(how="all")
    df_items.columns = df_items.columns.astype(str).str.strip()
    df_items = df_items.loc[:, ~df_items.columns.duplicated()]
    if "商品ID" in df_items.columns:
        df_items = df_items.set_index("商品ID")

    # --- 2. 箱マスタ ---
    df_boxes = pd.read_csv(get_sheet_url("箱マスタ")).dropna(how="all")
    df_boxes = df_boxes.loc[:, df_boxes.columns.notna()]
    df_boxes.columns = df_boxes.columns.astype(str).str.strip()

    # 列名の標準化（箱代・単価列にも対応）
    box_col_map = {}
    for col in df_boxes.columns:
        if "箱" in col and "名" in col:
            box_col_map[col] = "箱名称"
        elif "幅" in col:
            box_col_map[col] = "幅(cm)"
        elif "高さ" in col or "高" in col:
            box_col_map[col] = "高さ(cm)"
        elif "奥行" in col:
            box_col_map[col] = "奥行(cm)"
        elif "重" in col:
            box_col_map[col] = "箱重量(kg)"
        elif any(k in col for k in ["単価", "価格", "代", "コスト", "円"]):
            box_col_map[col] = "箱単価(円)"

    df_boxes = df_boxes.rename(columns=box_col_map)
    df_boxes = df_boxes.loc[:, ~df_boxes.columns.duplicated(keep="first")]

    # 箱単価列がスプレッドシートにまだ無い場合は0円で補完
    if "箱単価(円)" not in df_boxes.columns:
        df_boxes["箱単価(円)"] = 0

    # --- 3. 送料マスタ共通クリーンアップ ---
    def clean_shipping_df(sheet_name: str) -> pd.DataFrame:
        df = pd.read_csv(get_sheet_url(sheet_name))
        df = df.dropna(how="all").dropna(how="all", axis=1)
        df.columns = df.columns.astype(str).str.strip()
        df = df.loc[:, ~df.columns.str.contains(r'^Unnamed', case=False, regex=True)]
        df = df.loc[:, df.columns != ""]
        df = df.loc[:, ~df.columns.duplicated(keep="first")]
        return df

    # --- 4. 配送ルール辞書定義（zoneで国内/海外を識別） ---
    shipping_masters = {}

    rules_config = [
        {
            "key": "🚚 ヤフオクゆうパック",
            "sheet": "ヤフオクおてがる配送(日本郵便)",
            "zone": "dom",
            "type": "dom",
        },
        {
            "key": "🐱 ヤフオクヤマト",
            "sheet": "ヤフオクおてがる配送(ヤマト運輸)",
            "zone": "dom",
            "type": "dom",
        },
        {
            "key": "🚛 佐川急便 (サイズ基準)",
            "sheet": "佐川急便_飛脚",
            "zone": "dom",
            "type": "dom",
        },
        {
            "key": "✈️ 国際エアパケット(米国)",
            "sheet": "国際エアパケット(米国)",
            "zone": "intl",
            "type": "intl",
            "divisor": 99999999.0,
            "custom_check": check_small_packet_limits,
        },
        {
            "key": "📦 eBay SpeedPAK Economy",
            "sheet": "eBay SpeedPAK Economy",
            "zone": "intl",
            "type": "intl",
            "divisor": 8000.0,
            "custom_check": check_speedpak_limits,
        },
    ]

    for cfg in rules_config:
        try:
            df_s = clean_shipping_df(cfg["sheet"])
            shipping_masters[cfg["key"]] = {
                "df": df_s,
                "zone": cfg["zone"],
                "type": cfg["type"],
                "divisor": cfg.get("divisor", 5000.0),
                "custom_check": cfg.get("custom_check", None),
            }
        except Exception:
            pass  # 該当シートがまだ存在しない場合はスキップ

    return df_items, df_boxes, shipping_masters


# ==========================================
# 5. データ読み込み実行
# ==========================================
try:
    df_master, df_boxes, shipping_masters = load_all_masters()
except Exception as e:
    st.error("⚠️ スプレッドシートの読み込みに失敗しました：")
    st.exception(e)
    st.stop()


# ==========================================
# 6. 画面表示：マスタデータ確認ビュー
# ==========================================
header_col1, header_col2 = st.columns([8, 2])
with header_col1:
    st.subheader("📋 登録マスタ一覧")
with header_col2:
    if st.button("🔄 最新データに更新", use_container_width=True):
        st.cache_data.clear()
        st.rerun()

# サマリー指標の表示
m_col1, m_col2, m_col3 = st.columns(3)
m_col1.metric("登録商品数", f"{len(df_master)} 件")
m_col2.metric("登録箱数", f"{len(df_boxes)} 種類")
m_col3.metric("有効な配送ルール数", f"{len(shipping_masters)} ルール")

# タブで全マスタを切り替え表示
tab_labels = ["📦 商品マスタ", "📐 箱マスタ"] + list(shipping_masters.keys())
tabs = st.tabs(tab_labels)

with tabs[0]:
    st.dataframe(df_master, use_container_width=True)

with tabs[1]:
    st.dataframe(df_boxes, use_container_width=True)

for idx, (rule_name, rule_info) in enumerate(shipping_masters.items()):
    with tabs[idx + 2]:
        zone_badge = "🇯🇵 国内発送" if rule_info["zone"] == "dom" else "🌏 海外発送"
        st.caption(f"区分: {zone_badge} ｜ 計算方式: {rule_info['type']} ｜ 容積係数: {rule_info['divisor']}")
        st.dataframe(rule_info["df"], use_container_width=True)
