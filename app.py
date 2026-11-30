import logging
import os
import time
import uuid

import numpy as np
import pandas as pd
import streamlit as st

from audit import audit_event, get_audit_logger
from auth import LoginThrottle, credentials_configured, verify_credentials
from helpers import (
    filter_by_client,
    generate_copyable_table,
    generate_html_table,
    is_valid_qty,
    is_valid_symbol,
    load_lot_sizes,
    load_trade_data,
    RUPEES_PER_CRORE,
    VALUE_UNITS,
    detail_table_height,
    format_inr,
    parse_excel_paste,
    sha256_hex,
    sort_trades,
    to_crores,
    unit_hint,
)

# =====================================================================
# 1. PAGE CONFIGURATION & SAFE CUSTOM CSS
# =====================================================================
st.set_page_config(page_title="Dashboard", layout="wide", initial_sidebar_state="expanded")

st.markdown("""
    <style>
    .block-container {
        padding-top: 1rem !important;
        padding-bottom: 1rem !important;
    }
    h1 { font-family: 'Segoe UI', sans-serif; padding-bottom: 0px; margin-bottom: 4px; color: white !important;}
    h3 { padding-top: 0.4rem !important; padding-bottom: 0.2rem !important; margin-bottom: 0 !important; }
    .stNumberInput input, .stTextInput input, .stTextArea textarea {
        color: #FFFFFF !important;
        font-weight: 600;
        background-color: #121212 !important;
        border: 1px solid #333 !important;
    }
    label {
        font-size: 11px !important;
        font-weight: 600 !important;
        color: #A0A0A0 !important;
        text-transform: uppercase !important;
    }
    .stButton > button {
        height: 40px !important;
        background-color: #1D4ED8 !important;
        color: white !important;
        font-weight: bold !important;
        border: none !important;
        transition: 0.2s;
    }
    .stButton > button:hover {
        background-color: #1E3A8A !important;
    }
    /* Only the inline "Add" buttons need pushing down to line up with the inputs beside them */
    .st-key-fa_add_wrap button, .st-key-ra_add_wrap button { margin-top: 25px !important; }
    </style>
""", unsafe_allow_html=True)

# =====================================================================
# 2. SECURITY: LOGIN, IDLE TIMEOUT, AUDIT LOG
# =====================================================================
app_log = logging.getLogger("churn.app")


def secret(key, default=None):
    """Read an app secret; returns default when no secrets are configured (e.g. local runs)."""
    try:
        return st.secrets.get(key, default)
    except Exception:
        return default


# Local development only. Never set this on Streamlit Community Cloud or any shared host.
DEV_NO_AUTH = os.environ.get("CHURN_DEV_NO_AUTH") == "1"

try:
    IDLE_TIMEOUT_SEC = int(secret("idle_timeout_minutes", 30)) * 60
except (TypeError, ValueError):
    IDLE_TIMEOUT_SEC = 30 * 60

audit_logger = get_audit_logger(secret("audit_log_path"))
st.session_state.setdefault("sid", uuid.uuid4().hex[:12])
st.session_state.setdefault("gen", 0)  # bumped to reset file uploaders


def audit(event, **fields):
    audit_event(audit_logger, event, st.session_state.get("user", "-"), st.session_state["sid"], **fields)


@st.cache_resource
def get_throttle():
    """One throttle for the whole server process, shared by every browser session."""
    return LoginThrottle()


def require_login():
    """Stop the script unless the viewer has signed in with the configured user id and password."""
    if DEV_NO_AUTH:
        st.warning("DEV MODE: authentication is disabled. Do not use with real client data.")
        return "dev"

    login_cfg = secret("login") or {}
    cfg_user, cfg_pass = login_cfg.get("user_id"), login_cfg.get("password")
    if not credentials_configured(cfg_user, cfg_pass):
        st.error("Login is not configured. Add a [login] section (user_id, password of 12+ characters) to the app secrets.")
        st.stop()

    if st.session_state.get("auth_ok"):
        return cfg_user

    st.title("Dashboard")
    throttle = get_throttle()
    locked = throttle.seconds_locked()
    if locked:
        st.error(f"Too many failed attempts. Try again in {locked // 60 + 1} minute(s).")
        st.stop()

    with st.form("login_form"):
        user_in = st.text_input("User ID", max_chars=100)
        pass_in = st.text_input("Password", type="password", max_chars=200)
        submitted = st.form_submit_button("Sign in")

    if submitted:
        if verify_credentials(user_in, pass_in, cfg_user, cfg_pass):
            throttle.record_success()
            st.session_state["auth_ok"] = True
            st.session_state["user"] = cfg_user
            audit("login_success")
            st.rerun()
        throttle.record_failure()
        # Never log the password. The attempted id is hashed in case someone types a password into that field.
        audit("login_failed", attempted_id_sha=sha256_hex((user_in or "").encode("utf-8"))[:8], locked=bool(throttle.seconds_locked()))
        st.error("Invalid user ID or password.")
    st.stop()


def end_session(reason):
    """Audit and wipe all per-session data, which also signs the user out."""
    audit(reason)
    st.session_state.clear()


def clear_session_data():
    """Drop uploaded/parsed data but stay signed in."""
    keep = {"sid", "user", "auth_ok", "session_logged", "last_active", "signout_btn", "clear_btn", "value_unit"}
    gen = st.session_state.get("gen", 0) + 1
    for key in list(st.session_state.keys()):
        if key not in keep:
            del st.session_state[key]
    st.session_state["gen"] = gen  # new uploader keys -> uploaders reset too
    audit("data_cleared")


user = require_login()
st.session_state["user"] = user

# Idle timeout: checked on every interaction (Streamlit only runs code when the user does something).
_now = time.time()
if _now - st.session_state.get("last_active", _now) > IDLE_TIMEOUT_SEC:
    end_session("idle_timeout")
    st.warning("Your session timed out. Please sign in again.")
    st.stop()
st.session_state["last_active"] = _now

if not st.session_state.get("session_logged"):
    audit("session_start", dev_mode=DEV_NO_AUTH)
    st.session_state["session_logged"] = True

# =====================================================================
# 3. SESSION-SCOPED FILE LOADING (replaces st.cache_data, which is process-wide)
# =====================================================================
def load_once(slot, file, loader):
    """Parse an upload once per session (keyed by Streamlit's file id). Only the latest file per slot is kept.

    Returns {"result", "error", "sha"}. Parse failures are stored too, so a bad file is audited once, not on every rerun.
    """
    store = st.session_state.setdefault("_loaded", {})
    file_key = getattr(file, "file_id", None) or f"{file.name}:{file.size}"
    entry = store.get(slot)
    if entry is not None and entry["file_key"] == file_key:
        return entry

    data = file.getvalue()
    sha = sha256_hex(data)
    result, error = None, None
    try:
        result = loader(data)
    except ValueError as exc:
        error = str(exc)  # messages from helpers.py are written to be user-safe
    except Exception:
        ref = uuid.uuid4().hex[:8]
        app_log.exception("Unexpected error loading %s (ref %s)", slot, ref)
        error = f"Could not process the file (reference {ref})."

    entry = {"file_key": file_key, "result": result, "error": error, "sha": sha}
    store[slot] = entry
    audit(
        "upload", slot=slot, file_name=file.name, size=len(data), sha256=sha, ok=error is None,
        rows=len(result) if result is not None else 0, error=error,
    )
    return entry


def release_slot(slot):
    st.session_state.get("_loaded", {}).pop(slot, None)


def log_bps_edits(original, edited, file_sha):
    """Audit each BPS change once. Records row position and old/new value only - no client, symbol or strategy."""
    if "BPS" not in original.columns or "BPS" not in edited.columns:
        return
    logged = st.session_state.setdefault("bps_logged", {})
    for idx in edited.index.intersection(original.index):
        new, old = edited.at[idx, "BPS"], original.at[idx, "BPS"]
        last = logged.get((file_sha, idx), old)
        if not ((pd.isna(new) and pd.isna(last)) or new == last):
            audit("bps_edit", file_sha=file_sha[:12], row=str(idx), old=last, new=new)
            logged[(file_sha, idx)] = new
            st.session_state["bps_edits"] = st.session_state.get("bps_edits", 0) + 1


# =====================================================================
# 4. SIDEBAR & INITIALIZATION
# =====================================================================
gen = st.session_state["gen"]

with st.sidebar:
    st.markdown("## Trading Setup")
    st.caption(f"Signed in as {user}")
    sb1, sb2 = st.columns(2)
    sb1.button("Sign out", key="signout_btn", on_click=end_session, args=("logout",), use_container_width=True)
    sb2.button("Clear data", key="clear_btn", on_click=clear_session_data, use_container_width=True)
    st.divider()

    master_file = st.file_uploader("Drop 'NSE Master Lot Size File' here", type=['csv'], key=f"master_{gen}")
    lot_dict = {}
    if master_file:
        lot_entry = load_once("lot", master_file, load_lot_sizes)
        if lot_entry["error"]:
            st.warning(lot_entry["error"])
        else:
            lot_dict = lot_entry["result"]
    else:
        release_slot("lot")
    st.radio(
        "Value unit in net-position file",
        list(VALUE_UNITS),
        key="value_unit",
        help="The unit of the BuyValue/SellValue columns in the broker file. 'Value (Cr)' is calculated from this.",
        on_change=lambda: audit("value_unit_changed", unit=st.session_state["value_unit"]),
    )
    st.divider()
    st.markdown("<div style='text-align:center; font-size: 11px; color:#A0A0A0;'>Churn Dashboard v20.0</div>", unsafe_allow_html=True)

if 'fa_booted' not in st.session_state: st.session_state.update({'fa_booted': False, 'fa_repo': pd.DataFrame()})
if 'ra_booted' not in st.session_state: st.session_state.update({'ra_booted': False, 'ra_repo': pd.DataFrame()})
if 'fa_sym_input' not in st.session_state: st.session_state.fa_sym_input = ""
if 'fa_qty_input' not in st.session_state: st.session_state.fa_qty_input = 0.0
if 'ra_sym_input' not in st.session_state: st.session_state.ra_sym_input = ""
if 'ra_qty_input' not in st.session_state: st.session_state.ra_qty_input = 0.0

# =====================================================================
# 5. CALLBACK FUNCTIONS
# =====================================================================
def _skipped_note(skipped):
    return f" {skipped} line(s) skipped (headers or invalid rows)." if skipped else ""


def process_fa_batch():
    raw = st.session_state.fa_init_box
    success, res, skipped = parse_excel_paste(raw)
    if success:
        df = pd.DataFrame(res)
        df['Lot Size'] = df['NSE Symbol'].map(lot_dict).fillna(0)
        st.session_state['fa_repo'] = df
        st.session_state['fa_booted'] = True
        audit("batch_loaded", book="FA", rows=len(res), skipped=skipped)
        st.toast(f"✅ Success! Loaded {len(res)} FA entries." + _skipped_note(skipped), icon="✅")
    else: st.toast(f"❌ Error: {res}", icon="❌")

def process_ra_batch():
    raw = st.session_state.ra_init_box
    success, res, skipped = parse_excel_paste(raw)
    if success:
        df = pd.DataFrame(res)
        df['Lot Size'] = df['NSE Symbol'].map(lot_dict).fillna(0)
        st.session_state['ra_repo'] = df
        st.session_state['ra_booted'] = True
        audit("batch_loaded", book="RA", rows=len(res), skipped=skipped)
        st.toast(f"✅ Success! Loaded {len(res)} RA entries." + _skipped_note(skipped), icon="✅")
    else: st.toast(f"❌ Error: {res}", icon="❌")

def add_fa_single():
    sym = st.session_state.fa_sym_input.strip().upper()
    qty = float(st.session_state.fa_qty_input)
    auto_lot = lot_dict.get(sym, 0)
    if not sym: st.toast("⚠️ Please enter a Symbol.", icon="⚠️")
    elif not is_valid_symbol(sym): st.toast("❌ Symbol contains invalid characters.", icon="❌")
    elif auto_lot <= 0: st.toast(f"❌ Lot size for '{sym}' not found in Master file.", icon="❌")
    elif not is_valid_qty(qty): st.toast("⚠️ Please enter a valid Quantity greater than 0.", icon="⚠️")
    else:
        new_row = pd.DataFrame([{"NSE Symbol": sym, "Quantity": qty, "Lot Size": auto_lot}])
        st.session_state['fa_repo'] = pd.concat([st.session_state['fa_repo'], new_row], ignore_index=True)
        st.session_state.fa_sym_input = ""
        st.session_state.fa_qty_input = 0.0
        audit("entry_added", book="FA")

def add_ra_single():
    sym = st.session_state.ra_sym_input.strip().upper()
    qty = float(st.session_state.ra_qty_input)
    auto_lot = lot_dict.get(sym, 0)
    if not sym: st.toast("⚠️ Please enter a Symbol.", icon="⚠️")
    elif not is_valid_symbol(sym): st.toast("❌ Symbol contains invalid characters.", icon="❌")
    elif auto_lot <= 0: st.toast(f"❌ Lot size for '{sym}' not found in Master file.", icon="❌")
    elif not is_valid_qty(qty): st.toast("⚠️ Please enter a valid Quantity greater than 0.", icon="⚠️")
    else:
        new_row = pd.DataFrame([{"NSE Symbol": sym, "Quantity": qty, "Lot Size": auto_lot}])
        st.session_state['ra_repo'] = pd.concat([st.session_state['ra_repo'], new_row], ignore_index=True)
        st.session_state.ra_sym_input = ""
        st.session_state.ra_qty_input = 0.0
        audit("entry_added", book="RA")

# =====================================================================
# 6. MAIN DASHBOARD UI
# =====================================================================
st.title("Dashboard")
tab1, tab2 = st.tabs(["Trade Details", "Order Repository"])

# ---------------------------------------------------------------------
# TAB 1: TRADE DETAILS DASHBOARD
# ---------------------------------------------------------------------
with tab1:
    t1_c1, t1_c2 = st.columns(2)
    with t1_c1: client_filter = st.text_input("Client Code Filter (Optional)", placeholder="e.g. ABC123", max_chars=30).strip().upper()
    with t1_c2: pos_file = st.file_uploader("Drag and drop Net Position here to update execution view.", type=['xlsx', 'xls'], key=f"pos_{gen}")

    if pos_file:
        trade_entry = load_once("trade", pos_file, load_trade_data)
        if trade_entry["error"]:
            st.error(trade_entry["error"])
            df = pd.DataFrame()
        else:
            df = trade_entry["result"].copy()

        df = filter_by_client(df, client_filter)

        if df.empty and client_filter and not trade_entry["error"]:
            st.warning(f"No trades found for Client Code containing '{client_filter}'.")
        elif not df.empty:
            df = sort_trades(df)  # alphabetical by Symbol within each Strategy
            value_unit = st.session_state.get("value_unit", "Crores")

            # Summary and Client Order Update side by side; both are filled after the editor below,
            # because they depend on BPS edits made in it.
            top_left, top_right = st.columns([1.35, 1], gap="medium")
            with top_left:
                st.markdown("### Consolidated Summary")
                unit_note = st.empty()
                summary_placeholder = st.empty()
            with top_right:
                st.markdown("### Client Order Update")
                client_placeholder = st.empty()

            st.markdown("### Detailed Trade Execution View")
            cols_to_keep = ['ClientCode', 'Strategy', 'Symbol', 'Buy_Month', 'BuyQty', 'BuyLot', 'Buypx', 'BuyValue', 'Sell_Month', 'SellQty', 'SellLot', 'Sellpx', 'SellValue', 'Div', 'BPS', 'Tally']
            display_cols = [c for c in cols_to_keep if c in df.columns]
            display_df = df[display_cols]

            disabled_columns = [col for col in display_df.columns if col != 'BPS']

            # Setup native column config for perfect alignment (keeps true numeric nature)
            detail_col_config = {}
            for col in ['Buypx', 'BuyValue', 'Sellpx', 'SellValue', 'BPS']:
                if col in display_df.columns:
                    detail_col_config[col] = st.column_config.NumberColumn(format="%.2f")

            # Screen-fit table: the box is tall enough for every row, but CSS caps it at the browser
            # window height, so small files show in full and large files fill the screen with the
            # header pinned while rows scroll. Adapts to any monitor size.
            # Fallback if a Streamlit update breaks this: drop the container and use height="content".
            st.markdown(
                "<style>.st-key-detail_box { max-height: calc(100vh - 100px) !important; }</style>",
                unsafe_allow_html=True,
            )
            with st.container(height=detail_table_height(len(display_df)), border=False, key="detail_box"):
                edited_df = st.data_editor(
                    display_df,
                    disabled=disabled_columns,
                    use_container_width=True,
                    height="stretch",
                    hide_index=True,
                    column_config=detail_col_config,
                    key="trade_details_editor"
                )
            log_bps_edits(display_df, edited_df, trade_entry["sha"])

            # --- CLIENT ORDER UPDATE TABLE (HTML COPYABLE, values in crores) ---
            req_update_cols = ['Strategy', 'Symbol', 'BuyQty', 'BuyValue']
            act_update_cols = [c for c in req_update_cols if c in edited_df.columns]

            order_update_df = sort_trades(edited_df[act_update_cols].copy())
            order_update_df.rename(columns={'BuyQty': 'Qty', 'BuyValue': 'Value'}, inplace=True)

            copy_df = order_update_df.copy()
            if 'Qty' in copy_df.columns:
                copy_df['Qty'] = pd.to_numeric(copy_df['Qty'], errors='coerce').fillna(0).astype(int)
            if 'Value' in copy_df.columns:
                copy_df['Value'] = to_crores(pd.to_numeric(copy_df['Value'], errors='coerce').fillna(0), value_unit)
                copy_df['Value'] = copy_df['Value'].map(format_inr)  # crores, Indian grouping, 2 decimals

            # Render the Compact HTML table (all cells are escaped inside generate_copyable_table)
            client_placeholder.markdown(generate_copyable_table(copy_df), unsafe_allow_html=True)

            # Audit once per distinct view (file + filter + number of BPS edits), not on every rerun
            render_key = (trade_entry["sha"], client_filter, st.session_state.get("bps_edits", 0))
            if st.session_state.get("last_render_key") != render_key:
                audit("client_update_rendered", file_sha=trade_entry["sha"][:12], rows=len(copy_df),
                      client_filter_used=bool(client_filter), bps_edits=st.session_state.get("bps_edits", 0))
                st.session_state["last_render_key"] = render_key

            # --- SUMMARY MATH ---
            if "Strategy" in edited_df.columns:
                summary = edited_df.groupby('Strategy').agg(Qty=('BuyQty', 'sum'), Value=('BuyValue', 'sum')).reset_index()

                if 'BPS' in edited_df.columns and 'BuyQty' in edited_df.columns:
                    def calc_weighted_bps(x):
                        total_qty = x['BuyQty'].sum()
                        return (x['BPS'] * x['BuyQty']).sum() / total_qty if total_qty > 0 else 0.0
                    bps_weighted = edited_df.groupby('Strategy').apply(calc_weighted_bps).reset_index(name='BPS')
                    summary = pd.merge(summary, bps_weighted, on='Strategy', how='left')
                else:
                    summary['BPS'] = 0.0

                summary['Value (Cr)'] = to_crores(summary['Value'], value_unit)
                hint = unit_hint(float(summary['Value (Cr)'].sum()), value_unit)
                if hint:
                    unit_note.warning(hint)
                # Rupee value derived from the file's value column (option 1B), shown with Indian grouping
                summary['Value (₹)'] = (summary['Value (Cr)'] * RUPEES_PER_CRORE).map(format_inr)
                summary['Value (USD - Mil)'] = summary['Value (Cr)'] / 8.6

                summary = summary[['Strategy', 'Qty', 'Value (₹)', 'Value (Cr)', 'Value (USD - Mil)', 'BPS']]

                # Value (₹) is text (Streamlit can't do lakh/crore grouping natively); the rest stay numeric
                summary_placeholder.dataframe(
                    summary,
                    column_config={
                        "Value (Cr)": st.column_config.NumberColumn(format="%.2f"),
                        "Value (USD - Mil)": st.column_config.NumberColumn(format="%.2f"),
                        "BPS": st.column_config.NumberColumn(format="%.2f")
                    },
                    use_container_width=True,
                    hide_index=True
                )
    else:
        release_slot("trade")

# ---------------------------------------------------------------------
# TAB 2: ORDER REPOSITORY (FA vs RA)
# ---------------------------------------------------------------------
with tab2:
    col_fa, col_ra = st.columns(2)

    with col_fa:
        fa_card = st.container(border=True)
        with fa_card:
            st.markdown("<h3 style='color: white; font-size:18px; font-weight: 600; margin-bottom: 20px;'><span style='color:#3B82F6;'>●</span> Fresh Arbitrage (FA)</h3>", unsafe_allow_html=True)

            if not st.session_state['fa_booted']:
                st.text_area("Paste Excel Batch (Symbol & Quantity)", height=150, key="fa_init_box", placeholder="ABB\t13455\nADANIENSOL\t72166...")
                st.button("Process Initial FA Batch", use_container_width=True, on_click=process_fa_batch)
            else:
                fa_display = st.session_state['fa_repo'].copy()
                st.markdown(generate_html_table(fa_display), unsafe_allow_html=True)
                st.markdown("<span style='font-size: 13px; color: white; font-weight:bold;'>+ Add New Entry</span>", unsafe_allow_html=True)

                f_c1, f_c2, f_c3, f_c4, f_c5 = st.columns([2.5, 1.5, 1.2, 1, 1.2])
                sym_val = f_c1.text_input("SYMBOL", key="fa_sym_input", placeholder="Search...", max_chars=30).strip().upper()
                qty_val = f_c2.number_input("QUANTITY", min_value=0.0, step=1.0, key="fa_qty_input")
                auto_lot = lot_dict.get(sym_val, 0) if sym_val else 0
                lot_display = str(int(auto_lot)) if auto_lot > 0 else "Auto"
                f_c3.text_input("LOT SIZE", value=lot_display, disabled=True, key=f"fa_lot_lock_{sym_val}")
                calc_lots = int(np.floor(qty_val / auto_lot)) if auto_lot > 0 else 0
                f_c4.markdown(f"<div style='font-size:11px; font-weight:600; color:#A0A0A0; margin-bottom:5px; margin-top:2px;'>TOTAL LOTS</div><div style='color:white; font-weight:bold; font-size: 16px; margin-top: 10px;'>{calc_lots}</div>", unsafe_allow_html=True)
                f_c5.container(key="fa_add_wrap").button("Add", key="fa_add_btn", on_click=add_fa_single, use_container_width=True)

    with col_ra:
        ra_card = st.container(border=True)
        with ra_card:
            st.markdown("<h3 style='color: white; font-size:18px; font-weight: 600; margin-bottom: 20px;'><span style='color:#EF4444;'>●</span> Reverse Arbitrage (RA)</h3>", unsafe_allow_html=True)

            if not st.session_state['ra_booted']:
                st.text_area("Paste Excel Batch (Symbol & Quantity)", height=150, key="ra_init_box", placeholder="ALKEM\t6744\nASHOKLEY\t152750...")
                st.button("Process Initial RA Batch", use_container_width=True, on_click=process_ra_batch)
            else:
                ra_display = st.session_state['ra_repo'].copy()
                st.markdown(generate_html_table(ra_display), unsafe_allow_html=True)
                st.markdown("<span style='font-size: 13px; color: white; font-weight:bold;'>+ Add New Entry</span>", unsafe_allow_html=True)

                r_c1, r_c2, r_c3, r_c4, r_c5 = st.columns([2.5, 1.5, 1.2, 1, 1.2])
                rsym_val = r_c1.text_input("SYMBOL", key="ra_sym_input", placeholder="Search...", max_chars=30).strip().upper()
                rqty_val = r_c2.number_input("QUANTITY", min_value=0.0, step=1.0, key="ra_qty_input")
                r_auto_lot = lot_dict.get(rsym_val, 0) if rsym_val else 0
                rlot_display = str(int(r_auto_lot)) if r_auto_lot > 0 else "Auto"
                r_c3.text_input("LOT SIZE", value=rlot_display, disabled=True, key=f"ra_lot_lock_{rsym_val}")
                rcalc_lots = int(np.floor(rqty_val / r_auto_lot)) if r_auto_lot > 0 else 0
                r_c4.markdown(f"<div style='font-size:11px; font-weight:600; color:#A0A0A0; margin-bottom:5px; margin-top:2px;'>TOTAL LOTS</div><div style='color:white; font-weight:bold; font-size: 16px; margin-top: 10px;'>{rcalc_lots}</div>", unsafe_allow_html=True)
                r_c5.container(key="ra_add_wrap").button("Add", key="ra_add_btn", on_click=add_ra_single, use_container_width=True)

st.markdown("<div style='height: 100px; width: 100%;'></div>", unsafe_allow_html=True)
