import re
from decimal import Decimal
from urllib.parse import quote

import pandas as pd
import streamlit as st

# ==========================================
# 1. 画面基本設定
# ==========================================
st.set_page_config(
    page_title="梱包・送料・資材費 一括シミュレーションシステム",
    page_icon="📦",
    layout="wide",
)
st.title("📦 梱包・送料・資材費 一括シミュレーションシステム")

SHEET_ID = "13ijkSncdvliXRxUVKVl_xglaxPHTgOD8_hdQFXgE0pc"


# ==========================================
# 2. 汎用ユーティリティ関数
# ==========================================
def clean_decimal(val) -> Decimal:
    """入力値をクリーニングして安全にDecimal型へ変換する"""
    if pd.isna(val):
        return Decimal("0")
    val_str = str(val).strip()
    val_str = val_str.translate(str.maketrans("０１２３４５６７８９．", "0123456789."))
    val_str = val_str.replace(",", "")
    val_str = re.sub(r"[^0-9.]", "", val_str)
    if not val_str:
        return Decimal("0")
    try:
        return Decimal(val_str)
    except Exception:
        return Decimal("0")


def parse_optional_float(val):
    """空欄や0以下なら None、正の数値なら float を返す"""
    if pd.isna(val) or str(val).strip() == "":
        return None
    num = float(clean_decimal(val))
    return num if num > 0 else None


def parse_divisor(val, default: float = 5000.0) -> float:
    """
    容積係数を読み込む。
    空欄なら default(5000.0) を返し、0 や正の数値が入力されていればそのまま float で返す。
    """
    if pd.isna(val) or str(val).strip() == "":
        return default
    return float(clean_decimal(val))


def parse_fuel_surcharge(val) -> float:
    """
    燃料サーチャージの入力値を割合（float: 例 15% -> 0.15）に正規化する
    - "15%" や "15" -> 0.15 (15%)
    - "0.15" -> 0.15 (15%)
    - 空欄や 0 -> 0.0 (0%)
    """
    if pd.isna(val):
        return 0.0
    val_str = str(val).strip()
    if not val_str:
        return 0.0

    has_percent = "%" in val_str or "％" in val_str
    num = float(clean_decimal(val_str))
    if num <= 0:
        return 0.0

    if has_percent or num >= 1.0:
        return num / 100.0
    return num


def get_sheet_url(sheet_name: str) -> str:
    """シート名からCSVエクスポート用URLを生成する"""
    encoded_name = quote(sheet_name)
    return f"https://docs.google.com/spreadsheets/d/{SHEET_ID}/gviz/tq?tqx=out:csv&sheet={encoded_name}"


# ==========================================
# 3. 配送ルール別・制限チェック関数（数値上限＋特殊ルール）
# ==========================================
def check_speedpak_girth(dims, total_3sum, total_weight_kg):
    """特殊ルール：胴回り（最長辺 + 2*(中間辺+最短辺)）<= 274cm"""
    length, width, height = dims[0], dims[1], dims[2]
    girth = length + 2 * (width + height)
    if girth > 274.0:
        return False, "規格外(胴回り274cm超)"
    return True, ""


def check_ems_girth(dims, total_3sum, total_weight_kg):
    """特殊ルール：EMS 長さ＋横周（最長辺 + 2*(中間辺+最短辺)）<= 275cm (2.75m)"""
    length, width, height = dims[0], dims[1], dims[2]
    length_plus_girth = length + 2 * (width + height)
    if length_plus_girth > 275.0:
        return False, "規格外(長さ+横周275cm超)"
    return True, ""


CUSTOM_CHECK_MAP = {
    "speedpak_girth": check_speedpak_girth,
    "ems_girth": check_ems_girth,
}


def evaluate_rule_limits(dims, total_3sum, total_weight_kg, rule_info):
    """
    シートの数値上限 ＋ 特殊ルールの両方をまとめて判定する共通関数
    dims: [最長辺, 中間辺, 最短辺]
    """
    max_edge_limit = rule_info.get("max_edge_cm")
    sum3_limit = rule_info.get("max_3sum_cm")
    weight_limit = rule_info.get("max_weight_kg")
    special_fn = rule_info.get("custom_check")

    if max_edge_limit is not None and dims[0] > max_edge_limit:
        return False, f"規格外(最長辺{max_edge_limit:g}cm超)"

    if sum3_limit is not None and total_3sum > sum3_limit:
        return False, f"規格外(3辺合計{sum3_limit:g}cm超)"

    if weight_limit is not None and total_weight_kg > weight_limit:
        return False, f"規格外(重量{weight_limit:g}kg超)"

    if special_fn is not None:
        ok, reason = special_fn(dims, total_3sum, total_weight_kg)
        if not ok:
            return False, reason

    return True, ""


# ==========================================
# 4. 地域列の自動検出＆箱ごとの想定送料計算ヘルパー
# ==========================================
def detect_region_price_cols(df_rate: pd.DataFrame) -> list[str]:
    """
    料金表DataFrameから地域・ゾーン別の料金列候補を自動抽出する。
    サイズ・重量・上限・備考などの非料金列は除外する。
    """
    if df_rate is None or df_rate.empty:
        return []

    exclude_keywords = [
        "サイズ",
        "3辺",
        "長さ",
        "幅",
        "高さ",
        "奥行",
        "cm",
        "mm",
        "m",
        "重量",
        "重さ",
        "kg",
        "ｇ",
        "g",
        "容積",
        "係数",
        "上限",
        "下限",
        "備考",
        "メモ",
        "区分",
        "rule",
        "note",
    ]
    region_cols = []
    for col in df_rate.columns:
        col_str = str(col).strip()
        if not col_str:
            continue
        low = col_str.lower()
        if any(k in low for k in exclude_keywords):
            continue

        numeric_series = pd.to_numeric(
            df_rate[col]
            .astype(str)
            .str.replace(",", "")
            .str.extract(r"([0-9]+(?:\.[0-9]+)?)")[0],
            errors="coerce",
        )
        if numeric_series.notna().any():
            region_cols.append(col_str)

    return region_cols


def estimate_shipping_for_box(
    box_row: pd.Series,
    rule_info: dict,
    extra_weight_kg: float = 0.0,
    price_col: str | None = None,
):
    """
    箱1つ（＋任意の追加重量kg・指定地域列）に対する送料・制限判定・採用重量を返す
    戻り値: (送料_int_or_None, 備考_str, 判定重量_float)
    """
    df_rate = rule_info.get("df")
    if df_rate is None or df_rate.empty:
        return None, "料金表なし", 0.0

    w = float(clean_decimal(box_row.get("幅(cm)", 0)))
    h = float(clean_decimal(box_row.get("高さ(cm)", 0)))
    d = float(clean_decimal(box_row.get("奥行(cm)", 0)))
    box_wt = float(clean_decimal(box_row.get("箱重量(kg)", 0)))

    dims = sorted([w, h, d], reverse=True)
    total_3sum = sum(dims)
    actual_weight_kg = box_wt + extra_weight_kg

    # 容積重量と実重量の大きい方を採用（容積係数 > 0 の場合）
    calc_weight = actual_weight_kg
    divisor = rule_info.get("divisor", 0.0)
    used_vol = False
    if divisor and divisor > 0:
        vol_weight = (w * h * d) / divisor
        if vol_weight > actual_weight_kg:
            calc_weight = vol_weight
            used_vol = True

    judged_weight = round(calc_weight, 3)

    # 制限ルールチェック
    ok, reason = evaluate_rule_limits(dims, total_3sum, calc_weight, rule_info)
    if not ok:
        return None, reason, judged_weight

    # 対象料金列の決定（指定地域列 > 自動検出地域列 > 金額系列名 > 最終列）
    region_cols = detect_region_price_cols(df_rate)
    if price_col and price_col in df_rate.columns:
        target_price_col = price_col
    elif region_cols:
        target_price_col = region_cols[0]
    else:
        numeric_cols = [
            c
            for c in df_rate.columns
            if any(k in c for k in ["円", "送料", "料金", "価格", "コスト"])
        ]
        target_price_col = numeric_cols[0] if numeric_cols else df_rate.columns[-1]

    # サイズ上限列・重量上限列の特定
    size_limit_cols = [
        c
        for c in df_rate.columns
        if any(k in c for k in ["3辺", "サイズ", "cm"])
        and any(m in c for m in ["上限", "以下", "まで", "サイズ"])
    ]
    weight_limit_cols = [
        c
        for c in df_rate.columns
        if any(k in c for k in ["重量", "kg", "ｇ", "g"])
        and any(m in c for m in ["上限", "以下", "まで", "重量"])
    ]

    matched_row = None
    for _, r_row in df_rate.iterrows():
        size_ok = True
        weight_ok = True

        if size_limit_cols:
            lim_val = float(clean_decimal(r_row[size_limit_cols[0]]))
            if lim_val > 0 and total_3sum > lim_val:
                size_ok = False

        if weight_limit_cols:
            w_col = weight_limit_cols[0]
            lim_w = float(clean_decimal(r_row[w_col]))
            if ("g" in w_col.lower() or "ｇ" in w_col) and "kg" not in w_col.lower():
                lim_w = lim_w / 1000.0
            if lim_w > 0 and calc_weight > lim_w:
                weight_ok = False

        if size_ok and weight_ok:
            matched_row = r_row
            break

    if matched_row is None:
        return None, "上限オーバー", judged_weight

    base_fee = float(clean_decimal(matched_row[target_price_col]))
    fuel_rate = rule_info.get("fuel_rate", 0.0)
    final_fee = int(round(base_fee * (1.0 + fuel_rate)))

    notes = []
    if used_vol:
        notes.append("容積重量採用")
    if fuel_rate > 0:
        notes.append(f"サーチャージ+{fuel_rate * 100:.0f}%")
    note = " / ".join(notes) if notes else "OK"
    return final_fee, note, judged_weight


# ==========================================
# 5. スプレッドシート読み込み処理（完全連動対応）
# ==========================================
@st.cache_data(ttl=600)
def load_all_masters():
    """商品・箱・各送料マスタを一括読み込みして整形する"""

    # --- 1. 商品マスタ ---
    df_items = pd.read_csv(get_sheet_url("商品マスタ")).dropna(how="all").dropna(how="all", axis=1)
    df_items.columns = df_items.columns.astype(str).str.strip()
    df_items = df_items.loc[:, ~df_items.columns.str.contains(r"^Unnamed", case=False, regex=True)]
    df_items = df_items.loc[:, ~df_items.columns.isin(["", "nan", "None"])]
    df_items = df_items.loc[:, ~df_items.columns.duplicated()]
    if "商品ID" in df_items.columns:
        df_items = df_items.set_index("商品ID")

    # --- 2. 箱マスタ（空白列・Unnamed列を確実に除外） ---
    df_boxes = pd.read_csv(get_sheet_url("箱マスタ")).dropna(how="all").dropna(how="all", axis=1)
    df_boxes = df_boxes.loc[:, df_boxes.columns.notna()]
    df_boxes.columns = df_boxes.columns.astype(str).str.strip()
    df_boxes = df_boxes.loc[:, ~df_boxes.columns.str.contains(r"^Unnamed", case=False, regex=True)]
    df_boxes = df_boxes.loc[:, ~df_boxes.columns.isin(["", "nan", "None"])]
    df_boxes = df_boxes.dropna(how="all", axis=1)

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
    if "箱単価(円)" not in df_boxes.columns:
        df_boxes["箱単価(円)"] = 0

    # --- 3. 送料マスタ共通クリーンアップ ---
    def clean_shipping_df(sheet_name: str) -> pd.DataFrame:
        df = pd.read_csv(get_sheet_url(sheet_name))
        df = df.dropna(how="all").dropna(how="all", axis=1)
        df.columns = df.columns.astype(str).str.strip()
        df = df.loc[:, ~df.columns.str.contains(r"^Unnamed", case=False, regex=True)]
        df = df.loc[:, ~df.columns.isin(["", "nan", "None"])]
        df = df.loc[:, ~df.columns.duplicated(keep="first")]
        return df

    # --- 4. 「配送ルール管理」シートから動的読み込み ---
    rules_config = []
    sync_mode = "デフォルト定義"

    try:
        df_config = pd.read_csv(get_sheet_url("配送ルール管理")).dropna(how="all")
        df_config.columns = df_config.columns.astype(str).str.strip()

        if "シート名" in df_config.columns:
            sync_mode = "スプレッドシート連動（配送ルール管理）"
            for _, row in df_config.iterrows():
                if "有効" in df_config.columns and pd.notna(row["有効"]):
                    flag = str(row["有効"]).strip().upper()
                    if flag in ["FALSE", "0", "無効", "×", "NO"]:
                        continue

                sheet_name = str(row["シート名"]).strip()
                if not sheet_name or sheet_name == "nan":
                    continue

                zone = (
                    str(row["エリア区分"]).strip()
                    if "エリア区分" in df_config.columns and pd.notna(row["エリア区分"])
                    else "dom"
                )
                r_type = (
                    str(row["計算方式"]).strip()
                    if "計算方式" in df_config.columns and pd.notna(row["計算方式"])
                    else zone
                )
                divisor = (
                    parse_divisor(row["容積係数"], default=5000.0)
                    if "容積係数" in df_config.columns
                    else 5000.0
                )
                fuel_rate = (
                    parse_fuel_surcharge(row["燃料サーチャージ"])
                    if "燃料サーチャージ" in df_config.columns
                    else 0.0
                )

                max_edge_cm = (
                    parse_optional_float(row["最長辺上限(cm)"])
                    if "最長辺上限(cm)" in df_config.columns
                    else None
                )
                max_3sum_cm = (
                    parse_optional_float(row["3辺合計上限(cm)"])
                    if "3辺合計上限(cm)" in df_config.columns
                    else None
                )
                max_weight_kg = (
                    parse_optional_float(row["重量上限(kg)"])
                    if "重量上限(kg)" in df_config.columns
                    else None
                )

                special_key = (
                    str(row["特殊ルール"]).strip()
                    if "特殊ルール" in df_config.columns and pd.notna(row["特殊ルール"])
                    else ""
                )
                if special_key.lower() == "nan":
                    special_key = ""

                rules_config.append(
                    {
                        "sheet": sheet_name,
                        "zone": zone,
                        "type": r_type,
                        "divisor": divisor,
                        "fuel_rate": fuel_rate,
                        "max_edge_cm": max_edge_cm,
                        "max_3sum_cm": max_3sum_cm,
                        "max_weight_kg": max_weight_kg,
                        "special_key": special_key,
                        "custom_check": CUSTOM_CHECK_MAP.get(special_key, None),
                    }
                )
    except Exception:
        rules_config = [
            {
                "sheet": "ヤフオクおてがる配送(日本郵便)",
                "zone": "dom",
                "type": "dom",
                "divisor": 5000.0,
                "fuel_rate": 0.0,
            },
            {
                "sheet": "ヤフオクおてがる配送(ヤマト運輸)",
                "zone": "dom",
                "type": "dom",
                "divisor": 5000.0,
                "fuel_rate": 0.0,
            },
            {
                "sheet": "佐川急便_飛脚",
                "zone": "dom",
                "type": "dom",
                "divisor": 5000.0,
                "fuel_rate": 0.0,
            },
            {
                "sheet": "国際エアパケット(米国)",
                "zone": "intl",
                "type": "dom",
                "divisor": 0.0,
                "fuel_rate": 0.0,
                "max_edge_cm": 60.0,
                "max_3sum_cm": 90.0,
                "max_weight_kg": 2.0,
            },
            {
                "sheet": "eBay SpeedPAK Economy",
                "zone": "intl",
                "type": "intl",
                "divisor": 8000.0,
                "fuel_rate": 0.0,
                "max_edge_cm": 66.0,
                "special_key": "speedpak_girth",
                "custom_check": check_speedpak_girth,
            },
            {
                "sheet": "EMS",
                "zone": "intl",
                "type": "intl",
                "divisor": 0.0,
                "fuel_rate": 0.0,
                "max_edge_cm": 150.0,
                "special_key": "ems_girth",
                "custom_check": check_ems_girth,
            },
        ]

    shipping_masters = {}
    for cfg in rules_config:
        sheet_name = cfg["sheet"]
        try:
            df_s = clean_shipping_df(sheet_name)
            if "商品ID" in df_s.columns or "箱名称" in df_s.columns:
                continue
            shipping_masters[sheet_name] = {
                "df": df_s,
                "zone": cfg["zone"],
                "type": cfg["type"],
                "divisor": cfg.get("divisor", 5000.0),
                "fuel_rate": cfg.get("fuel_rate", 0.0),
                "max_edge_cm": cfg.get("max_edge_cm"),
                "max_3sum_cm": cfg.get("max_3sum_cm"),
                "max_weight_kg": cfg.get("max_weight_kg"),
                "special_key": cfg.get("special_key", ""),
                "custom_check": cfg.get("custom_check", None),
                "region_cols": detect_region_price_cols(df_s),
            }
        except Exception:
            pass

    return df_items, df_boxes, shipping_masters, sync_mode


# ==========================================
# 6. データ読み込み＆画面表示
# ==========================================
try:
    df_master, df_boxes, shipping_masters, sync_mode = load_all_masters()
except Exception as e:
    st.error("⚠️ スプレッドシートの読み込みに失敗しました：")
    st.exception(e)
    st.stop()

header_col1, header_col2 = st.columns([8, 2])
with header_col1:
    st.subheader("📋 登録マスタ一覧")
    st.caption(f"連携モード: **{sync_mode}**")
with header_col2:
    if st.button("🔄 最新データに更新", use_container_width=True):
        st.cache_data.clear()
        st.rerun()

m_col1, m_col2, m_col3 = st.columns(3)
m_col1.metric("登録商品数", f"{len(df_master)} 件")
m_col2.metric("登録箱数", f"{len(df_boxes)} 種類")
m_col3.metric("有効な配送ルール数", f"{len(shipping_masters)} ルール")

tab_labels = ["📦 商品マスタ", "📐 箱マスタ"] + list(shipping_masters.keys())
tabs = st.tabs(tab_labels)

with tabs[0]:
    st.dataframe(df_master, use_container_width=True)

with tabs[1]:
    if shipping_masters:
        # 複数地域列を持つ配送ルールがあれば地域切り替えUIを表示
        multi_region_rules = {
            r_name: r_info["region_cols"]
            for r_name, r_info in shipping_masters.items()
            if len(r_info.get("region_cols", [])) > 1
        }
        selected_region_map = {}

        if multi_region_rules:
            st.markdown("##### 🌍 地域別料金列の切り替え")
            reg_cols_ui = st.columns(min(len(multi_region_rules), 3))
            for idx_reg, (r_name, r_cols) in enumerate(multi_region_rules.items()):
                with reg_cols_ui[idx_reg % len(reg_cols_ui)]:
                    selected_region_map[r_name] = st.selectbox(
                        f"{r_name} の地域",
                        options=r_cols,
                        key=f"box_tab_region_{r_name}",
                    )

        c1, c2, c3 = st.columns([2, 1, 1])
        with c1:
            selected_rules_multi = st.multiselect(
                "一覧表示する配送ルール（未選択＝すべて表示）",
                options=list(shipping_masters.keys()),
                default=[],
                key="box_tab_rules_multi",
            )
        with c2:
            extra_wt = st.number_input(
                "内容物重量 (kg)",
                min_value=0.0,
                max_value=100.0,
                value=0.0,
                step=0.1,
                key="box_tab_extra_wt",
            )
        with c3:
            display_mode = st.radio(
                "表示金額",
                options=["箱代＋送料(円)", "送料のみ(円)"],
                horizontal=True,
                key="box_tab_display_mode",
            )

        target_rules = (
            selected_rules_multi if selected_rules_multi else list(shipping_masters.keys())
        )
        df_boxes_view = df_boxes.copy()

        # 基準となる判定重量（最初の対象ルール基準、または容積係数設定ルールの最大値）
        ref_weights = []
        for _, b_row in df_boxes_view.iterrows():
            box_wt = float(clean_decimal(b_row.get("箱重量(kg)", 0))) + extra_wt
            w = float(clean_decimal(b_row.get("幅(cm)", 0)))
            h = float(clean_decimal(b_row.get("高さ(cm)", 0)))
            d = float(clean_decimal(b_row.get("奥行(cm)", 0)))
            max_w = box_wt
            for r_name in target_rules:
                div = shipping_masters[r_name].get("divisor", 0.0)
                if div and div > 0:
                    max_w = max(max_w, (w * h * d) / div)
            ref_weights.append(round(max_w, 3))
        df_boxes_view["最大判定重量(kg)"] = ref_weights

        # ルールごとの金額列を作成
        rule_amount_cols = {}
        for r_name in target_rules:
            r_info = shipping_masters[r_name]
            chosen_region = selected_region_map.get(r_name)
            mode_tag = "箱+送" if display_mode == "箱代＋送料(円)" else "送料"
            col_label = (
                f"{r_name} [{chosen_region} / {mode_tag}]"
                if chosen_region
                else f"{r_name} [{mode_tag}]"
            )
            amounts = []
            for _, b_row in df_boxes_view.iterrows():
                fee, status, _ = estimate_shipping_for_box(
                    b_row, r_info, extra_weight_kg=extra_wt, price_col=chosen_region
                )
                box_price = int(clean_decimal(b_row.get("箱単価(円)", 0)))
                if fee is None:
                    amounts.append(f"× ({status})")
                else:
                    val = (fee + box_price) if display_mode == "箱代＋送料(円)" else fee
                    amounts.append(val)
            df_boxes_view[col_label] = amounts
            rule_amount_cols[r_name] = col_label

        # 各箱での最安金額・最安ルールを算出
        best_prices = []
        best_rules = []
        for idx_row in df_boxes_view.index:
            candidates = []
            for r_name, col_label in rule_amount_cols.items():
                v = df_boxes_view.at[idx_row, col_label]
                if isinstance(v, (int, float)):
                    candidates.append((v, r_name))
            if candidates:
                candidates.sort(key=lambda x: x[0])
                best_prices.append(candidates[0][0])
                best_rules.append(candidates[0][1])
            else:
                best_prices.append(pd.NA)
                best_rules.append("対応不可")

        insert_pos = len(df_boxes.columns)
        df_boxes_view.insert(insert_pos, "最安ルール", best_rules)
        df_boxes_view.insert(insert_pos + 1, f"最安{display_mode}", best_prices)

        st.dataframe(df_boxes_view, use_container_width=True)
    else:
        st.dataframe(df_boxes, use_container_width=True)

for idx, (sheet_name, rule_info) in enumerate(shipping_masters.items()):
    with tabs[idx + 2]:
        zone_badge = "🇯🇵 国内発送" if rule_info["zone"] == "dom" else "🌏 海外発送"
        fuel_pct = rule_info["fuel_rate"] * 100

        limits_parts = []
        if rule_info.get("max_edge_cm") is not None:
            limits_parts.append(f"最長辺≤{rule_info['max_edge_cm']:g}cm")
        if rule_info.get("max_3sum_cm") is not None:
            limits_parts.append(f"3辺≤{rule_info['max_3sum_cm']:g}cm")
        if rule_info.get("max_weight_kg") is not None:
            limits_parts.append(f"重量≤{rule_info['max_weight_kg']:g}kg")
        if rule_info.get("special_key"):
            limits_parts.append(f"特殊:{rule_info['special_key']}")
        limits_str = " / ".join(limits_parts) if limits_parts else "なし"

        reg_info_str = (
            f" ｜ 地域列: {', '.join(rule_info['region_cols'])}"
            if rule_info.get("region_cols")
            else ""
        )

        st.caption(
            f"区分: {zone_badge} ｜ 計算方式: {rule_info['type']} ｜ "
            f"容積係数: {rule_info['divisor']:g} ｜ ⛽ 燃料サーチャージ: **{fuel_pct:.1f}%** ｜ "
            f"制限: {limits_str}{reg_info_str}"
        )
        st.dataframe(rule_info["df"], use_container_width=True)
