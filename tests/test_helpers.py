import io
import json
import logging
import zipfile

import openpyxl
import openpyxl.xml
import pandas as pd
import pytest

import helpers
from audit import audit_event, build_record, get_audit_logger
from helpers import (
    filter_by_client,
    generate_copyable_table,
    generate_html_table,
    load_lot_sizes,
    load_trade_data,
    neutralize_formula,
    parse_excel_paste,
    detail_table_height,
    format_inr,
    safe_text,
    sort_trades,
    to_crores,
    unit_hint,
)


# ----------------------------- escaping / injection -----------------------------
def test_safe_text_escapes_html():
    out = safe_text('<a href="https://evil.example">x</a>')
    assert "<a" not in out and "&lt;a" in out


def test_formula_prefixes_are_neutralised():
    for prefix in ("=", "+", "-", "@"):
        assert neutralize_formula(prefix + "1+1").startswith("'")
    assert neutralize_formula("RELIANCE") == "RELIANCE"


def test_copyable_table_escapes_text_but_keeps_negative_numbers():
    df = pd.DataFrame({"Strategy": ['<img src="https://evil.example/p.gif">'], "Symbol": ["=HYPERLINK(1)"],
                       "Qty": [-5], "Value": ["-1,000.00"]})
    out = generate_copyable_table(df)
    assert "<img" not in out
    assert "&#x27;=HYPERLINK" in out   # leading apostrophe (HTML-escaped) keeps Excel from running it as a formula
    assert ">-5<" in out and ">-1,000.00<" in out


def test_internal_table_escapes_symbol_and_survives_bad_numbers():
    df = pd.DataFrame({"NSE Symbol": ["<b>ABB</b>"], "Quantity": [100.0], "Lot Size": [0]})
    out = generate_html_table(df)
    assert "<b>ABB" not in out and "&lt;b&gt;" in out


# ----------------------------- pasted batches -----------------------------
def test_parse_accepts_valid_rows_and_counts_header_as_skipped():
    ok, rows, skipped = parse_excel_paste("Symbol\tQuantity\nM&M\t1,200\nBAJAJ-AUTO\t50")
    assert ok and skipped == 1
    assert [r["NSE Symbol"] for r in rows] == ["M&M", "BAJAJ-AUTO"]
    assert rows[0]["Quantity"] == 1200.0


@pytest.mark.parametrize("line", ["ABB\tnan", "ABB\tinf", "ABB\t-5", "ABB\t0", "ABB\t1e12",
                                  '<A HREF="X">\t10', "ABB\tabc"])
def test_parse_rejects_bad_rows(line):
    ok, res, skipped = parse_excel_paste(line)
    assert not ok and skipped == 1


def test_parse_limits():
    assert not parse_excel_paste("")[0]
    assert not parse_excel_paste("\n".join(f"ABB\t{i + 1}" for i in range(helpers.MAX_PASTE_ROWS + 1)))[0]


# ----------------------------- file loading -----------------------------
def _xlsx_bytes(df):
    buf = io.BytesIO()
    df.to_excel(buf, index=False, engine="openpyxl")
    return buf.getvalue()


def test_tsv_with_comma_numbers_is_converted_not_zeroed():
    # Regression: under pandas 3 the old `dtype == object` check skipped comma stripping -> 0
    tsv = "Client\tStrategy\tSymbol\tBuyQty\tBuyVal\nC1\tS1\tABB\t1,000\t2,500.50\n".encode()
    df = load_trade_data(tsv)
    assert df.loc[0, "BuyQty"] == 1000 and df.loc[0, "BuyValue"] == 2500.5
    assert "ClientCode" in df.columns and df.loc[0, "BPS"] == 0.0


def test_integer_bps_column_becomes_float_so_decimals_can_be_entered():
    raw = pd.DataFrame({"Symbol": ["ABB"], "BuyQty": [1], "BPS": [2]})
    df = load_trade_data(_xlsx_bytes(raw))
    assert str(df["BPS"].dtype) == "float64"


def test_xlsx_roundtrip():
    raw = pd.DataFrame({"Client": ["C1"], "Strategy": ["S1"], "Symbol": ["ABB"], "BuyQty": [10], "BuyVal": [99.5]})
    df = load_trade_data(_xlsx_bytes(raw))
    assert df.loc[0, "BuyValue"] == 99.5


def test_format_detected_from_content_not_name():
    # An xlsx works no matter what the upload was called: loader never sees the filename
    raw = pd.DataFrame({"Symbol": ["ABB"], "BuyQty": [1]})
    assert len(load_trade_data(_xlsx_bytes(raw))) == 1


def test_rejects_empty_oversized_garbage_and_unrecognised(monkeypatch):
    with pytest.raises(ValueError):
        load_trade_data(b"")
    monkeypatch.setattr(helpers, "MAX_UPLOAD_BYTES", 10)
    with pytest.raises(ValueError, match="larger"):
        load_trade_data(b"x" * 11)
    monkeypatch.undo()
    with pytest.raises(ValueError):
        load_trade_data(b"PK\x03\x04 this is not a real zip")
    with pytest.raises(ValueError, match="does not look like"):
        load_trade_data(b"foo\tbar\n1\t2\n")


def test_zip_bomb_is_rejected(monkeypatch):
    monkeypatch.setattr(helpers, "MAX_UNZIPPED_BYTES", 5 * 1024 * 1024)
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("xl/big.xml", b"0" * (20 * 1024 * 1024))
    with pytest.raises(ValueError, match="unsafe size"):
        load_trade_data(buf.getvalue())


def test_row_cap(monkeypatch):
    monkeypatch.setattr(helpers, "MAX_ROWS", 2)
    with pytest.raises(ValueError, match="more than"):
        load_trade_data(b"Symbol\tBuyQty\nA\t1\nB\t2\nC\t3\n")


def test_lot_sizes_valid_and_invalid():
    lots = load_lot_sizes(b"SYMBOL,LOT_2026\nABB,125\nBAD,-1\nNAN,abc\n")
    assert lots == {"ABB": 125.0}
    with pytest.raises(ValueError, match="SYMBOL"):
        load_lot_sizes(b"NAME,LOT_2026\nABB,125\n")
    with pytest.raises(ValueError, match="lot-size column"):
        load_lot_sizes(b"SYMBOL,LOT\nABB,125\n")


def test_client_filter_is_not_a_regex():
    df = pd.DataFrame({"ClientCode": ["AB1", "AB(2"]})
    assert list(filter_by_client(df, "AB(")["ClientCode"]) == ["AB(2"]   # would raise re.error as a regex
    assert len(filter_by_client(df, "")) == 2


def test_openpyxl_uses_defusedxml():
    assert openpyxl.xml.DEFUSEDXML


# ----------------------------- audit log -----------------------------
def test_audit_record_is_single_line_json_and_carries_identity():
    line = build_record("upload", "user@example.com", "s1", file_name="a\nb.xlsx", rows=3)
    assert "\n" not in line
    data = json.loads(line)
    assert data["event"] == "upload" and data["user"] == "user@example.com"
    assert data["file_name"] == "a\nb.xlsx" and data["rows"] == 3 and data["ts"].endswith("+00:00")


def test_audit_file_handler_writes_lines(tmp_path):
    path = tmp_path / "audit.log"
    logger = get_audit_logger(str(path), name="test.audit.file")
    audit_event(logger, "session_start", "u@x.com", "s1")
    audit_event(logger, "logout", "u@x.com", "s1")
    for handler in logger.handlers:
        handler.flush()
    lines = path.read_text().strip().splitlines()
    assert [json.loads(l)["event"] for l in lines] == ["session_start", "logout"]
    logging.getLogger("test.audit.file").handlers.clear()


# ----------------------------- value units -----------------------------
@pytest.mark.parametrize("unit,raw,expected", [("Crores", 25.0, 25.0), ("Lakhs", 2500.0, 25.0), ("Rupees", 250_000_000.0, 25.0)])
def test_to_crores(unit, raw, expected):
    assert to_crores(pd.Series([raw]), unit).iloc[0] == pytest.approx(expected)


def test_crore_data_treated_as_rupees_gives_the_reported_zero():
    # Regression for the reported bug: a file already in Cr, divided by 1e7, displays as 0.00
    assert f"{to_crores(pd.Series([25.0]), 'Rupees').iloc[0]:.2f}" == "0.00"
    assert f"{to_crores(pd.Series([25.0]), 'Crores').iloc[0]:.2f}" == "25.00"


def test_unknown_unit_raises():
    with pytest.raises(ValueError):
        to_crores(pd.Series([1.0]), "Dollars")


def test_unit_hint_flags_likely_wrong_unit_only():
    assert unit_hint(0.0000025, "Rupees") and "Crores" in unit_hint(0.0000025, "Rupees")
    assert unit_hint(5e7, "Crores") and "Rupees" in unit_hint(5e7, "Crores")
    assert unit_hint(25.0, "Crores") is None and unit_hint(25.0, "Rupees") is None
    assert unit_hint(0.0, "Rupees") is None and unit_hint(float("nan"), "Crores") is None


# ----------------------------- Indian formatting / sorting / sizing -----------------------------
@pytest.mark.parametrize("value,expected", [
    (588_700_000, "58,87,00,000.00"),
    (12_345_678.5, "1,23,45,678.50"),
    (1234, "1,234.00"),
    (123, "123.00"),
    (0, "0.00"),
    (-1_234_567, "-12,34,567.00"),
    (-0.001, "0.00"),
    (99_999.999, "1,00,000.00"),
    (58.87 * 10_000_000, "58,87,00,000.00"),   # float noise from Cr x 1e7 must not leak
    (float("nan"), ""), (None, ""), ("abc", ""),
])
def test_format_inr(value, expected):
    assert format_inr(value) == expected


def test_sort_trades_alphabetical_within_strategy_keeps_index():
    df = pd.DataFrame({"Strategy": ["RA", "FA", "RA", "FA"], "Symbol": ["titan", "BEL", "ALKEM", "abb"]}, index=[10, 11, 12, 13])
    out = sort_trades(df)
    assert list(zip(out["Strategy"], out["Symbol"])) == [("FA", "abb"), ("FA", "BEL"), ("RA", "ALKEM"), ("RA", "titan")]
    assert list(out.index) == [13, 11, 12, 10]
    assert sort_trades(pd.DataFrame({"x": [2, 1]}))["x"].tolist() == [2, 1]


def test_detail_table_height_grows_with_rows_and_has_minimum():
    assert detail_table_height(0) == detail_table_height(3)
    assert detail_table_height(100) - detail_table_height(99) == 35


def test_copyable_table_header_states_crores():
    out = generate_copyable_table(pd.DataFrame({"Strategy": ["FA"], "Symbol": ["ABB"], "Qty": [1], "Value": ["1.35"]}))
    assert ">Value (Cr)</th>" in out
