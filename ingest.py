import io
import json
import re
import pandas as pd

PAT = {
    "date": re.compile(r"date|day|time|timestamp|created|updated|month|\bdt\b", re.I),
    "group": re.compile(
        r"bill|invoice|receipt|order|txn|transaction|voucher|ticket|roll|"
        r"dept|department|section|class|group|batch|"
        r"(?:^|[_\s])(id|no|num|number|code|ref)$",
        re.I,
    ),
    "item": re.compile(
        r"product|item|name|student|employee|staff|customer|client|vendor|supplier|"
        r"particular|description|goods|sku|title|label|member|patient|asset|topic|"
        r"subject|course|branch|store|category",
        re.I,
    ),
    "value": re.compile(
        r"amount|total|value|sales|revenue|marks|score|points|grade|salary|wage|"
        r"pay|expense|cost|spend|price|rate|mrp|fee|profit|loss|income|budget|"
        r"balance|net|gross|sum|grand",
        re.I,
    ),
    "qty": re.compile(
        r"qty|quantity|units|nos|pcs|count|hours|hrs|days|attendance|present|visits|volume|weight",
        re.I,
    ),
}

UNLABELED = "(unlabeled)"
_NUM_RE = re.compile(r"^[\s$€£₹¥,+\-()0-9.%]+$")


def _text(v):
    if v is None:
        return ""
    if isinstance(v, float) and v.is_integer():
        return str(int(v))
    return str(v).strip()


def _num(v):
    if v in (None, ""):
        return None
    if isinstance(v, (int, float)) and not isinstance(v, bool):
        return float(v)
    s = str(v).strip()
    if not s:
        return None
    neg = s.startswith("(") and s.endswith(")")
    cleaned = re.sub(r"[^0-9.\-]", "", s)
    if not cleaned or cleaned in ("-", ".", "-."):
        return None
    try:
        val = float(cleaned)
        return -abs(val) if neg else val
    except ValueError:
        return None


_ISO_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}")
_UNIT_PRICE_RE = re.compile(r"\b(price|rate|mrp|unit[_\s]?price)\b", re.I)
_PRIMARY_VALUE_RE = re.compile(r"\b(amount|total|sales|revenue|marks|score|cost|spend|expense|value|net|gross)\b", re.I)


def _parse_date(val):
    if val in (None, ""):
        return pd.NaT
    sv = str(val).strip()
    if not sv:
        return pd.NaT
    dayfirst = not bool(_ISO_DATE_RE.match(sv))
    return pd.to_datetime(sv, errors="coerce", dayfirst=dayfirst)


def _col_kind(series):
    vals = [v for v in series if v not in (None, "")]
    if not vals:
        return "text"
    sample = vals[:50]
    num_hits = sum(1 for v in sample if _num(v) is not None and _NUM_RE.match(str(v).strip()))
    if num_hits >= max(1, len(sample) * 0.6):
        return "numeric"
    date_hits = 0
    for v in sample:
        sv = str(v).strip()
        if re.search(r"[-/T:]", sv) and not _NUM_RE.match(sv):
            d = _parse_date(sv)
            if not pd.isna(d):
                date_hits += 1
    if date_hits >= max(1, len(sample) * 0.6):
        return "date"
    return "text"


def _detect(df):
    columns = [str(c) for c in df.columns]
    kinds = {c: _col_kind(df[c].tolist()) for c in columns}
    mapping = {"item": None, "value": None, "qty": None, "date": None, "group": None}
    used = set()

    def pick(role, prefer_kind=None, allow_kind=None):
        pat = PAT[role]
        candidates = [c for c in columns if c not in used and pat.search(c)]
        if allow_kind:
            candidates = [c for c in candidates if kinds[c] in allow_kind]
        if prefer_kind:
            preferred = [c for c in candidates if kinds[c] == prefer_kind]
            if preferred:
                candidates = preferred
        if role == "value" and len(candidates) > 1:
            candidates.sort(key=lambda c: (bool(_UNIT_PRICE_RE.search(c)), not bool(_PRIMARY_VALUE_RE.search(c))))
        if candidates:
            mapping[role] = candidates[0]
            used.add(candidates[0])

    pick("date", prefer_kind="date")
    pick("group")
    pick("item", prefer_kind="text")
    pick("value", prefer_kind="numeric", allow_kind={"numeric"})
    pick("qty", prefer_kind="numeric", allow_kind={"numeric"})

    # Fallbacks for generic spreadsheets with unfamiliar header names
    if mapping["date"] is None:
        dcol = next((c for c in columns if c not in used and kinds[c] == "date"), None)
        if dcol:
            mapping["date"] = dcol
            used.add(dcol)

    if mapping["item"] is None:
        icol = next((c for c in columns if c not in used and kinds[c] == "text"), None)
        if icol is None:
            icol = next((c for c in columns if c not in used), None)
        if icol:
            mapping["item"] = icol
            used.add(icol)

    if mapping["value"] is None:
        vcol = next((c for c in columns if c not in used and kinds[c] == "numeric"), None)
        if vcol:
            mapping["value"] = vcol
            used.add(vcol)

    return mapping, kinds


def _read_sheets(filename, data):
    if filename.lower().endswith(".csv"):
        for enc in ("utf-8-sig", "utf-8", "cp1252", "latin-1"):
            try:
                df = pd.read_csv(io.BytesIO(data), dtype=str, keep_default_na=False, encoding=enc)
                sheets = {"csv": df}
                break
            except UnicodeDecodeError:
                continue
        else:
            raise ValueError("Could not decode CSV file encoding")
    else:
        raw_sheets = pd.read_excel(io.BytesIO(data), sheet_name=None, header=None)
        sheets = {}
        for sname, raw_df in raw_sheets.items():
            if raw_df.empty:
                sheets[sname] = raw_df
                continue
            # Promote the first header-like row (handles title/banner rows above the table)
            best_idx = 0
            best_score = -1
            for r_idx in range(min(10, len(raw_df))):
                vals = [v for v in raw_df.iloc[r_idx].tolist() if pd.notna(v) and str(v).strip() != ""]
                if len(vals) >= 2:
                    text_count = sum(1 for v in vals if isinstance(v, str) and not _NUM_RE.match(v.strip()))
                    score = len(vals) * 10 + text_count
                    if score > best_score:
                        best_score = score
                        best_idx = r_idx
                        if r_idx == 0 and len(vals) == len(raw_df.columns):
                            break
            hdr_vals = raw_df.iloc[best_idx].tolist()
            df = raw_df.iloc[best_idx + 1:].reset_index(drop=True)
            df.columns = [str(c).strip() if pd.notna(c) and str(c).strip() else f"Column_{i + 1}" for i, c in enumerate(hdr_vals)]
            sheets[sname] = df

    cleaned = {}
    for name, df in sheets.items():
        df = df.copy()
        df.columns = [str(c).strip() or f"Column_{idx + 1}" for idx, c in enumerate(df.columns)]
        cleaned[str(name)] = df
    return cleaned


def _records_for_df(df, keep_blank=False):
    raw_records = json.loads(df.to_json(orient="records", date_format="iso", force_ascii=False))
    if keep_blank:
        return raw_records
    return [r for r in raw_records if any(v not in (None, "") for v in r.values())]


def inspect_upload(filename, data):
    """Inspect an uploaded CSV/Excel file and return columns, guessed mapping, and sample rows."""
    sheets = _read_sheets(filename, data)
    primary_sheet = None
    primary_df = None
    primary_records = []
    total_rows = 0

    for sheet_name, df in sheets.items():
        recs = _records_for_df(df)
        total_rows += len(recs)
        if primary_df is None and recs:
            primary_sheet = sheet_name
            primary_df = df
            primary_records = recs

    if primary_df is None:
        # Fallback to first sheet even if empty
        primary_sheet = next(iter(sheets))
        primary_df = sheets[primary_sheet]

    detected, kinds = _detect(primary_df)
    columns = [str(c) for c in primary_df.columns]
    col_stats = []
    for c in columns:
        vals = [r.get(c) for r in primary_records if r.get(c) not in (None, "")]
        col_stats.append({
            "name": c,
            "kind": kinds.get(c, "text"),
            "non_empty": len(vals),
        })

    return {
        "filename": filename,
        "sheets": list(sheets.keys()),
        "primary_sheet": primary_sheet,
        "total_rows": total_rows,
        "columns": columns,
        "column_stats": col_stats,
        "detected": detected,
        "sample_rows": primary_records[:6],
    }


def parse_upload(filename, data, mapping=None):
    """Return one dict per non-empty row across all sheets. Nothing is dropped except blank rows."""
    sheets = _read_sheets(filename, data)
    out = []

    for sheet, df in sheets.items():
        df_cols = set(str(c) for c in df.columns)
        mapped_vals = [v for v in (mapping or {}).values() if v]
        if mapping is not None and (not mapped_vals or any(v in df_cols for v in mapped_vals)):
            cols = {k: (v if v in df_cols else None) for k, v in mapping.items()}
        else:
            cols, _ = _detect(df)

        raw_records = _records_for_df(df, keep_blank=True)
        has_value_col = bool(cols.get("value"))
        has_qty_col = bool(cols.get("qty"))

        for i, rec in enumerate(raw_records, start=2):  # row 2 = first data row in Excel
            if all(v in (None, "") for v in rec.values()):
                continue
            def g(key):
                col_name = cols.get(key)
                return rec.get(col_name) if col_name else None

            raw_item = _text(g("item"))
            item_name = raw_item if raw_item else UNLABELED

            qty_val = _num(g("qty")) if has_qty_col else None
            qty = qty_val if qty_val is not None else (0.0 if has_qty_col else 1.0)

            if has_value_col:
                parsed_val = _num(g("value"))
                amount = parsed_val if parsed_val is not None else 0.0
            else:
                # No numeric value column mapped: each row counts as 1
                amount = 1.0

            raw_date = g("date")
            d = _parse_date(raw_date)

            raw_group = _text(g("group"))
            out.append({
                "sheet": sheet,
                "row_number": i,
                "bill_no": raw_group if raw_group else None,
                "product": item_name,
                "qty": qty,
                "price": None,
                "amount": amount,
                "sale_date": None if pd.isna(d) else d.date(),
                "raw": rec,
            })
    return out
