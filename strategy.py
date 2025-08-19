import hmac
import hashlib
import base64
import json
import time
import requests
import csv
import os
import logging
from logging.handlers import RotatingFileHandler
from datetime import datetime, timezone, timedelta

try:
    from zoneinfo import ZoneInfo
    IST = ZoneInfo("Asia/Kolkata")
except Exception:
    IST = timezone(timedelta(hours=5, minutes=30))


# Global trading parameters
PAIR = "B-BTC_USDT"
ORDER_TYPE = "market_order"
TOTAL_QUANTITY =1  #0.002 #1
LEVERAGE = 50 #50 

# In-memory journal counters for this run
TOTAL_TRADES = 0
TOTAL_PNL = 0.0
COMPLETED_SETS_FOR_SHEET = 0

try:
    from dotenv import load_dotenv, find_dotenv  
    loaded = load_dotenv(find_dotenv())
    if not loaded:
        load_dotenv(os.path.join(os.path.dirname(__file__), ".env"))
except Exception:
    pass
    
# Now that .env is loaded, read CoinDCX credentials
KEY = os.getenv("COINDCX_API_KEY", "").strip()
SECRET = os.getenv("COINDCX_API_SECRET", "").strip()
GCP_SERVICE_ACCOUNT_FILE = os.path.join(os.path.dirname(__file__), "coin_dcx_gcp_api_key.json")
SPREADSHEET_ID = os.getenv("GOOGLE_SHEETS_SPREADSHEET_ID", "").strip()
SHEET_NAME = os.getenv("GOOGLE_SHEETS_SHEET_NAME", "TradeJournal").strip() or "TradeJournal"

def _setup_logging():
    try:
        log_dir = os.path.dirname(__file__)
        log_path = os.path.join(log_dir, "strategy.log")
        logger = logging.getLogger()
        if logger.handlers:
            return
        logger.setLevel(logging.INFO)
        formatter = logging.Formatter("%(asctime)s %(levelname)s %(message)s")
        file_handler = RotatingFileHandler(log_path, maxBytes=5 * 1024 * 1024, backupCount=3)
        file_handler.setFormatter(formatter)
        stream_handler = logging.StreamHandler()
        stream_handler.setFormatter(formatter)
        logger.addHandler(file_handler)
        logger.addHandler(stream_handler)
        logging.info("Logging initialized; writing to %s", log_path)
    except Exception:
        pass

_setup_logging()

_g_sheets_service = None
_g_sheets_init_attempted = False
_g_sheets_init_error_logged = False
_g_sheets_initialized = False

# Whether to clear the target sheet and write header at start (default: true)
SHEETS_CLEAR_ON_START = os.getenv("GOOGLE_SHEETS_CLEAR_ON_START", "true").strip().lower() in ("1", "true", "yes", "y")

def _get_sheets_service():
    global _g_sheets_service, _g_sheets_init_attempted, _g_sheets_init_error_logged
    if _g_sheets_service is not None:
        return _g_sheets_service
    if _g_sheets_init_attempted:
        return None
    _g_sheets_init_attempted = True
    try:
        if not SPREADSHEET_ID:
            if not _g_sheets_init_error_logged:
                print("Google Sheets disabled: set GOOGLE_SHEETS_SPREADSHEET_ID.", flush=True)
                _g_sheets_init_error_logged = True
            return None
        if not os.path.exists(GCP_SERVICE_ACCOUNT_FILE):
            if not _g_sheets_init_error_logged:
                print(f"Google Sheets disabled: service account file not found at {GCP_SERVICE_ACCOUNT_FILE}.", flush=True)
                _g_sheets_init_error_logged = True
            return None
        from google.oauth2.service_account import Credentials  # type: ignore
        from googleapiclient.discovery import build  # type: ignore
        scopes = ["https://www.googleapis.com/auth/spreadsheets"]
        creds = Credentials.from_service_account_file(GCP_SERVICE_ACCOUNT_FILE, scopes=scopes)
        _g_sheets_service = build("sheets", "v4", credentials=creds)
        _initialize_sheet(_g_sheets_service)
        return _g_sheets_service
    except Exception as e:
        if not _g_sheets_init_error_logged:
            print(f"Google Sheets disabled: {e}", flush=True)
            _g_sheets_init_error_logged = True
        return None

def _initialize_sheet(service):
    global _g_sheets_initialized
    if _g_sheets_initialized:
        return
    try:
        header = ["Timestamp", "Action", "Price", "Quantity", "PnL", "Total Trades", "Total PnL"]
        if SHEETS_CLEAR_ON_START:
            # Clear entire used range (safe wide range)
            service.spreadsheets().values().clear(
                spreadsheetId=SPREADSHEET_ID,
                range=f"{SHEET_NAME}!A:Z",
                body={},
            ).execute()
        # Write header to A1:G1
        body = {"values": [header]}
        service.spreadsheets().values().update(
            spreadsheetId=SPREADSHEET_ID,
            range=f"{SHEET_NAME}!A1:G1",
            valueInputOption="USER_ENTERED",
            body=body,
        ).execute()
        _g_sheets_initialized = True
    except Exception:
        # Silent; do not block trading
        pass

def append_trade_row_to_sheet(ts, action, price_str, quantity_str, pnl_str, running_trades_str, running_pnl_str):
    try:
        service = _get_sheets_service()
        if service is None:
            return
        body = {
            "values": [[
                ts,
                action,
                price_str,
                quantity_str,
                pnl_str,
                running_trades_str,
                running_pnl_str,
            ]]
        }
        # Append to the end of the sheet
        service.spreadsheets().values().append(
            spreadsheetId=SPREADSHEET_ID,
            range=f"{SHEET_NAME}!A2:G",
            valueInputOption="USER_ENTERED",
            insertDataOption="INSERT_ROWS",
            body=body,
        ).execute()
    except Exception:
        # Silent fail to avoid breaking trading loop
        pass

def place_order(side):
    # Convert secret to bytes
    secret_bytes = bytes(SECRET, encoding='utf-8')
    
    # Generate timestamp
    timeStamp = int(round(time.time() * 1000))
    
    # Create request body
    body = {
        "timestamp": timeStamp,
        "order": {
            "side": side,
            "pair": PAIR,
            "order_type": ORDER_TYPE,
            "total_quantity": TOTAL_QUANTITY,
            "leverage": LEVERAGE,
        }
    }
    
    # Convert to JSON string
    json_body = json.dumps(body, separators=(',', ':'))
    
    # Generate signature
    signature = hmac.new(secret_bytes, json_body.encode(), hashlib.sha256).hexdigest()
    
    # API endpoint
    url = "https://api.coindcx.com/exchange/v1/derivatives/futures/orders/create"
    
    # Headers
    headers = {
        'Content-Type': 'application/json',
        'X-AUTH-APIKEY': KEY,
        'X-AUTH-SIGNATURE': signature
    }
    
    # Make the request
    try:
        response = requests.post(url, data=json_body, headers=headers)
        return response.json()
    except requests.exceptions.RequestException as e:
        return {"error": f"Request failed: {str(e)}"}

def log_trade_to_csv(side, position, ask_total, bid_total, imbalance, result):
    file_path = os.path.join(os.path.dirname(__file__), "trades.csv")
    file_exists = os.path.isfile(file_path)

    # Best-effort extraction of identifiers/status
    order_id = None
    if isinstance(result, dict):
        order_id = (
            result.get("order_id")
            or result.get("id")
            or (result.get("data") or {}).get("order_id")
            or (result.get("data") or {}).get("id")
        )
        status = "error" if "error" in result else "ok"
    else:
        status = "unknown"

    row = {
        "timestamp": datetime.now(IST).isoformat(),
        "pair": PAIR,
        "side": side,
        "position": position,
        "order_type": ORDER_TYPE,
        "total_quantity": TOTAL_QUANTITY,
        "leverage": LEVERAGE,
        "ask_total": f"{ask_total:.8f}",
        "bid_total": f"{bid_total:.8f}",
        "imbalance": f"{imbalance:.8f}",
        "order_id": order_id or "",
        "status": status,
        "raw_response": json.dumps(result, separators=(",", ":"), ensure_ascii=False),
    }

    fieldnames = [
        "timestamp",
        "pair",
        "side",
        "position",
        "order_type",
        "total_quantity",
        "leverage",
        "ask_total",
        "bid_total",
        "imbalance",
        "order_id",
        "status",
        "raw_response",
    ]

    with open(file_path, mode="a", newline="") as csvfile:
        writer = csv.DictWriter(csvfile, fieldnames=fieldnames)
        if not file_exists:
            writer.writeheader()
        writer.writerow(row)

def ensure_trade_journal_header(file_path):
    try:
        if not os.path.exists(file_path) or os.path.getsize(file_path) == 0:
            with open(file_path, mode="a") as f:
                f.write("=== TRADE JOURNAL ===\n")
                f.write("Timestamp | Action | Price | Quantity | PnL | Total Trades | Total PnL\n")
                f.write("------------------------------------------------------------\n")
    except Exception:
        pass

def write_trade_journal_entry(action, price, quantity, pnl, running_trades, running_pnl):
    file_path = os.path.join(os.path.dirname(__file__), "trade_journal.txt")
    ensure_trade_journal_header(file_path)
    ts = datetime.now(IST).strftime("%Y-%m-%d %H:%M:%S")
    price_str = f"{float(price):.4f}" if isinstance(price, (int, float)) else (str(price) if price is not None else "0.0000")
    line = (
        f"{ts} | {action} | Price: {price_str} | Qty: {quantity:.3f} | "
        f"PnL: {pnl:.4f} | Total Trades: {running_trades} | Total PnL: {running_pnl:.4f}\n"
    )
    try:
        with open(file_path, mode="a") as f:
            f.write(line)
            if action == "CLOSE_LONG" or action == "CLOSE_SHORT":
                f.write("\n")
    except Exception:
        pass

    # Also append to Google Sheets (best-effort)
    try:
        global COMPLETED_SETS_FOR_SHEET
        append_trade_row_to_sheet(
            ts,
            action,
            price_str,
            f"{quantity:.3f}",
            f"{pnl:.4f}",
            str(running_trades),
            f"{running_pnl:.4f}",
        )
        if action == "CLOSE_LONG" or action == "CLOSE_SHORT":
            # Simple visible separator row with incrementing set counter
            COMPLETED_SETS_FOR_SHEET += 1
            append_trade_row_to_sheet("", f"{COMPLETED_SETS_FOR_SHEET} set complete", "", "", "", "", "")
    except Exception:
        pass

def extract_trade_price(result):
    try:
        if isinstance(result, list) and result and isinstance(result[0], dict):
            obj = result[0]
            price_val = obj.get("avg_price") or obj.get("price")
            return float(price_val) if price_val is not None else None
        if isinstance(result, dict):
            data = result.get("data") if isinstance(result.get("data"), dict) else None
            price_val = (
                result.get("avg_price")
                or result.get("price")
                or (data or {}).get("avg_price")
                or (data or {}).get("price")
            )
            return float(price_val) if price_val is not None else None
    except Exception:
        return None
    return None

def get_best_prices(orderbook_data):
    try:
        bid_prices = [float(p) for p in orderbook_data.get("bids", {}).keys()]
        ask_prices = [float(p) for p in orderbook_data.get("asks", {}).keys()]
        best_bid = max(bid_prices) if bid_prices else None
        best_ask = min(ask_prices) if ask_prices else None
        return best_bid, best_ask
    except Exception:
        return None, None

def get_orderbook(instrument_name):
    url = f"https://public.coindcx.com/market_data/v3/orderbook/{instrument_name}/50"
    response = requests.get(url)
    return response.json()

def get_ask_bid_totals(orderbook_data):
    ask_total = sum(float(quantity) for quantity in orderbook_data['asks'].values())
    bid_total = sum(float(quantity) for quantity in orderbook_data['bids'].values())
    return ask_total, bid_total

def trading_strategy():
    global TOTAL_TRADES, TOTAL_PNL
    current_position = None
    entry_price = None
    
    while True:
        orderbook = get_orderbook("B-BTC_USDT-futures")
        ask_total, bid_total = get_ask_bid_totals(orderbook)
        imbalance = bid_total - ask_total

        # Always print the core calculations
        logging.info("Ask total: %.4f, Bid total: %.4f, Diff (Bid-Ask): %.4f", ask_total, bid_total, imbalance)
        
        best_bid, best_ask = get_best_prices(orderbook)

        if ask_total > bid_total and current_position != "short":
            # Flip or open SHORT
            side = "sell"
            result = place_order(side)
            trade_price = extract_trade_price(result)
            if trade_price is None:
                trade_price = best_bid if best_bid is not None else best_ask

            # If we were in LONG, close it
            if current_position == "long" and entry_price is not None and trade_price is not None:
                pnl = (trade_price - entry_price) * float(TOTAL_QUANTITY)
                TOTAL_PNL += pnl
                TOTAL_TRADES += 1
                write_trade_journal_entry("CLOSE_LONG", trade_price, float(TOTAL_QUANTITY), pnl, TOTAL_TRADES, TOTAL_PNL)

            # Now open SHORT
            current_position = "short"
            entry_price = trade_price
            logging.info("Opened SHORT - Ask: %.4f > Bid: %.4f", ask_total, bid_total)
            TOTAL_TRADES += 1
            write_trade_journal_entry("OPEN_SHORT", trade_price, float(TOTAL_QUANTITY), 0.0, TOTAL_TRADES, TOTAL_PNL)
            log_trade_to_csv("sell", current_position, ask_total, bid_total, imbalance, result)
            
        elif bid_total > ask_total and current_position != "long":
            # Flip or open LONG
            side = "buy"
            result = place_order(side)
            trade_price = extract_trade_price(result)
            if trade_price is None:
                trade_price = best_ask if best_ask is not None else best_bid

            # If we were in SHORT, close it
            if current_position == "short" and entry_price is not None and trade_price is not None:
                pnl = (entry_price - trade_price) * float(TOTAL_QUANTITY)
                TOTAL_PNL += pnl
                TOTAL_TRADES += 1
                write_trade_journal_entry("CLOSE_SHORT", trade_price, float(TOTAL_QUANTITY), pnl, TOTAL_TRADES, TOTAL_PNL)

            # Now open LONG
            current_position = "long"
            entry_price = trade_price
            logging.info("Opened LONG - Bid: %.4f > Ask: %.4f", bid_total, ask_total)
            TOTAL_TRADES += 1
            write_trade_journal_entry("OPEN_LONG", trade_price, float(TOTAL_QUANTITY), 0.0, TOTAL_TRADES, TOTAL_PNL)
            log_trade_to_csv("buy", current_position, ask_total, bid_total, imbalance, result)
        
        time.sleep(0.1)

# Start trading
trading_strategy()
