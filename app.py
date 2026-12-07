"""SpreadDesk paper-trading dashboard and market monitor."""
import asyncio
import base64
import json
import math
import os
import secrets
import sqlite3
import time
from contextlib import asynccontextmanager
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any

import aiohttp
import ccxt.async_support as ccxt
import uvicorn
from dotenv import load_dotenv
from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, ConfigDict, Field

BASE = Path(__file__).resolve().parent
load_dotenv(BASE / ".env")
E = os.getenv

EX_A, EX_B = E("EXCHANGE_A", "hyperliquid"), E("EXCHANGE_B", "binance")
SYMBOL_A, SYMBOL_B = E("SYMBOL_A", "BTC/USDC:USDC"), E("SYMBOL_B", "BTC/USDT:USDT")
PAPER = E("PAPER_MODE", "true").strip().lower() != "false"
HL_TESTNET = E("HL_TESTNET", "false").strip().lower() == "true"
TG_TOKEN, TG_CHAT = E("TELEGRAM_TOKEN", ""), E("TELEGRAM_CHAT_ID", "")
HOST = E("HOST", "127.0.0.1")
CLIENT_ACCESS_PASSWORD = E("CLIENT_ACCESS_PASSWORD", "")
DB_PATH = Path(E("DATABASE_PATH", str(BASE / "spreaddesk.sqlite3")))
CONTACTS_PATH = Path(E("CONTACTS_PATH", str(BASE / "contacts.jsonl")))

if HOST in ("0.0.0.0", "::") and not CLIENT_ACCESS_PASSWORD:
    raise RuntimeError("Set CLIENT_ACCESS_PASSWORD before binding the app publicly.")


def client_auth_header(password: str) -> str:
    credentials = base64.b64encode(f"client:{password}".encode("utf-8")).decode("ascii")
    return f"Basic {credentials}"


def is_client_authorized(authorization: str | None, password: str) -> bool:
    if not password:
        return True
    expected = client_auth_header(password)
    return secrets.compare_digest(authorization or "", expected)

config: dict[str, float | int] = {
    "volume": float(E("VOLUME", "0.01")),
    "min_gap_usd": float(E("MIN_GAP_USD", "5")),
    "fee_a_pct": float(E("FEE_A_PCT", "0.045")),
    "fee_b_pct": float(E("FEE_B_PCT", "0.05")),
    "max_trades_per_day": int(E("MAX_TRADES_PER_DAY", "50")),
    "max_daily_loss_usd": float(E("MAX_DAILY_LOSS_USD", "100")),
    "cooldown_seconds": float(E("COOLDOWN_SECONDS", "5")),
    "scan_interval": float(E("SCAN_INTERVAL", "1")),
}

state: dict[str, Any] = {
    "exchange_a": EX_A,
    "exchange_b": EX_B,
    "symbol_a": SYMBOL_A,
    "symbol_b": SYMBOL_B,
    "symbol": SYMBOL_A,
    "price_a": None,
    "price_b": None,
    "gap": None,
    "net_profit_estimate": None,
    "min_gap_usd": config["min_gap_usd"],
    "paper": PAPER,
    "running": False,
    "last_signal": None,
    "error": None,
    "trades_today": 0,
    "daily_pnl_estimate": 0.0,
    "exchange_status": {EX_A: "disconnected", EX_B: "disconnected"},
    "updated_at": None,
    "stop_reason": None,
}

bot_task: asyncio.Task | None = None
last_error_alert = 0.0


def db_connect() -> sqlite3.Connection:
    db = sqlite3.connect(DB_PATH, timeout=10)
    db.row_factory = sqlite3.Row
    return db


def init_db() -> None:
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    with db_connect() as db:
        db.execute(
            """CREATE TABLE IF NOT EXISTS trades (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                at TEXT NOT NULL,
                buy_exchange TEXT NOT NULL,
                sell_exchange TEXT NOT NULL,
                symbol TEXT NOT NULL,
                volume REAL NOT NULL,
                buy_price REAL NOT NULL,
                sell_price REAL NOT NULL,
                fees REAL NOT NULL,
                pnl_estimate REAL NOT NULL,
                mode TEXT NOT NULL,
                status TEXT NOT NULL
            )"""
        )
        db.execute(
            """CREATE TABLE IF NOT EXISTS settings (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL
            )"""
        )
        saved = db.execute("SELECT key, value FROM settings").fetchall()
    for row in saved:
        if row["key"] in config:
            config[row["key"]] = type(config[row["key"]])(json.loads(row["value"]))
    state["min_gap_usd"] = config["min_gap_usd"]


def get_trades(limit: int = 50) -> list[dict[str, Any]]:
    with db_connect() as db:
        rows = db.execute(
            "SELECT * FROM trades ORDER BY id DESC LIMIT ?", (limit,)
        ).fetchall()
    return [dict(row) for row in rows]


def daily_totals() -> tuple[int, float]:
    today = datetime.now(timezone.utc).date().isoformat()
    with db_connect() as db:
        row = db.execute(
            "SELECT COUNT(*) AS count, COALESCE(SUM(pnl_estimate), 0) AS pnl "
            "FROM trades WHERE substr(at, 1, 10) = ?",
            (today,),
        ).fetchone()
    return int(row["count"]), float(row["pnl"])


def persist_config() -> None:
    with db_connect() as db:
        db.executemany(
            "INSERT INTO settings(key, value) VALUES(?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            [(key, json.dumps(value)) for key, value in config.items()],
        )


def vwap(levels: list[list[float]], amount: float) -> float | None:
    remaining = amount
    total_cost = 0.0
    filled = 0.0
    for price, available in levels:
        take = min(remaining, float(available))
        total_cost += take * float(price)
        filled += take
        remaining -= take
        if remaining <= 1e-12:
            break
    if remaining > 1e-12 or filled <= 0:
        return None
    return total_cost / filled


def calculate_opportunity(
    asks_a: list[list[float]],
    bids_a: list[list[float]],
    asks_b: list[list[float]],
    bids_b: list[list[float]],
    amount: float,
    fee_a_pct: float,
    fee_b_pct: float,
) -> dict[str, float | str] | None:
    ask_a, bid_a = vwap(asks_a, amount), vwap(bids_a, amount)
    ask_b, bid_b = vwap(asks_b, amount), vwap(bids_b, amount)
    candidates: list[dict[str, float | str]] = []
    for buy_price, sell_price, buy_fee, sell_fee, buy_name, sell_name in (
        (ask_a, bid_b, fee_a_pct, fee_b_pct, "a", "b"),
        (ask_b, bid_a, fee_b_pct, fee_a_pct, "b", "a"),
    ):
        if buy_price is None or sell_price is None:
            continue
        fees = amount * (
            buy_price * buy_fee / 100 + sell_price * sell_fee / 100
        )
        pnl = amount * (sell_price - buy_price) - fees
        candidates.append(
            {
                "buy_price": buy_price,
                "sell_price": sell_price,
                "fees": fees,
                "pnl": pnl,
                "buy": buy_name,
                "sell": sell_name,
                "per_unit": pnl / amount,
            }
        )
    return max(candidates, key=lambda candidate: float(candidate["pnl"])) if candidates else None


async def send_alert(message: str) -> None:
    print(message)
    if not (TG_TOKEN and TG_CHAT):
        return
    try:
        timeout = aiohttp.ClientTimeout(total=8)
        async with aiohttp.ClientSession(timeout=timeout) as session:
            async with session.post(
                f"https://api.telegram.org/bot{TG_TOKEN}/sendMessage",
                json={"chat_id": TG_CHAT, "text": message},
            ) as response:
                response.raise_for_status()
    except (aiohttp.ClientError, asyncio.TimeoutError) as exc:
        print(f"Telegram alert failed: {exc}")


def make_exchange(name: str, prefix: str, symbol: str):
    cfg: dict[str, Any] = {"enableRateLimit": True}
    if ":" in symbol and name != "hyperliquid":
        cfg["options"] = {"defaultType": "swap"}
    exchange = getattr(ccxt, name)(cfg)
    if name == "hyperliquid" and HL_TESTNET:
        exchange.set_sandbox_mode(True)
    return exchange


def record_paper_trade(
    opportunity: dict[str, float | str], volume: float
) -> dict[str, Any]:
    buy_key, sell_key = str(opportunity["buy"]), str(opportunity["sell"])
    buy_name = EX_A if buy_key == "a" else EX_B
    sell_name = EX_B if sell_key == "b" else EX_A
    row = {
        "at": datetime.now(timezone.utc).isoformat(),
        "buy_exchange": buy_name,
        "sell_exchange": sell_name,
        "symbol": SYMBOL_A if buy_key == "a" else SYMBOL_B,
        "volume": volume,
        "buy_price": float(opportunity["buy_price"]),
        "sell_price": float(opportunity["sell_price"]),
        "fees": float(opportunity["fees"]),
        "pnl_estimate": float(opportunity["pnl"]),
        "mode": "PAPER",
        "status": "SIMULATED (estimate)",
    }
    with db_connect() as db:
        cursor = db.execute(
            """INSERT INTO trades(at, buy_exchange, sell_exchange, symbol,
               volume, buy_price, sell_price, fees, pnl_estimate, mode, status)
               VALUES(:at, :buy_exchange, :sell_exchange, :symbol, :volume,
               :buy_price, :sell_price, :fees, :pnl_estimate, :mode, :status)""",
            row,
        )
        row["id"] = cursor.lastrowid
    return row


async def report_error(message: str) -> None:
    global last_error_alert
    state["error"] = message[:300]
    print(f"Trading monitor error: {message}")
    now = time.time()
    if now - last_error_alert > 60:
        last_error_alert = now
        await send_alert(f"SpreadDesk error: {message[:250]}")


async def bot_loop() -> None:
    a = b = None
    last_trade = 0.0
    day = date.today()
    state["stop_reason"] = None
    try:
        a = make_exchange(EX_A, "A", SYMBOL_A)
        b = make_exchange(EX_B, "B", SYMBOL_B)
        while True:
            try:
                current_day = date.today()
                if current_day != day:
                    prior_pnl = state["daily_pnl_estimate"]
                    await send_alert(
                        f"SpreadDesk daily paper report: estimated P&L "
                        f"${prior_pnl:.2f}; trades {state['trades_today']}."
                    )
                    day = current_day
                    state["trades_today"], state["daily_pnl_estimate"] = daily_totals()

                books = await asyncio.gather(
                    a.fetch_order_book(SYMBOL_A, 20),
                    b.fetch_order_book(SYMBOL_B, 20),
                )
                book_a, book_b = books
                now_iso = datetime.now(timezone.utc).isoformat()
                state["exchange_status"] = {EX_A: "connected", EX_B: "connected"}
                state["updated_at"] = now_iso
                if not book_a["asks"] or not book_a["bids"] or not book_b["asks"] or not book_b["bids"]:
                    raise ValueError("An exchange returned an empty order book.")
                state["price_a"] = (
                    float(book_a["bids"][0][0]) + float(book_a["asks"][0][0])
                ) / 2
                state["price_b"] = (
                    float(book_b["bids"][0][0]) + float(book_b["asks"][0][0])
                ) / 2
                state["error"] = None

                opportunity = calculate_opportunity(
                    book_a["asks"],
                    book_a["bids"],
                    book_b["asks"],
                    book_b["bids"],
                    float(config["volume"]),
                    float(config["fee_a_pct"]),
                    float(config["fee_b_pct"]),
                )
                if opportunity is None:
                    state["gap"] = None
                    state["net_profit_estimate"] = None
                    await asyncio.sleep(float(config["scan_interval"]))
                    continue
                state["gap"] = float(opportunity["per_unit"])
                state["net_profit_estimate"] = float(opportunity["pnl"])
                state["trades_today"], state["daily_pnl_estimate"] = daily_totals()
                max_loss = float(config["max_daily_loss_usd"])
                if state["daily_pnl_estimate"] <= -max_loss:
                    state["stop_reason"] = "Maximum daily loss reached."
                    state["running"] = False
                    await send_alert(
                        f"SpreadDesk stopped: {state['stop_reason']} Estimated "
                        f"daily P&L ${state['daily_pnl_estimate']:.2f}."
                    )
                    return

                threshold = float(config["min_gap_usd"])
                ready = (
                    float(opportunity["per_unit"]) >= threshold
                    and time.time() - last_trade >= float(config["cooldown_seconds"])
                    and state["trades_today"] < int(config["max_trades_per_day"])
                )
                if ready:
                    last_trade = time.time()
                    trade = record_paper_trade(opportunity, float(config["volume"]))
                    state["trades_today"], state["daily_pnl_estimate"] = daily_totals()
                    state["last_signal"] = (
                        f"PAPER estimate: buy {trade['buy_exchange']} / "
                        f"sell {trade['sell_exchange']}, "
                        f"estimated net ${trade['pnl_estimate']:.2f}. "
                        "No exchange orders were placed."
                    )
                    await send_alert(
                        f"SpreadDesk paper trade estimate\n"
                        f"Buy {trade['buy_exchange']} / sell {trade['sell_exchange']}\n"
                        f"{trade['volume']} units; estimated net "
                        f"${trade['pnl_estimate']:.2f} after fees.\n"
                        "No exchange orders were placed."
                    )
                await asyncio.sleep(float(config["scan_interval"]))
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                state["exchange_status"] = {
                    EX_A: "error" if a.id in str(exc).lower() else "unknown",
                    EX_B: "error" if b.id in str(exc).lower() else "unknown",
                }
                await report_error(str(exc))
                await asyncio.sleep(3)
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        await report_error(str(exc))
    finally:
        state["running"] = False
        await asyncio.gather(
            *(exchange.close() for exchange in (a, b) if exchange is not None),
            return_exceptions=True,
        )


@asynccontextmanager
async def lifespan(_: FastAPI):
    global bot_task
    init_db()
    state["trades_today"], state["daily_pnl_estimate"] = daily_totals()
    yield
    if bot_task and not bot_task.done():
        bot_task.cancel()
        await asyncio.gather(bot_task, return_exceptions=True)


app = FastAPI(title="SpreadDesk", lifespan=lifespan)


@app.middleware("http")
async def protect_api(request, call_next):
    if (
        request.url.path.startswith("/api/")
        and request.url.path != "/api/health"
        and not is_client_authorized(
            request.headers.get("authorization"), CLIENT_ACCESS_PASSWORD
        )
    ):
        return JSONResponse(
            {"detail": "Client password required."},
            status_code=401,
            headers={"WWW-Authenticate": 'Basic realm="SpreadDesk"'},
        )
    return await call_next(request)


class Contact(BaseModel):
    name: str = Field(min_length=1, max_length=120)
    email: str = Field(min_length=3, max_length=254)
    exchanges: str = Field(default="", max_length=300)
    capital: str = Field(default="", max_length=100)


class ConfigUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    volume: float | None = Field(default=None, gt=0, le=1)
    min_gap_usd: float | None = Field(default=None, ge=0)
    max_trades_per_day: int | None = Field(default=None, ge=1, le=1000)
    max_daily_loss_usd: float | None = Field(default=None, gt=0, le=1_000_000)
    cooldown_seconds: float | None = Field(default=None, ge=1, le=3600)
    scan_interval: float | None = Field(default=None, ge=0.5, le=60)


@app.get("/api/health")
async def health():
    return {"ok": True, "running": state["running"], "mode": "paper-only"}


@app.get("/api/state")
async def get_state():
    state["trades_today"], state["daily_pnl_estimate"] = daily_totals()
    return {**state, "config": dict(config), "recent_trades": get_trades(20)}


@app.get("/api/trades")
async def trades():
    return get_trades()


@app.post("/api/start")
async def start_bot():
    global bot_task
    if not PAPER:
        raise HTTPException(
            status_code=409,
            detail="Live order execution is disabled. Set PAPER_MODE=true; this build is paper-trading only.",
        )
    if bot_task and not bot_task.done():
        return {"ok": True, "running": True}
    bot_task = asyncio.create_task(bot_loop())
    state["running"] = True
    state["stop_reason"] = None
    return {"ok": True, "running": True}


@app.post("/api/stop")
async def stop_bot():
    global bot_task
    if bot_task and not bot_task.done():
        bot_task.cancel()
        await asyncio.gather(bot_task, return_exceptions=True)
    state["running"] = False
    state["stop_reason"] = "Stopped by operator."
    return {"ok": True, "running": False}


@app.put("/api/config")
async def update_config(update: ConfigUpdate):
    changes = update.model_dump(exclude_unset=True, exclude_none=True)
    if not changes:
        raise HTTPException(status_code=400, detail="Provide at least one setting to update.")
    for key, value in changes.items():
        if isinstance(value, float) and not math.isfinite(value):
            raise HTTPException(status_code=422, detail=f"{key} must be finite.")
        config[key] = value
    persist_config()
    state["min_gap_usd"] = config["min_gap_usd"]
    return {"ok": True, "config": dict(config)}


@app.post("/api/contact")
async def contact(c: Contact):
    row = {**c.model_dump(), "at": datetime.now(timezone.utc).isoformat()}
    CONTACTS_PATH.parent.mkdir(parents=True, exist_ok=True)
    with open(CONTACTS_PATH, "a", encoding="utf-8") as file:
        file.write(json.dumps(row) + "\n")
    await send_alert(f"New access request: {c.name} ({c.email})")
    return {"ok": True}


@app.get("/")
async def index():
    return FileResponse(BASE / "static" / "index.html")


app.mount("/static", StaticFiles(directory=BASE / "static"), name="static")

if __name__ == "__main__":
    if not PAPER:
        raise SystemExit(
            "This build is paper-trading only. Set PAPER_MODE=true before starting."
        )
    init_db()
    print("Mode: PAPER ONLY (no real orders)  Open http://localhost:8000")
    uvicorn.run(app, host=HOST, port=int(E("PORT", "8000")))
