"""Load bank statements in multiple formats and normalise to one schema:

    txn_id | date | description | amount (positive) | direction (debit/credit)

Supported formats:
    .csv  — comma-separated (any bank CSV export)
    .tsv  — tab-separated
    .txt  — auto-detects delimiter (tab, comma, pipe, semicolon)
    .xlsx — Excel 2007+
    .xls  — Excel 97-2003
    .ods  — OpenDocument Spreadsheet
    .pdf  — PDF bank statement (table extraction via pdfplumber)
"""
import hashlib
import re
import warnings
from pathlib import Path

import pandas as pd

from .config import STORE_CSV


class PDFPasswordRequired(Exception):
    """Raised when a PDF is encrypted and no password (or a wrong one) was supplied."""

# ── column aliases ─────────────────────────────────────────────────────────────

ALIASES = {
    "date": [
        "date", "txn date", "transaction date", "value date",
        "posting date", "tran date", "trans date", "book date",
        "settlement date", "entry date",
    ],
    "description": [
        "description", "narration", "details", "particulars",
        "remarks", "transaction details", "transaction description",
        "memo", "reference", "narrative", "detail",
    ],
    "debit": [
        "debit", "withdrawal", "withdrawal amt", "withdrawal amt.",
        "dr", "debit amount", "debits", "paid out", "debit (inr)",
        "withdrawals", "debit amt",
    ],
    "credit": [
        "credit", "deposit", "deposit amt", "deposit amt.", "cr",
        "credit amount", "credits", "paid in", "credit (inr)",
        "deposits", "credit amt",
    ],
    "amount": [
        "amount", "amt", "transaction amount", "net amount",
        "value", "sum",
    ],
}


# Looser keyword match used when no exact alias hits — PDF headers often come
# through as "Withdrawal\nAmt.", "Withdrawal Amount (INR )", "Transaction Remarks".
KEYWORDS = {
    "date":        ["date", "dt"],
    "description": ["narration", "description", "particulars", "remarks", "details", "memo"],
    "debit":       ["withdrawal", "debit", "paid out"],
    "credit":      ["deposit", "credit", "paid in"],
    "amount":      ["amount", "amt"],
}
DRCR_ALIASES = {"dr/cr", "cr/dr", "dr / cr", "cr / dr", "drcr", "type", "txn type", "debit/credit"}


def _norm_header(c) -> str:
    """'Withdrawal\\nAmt. (INR )' -> 'withdrawal amt.'"""
    s = re.sub(r"\s+", " ", str(c)).strip().lower()
    s = re.sub(r"\((inr|rs\.?|₹)\s*\)", "", s).strip()
    return s


def _find(cols: list[str], key: str) -> str | None:
    for c in cols:
        if _norm_header(c) in ALIASES[key]:
            return c
    for c in cols:
        h = _norm_header(c)
        if "balance" in h:
            continue
        if key == "amount" and any(k in h for k in ("withdrawal", "deposit", "debit", "credit")):
            continue
        if key == "date" and not re.search(r"\b(date|dt)\b", h):
            continue
        if any(k in h for k in KEYWORDS[key]):
            return c
    return None


def _to_number(series: pd.Series) -> pd.Series:
    """'₹ 1,23,456.00 Dr' -> -123456.0 ; '(500)' -> -500 ; '' -> NaN"""
    s = series.astype(str).str.replace(r"\s+", "", regex=True)
    neg = s.str.contains(r"^\(.*\)$|^-|dr\.?$", case=False, regex=True)
    num = pd.to_numeric(s.str.replace(r"[^0-9.]", "", regex=True), errors="coerce")
    return num.where(~neg, -num)


# ── shared normalisation ───────────────────────────────────────────────────────

def _normalise(raw: pd.DataFrame) -> pd.DataFrame:
    """Detect date/description/amount columns and return the canonical schema."""
    # Strip column names
    raw.columns = [str(c).strip() for c in raw.columns]
    cols = list(raw.columns)

    dcol = _find(cols, "date")
    desc = _find(cols, "description")
    if not dcol or not desc:
        raise ValueError(
            f"Could not find date/description columns.\n"
            f"Columns found: {cols}\n"
            f"Expected one of: {ALIASES['date']}  and  {ALIASES['description']}"
        )

    df = pd.DataFrame()
    dates = raw[dcol].astype(str).str.replace(r"\s+", " ", regex=True).str.strip()
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", UserWarning)
        df["date"] = pd.to_datetime(dates, dayfirst=True, errors="coerce", format="mixed")
    df["description"] = raw[desc].astype(str).str.replace(r"\s+", " ", regex=True).str.strip()

    deb  = _find(cols, "debit")
    cred = _find(cols, "credit")
    amt  = _find(cols, "amount")
    drcr = next((c for c in cols if _norm_header(c) in DRCR_ALIASES), None)

    if deb or cred:
        d      = _to_number(raw[deb]).abs().fillna(0) if deb else 0
        c      = _to_number(raw[cred]).abs().fillna(0) if cred else 0
        signed = c - d
    elif amt:
        signed = _to_number(raw[amt])
        if drcr:
            is_dr  = raw[drcr].astype(str).str.strip().str.lower().str.startswith(("dr", "d", "debit"))
            signed = signed.abs().where(~is_dr, -signed.abs())
    else:
        raise ValueError(
            "Need Debit/Credit columns or a signed Amount column.\n"
            f"Columns found: {cols}"
        )

    df["amount"]    = pd.Series(signed).abs().values
    df["direction"] = ["credit" if s > 0 else "debit" for s in pd.Series(signed).values]

    bad = df["date"].isna() | df["amount"].isna() | (df["amount"] == 0)
    df  = df[~bad].copy()

    df["txn_id"] = [
        hashlib.md5(f"{r.date}{r.description}{r.amount}".encode()).hexdigest()[:8]
        for r in df.itertuples()
    ]
    df = df.drop_duplicates("txn_id")
    return df[["txn_id", "date", "description", "amount", "direction"]].sort_values("date")


def _find_header_row(df: pd.DataFrame) -> pd.DataFrame:
    """
    Scan rows to find the actual header (useful for Excel/ODS/PDF files that
    have account metadata rows above the transaction table).
    Returns a new DataFrame with the detected header row applied.
    """
    date_kws  = set(ALIASES["date"])
    desc_kws  = set(ALIASES["description"])

    for i, row in df.iterrows():
        cells = [_norm_header(v) for v in row.values]
        if any(c in date_kws for c in cells) and any(c in desc_kws for c in cells):
            new_df = df.iloc[int(i) + 1:].copy()
            new_df.columns = [str(v).strip() for v in df.iloc[int(i)].values]
            new_df = new_df.reset_index(drop=True)
            return new_df

    return df  # no header row found — use as-is


# ── format-specific loaders ───────────────────────────────────────────────────

def _load_flat(path, sep=None) -> pd.DataFrame:
    """CSV / TSV / TXT with auto-detected or supplied separator."""
    if sep is None:
        # Sniff from first 4 KB
        with open(path, "r", encoding="utf-8", errors="replace") as fh:
            sample = fh.read(4096)
        counts = {s: sample.count(s) for s in [",", "\t", "|", ";"]}
        sep = max(counts, key=counts.get)

    raw = pd.read_csv(path, sep=sep, thousands=",", encoding="utf-8", encoding_errors="replace")
    return _normalise(raw)


def _load_excel(path) -> pd.DataFrame:
    """Excel .xlsx / .xls — tries every sheet, picks the first with valid data."""
    xl   = pd.ExcelFile(path)
    last_err = None
    for sheet in xl.sheet_names:
        try:
            # Read without assuming a header; we'll detect it ourselves
            raw = pd.read_excel(path, sheet_name=sheet, header=None, dtype=str)
            raw = _find_header_row(raw)
            return _normalise(raw)
        except Exception as exc:
            last_err = exc
            continue
    raise ValueError(f"No valid transaction sheet found in Excel file. Last error: {last_err}")


def _load_ods(path) -> pd.DataFrame:
    """OpenDocument Spreadsheet (.ods)."""
    raw = pd.read_excel(path, engine="odf", header=None, dtype=str)
    raw = _find_header_row(raw)
    return _normalise(raw)


def _load_pdf(path, password: str | None = None) -> pd.DataFrame:
    """PDF bank statement — table extraction via pdfplumber.

    Handles:
    - Standard (unprotected) PDFs
    - Password-protected PDFs (WPS, Acrobat, etc.) — pass the password
    - Multi-page statements (tables are merged across pages)
    - PDFs whose header row appears only on the first page
    """
    try:
        import pdfplumber
        from pdfminer.pdfdocument import PDFPasswordIncorrect, PDFEncryptionError
    except ImportError:
        raise ImportError("pdfplumber is required for PDF support: pip install pdfplumber")

    pw = password or ""

    try:
        pdf_obj = pdfplumber.open(path, password=pw)
    except (PDFPasswordIncorrect, PDFEncryptionError):
        raise PDFPasswordRequired(
            "This PDF is password-protected. Please enter the password and try again."
        )
    except Exception as exc:
        # Some versions surface the encryption error wrapped in a generic Exception
        msg = str(exc).lower()
        if any(k in msg for k in ("password", "encrypt", "decrypt", "not allowed", "incorrect")):
            raise PDFPasswordRequired(
                "This PDF is password-protected. Please enter the password and try again."
            )
        raise

    def _is_header(cells: list[str]) -> bool:
        return bool(_find(cells, "date") and _find(cells, "description"))

    def _collect(table_settings: dict | None) -> tuple[list | None, list[list]]:
        header: list | None = None
        rows:   list[list] = []
        for page in pdf_obj.pages:
            tables = page.extract_tables(table_settings) if table_settings else page.extract_tables()
            for table in tables or []:
                for row in table or []:
                    clean = [re.sub(r"\s+", " ", str(c)).strip() if c else "" for c in row]
                    if not any(clean):
                        continue
                    if _is_header(clean):
                        if header is None:
                            header = clean
                        continue          # header repeated on later pages
                    if header is None:
                        continue          # account details above the table
                    clean = (clean + [""] * len(header))[:len(header)]
                    # Narration wrapped onto its own row: no date, no amounts
                    di = header.index(_find(header, "description"))
                    dt = header.index(_find(header, "date"))
                    others = [v for j, v in enumerate(clean) if j not in (di, dt)]
                    if rows and not clean[dt] and clean[di] and not any(others):
                        rows[-1][di] = f"{rows[-1][di]} {clean[di]}".strip()
                        continue
                    rows.append(clean)
        return header, rows

    try:
        with pdf_obj:
            header, all_rows = _collect(None)       # ruled tables
            if not all_rows:                        # tables drawn without lines
                header, all_rows = _collect({"vertical_strategy": "text",
                                             "horizontal_strategy": "text"})

    except (PDFPasswordIncorrect, PDFEncryptionError):
        raise PDFPasswordRequired(
            "This PDF is password-protected. Please enter the password and try again."
        )
    except Exception as exc:
        msg = str(exc).lower()
        if any(k in msg for k in ("password", "encrypt", "decrypt", "not allowed", "incorrect")):
            raise PDFPasswordRequired(
                "This PDF is password-protected. Please enter the password and try again."
            )
        raise

    if not all_rows:
        raise ValueError(
            "No transaction table found in the PDF.\n"
            "• Check the PDF contains a formatted table (not a scanned image).\n"
            "• The table must have Date and Description columns.\n"
            "• If the PDF is image-based, convert it to a searchable PDF first."
        )

    df = _normalise(pd.DataFrame(all_rows, columns=header))
    if df.empty:
        raise ValueError(
            f"Found a table with columns {header} but no rows had a readable date and amount."
        )
    return df


# ── public entry points ────────────────────────────────────────────────────────

SUPPORTED_EXTENSIONS = {
    ".csv":  "CSV (comma-separated)",
    ".tsv":  "TSV (tab-separated)",
    ".txt":  "Text (auto-detected delimiter)",
    ".xlsx": "Excel 2007+ (.xlsx)",
    ".xls":  "Excel 97-2003 (.xls)",
    ".ods":  "OpenDocument Spreadsheet (.ods)",
    ".pdf":  "PDF bank statement",
}


def load_bank_csv(path) -> pd.DataFrame:
    """Legacy entry point — kept for CLI compatibility."""
    return _load_flat(path, sep=",")


def load_document(path, password: str | None = None) -> pd.DataFrame:
    """
    Universal loader: dispatch to the right parser based on file extension.
    Returns the canonical schema: txn_id, date, description, amount, direction.

    For password-protected PDFs, supply the password argument.
    Raises PDFPasswordRequired if the PDF is encrypted and no/wrong password given.
    """
    ext = Path(path).suffix.lower()
    if ext == ".csv":
        return _load_flat(path, sep=",")
    if ext == ".tsv":
        return _load_flat(path, sep="\t")
    if ext == ".txt":
        return _load_flat(path, sep=None)
    if ext in (".xlsx", ".xls"):
        return _load_excel(path)
    if ext == ".ods":
        return _load_ods(path)
    if ext == ".pdf":
        return _load_pdf(path, password=password)
    raise ValueError(
        f"Unsupported format '{ext}'. "
        f"Supported: {', '.join(SUPPORTED_EXTENSIONS)}"
    )


def save_store(df: pd.DataFrame, append=True):
    if append and STORE_CSV.exists():
        old = load_store()
        df  = pd.concat([old, df]).drop_duplicates("txn_id", keep="last")
    df.sort_values("date").to_csv(STORE_CSV, index=False)
    return df


def load_store() -> pd.DataFrame:
    if not STORE_CSV.exists():
        raise SystemExit("No transactions yet. Run:  python -m spendwise upload <file.csv>")
    df = pd.read_csv(STORE_CSV, parse_dates=["date"])
    return df


def expenses(df: pd.DataFrame) -> pd.DataFrame:
    """Debits only, with a month column."""
    e         = df[df["direction"] == "debit"].copy()
    e["month"] = e["date"].dt.to_period("M")
    return e


def monthly_by_category(df: pd.DataFrame) -> pd.DataFrame:
    e = expenses(df)
    return e.pivot_table(index="month", columns="category", values="amount", aggfunc="sum", fill_value=0)
