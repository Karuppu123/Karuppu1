import io
import logging
import os
import re
import time

import openpyxl
import requests
import yfinance as yf
from flask import Flask, jsonify, render_template, request

# Prevent yfinance from flooding Vercel logs with stderr warnings
logging.getLogger("yfinance").setLevel(logging.CRITICAL)

os.makedirs("/tmp/py-yfinance", exist_ok=True)
yf.set_tz_cache_location("/tmp/py-yfinance")

app = Flask(__name__)

SESSION = requests.Session()
SESSION.headers.update({
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
    ),
    "Accept": "text/csv,application/json,text/plain,*/*",
    "Referer": "https://nseindia.com",
})

PRICE_CACHE = {}
CACHE_TTL = 25
VALID_SYMBOL_RE = re.compile(r"^[A-Z0-9&-]{2,20}$")


@app.after_request
def add_cors_headers(response):
    response.headers["Access-Control-Allow-Origin"] = "*"
    response.headers["Access-Control-Allow-Headers"] = "Content-Type"
    response.headers["Access-Control-Allow-Methods"] = "GET, POST, OPTIONS"
    return response


def clean_symbol(raw):
    if not raw:
        return ""
    sym = str(raw).strip().upper()
    for suffix in (".NS", ".BO", "-EQ", "-SM", "-BE"):
        if sym.endswith(suffix):
            sym = sym[: -len(suffix)]
    return sym


def extract_from_yf_df(df, ticker, multi=True):
    try:
        sub = df[ticker] if multi else df
        sub = sub.dropna(subset=["Close"])
        if sub.empty:
            return None
        last_row = sub.iloc[-1]
        close_price = float(last_row["Close"])
        day_high = float(last_row["High"])
        day_low = float(last_row["Low"])
        prev_close = float(sub.iloc[-2]["Close"]) if len(sub) >= 2 else float(last_row["Open"])
        change = close_price - prev_close
        pct_change = (change / prev_close * 100.0) if prev_close else 0.0
        return {
            "price": round(close_price, 2),
            "high": round(day_high, 2),
            "low": round(day_low, 2),
            "change": round(change, 2),
            "pct_change": round(pct_change, 2),
            "status": "OK",
        }
    except Exception:
        return None


def download_batch_with_suffix(symbols, suffix):
    results = {}
    if not symbols:
        return results
    tickers = [f"{s}{suffix}" for s in symbols]
    try:
        df = yf.download(
            tickers=tickers,
            period="5d",
            interval="1d",
            group_by="ticker",
            progress=False,
            threads=True,
        )
        if df is None or df.empty:
            return results
        multi = len(tickers) > 1
        for sym, ticker in zip(symbols, tickers):
            parsed = extract_from_yf_df(df, ticker, multi=multi)
            if parsed:
                results[sym] = parsed
    except Exception:
        pass
    return results


def fetch_prices_for_symbols(symbols):
    now = time.time()
    output = {}
    to_fetch = []

    for sym in symbols:
        cached = PRICE_CACHE.get(sym)
        if cached and (now - cached["ts"] < CACHE_TTL):
            output[sym] = cached["data"]
        else:
            to_fetch.append(sym)

    if not to_fetch:
        return output

    # 1. Primary NSE (.NS)
    found_ns = download_batch_with_suffix(to_fetch, ".NS")
    missing_ns = [s for s in to_fetch if s not in found_ns]

    # 2. NSE SME (-SM.NS) and BSE (.BO) fallback
    found_sm = download_batch_with_suffix(missing_ns, "-SM.NS") if missing_ns else {}
    missing_sm = [s for s in missing_ns if s not in found_sm]
    found_bo = download_batch_with_suffix(missing_sm, ".BO") if missing_sm else {}

    merged = {**found_ns, **found_sm, **found_bo}

    for sym in to_fetch:
        if sym in merged:
            entry = {"symbol": sym, **merged[sym]}
        else:
            entry = {
                "symbol": sym,
                "price": None,
                "high": None,
                "low": None,
                "change": None,
                "pct_change": None,
                "status": "N/A",
            }
        PRICE_CACHE[sym] = {"ts": now, "data": entry}
        output[sym] = entry

    return output


@app.route("/")
def index():
    return render_template("index.html")


@app.route("/api/prices", methods=["POST", "OPTIONS"])
def api_prices():
    if request.method == "OPTIONS":
        return ("", 204)

    payload = request.get_json(silent=True) or {}
    raw_symbols = payload.get("symbols", [])
    cleaned = []
    seen = set()

    for item in raw_symbols:
        sym = clean_symbol(item)
        if sym and VALID_SYMBOL_RE.match(sym) and sym not in seen:
            seen.add(sym)
            cleaned.append(sym)

    if not cleaned:
        return jsonify({"stocks": []})

    data_map = fetch_prices_for_symbols(cleaned)
    ordered = [data_map[s] for s in cleaned if s in data_map]
    return jsonify({"stocks": ordered})


@app.route("/api/upload", methods=["POST", "OPTIONS"])
def api_upload():
    if request.method == "OPTIONS":
        return ("", 204)

    file = request.files.get("file")
    if not file:
        return jsonify({"error": "No file uploaded", "symbols": []}), 400

    filename = (file.filename or "").lower()
    raw_bytes = file.read()
    extracted = []
    seen = set()

    ignore_words = {
        "SYMBOL", "TICKER", "STOCK", "NAME", "COMPANY", "PRICE", "LTP",
        "HIGH", "LOW", "OPEN", "CLOSE", "VOLUME", "CHANGE", "DATE", "QTY",
        "QUANTITY", "AVG", "BUY", "SELL", "TOTAL", "VALUE", "SERIES", "EQ",
        "ISIN", "SR", "NO", "SNO", "MARKET", "CAP", "SECTOR", "INDUSTRY",
    }

    def add_candidate(val):
        sym = clean_symbol(val)
        if (
            sym
            and sym not in ignore_words
            and not sym.isdigit()
            and VALID_SYMBOL_RE.match(sym)
            and sym not in seen
        ):
            seen.add(sym)
            extracted.append(sym)

    try:
        if filename.endswith(".csv"):
            text = raw_bytes.decode("utf-8", errors="ignore")
            for line in text.splitlines():
                for cell in line.split(","):
                    add_candidate(cell)
        else:
            wb = openpyxl.load_workbook(io.BytesIO(raw_bytes), data_only=True, read_only=True)
            for sheet in wb.worksheets:
                for row in sheet.iter_rows(values_only=True):
                    for cell in row:
                        if isinstance(cell, str):
                            add_candidate(cell)
            wb.close()
    except Exception as exc:
        return jsonify({"error": f"Failed to parse file: {exc}", "symbols": []}), 400

    return jsonify({"symbols": extracted, "count": len(extracted)})


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", 5000)), debug=False)
          
