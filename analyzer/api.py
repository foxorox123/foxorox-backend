import json
import os
from functools import lru_cache
from io import StringIO
from time import time as clock
from urllib.request import Request, urlopen
from datetime import datetime, time
from threading import BoundedSemaphore
from zoneinfo import ZoneInfo
from typing import Literal

import firebase_admin
import pandas as pd
import stripe
import yfinance as yf
from fastapi import Depends, FastAPI, HTTPException
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import StreamingResponse
from fastapi.middleware.cors import CORSMiddleware
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from firebase_admin import auth, credentials
from pydantic import BaseModel, Field

from model import analyze_history

firebase_app = firebase_admin.initialize_app(
    credentials.Certificate(os.environ["FIREBASE_ADMIN_FILE"]),
    {"projectId": os.environ["FIREBASE_PROJECT_ID"]},
)

stripe_client = stripe.StripeClient(os.environ["STRIPE_SECRET_KEY"], max_network_retries=0)
allowed_prices = frozenset(filter(None, (item.strip() for item in os.environ["BASIC_PRICE_IDS"].split(","))))
if not allowed_prices or any(not item.startswith("price_") for item in allowed_prices):
    raise RuntimeError("Set BASIC_PRICE_IDS to the Basic Stripe price identifiers.")

app = FastAPI(title="Foxorox Basic Analyzer")
app.add_middleware(
    CORSMiddleware,
    allow_origins=[origin.strip() for origin in os.environ["FOXOROX_WEB_ORIGIN"].split(",")],
    allow_methods=["POST", "GET"],
    allow_headers=["Authorization", "Content-Type"],
)
bearer = HTTPBearer()
compute_slots = BoundedSemaphore(1)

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
    index: Literal["sp500", "nasdaq100"]


index_sources = {
    "sp500": ("List_of_S%26P_500_companies", "Symbol", "Security", 480),
    "nasdaq100": ("List_of_NASDAQ-100_companies", "Ticker", "Company", 95),
}


@lru_cache(maxsize=4)
def index_members(index, day):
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


def require_basic_user(credential: HTTPAuthorizationCredentials = Depends(bearer)):
    try:
        user = auth.verify_id_token(credential.credentials, app=firebase_app)
    except (ValueError, auth.InvalidIdTokenError):
        raise HTTPException(401, "Please sign in again.")
    if not user.get("email_verified") or not user.get("email"):
        raise HTTPException(403, "A verified email is required.")

    try:
        customers = stripe_client.v1.customers.list({"email": user["email"], "limit": 20})
        for customer in customers.auto_paging_iter():
            subscriptions = stripe_client.v1.subscriptions.list(
                {"customer": customer.id, "status": "active", "limit": 20}
            )
            for subscription in subscriptions.auto_paging_iter():
                if any(item.price.id in allowed_prices for item in subscription["items"].data):
                    return
    except stripe.StripeError:
        raise HTTPException(503, "Subscription check unavailable. Try again.")
    raise HTTPException(403, "An active Basic subscription is required.")


@app.get("/health")
def health():
    return {"ok": True}


def analyze_symbol(symbol, inputs):
    try:
        history = yf.Ticker(symbol).history(period="300d", interval="1d", timeout=12, raise_errors=True)
    except Exception:
        raise HTTPException(503, "Market data unavailable. Try again.")
    if history.empty:
        raise HTTPException(422, "No market data for this symbol.")
    now = datetime.now(ZoneInfo("America/New_York"))
    if now.time() < time(16, 15):
        history = history[history.index.date < now.date()]
    try:
        result = analyze_history(
            history, inputs.threshold, inputs.iterations, inputs.depth,
            inputs.learning_rate, inputs.direction,
        )
    except ValueError as exc:
        raise HTTPException(422, str(exc))
    return {"symbol": symbol, "direction": inputs.direction, "threshold": inputs.threshold, **result}


@app.post("/analyze", dependencies=[Depends(require_basic_user)])
def analyze(inputs: AnalysisRequest):
    symbol = inputs.symbol.strip().upper()
    if symbol not in symbols:
        raise HTTPException(400, "Select a supported symbol.")
    if not compute_slots.acquire(blocking=False):
        raise HTTPException(429, "Analysis is busy. Try again shortly.")
    try:
        return analyze_symbol(symbol, inputs)
    finally:
        compute_slots.release()


@app.post("/analyze-index", dependencies=[Depends(require_basic_user)])
async def analyze_index(inputs: IndexRequest):
    if not compute_slots.acquire(blocking=False):
        raise HTTPException(429, "Analysis is busy. Try again shortly.")
    try:
        members = await run_in_threadpool(index_members, inputs.index, int(clock() // 86400))
    except BaseException as exc:
        compute_slots.release()
        if isinstance(exc, Exception):
            raise HTTPException(503, "Index members unavailable. Try again.") from exc
        raise

    async def stream():
        try:
            yield json.dumps({"total": len(members)}) + "\n"
            for symbol, company in members:
                try:
                    result = await run_in_threadpool(analyze_symbol, symbol, inputs)
                except HTTPException as exc:
                    result = {"symbol": symbol, "error": exc.detail}
                yield json.dumps({"company": company, **result}, allow_nan=False) + "\n"
            yield '{"complete":true}\n'
        finally:
            compute_slots.release()

    return StreamingResponse(stream(), media_type="application/x-ndjson", headers={"Cache-Control": "no-store"})
