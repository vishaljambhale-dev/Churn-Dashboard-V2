"""Pure helpers for the Churn Dashboard.

Nothing in here imports Streamlit, so every function can be unit-tested.
Covers: input validation, safe HTML rendering, formula-injection neutralising,
and hardened loading of uploaded files.
"""
import hashlib
import html
import io
import math
import re
import zipfile

import defusedxml  # noqa: F401  openpyxl uses it automatically when installed; fail closed if missing
import numpy as np
import pandas as pd

# ---------------------------------------------------------------------
# Limits
# ---------------------------------------------------------------------
MAX_UPLOAD_BYTES = 25 * 1024 * 1024        # keep in sync with server.maxUploadSize
MAX_UNZIPPED_BYTES = 100 * 1024 * 1024     # zip-bomb guard for .xlsx
MAX_ROWS = 100_000
MAX_PASTE_ROWS = 5_000
MAX_PASTE_CHARS = 500_000
MAX_QTY = 1_000_000_000

# NSE symbols include letters, digits, '&', '-', '_' and '.', e.g. M&M, BAJAJ-AUTO
SYMBOL_RE = re.compile(r"^[A-Z0-9&_.\-]{1,30}$")
_FORMULA_PREFIXES = ("=", "+", "-", "@", "\t", "\r")
_EXPECTED_TRADE_COLUMNS = {"Symbol", "Strategy", "ClientCode", "BuyQty", "SellQty"}


# ---------------------------------------------------------------------
# Small utilities
# ---------------------------------------------------------------------
def sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def is_valid_symbol(symbol: str) -> bool:
    return bool(SYMBOL_RE.match(symbol or ""))


def is_valid_qty(qty) -> bool:
    try:
        qty = float(qty)
    except (TypeError, ValueError):
        return False
    return math.isfinite(qty) and 0 < qty <= MAX_QTY


def neutralize_formula(text: str) -> str:
    """Prefix a quote so Excel treats the cell as text, not a formula."""
    return "'" + text if text.startswith(_FORMULA_PREFIXES) else text


def safe_text(value) -> str:
    """HTML-escape a text cell and neutralise spreadsheet-formula prefixes."""
    if value is None or (not isinstance(value, (list, tuple, dict)) and pd.isna(value)):
        return ""
    return html.escape(neutralize_formula(str(value)), quote=True)


def safe_number_text(value) -> str:
    """HTML-escape a numeric/pre-formatted cell (no formula prefix: negatives are legitimate)."""
    if value is None or (not isinstance(value, (list, tuple, dict)) and pd.isna(value)):
        return ""
    return html.escape(str(value), quote=True)


def _fmt_g(value) -> str:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return "0"
    return f"{number:g}" if math.isfinite(number) else "0"


def _as_int(value) -> int:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return 0
    return int(number) if math.isfinite(number) else 0


def filter_by_client(df: pd.DataFrame, client_code: str) -> pd.DataFrame:
    """Substring filter on ClientCode. regex=False so user input is never treated as a pattern."""
    if not client_code or "ClientCode" not in df.columns:
        return df
    mask = df["ClientCode"].astype(str).str.upper().str.contains(client_code, regex=False, na=False)
    return df[mask]


# ---------------------------------------------------------------------
# Pasted batches (Order Repository tab)
# ---------------------------------------------------------------------
def parse_excel_paste(raw_text):
    """Parse 'SYMBOL<tab>QTY' lines.

    Returns (ok, rows_or_message, skipped). Invalid lines (headers, bad symbols,
    non-finite / non-positive / oversized quantities) are skipped and counted,
    never silently accepted.
    """
    if not raw_text or not raw_text.strip():
        return False, "No data found.", 0
    if len(raw_text) > MAX_PASTE_CHARS:
        return False, "Pasted data is too large.", 0
    lines = raw_text.strip().splitlines()
    if len(lines) > MAX_PASTE_ROWS:
        return False, f"Too many rows (max {MAX_PASTE_ROWS}).", 0

    rows, skipped = [], 0
    for line in lines:
        if not line.strip():
            continue
        parts = line.split("\t")
        if len(parts) < 2:
            parts = line.split()
        if len(parts) < 2:
            skipped += 1
            continue
        sym = parts[0].strip().upper()
        try:
            qty = float(parts[-1].replace(",", "").strip())
        except ValueError:
            skipped += 1
            continue
        if not is_valid_symbol(sym) or not is_valid_qty(qty):
            skipped += 1
            continue
        rows.append({"NSE Symbol": sym, "Quantity": qty})

    if rows:
        return True, rows, skipped
    return False, "Unable to read format.", skipped


# ---------------------------------------------------------------------
# Uploaded files
# ---------------------------------------------------------------------
def _check_size(data: bytes) -> None:
    if not data:
        raise ValueError("The file is empty.")
    if len(data) > MAX_UPLOAD_BYTES:
        raise ValueError(f"The file is larger than {MAX_UPLOAD_BYTES // (1024 * 1024)} MB.")


def _sniff(data: bytes) -> str:
    """Decide the format from the content, not the filename."""
    if data.startswith(b"PK\x03\x04"):
        return "xlsx"
    if data.startswith(b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"):
        return "xls"
    return "text"


def _check_zip(data: bytes) -> None:
    """Stream-decompress every member with a hard cap (declared sizes can be forged)."""
    total = 0
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as zf:
            for info in zf.infolist():
                with zf.open(info) as member:
                    while True:
                        chunk = member.read(1024 * 1024)
                        if not chunk:
                            break
                        total += len(chunk)
                        if total > MAX_UNZIPPED_BYTES:
                            raise ValueError("The .xlsx file expands to an unsafe size.")
    except zipfile.BadZipFile as exc:
        raise ValueError("The .xlsx file is corrupt.") from exc


def load_lot_sizes(data: bytes) -> dict:
    """Parse the NSE master lot-size CSV into {SYMBOL: lot}. Raises ValueError with a safe message."""
    _check_size(data)
    try:
        df = pd.read_csv(io.BytesIO(data))
    except Exception as exc:
        raise ValueError("Could not read the lot-size file as CSV.") from exc
    if len(df) > MAX_ROWS:
        raise ValueError(f"The lot-size file has more than {MAX_ROWS} rows.")

    df.columns = df.columns.astype(str).str.strip()
    if "SYMBOL" not in df.columns:
        raise ValueError("The lot-size file must contain a SYMBOL column.")
    lot_cols = [col for col in df.columns if "26" in col or "27" in col]
    if not lot_cols:
        raise ValueError("No lot-size column found (expected a header containing '26' or '27').")

    lot_col = lot_cols[0]
    df["SYMBOL"] = df["SYMBOL"].astype(str).str.strip()
    lots = pd.to_numeric(df[lot_col], errors="coerce").fillna(0)
    valid = np.isfinite(lots) & (lots > 0)
    return dict(zip(df.loc[valid, "SYMBOL"], lots[valid]))


def load_trade_data(data: bytes) -> pd.DataFrame:
    """Parse the broker net-position file (xlsx, xls, or TSV disguised as xls).

    Format is detected from the content. Raises ValueError with a safe,
    user-displayable message; internal parser errors are never shown.
    """
    _check_size(data)
    kind = _sniff(data)
    try:
        if kind == "xlsx":
            _check_zip(data)
            df = pd.read_excel(io.BytesIO(data), sheet_name=0, engine="openpyxl")
        elif kind == "xls":
            df = pd.read_excel(io.BytesIO(data), sheet_name=0, engine="xlrd")
        else:
            df = pd.read_csv(io.BytesIO(data), sep="\t")
    except ValueError:
        raise
    except Exception as exc:
        raise ValueError("Could not read the file. Check that it is a valid net-position export.") from exc

    if len(df) > MAX_ROWS:
        raise ValueError(f"The file has more than {MAX_ROWS} rows.")

    df.rename(
        columns={
            "Client": "ClientCode",
            "BuyVal": "BuyValue",
            "SellVal": "SellValue",
            "BuyAvg": "Buypx",
            "SellAvg": "Sellpx",
        },
        inplace=True,
    )
    if not df.empty and not (_EXPECTED_TRADE_COLUMNS & set(map(str, df.columns))):
        raise ValueError("The file does not look like a net-position export (no expected columns found).")

    # Enforce true numeric types. is_numeric_dtype (not `== object`) because pandas 3
    # reads text columns as 'str', which made the old comma-stripping check a silent no-op.
    numeric_cols = ["BuyQty", "BuyValue", "SellQty", "SellValue", "Buypx", "Sellpx", "BuyLot", "SellLot"]
    for col in numeric_cols:
        if col in df.columns:
            if not pd.api.types.is_numeric_dtype(df[col]):
                df[col] = df[col].astype(str).str.replace(",", "", regex=False)
            df[col] = pd.to_numeric(df[col], errors="coerce").fillna(0)

    # BPS is edited by hand in the UI and needs decimals, even if the broker sends whole numbers
    if "BPS" in df.columns:
        df["BPS"] = pd.to_numeric(df["BPS"], errors="coerce").fillna(0.0).astype(float)
    else:
        df["BPS"] = 0.0
    if "Tally" not in df.columns:
        df["Tally"] = 0
    if "Buy_Month" not in df.columns:
        df["Buy_Month"] = ""
    if "Sell_Month" not in df.columns:
        df["Sell_Month"] = ""
    if "Div" not in df.columns:
        df["Div"] = 0.0
    return df


# ---------------------------------------------------------------------
# Value units
# ---------------------------------------------------------------------
# Multiplier that converts one unit of the file's value column into crores.
# 1 crore = 100 lakh = 10,000,000 rupees.
VALUE_UNITS = {"Crores": 1.0, "Lakhs": 0.01, "Rupees": 1e-7}


def to_crores(values, unit: str):
    """Convert a value column (Series or number) from the file's unit into crores."""
    if unit not in VALUE_UNITS:
        raise ValueError(f"Unknown value unit: {unit!r}")
    return values * VALUE_UNITS[unit]


def unit_hint(total_crores: float, unit: str):
    """Return a warning if the chosen unit looks wrong for the data, else None.

    Heuristic only: it never changes numbers, it just prompts the user to double-check the setting.
    """
    if not math.isfinite(total_crores) or total_crores <= 0:
        return None
    if unit == "Rupees" and total_crores < 0.01:
        return ("Total value is under 0.01 Cr with the unit set to Rupees. "
                "If the file's Value column is already in Crores, switch the unit in the sidebar.")
    if unit in ("Crores", "Lakhs") and total_crores > 1_000_000:
        return ("Total value is above 10 lakh crore with the unit set to "
                f"{unit}. If the file's Value column is in Rupees, switch the unit in the sidebar.")
    return None


RUPEES_PER_CRORE = 10_000_000


def format_inr(value, decimals: int = 2) -> str:
    """Indian digit grouping: 588700000 -> '58,87,00,000.00'. Blank for missing/non-finite values."""
    try:
        number = float(value)
    except (TypeError, ValueError):
        return ""
    if not math.isfinite(number):
        return ""
    sign = "-" if number < 0 else ""
    text = f"{abs(number):.{decimals}f}"
    whole, _, frac = text.partition(".")
    if len(whole) > 3:
        head, tail = whole[:-3], whole[-3:]
        pairs = []
        while len(head) > 2:
            pairs.insert(0, head[-2:])
            head = head[:-2]
        if head:
            pairs.insert(0, head)
        whole = ",".join(pairs) + "," + tail
    if sign and float(text) == 0:
        sign = ""  # avoid '-0.00'
    return f"{sign}{whole}.{frac}" if decimals else f"{sign}{whole}"


def sort_trades(df: pd.DataFrame) -> pd.DataFrame:
    """Alphabetical by Symbol within each Strategy (case-insensitive, stable). Keeps the original index."""
    cols = [c for c in ("Strategy", "Symbol") if c in df.columns]
    if not cols:
        return df
    return df.sort_values(cols, key=lambda s: s.astype(str).str.strip().str.upper(), kind="stable")


# Detail-table sizing (Streamlit's default grid row height is ~35px)
TABLE_ROW_PX = 35
TABLE_HEADER_PX = 36
TABLE_MIN_ROWS = 3


def detail_table_height(n_rows: int) -> int:
    """Pixel height that shows every row; CSS then caps it at the browser window height."""
    rows = max(int(n_rows), TABLE_MIN_ROWS)
    return TABLE_HEADER_PX + rows * TABLE_ROW_PX + 4


# ---------------------------------------------------------------------
# HTML tables (every cell is escaped before it reaches unsafe_allow_html)
# ---------------------------------------------------------------------
def generate_html_table(df: pd.DataFrame) -> str:
    """Dark-themed table for internal dashboard viewing"""
    df = df.copy()
    if "Lot Size" not in df.columns:
        df["Lot Size"] = 0
    qty = pd.to_numeric(df["Quantity"], errors="coerce").fillna(0)
    lot = pd.to_numeric(df["Lot Size"], errors="coerce").fillna(0)
    df["Total Lots"] = np.where(lot > 0, np.floor(qty / lot.where(lot > 0, 1)), 0)

    html_out = '<div style="margin-bottom: 25px;">'
    html_out += '<table style="width: 100%; border-collapse: collapse; font-size: 11px; color: #E0E0E0; font-family: \'Segoe UI\', sans-serif;">'
    html_out += '<thead style="background-color: #2D303E; border-bottom: 2px solid #555;"><tr>'
    html_out += '<th style="text-align: left; padding: 6px 6px; font-weight: 700; color: #FFFFFF; width: 40%;">NSE Symbol</th>'
    html_out += '<th style="text-align: right; padding: 6px 6px; font-weight: 700; color: #FFFFFF; width: 20%;">Quantity</th>'
    html_out += '<th style="text-align: right; padding: 6px 6px; font-weight: 700; color: #FFFFFF; width: 20%;">Lot Size</th>'
    html_out += '<th style="text-align: right; padding: 6px 6px; font-weight: 700; color: #FFFFFF; width: 20%;">Total Lots</th>'
    html_out += '</tr></thead><tbody>'

    for i, (_, row) in enumerate(df.iterrows()):
        bg_color = "#1A1C23" if i % 2 == 0 else "#22242C"
        html_out += f'<tr style="background-color: {bg_color}; border-bottom: 1px solid #2A2C35;">'
        html_out += f'<td style="text-align: left; padding: 2px 6px; font-weight: 500;">{safe_text(row.get("NSE Symbol", ""))}</td>'
        html_out += f'<td style="text-align: right; padding: 2px 6px;">{_fmt_g(row.get("Quantity", 0))}</td>'
        html_out += f'<td style="text-align: right; padding: 2px 6px;">{_fmt_g(row.get("Lot Size", 0))}</td>'
        html_out += f'<td style="text-align: right; padding: 2px 6px;">{_as_int(row.get("Total Lots", 0))}</td>'
        html_out += '</tr>'

    html_out += '</tbody></table></div>'
    return html_out


def generate_copyable_table(df: pd.DataFrame) -> str:
    """Compact Light-themed table strictly designed for pristine copy-pasting"""
    # Wrapper is inline-block so it hugs the table content instead of stretching 100% wide
    html_out = '<div style="background-color: #FFFFFF; padding: 15px 25px 15px 15px; border-radius: 6px; border: 1px solid #E2E8F0; margin-bottom: 20px; display: inline-block; min-width: 400px;">'
    html_out += '<p style="color: #1D4ED8; font-size: 13px; margin-top: 0px; margin-bottom: 12px; font-weight: 600;">💡 How to Copy: Click and drag your mouse to highlight this entire table, then press Ctrl+C (Cmd+C).</p>'
    html_out += '<table style="width: 100%; border-collapse: collapse; font-size: 13px; color: #000000; font-family: Calibri, Helvetica, Arial, sans-serif;">'
    html_out += '<thead style="background-color: #F1F5F9;"><tr>'
    html_out += '<th style="text-align: left; padding: 6px 15px 6px 8px; border: 1px solid #CBD5E1; font-weight: bold;">Strategy</th>'
    html_out += '<th style="text-align: left; padding: 6px 15px 6px 8px; border: 1px solid #CBD5E1; font-weight: bold;">Symbol</th>'
    html_out += '<th style="text-align: right; padding: 6px 15px 6px 8px; border: 1px solid #CBD5E1; font-weight: bold;">Qty</th>'
    html_out += '<th style="text-align: right; padding: 6px 15px 6px 8px; border: 1px solid #CBD5E1; font-weight: bold;">Value (Cr)</th>'
    html_out += '</tr></thead><tbody>'

    for _, row in df.iterrows():
        html_out += '<tr>'
        html_out += f'<td style="text-align: left; padding: 4px 15px 4px 8px; border: 1px solid #CBD5E1;">{safe_text(row.get("Strategy", ""))}</td>'
        html_out += f'<td style="text-align: left; padding: 4px 15px 4px 8px; border: 1px solid #CBD5E1;">{safe_text(row.get("Symbol", ""))}</td>'
        html_out += f'<td style="text-align: right; padding: 4px 15px 4px 8px; border: 1px solid #CBD5E1;">{safe_number_text(row.get("Qty", ""))}</td>'
        html_out += f'<td style="text-align: right; padding: 4px 15px 4px 8px; border: 1px solid #CBD5E1;">{safe_number_text(row.get("Value", ""))}</td>'
        html_out += '</tr>'

    html_out += '</tbody></table></div>'
    return html_out
