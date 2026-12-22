import asyncio
import json
import logging
import os
from contextlib import asynccontextmanager, suppress
from functools import lru_cache
from hashlib import sha256
from io import StringIO
from pathlib import Path
from time import monotonic, time as clock
from urllib.request import Request, urlopen
from datetime import datetime, time, timedelta
from threading import BoundedSemaphore
from zoneinfo import ZoneInfo
from typing import Literal
from dataclasses import dataclass, field

import firebase_admin
import pandas as pd
import stripe
import yfinance as yf
from fastapi import Depends, FastAPI, HTTPException, Request as IncomingRequest, Response
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import StreamingResponse
from fastapi.middleware.cors import CORSMiddleware
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from firebase_admin import auth, credentials
from pydantic import BaseModel, Field

from model import analyze_history, daily_chart
from diamond import forecast, clean, stock_trend, holding_plan, select_candidates
from diamond_guard import filtered_regime
from amber_model.strategy import scan as amber_strategy, wig20_basket
from refresh_ftse100 import refresh_members, latest_members

firebase_app = firebase_admin.initialize_app(
    credentials.Certificate(os.environ["FIREBASE_ADMIN_FILE"]),
    {"projectId": os.environ["FIREBASE_PROJECT_ID"]},
)

stripe_client = stripe.StripeClient(os.environ["STRIPE_SECRET_KEY"], max_network_retries=0)
allowed_prices = frozenset(filter(None, (item.strip() for item in os.environ["BASIC_PRICE_IDS"].split(","))))
if not allowed_prices or any(not item.startswith("price_") for item in allowed_prices):
    raise RuntimeError("Set BASIC_PRICE_IDS to the Basic Stripe price identifiers.")

basic_three_day_prices = frozenset({
    "price_1UkIeXJ4fqnNjw0FxQjafCJX",
    "price_1UkRB3J4fqnNjw0FCaa6FsnF",
})
allowed_prices |= basic_three_day_prices
forex_price = "price_1RwgJMJ4fqnNjw0FyDI9GsiC"
forex_members = (
    ("EURUSD=X", "EUR/USD"), ("JPY=X", "USD/JPY"), ("GBPUSD=X", "GBP/USD"),
    ("AUDUSD=X", "AUD/USD"), ("CHF=X", "USD/CHF"), ("NZDUSD=X", "NZD/USD"),
    ("CAD=X", "USD/CAD"),
)
premium_three_day_price = os.getenv("PREMIUM_THREE_DAY_PRICE_ID", "").strip()
upgrade_configuration = os.getenv("STRIPE_UPGRADE_PORTAL_CONFIGURATION", "").strip()
web_origins = [origin.strip() for origin in os.environ["FOXOROX_WEB_ORIGIN"].split(",")]
portal_key = os.getenv("STRIPE_PORTAL_SECRET_KEY")
portal_client = stripe.StripeClient(portal_key, max_network_retries=0) if portal_key else stripe_client


def provision_upgrade_portal(product):
    if not portal_key or not premium_three_day_price:
        raise RuntimeError("Missing Stripe portal provisioning settings.")
    configuration = portal_client.v1.billing_portal.configurations.create(
        {
            "metadata": {"foxorox_flow": "basic-to-premium-three-day"},
            "features": {
                "payment_method_update": {"enabled": True},
                "subscription_update": {
                    "enabled": True,
                    "default_allowed_updates": ["price"],
                    "proration_behavior": "always_invoice",
                    "products": [{"product": product, "prices": [premium_three_day_price]}],
                },
            },
        },
        options={"idempotency_key": f"foxorox-three-day-upgrade-v2-{premium_three_day_price}"},
    )
    logging.getLogger("uvicorn.error").info("Foxorox portal configuration: %s", configuration.id)
    return configuration.id


portal_product = os.getenv("STRIPE_UPGRADE_PROVISION_PRODUCT", "").strip()
if portal_product and not upgrade_configuration:
    try:
        upgrade_configuration = provision_upgrade_portal(portal_product)
    except stripe.StripeError as exc:
        logging.getLogger("uvicorn.error").error(
            "Foxorox portal provisioning failed: %s (%s)", type(exc).__name__, exc.code
        )


# Current Global checkout prices and the legacy Premium desktop entitlements.
premium_prices = frozenset({
    "price_1UkQPwJ4fqnNjw0F5zZQpq7I",
    "price_1UkRBPJ4fqnNjw0FktQow9w2",
    "price_1Ria0DJ4fqnNjw0Fiy21BPEq",
    "price_1Ria1PJ4fqnNjw0FxoFy0z6Q",
    "price_1RY0pYQvveS6IpXvhyJQEk4Y",
    "price_1RY0cLQvveS6IpXvdkA3BN2D",
}) | ({premium_three_day_price} if premium_three_day_price else set())
premium_constituents = json.loads(
    Path(__file__).with_name("premium_constituents.json").read_text(encoding="utf-8")
)
ftse_members = latest_members()
premium_market_hours = {
    "forex": (ZoneInfo("Europe/London"), time(0)),
    "dax40": (ZoneInfo("Europe/Berlin"), time(17, 45)),
    "wig20": (ZoneInfo("Europe/Warsaw"), time(17, 30)),
    "cac40": (ZoneInfo("Europe/Paris"), time(17, 45)),
    "ftse100": (ZoneInfo("Europe/London"), time(16, 45)),
    "nikkei225": (ZoneInfo("Asia/Tokyo"), time(15, 45)),
}

async def refresh_ftse_loop():
    global ftse_members
    while True:
        try:
            ftse_members = await run_in_threadpool(refresh_members)
        except Exception:
            logging.getLogger("uvicorn.error").exception("Keeping last complete FTSE 100 list")
        await asyncio.sleep(86400)


@asynccontextmanager
async def lifespan(app):
    task = asyncio.create_task(refresh_ftse_loop())
    try:
        yield
    finally:
        task.cancel()
        with suppress(asyncio.CancelledError):
            await task


app = FastAPI(title="Foxorox Analyzer", lifespan=lifespan)
app.add_middleware(
    CORSMiddleware,
    allow_origins=web_origins,
    allow_methods=["POST", "GET"],
    allow_headers=["Authorization", "Content-Type"],
)
bearer = HTTPBearer()
compute_slots = BoundedSemaphore(1)
logger = logging.getLogger(__name__)
market_timezone = ZoneInfo("America/New_York")
daily_data_cutoff = time(16, 15)
max_cached_scans = 4


@dataclass
class IndexScan:
    lines: list[str] = field(default_factory=list)
    updated: asyncio.Event = field(default_factory=asyncio.Event)
    task: asyncio.Task | None = None
    expires_at: float = 0

    def append(self, line: str):
        self.lines.append(line)
        self.updated.set()
        self.updated = asyncio.Event()


index_scans: dict[tuple, IndexScan] = {}

# First release uses a curated set of US stocks.
symbols = {
    "AAPL", "AMD", "AMZN", "AVGO", "GOOGL", "META", "MSFT", "NFLX", "NVDA", "TSLA",
    "ADBE", "COST", "HCA", "JPM", "XOM",
}


class ModelSettings(BaseModel):
    direction: Literal["bullish", "bearish"] = "bullish"
    threshold: float = Field(default=1, gt=0, le=30)
    iterations: int = Field(default=100, ge=10, le=300)
    depth: int = Field(default=6, ge=2, le=8)
    learning_rate: float = Field(default=0.08, gt=0, le=0.5)


class AnalysisRequest(ModelSettings):
    symbol: str


class IndexRequest(ModelSettings):
    index: Literal["sp500", "nasdaq100", "dax40", "wig20", "cac40", "ftse100", "nikkei225", "forex"]


index_sources = {
    "sp500": ("List_of_S%26P_500_companies", "Symbol", "Security", 480),
    "nasdaq100": ("List_of_NASDAQ-100_companies", "Ticker", "Company", 95),
}


@lru_cache(maxsize=4)
def index_members(index, day):
    if index == "forex":
        return forex_members
    if index in premium_constituents:
        return tuple((symbol, name) for name, symbol in premium_constituents[index].items())
    page, symbol_column, name_column, minimum = index_sources[index]
    request = Request(f"https://en.wikipedia.org/wiki/{page}", headers={"User-Agent": "Foxorox Market Analyzer (https://foxorox.com)"})
    with urlopen(request, timeout=12) as response:
        tables = pd.read_html(StringIO(response.read().decode("utf-8")), match=symbol_column)
    for table in tables:
        if symbol_column not in table or name_column not in table:
            continue
        members = {}
        for symbol, name in table[[symbol_column, name_column]].dropna().itertuples(index=False, name=None):
            members[str(symbol).strip().replace(".", "-")] = str(name).strip()
        if len(members) >= minimum:
            return tuple(members.items())
    raise ValueError("Incomplete index membership list.")


def verified_user(credential: HTTPAuthorizationCredentials = Depends(bearer)):
    try:
        user = auth.verify_id_token(credential.credentials, app=firebase_app)
    except (ValueError, auth.InvalidIdTokenError):
        raise HTTPException(401, "Please sign in again.")
    if not user.get("email_verified") or not user.get("email"):
        raise HTTPException(403, "A verified email is required.")

    return user


def verified_email(user: dict = Depends(verified_user)):
    return user["email"]


# SHA-256 of the Firebase UID for the owner’s Premium test account.
OWNER_TEST_UID_HASH = "b8473e18b74feb130dcf8b8bb5b88b1b5da17edffb2bd07842e8e8307dd67b1d"


def has_owner_test_access(user: dict) -> bool:
    uid = user.get("uid", "")
    return bool(uid) and sha256(uid.encode("utf-8")).hexdigest() == OWNER_TEST_UID_HASH


def active_subscriptions(email):
    customers = stripe_client.v1.customers.list({"email": email, "limit": 20})
    for customer in customers.auto_paging_iter():
        subscriptions = stripe_client.v1.subscriptions.list(
            {"customer": customer.id, "status": "active", "limit": 20}
        )
        for subscription in subscriptions.auto_paging_iter():
            yield customer.id, subscription


DIAMOND_KEY = "foxorox_diamond_monthly_v1"
DIAMOND_ENTITLEMENT = "diamond_entitlement"
AMBER_ENTITLEMENT = "amber_aggressive_entitlement"
AMBER_KEY = "foxorox_amber_aggressive_monthly_v1"

def is_amber_price(price):
    recurring = price.get("recurring") or {}
    return (price.get("lookup_key") == AMBER_KEY and price.get("currency") == "usd"
            and price.get("unit_amount") == 79900 and recurring.get("interval") == "month"
            and recurring.get("interval_count") == 1)

def has_amber_grant(user):
    # Existing verified owner test account, and optionally a single separately configured verified email.
    email_hash = os.getenv("AMBER_OWNER_EMAIL_SHA256", "").strip()
    email = user.get("email", "").lower().strip()
    return has_owner_test_access(user) or bool(email and email_hash and sha256(email.encode()).hexdigest() == email_hash)


def is_diamond_price(price):
    recurring = price.get("recurring") or {}
    return (price.get("lookup_key") == DIAMOND_KEY and price.get("currency") == "usd"
            and price.get("unit_amount") == 100000 and recurring.get("interval") == "month"
            and recurring.get("interval_count") == 1)

def active_price_ids(email):
    try:
        prices = set()
        for _, subscription in active_subscriptions(email):
            for item in subscription["items"].data:
                prices.add(item.price.id)
                if is_diamond_price(item.price):
                    prices.add(DIAMOND_ENTITLEMENT)
                if is_amber_price(item.price):
                    prices.add(AMBER_ENTITLEMENT)
        return prices
    except stripe.StripeError:
        raise HTTPException(503, "Subscription check unavailable. Try again.")


def account_price_ids(email, has_test_access):
    try:
        return active_price_ids(email)
    except HTTPException as error:
        if has_test_access and error.status_code == 503:
            return set()
        raise


def analyzer_plan(user: dict = Depends(verified_user)):
    has_test_access = has_owner_test_access(user)
    prices = account_price_ids(user["email"], has_test_access or has_amber_grant(user))
    plans = {"premium", "diamond"} if has_test_access else set()
    if DIAMOND_ENTITLEMENT in prices:
        plans.update({"premium", "diamond"})
    if has_amber_grant(user) or AMBER_ENTITLEMENT in prices:
        plans.add("amber")
    if prices & premium_prices:
        plans.add("premium")
    if prices & allowed_prices:
        plans.add("basic")
    if forex_price in prices:
        plans.add("forex")
    if plans:
        return plans
    raise HTTPException(403, "An active Foxorox subscription is required.")


@app.get("/my-plans")
def my_plans(response: Response, user: dict = Depends(verified_user)):
    response.headers["Cache-Control"] = "private, no-store"
    has_test_access = has_owner_test_access(user)
    prices = account_price_ids(user["email"], has_test_access or has_amber_grant(user))
    labels = [
        ("Basic 3-Day", basic_three_day_prices),
        ("Basic Monthly", {"price_1RiZxFJ4fqnNjw0F5z3SCLsX"}),
        ("Basic Yearly", {"price_1RiZz3J4fqnNjw0FDoBDFnUb"}),
        ("Premium 3-Day", {"price_1UkQPwJ4fqnNjw0F5zZQpq7I", "price_1UkRBPJ4fqnNjw0FktQow9w2"}),
        ("Global Monthly", {"price_1Ria0DJ4fqnNjw0Fiy21BPEq"}),
        ("Global Yearly", {"price_1Ria1PJ4fqnNjw0FxoFy0z6Q"}),
        ("Forex Monthly", {forex_price}),
        ("Diamond Monthly", {DIAMOND_ENTITLEMENT}),
        ("Amber Aggressive Monthly", {AMBER_ENTITLEMENT}),
    ]
    listed_prices = set().union(*(ids for _, ids in labels))
    if prices & (allowed_prices - listed_prices):
        labels.append(("Basic", allowed_prices - listed_prices))
    if prices & (premium_prices - listed_prices):
        labels.append(("Premium (Global)", premium_prices - listed_prices))
    plans = [label for label, ids in labels if prices & ids]
    if has_test_access:
        plans.append("Admin Test Access")
        plans.append("Diamond (Admin Access)")
    if has_amber_grant(user):
        plans.append("Amber Aggressive (Admin Access)")
    return {"plans": plans, "diamond": has_test_access or DIAMOND_ENTITLEMENT in prices,
            "amber": has_amber_grant(user) or AMBER_ENTITLEMENT in prices,
            "standard": bool(has_test_access or DIAMOND_ENTITLEMENT in prices or prices & (allowed_prices | premium_prices | {forex_price}))}


@app.post("/upgrade-plan")
def upgrade_plan(request: IncomingRequest, email: str = Depends(verified_email)):
    origin = request.headers.get("origin")
    if origin not in web_origins:
        raise HTTPException(403, "Open the upgrade from the Foxorox dashboard.")
    if not premium_three_day_price or not upgrade_configuration:
        raise HTTPException(503, "Plan upgrades are not available yet.")

    try:
        eligible = []
        for customer, subscription in active_subscriptions(email):
            items = subscription["items"].data
            if any(item.price.id in premium_prices for item in items):
                raise HTTPException(409, "Your account already has an active Premium plan.")
            if len(items) == 1 and items[0].price.id in basic_three_day_prices:
                eligible.append((customer, subscription.id, items[0]))
        if len(eligible) != 1:
            raise HTTPException(409, "An account with exactly one active Basic 3-Day subscription is required.")

        customer, subscription, item = eligible[0]
        dashboard = f"{origin}/dashboard#analyze"
        session = portal_client.v1.billing_portal.sessions.create({
            "customer": customer,
            "configuration": upgrade_configuration,
            "return_url": dashboard,
            "flow_data": {
                "type": "subscription_update_confirm",
                "after_completion": {"type": "redirect", "redirect": {"return_url": dashboard}},
                "subscription_update_confirm": {
                    "subscription": subscription,
                    "items": [{"id": item.id, "price": premium_three_day_price, "quantity": item.quantity or 1}],
                },
            },
        })
        return {"url": session.url}
    except stripe.StripeError:
        logger.exception("Could not create Stripe upgrade session")
        raise HTTPException(503, "Could not open Stripe to change your plan. Try again.")


@app.get("/health")
def health():
    return {"ok": True, "diamondVersion": "2.1", "amberVersion": "1.2-aggressive"}


def analyze_symbol(symbol, inputs):
    index = getattr(inputs, "index", None)
    timezone, cutoff = premium_market_hours.get(index, (market_timezone, daily_data_cutoff))
    now = datetime.now(timezone)
    period_days = 365 if index == "forex" else 300
    ticker = yf.Ticker(symbol)
    try:
        history = ticker.history(
            start=now.date() - timedelta(days=period_days),
            end=now.date() + timedelta(days=1),
            interval="1d", timeout=12, raise_errors=True,
        )
    except Exception:
        raise HTTPException(503, "Market data unavailable. Try again.")
    if history.empty:
        raise HTTPException(422, "No market data for this symbol.")
    market_date = now.astimezone(history.index.tz).date() if history.index.tz else now.date()
    history = history[history.index.date <= market_date]
    session_is_open = index == "forex" or now.time() < cutoff
    opening_time = time(9, 30) if index in {None, "sp500", "nasdaq100"} else time(9)
    if index == "ftse100":
        opening_time = time(8)
    latest_daily = history.index.max().date() if not history.empty else None
    expected_date = market_data_version(now, cutoff)
    should_refresh_today = session_is_open and now.weekday() < 5 and (
        index == "forex" or now.time() >= opening_time
    )
    if should_refresh_today or latest_daily is None or latest_daily < expected_date:
        try:
            intraday = ticker.history(period="5d", interval="5m", timeout=8, raise_errors=True)
            if history.index.tz and intraday.index.tz:
                intraday = intraday.tz_convert(history.index.tz)
            intraday = intraday.sort_index()[["Open", "High", "Low", "Close", "Volume"]].dropna()
            if not intraday.empty:
                missing_dates = intraday.index.date <= market_date
                if latest_daily is not None:
                    missing_dates &= intraday.index.date > latest_daily
                intraday = intraday[missing_dates | (
                    should_refresh_today & (intraday.index.date == market_date)
                )]
                if not intraday.empty:
                    restored = intraday.groupby(intraday.index.normalize()).agg({
                        "Open": "first", "High": "max", "Low": "min",
                        "Close": "last", "Volume": "sum",
                    })
                    history = pd.concat([history[~history.index.isin(restored.index)], restored])
        except Exception:
            logger.info("Intraday market data unavailable for %s; using daily feed.", symbol)
    partial_date = market_date if session_is_open else None
    try:
        result = analyze_history(
            history, inputs.threshold, inputs.iterations, inputs.depth,
            inputs.learning_rate, inputs.direction, partial_date=partial_date,
        )
    except ValueError as exc:
        raise HTTPException(422, str(exc))
    return {
        "symbol": symbol, "direction": inputs.direction, "threshold": inputs.threshold,
        "expectedSession": expected_date.isoformat(), **result,
    }


@app.post("/analyze")
def analyze(inputs: AnalysisRequest, plans: set[str] = Depends(analyzer_plan)):
    if not plans & {"basic", "premium"}:
        raise HTTPException(403, "This analysis requires an active Basic or Premium subscription.")
    symbol = inputs.symbol.strip().upper()
    if symbol not in symbols:
        raise HTTPException(400, "Select a supported symbol.")
    if not compute_slots.acquire(blocking=False):
        raise HTTPException(429, "Analysis is busy. Try again shortly.")
    try:
        return analyze_symbol(symbol, inputs)
    finally:
        compute_slots.release()


def market_data_version(now, cutoff=daily_data_cutoff):
    day = now.date()
    if now.time() < cutoff:
        day -= timedelta(days=1)
    while day.weekday() >= 5:
        day -= timedelta(days=1)
    return day


async def compute_index(scan, inputs):
    incomplete = False
    try:
        try:
            members = ftse_members if inputs.index == "ftse100" else await run_in_threadpool(index_members, inputs.index, int(clock() // 86400))
        except Exception:
            logger.exception("Could not load index members")
            raise RuntimeError("Index members unavailable. Try again.")
        scan.append(json.dumps({"total": len(members)}) + "\n")
        for symbol, company in members:
            try:
                result = await run_in_threadpool(analyze_symbol, symbol, inputs)
                line = json.dumps({"company": company, **result}, allow_nan=False)
            except Exception as exc:
                incomplete = True
                if not isinstance(exc, HTTPException):
                    logger.exception("Analysis failed for %s", symbol)
                detail = exc.detail if isinstance(exc, HTTPException) else "Analysis unavailable."
                row = {"company": company, "symbol": symbol, "error": detail}
                if inputs.index == "ftse100":
                    row["missingData"] = detail in {
                        "Market data unavailable. Try again.", "No market data for this symbol.",
                        "At least 60 valid daily sessions are required.",
                    }
                line = json.dumps(row)
            scan.append(line + "\n")
        scan.append('{"complete":true}\n')
        scan.expires_at = monotonic() + (300 if incomplete else 900)
    except Exception as exc:
        scan.append(json.dumps({"scanError": str(exc)}) + "\n")
    finally:
        compute_slots.release()


@app.post("/analyze-index")
async def analyze_index(inputs: IndexRequest, plans: set[str] = Depends(analyzer_plan)):
    if inputs.index == "forex":
        if "forex" not in plans:
            raise HTTPException(403, "This scan requires an active Forex Monthly subscription.")
    elif inputs.index == "ftse100" or inputs.index in premium_constituents:
        if "premium" not in plans:
            raise HTTPException(403, "This index requires an active Foxorox Premium (Global) subscription.")
    elif not plans & {"basic", "premium"}:
        raise HTTPException(403, "This index requires an active Basic or Premium subscription.")

    timezone, cutoff = premium_market_hours.get(inputs.index, (market_timezone, daily_data_cutoff))
    now = datetime.now(timezone)
    version = (
        (now.date(), now.hour, now.minute // 5)
        if now.weekday() < 5 and (inputs.index == "forex" or now.time() < cutoff)
        else market_data_version(now, cutoff)
    )
    key = (version, inputs.index, inputs.direction, inputs.threshold, inputs.iterations,
           inputs.depth, inputs.learning_rate)
    for cached_key, cached in list(index_scans.items()):
        if cached.task.done() and ((cached_key[1] == inputs.index and cached_key[0] != version) or cached.expires_at <= monotonic()):
            del index_scans[cached_key]

    scan = index_scans.get(key)
    if scan is None:
        if not compute_slots.acquire(blocking=False):
            raise HTTPException(429, "Another index scan is running. Please try again shortly.")
        if len(index_scans) >= max_cached_scans:
            del index_scans[next(iter(index_scans))]
        scan = IndexScan()
        index_scans[key] = scan
        scan.task = asyncio.create_task(compute_index(scan, inputs))

    async def stream():
        position = 0
        while True:
            pending = scan.lines[position:]
            if pending:
                position += len(pending)
                yield "".join(pending)
                continue
            if scan.task.done():
                return
            try:
                await asyncio.wait_for(scan.updated.wait(), timeout=10)
            except asyncio.TimeoutError:
                yield '{"heartbeat":true}\n'

    return StreamingResponse(stream(), media_type="application/x-ndjson", headers={"Cache-Control": "no-store"})


def diamond_history(symbol, cutoff):
    history = yf.Ticker(symbol).history(
        start=cutoff - timedelta(days=360), end=cutoff + timedelta(days=1),
        interval="1d", timeout=12, raise_errors=True, auto_adjust=True)
    return clean(history[history.index.date <= cutoff])

async def compute_diamond(scan, cutoff):
    try:
        index = await run_in_threadpool(diamond_history, "^GSPC", cutoff)
        if index.empty or (cutoff - index.index[-1].date()).days > 4:
            raise ValueError("Index data is stale.")
        as_of = index.index[-1].date()
        market = await run_in_threadpool(filtered_regime, index)
        members = await run_in_threadpool(index_members, "sp500", int(clock() // 86400))
        labels = {"long": "bullish", "short": "bearish", "neutral": "neutral"}
        # A reversal guard changes confidence, not the underlying direction.
        # A truly flat main trend has no directional candidates.
        strong_trend = market["direction"] == "neutral" and market["original_direction"] in ("long", "short")
        candidate_direction = market["original_direction"] if strong_trend else market["direction"]
        selection_mode = "strong_trend" if strong_trend else "standard" if candidate_direction != "neutral" else "no_trend"
        scan.append(json.dumps({"total": len(members), "market": {**market,
            "direction": labels[market["direction"]], "candidate_direction": labels[candidate_direction],
            "selection_mode": selection_mode}, "asOf": as_of.isoformat()})+"\n")
        rows, failed, processed = [], 0, 0
        picked_history = {}
        if candidate_direction != "neutral":
            for symbol, company in members:
                try:
                    history = await run_in_threadpool(diamond_history, symbol, as_of)
                    if history.empty or history.index[-1].date() != as_of:
                        raise ValueError("Stale stock data")
                    result = await run_in_threadpool(forecast, history, candidate_direction)
                    if result is not None:
                        rows.append({"symbol": symbol, "company": company, "direction": labels[candidate_direction], **result})
                        picked_history[symbol] = history
                except Exception:
                    failed += 1
                processed += 1
                if processed % 5 == 0:
                    scan.append(json.dumps({"processed": processed, "failed": failed})+"\n")
            if failed > len(members)*.1:
                raise ValueError("Insufficient data coverage: more than 10% of stocks could not be evaluated.")
        eligible = len(rows)
        rows, pool_size = select_candidates(rows, strong_trend)
        for row in rows:
            history = picked_history[row["symbol"]]
            row["chart"] = daily_chart(history)
            try:
                row["holdingPlan"] = await run_in_threadpool(holding_plan, history, candidate_direction, row["probability"])
            except Exception:
                logger.exception("Diamond holding plan unavailable for %s", row["symbol"])
                row["holdingPlan"] = None
        scan.append(json.dumps({"complete": True, "processed": processed, "failed": failed,
            "eligible": eligible, "selectionPool": pool_size, "picks": rows}, allow_nan=False)+"\n")
        scan.expires_at = monotonic()+900
    except Exception as exc:
        logger.exception("Diamond scan failed")
        scan.append(json.dumps({"scanError": str(exc) if isinstance(exc, ValueError) else "Diamond data unavailable. Try again."})+"\n")
    finally:
        compute_slots.release()

diamond_scans = {}

@app.post("/diamond-scan")
async def diamond_scan(user: dict = Depends(verified_user)):
    # Owner entitlement is independent of payment and Stripe availability.
    if not has_owner_test_access(user) and DIAMOND_ENTITLEMENT not in await run_in_threadpool(active_price_ids, user["email"]):
        raise HTTPException(403, "Diamond subscription required.")
    cutoff = market_data_version(datetime.now(market_timezone))
    for key, cached in list(diamond_scans.items()):
        if cached.task.done() and (key != cutoff or cached.expires_at <= monotonic()):
            del diamond_scans[key]
    scan = diamond_scans.get(cutoff)
    if scan is None:
        if not compute_slots.acquire(blocking=False):
            raise HTTPException(429, "Another scan is running. Please try again.")
        scan = IndexScan()
        diamond_scans[cutoff] = scan
        scan.task = asyncio.create_task(compute_diamond(scan, cutoff))

    async def stream():
        position = 0
        while True:
            pending = scan.lines[position:]
            if pending:
                position += len(pending)
                yield "".join(pending)
                continue
            if scan.task.done():
                return
            try:
                await asyncio.wait_for(scan.updated.wait(), timeout=10)
            except asyncio.TimeoutError:
                yield '{"heartbeat":true}\n'
    return StreamingResponse(stream(), media_type="application/x-ndjson", headers={"Cache-Control": "no-store"})

class DiamondTrendRequest(BaseModel):
    symbol: str = Field(min_length=1, max_length=12)

@app.post("/diamond-trend")
def diamond_trend(inputs: DiamondTrendRequest, user: dict = Depends(verified_user)):
    if not has_owner_test_access(user) and DIAMOND_ENTITLEMENT not in active_price_ids(user["email"]):
        raise HTTPException(403, "Diamond subscription required.")
    symbol = inputs.symbol.strip().upper().replace(".", "-")
    try:
        if symbol not in dict(index_members("sp500", int(clock() // 86400))):
            raise HTTPException(400, "Select a current S&P 500 constituent.")
        cutoff = market_data_version(datetime.now(market_timezone))
        index = diamond_history("^GSPC", cutoff)
        if index.empty or (cutoff - index.index[-1].date()).days > 4:
            raise ValueError("Index data is stale.")
        as_of = index.index[-1].date()
        history = diamond_history(symbol, as_of)
        if history.empty or history.index[-1].date() != as_of:
            raise ValueError("Stock data is stale.")
        return {"symbol": symbol, "asOf": as_of.isoformat(), **stock_trend(history)}
    except HTTPException:
        raise
    except Exception:
        raise HTTPException(503, "Trend data unavailable. Try again.")


# Amber is an independent subscription and compute path. No automated execution.
AMBER_INDEX = {"sp500":"^GSPC","nasdaq100":"^NDX","wig20":"WIG20_PRICE_INDEX"}
amber_scans = {}

class AmberRequest(BaseModel):
    index: Literal["sp500", "nasdaq100", "wig20"]

def amber_authorized(user):
    if not has_amber_grant(user) and AMBER_ENTITLEMENT not in active_price_ids(user["email"]):
        raise HTTPException(403,"Amber Aggressive subscription required.")

def amber_cutoff(index):
    timezone, cutoff = premium_market_hours.get(index, (market_timezone,daily_data_cutoff))
    return market_data_version(datetime.now(timezone),cutoff)

def amber_history(symbol, cutoff):
    if symbol == "WIG20_PRICE_INDEX":
        # The Yahoo WIG20.WA listing is not the official price index.
        # An authorized daily CSV feed or file can be configured by the operator.
        file_path=os.getenv("AMBER_WIG20_INDEX_FILE", "").strip()
        url=os.getenv("AMBER_WIG20_INDEX_URL", "").strip()
        if not file_path and not url:
            raise ValueError("WIG20 is pending an official historical index data feed. US markets remain available.")
        try:
            if file_path:
                history=pd.read_csv(file_path)
            else:
                if not url.startswith("https://"):raise ValueError("HTTPS required")
                token=os.getenv("AMBER_WIG20_INDEX_TOKEN", "").strip()
                req=Request(url,headers={"Authorization":"Bearer "+token} if token else {})
                with urlopen(req,timeout=15) as handle:
                    history=pd.read_csv(handle)
            history.columns=history.columns.str.strip().str.lower()
            history=history.rename(columns={"close":"Close"})
            history.index=pd.DatetimeIndex(pd.to_datetime(history["date"],errors="raise")).normalize()
            history["Close"]=pd.to_numeric(history["Close"],errors="raise")
            history=history.loc[~history.index.duplicated(keep="last")].sort_index().dropna(subset=["Close"])
            history=history[(history.index.date<=cutoff)&(history.index.date>=cutoff-timedelta(days=1100))&(history.Close>0)]
            if len(history)<360:raise ValueError("Insufficient index history")
            return history[["Close"]]
        except Exception:
            raise ValueError("Official WIG20 historical feed is unavailable or invalid.") from None
    history=yf.Ticker(symbol).history(start=cutoff-timedelta(days=1100),end=cutoff+timedelta(days=1),
        interval="1d",auto_adjust=True,timeout=12,raise_errors=True)
    history=history[history.index.date<=cutoff]
    if symbol in AMBER_INDEX.values():
        history=history.sort_index().dropna(subset=["Close"])
        history=history[history.Close>0]
    else:
        history=clean(history)
    history.index=pd.DatetimeIndex(history.index.date)
    return history

def amber_members(index):
    return index_members(index,int(clock()//86400))

def wig20_latest_session(histories,cutoff,member_count):
    counts={}
    for frame in histories.values():
        for day in set(frame.index.date):
            if day<=cutoff and (cutoff-day).days<=4:counts[day]=counts.get(day,0)+1
    dates=[day for day,count in counts.items() if count>=member_count*.9]
    if not dates:raise ValueError("WIG20 completed-session coverage unavailable.")
    return max(dates)

def amber_batch(symbols,cutoff,require_exact=True):
    # Bounded batches; individual retry if the provider missed a symbol.
    try:
        table=yf.download(list(symbols), start=cutoff-timedelta(days=1100),end=cutoff+timedelta(days=1),
            interval="1d",auto_adjust=True,threads=4,group_by="ticker",timeout=12,progress=False)
    except Exception:
        table=pd.DataFrame()
    out={}
    for symbol in symbols:
        try:
            frame=table[symbol] if isinstance(table.columns,pd.MultiIndex) and symbol in table.columns.get_level_values(0) else table if len(symbols)==1 else pd.DataFrame()
            if frame.empty:raise ValueError("Missing quote")
            frame=clean(frame[frame.index.date<=cutoff])
            frame.index=pd.DatetimeIndex(frame.index.date)
            if frame.empty or (require_exact and frame.index[-1].date()!=cutoff):raise ValueError("Stale quote")
        except Exception:
            try:frame=amber_history(symbol,cutoff)
            except Exception:continue
        if not frame.empty and (not require_exact or frame.index[-1].date()==cutoff) and len(frame)>=100:out[symbol]=frame
    return out

async def compute_amber(scan,market,cutoff):
    try:
        members=await run_in_threadpool(amber_members,market)
        proxy=market=="wig20" and not (os.getenv("AMBER_WIG20_INDEX_FILE") or os.getenv("AMBER_WIG20_INDEX_URL"))
        index=None
        if not proxy:
            index=await run_in_threadpool(amber_history,AMBER_INDEX[market],cutoff)
            if index.empty or (cutoff-index.index[-1].date()).days>4:raise ValueError("Index data is stale.")
        as_of=index.index[-1].date() if index is not None else cutoff
        scan.append(json.dumps({"total":len(members),"asOf":as_of.isoformat(),"index":market,"stage":"Fetching completed daily bars"})+"\n")
        histories={}
        for i in range(0,len(members),25):
            batch=members[i:i+25]
            histories.update(await run_in_threadpool(amber_batch,[symbol for symbol,_ in batch],as_of,not proxy))
            done=min(i+25,len(members))
            scan.append(json.dumps({"processed":done,"failed":done-len(histories)})+"\n")
        if proxy:
            as_of=wig20_latest_session(histories,cutoff,len(members))
            histories={symbol:frame.loc[frame.index.date<=as_of] for symbol,frame in histories.items() if as_of in set(frame.index.date)}
            index=await run_in_threadpool(wig20_basket,histories,len(members))
            if index.index[-1].date()!=as_of:raise ValueError("WIG20 basket data is stale.")
        failed=len(members)-len(histories)
        if failed>len(members)*.1:raise ValueError("Insufficient data coverage: more than 10% of constituents are unavailable.")
        scan.append(json.dumps({"asOf":as_of.isoformat(),"indexSource":"WIG20 constituent basket (equal-weight adjusted closes; not official index)" if proxy else "Official index series","failed":failed})+"\n")
        scan.append(json.dumps({"stage":"Training six directional models and reconstructing the adaptive threshold"})+"\n")
        loop=asyncio.get_running_loop()
        def progress(n):
            loop.call_soon_threadsafe(scan.append,json.dumps({"trainingCycles":n})+"\n")
        result=await run_in_threadpool(amber_strategy,index,histories,market,progress)
        names=dict(members)
        for row in result["picks"]+result["watchlist"]:
            row["company"]=names[row["symbol"]]
            row["chart"]=daily_chart(histories[row["symbol"]])
        scan.append(json.dumps({"complete":True,"stage":"Complete","processed":len(members),"failed":failed,**result},allow_nan=False)+"\n")
        scan.expires_at=monotonic()+900
    except Exception as exc:
        logger.exception("Amber scan failed")
        scan.append(json.dumps({"scanError":str(exc) if isinstance(exc,ValueError) else "Amber data unavailable. Try again."})+"\n")
    finally:compute_slots.release()

@app.post("/amber-scan")
async def amber_scan(inputs:AmberRequest,user:dict=Depends(verified_user)):
    await run_in_threadpool(amber_authorized,user)
    cutoff=amber_cutoff(inputs.index)
    for key,cached in list(amber_scans.items()):
        if cached.task.done() and cached.expires_at<=monotonic():del amber_scans[key]
    key=(inputs.index,cutoff)
    scan=amber_scans.get(key)
    if scan is None:
        if not compute_slots.acquire(blocking=False):raise HTTPException(429,"Another scan is running. Please try again.")
        scan=IndexScan()
        amber_scans[key]=scan
        scan.task=asyncio.create_task(compute_amber(scan,inputs.index,cutoff))
    async def stream():
        position=0
        while True:
            pending=scan.lines[position:]
            if pending:
                position+=len(pending)
                yield "".join(pending)
                continue
            if scan.task.done():return
            try:await asyncio.wait_for(scan.updated.wait(),timeout=10)
            except asyncio.TimeoutError:yield '{"heartbeat":true}\n'
    return StreamingResponse(stream(),media_type="application/x-ndjson",headers={"Cache-Control":"no-store"})

class AmberPosition(BaseModel):
    symbol:str=Field(min_length=1,max_length=20)
    side:Literal["bullish","bearish"]
    entryPrice:float=Field(gt=0,allow_inf_nan=False)
    weight:float=Field(gt=0,le=100,allow_inf_nan=False)
    # Enter the actual completed exit fill for closed holdings; costs included by user.
    exitPrice:float|None=Field(default=None,gt=0,allow_inf_nan=False)
    costPercent:float=Field(default=0,ge=0,le=100,allow_inf_nan=False)
class AmberMonitor(AmberRequest):
    positions:list[AmberPosition]=Field(min_length=1,max_length=6)

@app.post("/amber-monitor")
def amber_monitor(inputs:AmberMonitor,user:dict=Depends(verified_user)):
    amber_authorized(user)
    if sum(p.weight for p in inputs.positions)>100.001 or len({p.symbol for p in inputs.positions})!=len(inputs.positions):
        raise HTTPException(422,"Use distinct positions with total original capital weights no greater than 100%.")
    members=dict(amber_members(inputs.index))
    cutoff=amber_cutoff(inputs.index)
    try:
        if inputs.index=="wig20" and not (os.getenv("AMBER_WIG20_INDEX_FILE") or os.getenv("AMBER_WIG20_INDEX_URL")):
            as_of=wig20_latest_session(amber_batch(members,cutoff,False),cutoff,len(members))
        else:
            index=amber_history(AMBER_INDEX[inputs.index],cutoff)
            if index.empty or (cutoff-index.index[-1].date()).days>4:raise ValueError("Index data is stale.")
            as_of=index.index[-1].date()
    except ValueError as exc:raise HTTPException(503,str(exc)) from None
    except Exception:raise HTTPException(503,"Index data unavailable.") from None
    pnl=0.;rows=[]
    for p in inputs.positions:
        if p.symbol not in members:raise HTTPException(422,"Use current index constituents.")
        if p.exitPrice is None:
            bars=amber_history(p.symbol,as_of)
            if bars.empty or bars.index[-1].date()!=as_of:raise HTTPException(503,"Missing completed closing price.")
            price=float(bars.Close.iloc[-1])
        else:price=p.exitPrice
        ret=(1 if p.side=="bullish" else -1)*(price/p.entryPrice-1)*100-p.costPercent
        pnl+=p.weight/100*ret
        rows.append({"symbol":p.symbol,"mark":price,"returnPercent":ret,"closed":p.exitPrice is not None})
    return {"asOf":as_of.isoformat(),"returnPercent":pnl,"stopTriggered":pnl<=-3,"positions":rows}
