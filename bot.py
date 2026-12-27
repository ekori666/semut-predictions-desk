"""Live binary prediction-market bot for predicted-predictions-week-01 (Python 3.13, stdlib only).

Runs on the entrant's own infrastructure. Tagged orders: mf1.<commit8>.<n>.
Strategy: conservative binary favorites with tight risk guards (MPPM gamma=10).

Environment:
  CT_API_KEY (required), PREDICTED_API_URL/CT_API_URL (optional),
  RACE_COMMIT8 (required for live tagging; sane fallback provided),
  DRY_RUN=1 (no orders placed), BOT_STATE_DIR (optional),
  POLL_INTERVAL_SEC (default 60), ONCE=1 (single cycle).
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------
ASSET_CLASS = "prediction"
TIME_IN_FORCE = "gtc"
USER_AGENT = "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
COMMIT8_RE = re.compile(r"^[0-9a-f]{8}$", re.IGNORECASE)
DEADLINE = datetime(2027, 1, 2, 23, 47, tzinfo=timezone.utc).timestamp()
NO_NEW_ENTRIES_BEFORE = 24 * 3600
FLATTEN_START_BEFORE = 12 * 3600
FLATTEN_COMPLETE_BEFORE = 1 * 3600
FILL_ASSURANCE_START = datetime(2026, 12, 29, 0, 0, tzinfo=timezone.utc).timestamp()

MIN_FAVORITE = 0.55
MAX_FAVORITE = 0.82
AVOID_HIGH = 0.85
LONGSHOT = 0.50
NEW_ENTRY_MIN_HOURS = 72
CLIP_NOTIONAL = 1000.0
MIN_DELTA_TRADE = 400.0
MAX_CONTRACTS = 8
MAX_THEME = 3
MAX_NEW_PER_DAY = 2
ROUNDTRIP_NOTIONAL = 300.0
ROUNDTRIP_COOLDOWN = 2 * 3600
MIN_VOLUME = 3000.0
MAX_SPREAD = 0.04
TARGET_PCT_MIN = 2.0
TARGET_PCT_MAX = 3.0
GROSS_CAP_FRAC = 0.20
CASH_RESERVE_FRAC = 0.75

THEME_KEYWORDS = ["crypto", "bitcoin", "election", "trump", "fed", "rate", "cuba", "war", "sports", "nfl", "nba"]


def state_dir() -> Path:
    d = os.environ.get("BOT_STATE_DIR", "").strip() or "/data/home/makefun/predicted-predictions"
    p = Path(d)
    p.mkdir(parents=True, exist_ok=True)
    return p


def now_ts() -> float:
    return time.time()


def utc_date(ts: float) -> str:
    return datetime.fromtimestamp(ts, tz=timezone.utc).date().isoformat()


# ---------------------------------------------------------------------------
# Data classes
# ---------------------------------------------------------------------------
@dataclass
class PolyInfo:
    token: str
    end_ts: float
    volume: float
    liquidity: float
    bid: float | None
    ask: float | None
    mid: float | None
    name: str
    market_slug: str


@dataclass
class BotState:
    commit8: str = "00000000"
    seq: int = 0
    day_start_equity: float = 0.0
    day_peak_equity: float = 0.0
    all_time_peak: float = 0.0
    current_day: str = ""
    stand_down_until: float = 0.0
    entries: dict = field(default_factory=dict)   # symbol -> {entry_avg, qty}
    universe: list = field(default_factory=list)
    last_universe_refresh: float = 0.0
    fills_estimate: int = 0
    last_roundtrip: float = 0.0
    pending_roundtrips: list = field(default_factory=list)
    last_rebalance_ts: float = 0.0
    last_trim: dict = field(default_factory=dict)
    # prices cache
    prices: dict = field(default_factory=dict)
    tokens: dict = field(default_factory=dict)
    poly_cache: dict = field(default_factory=dict)
    next_poly_lookup: float = 0.0
    last_account_ok: float = 0.0


# ---------------------------------------------------------------------------
# Persistence
# ---------------------------------------------------------------------------
def load_state() -> BotState:
    sd = state_dir()
    path = sd / "state.json"
    bs = BotState()
    bs.commit8 = resolve_commit8()
    if path.exists():
        try:
            raw = json.loads(path.read_text())
            for k, v in raw.items():
                if hasattr(bs, k):
                    setattr(bs, k, v)
        except Exception:
            pass
    if not bs.current_day:
        bs.current_day = utc_date(now_ts())
    if bs.seq == 0:
        bs.seq = int(time.time())
    if bs.commit8 == "00000000":
        bs.commit8 = resolve_commit8()
    return bs


def save_state(bs: BotState) -> None:
    sd = state_dir()
    (sd / "state.json").write_text(json.dumps(bs.__dict__, indent=2, default=str))


def resolve_commit8() -> str:
    v = os.environ.get("RACE_COMMIT8", "").strip().lower()
    if COMMIT8_RE.match(v):
        return v
    # sane fallback
    return "00000000"


# ---------------------------------------------------------------------------
# HTTP helpers
# ---------------------------------------------------------------------------
def _request(url: str, method: str = "GET", data: Any = None, headers: dict | None = None, api_key: str = "") -> Any:
    h = {"Accept": "application/json", "User-Agent": USER_AGENT}
    if headers:
        h.update(headers)
    if api_key:
        h["Authorization"] = f"Bearer {api_key}"
    body = None
    if data is not None:
        body = json.dumps(data).encode("utf-8")
        h.setdefault("Content-Type", "application/json")
    last_exc = None
    for attempt in range(4):
        try:
            req = urllib.request.Request(url, data=body, method=method, headers=h)
            with urllib.request.urlopen(req, timeout=30) as resp:
                raw = resp.read().decode("utf-8")
                if not raw:
                    return {}
                return json.loads(raw)
        except Exception as exc:
            last_exc = exc
            time.sleep(min(8, 0.5 * (2 ** attempt)))
    raise RuntimeError(f"request failed {method} {url}: {last_exc}")


def api_json(base_url: str, api_key: str, path: str, payload: dict | None = None, method: str | None = None) -> Any:
    url = f"{base_url.rstrip('/')}{path}"
    if method is None:
        method = "POST" if payload is not None else "GET"
    return _request(url, method=method, data=payload, api_key=api_key)


def fetch_json(url: str, method: str = "GET", data: Any = None) -> Any:
    return _request(url, method=method, data=data)


# ---------------------------------------------------------------------------
# Logging
# ---------------------------------------------------------------------------
def log(msg: str, level: str = "INFO") -> None:
    sd = state_dir()
    ts = datetime.now(timezone.utc).isoformat()
    line = f"[{ts}] {level} {msg}"
    print(line, flush=True)
    try:
        with open(sd / "bot.log", "a") as f:
            f.write(line + "\n")
    except Exception:
        pass
    try:
        with open(sd / "bot.jsonl", "a") as f:
            f.write(json.dumps({"ts": ts, "level": level, "msg": msg}) + "\n")
    except Exception:
        pass


def write_heartbeat(bs: BotState, equity: float, candidates: list[str]) -> None:
    sd = state_dir()
    (sd / "heartbeat.json").write_text(json.dumps({
        "ts": datetime.now(timezone.utc).isoformat(),
        "equity": equity,
        "candidates": candidates,
        "universe": bs.universe,
        "fills_estimate": bs.fills_estimate,
        "stand_down_until": bs.stand_down_until,
    }, indent=2))


# ---------------------------------------------------------------------------
# Polymarket helpers
# ---------------------------------------------------------------------------
def contract_symbol(slug: str, side: str, token: str) -> str:
    suffix = f"_{side}.POLYMARKET"
    name = re.sub(r"[^A-Z0-9]+", "_", slug.upper()).strip("_")
    room = 64 - len(suffix)
    if len(name) > room:
        digest = hashlib.sha256(f"{name}:{token}".encode()).hexdigest()[:8].upper()
        name = f"{name[: room - 9].rstrip('_')}_{digest}"
    return name + suffix


def fetch_poly_markets(limit: int = 400) -> list[dict]:
    markets = []
    for off in range(0, limit, 100):
        url = f"https://gamma-api.polymarket.com/markets?active=true&closed=false&order=volume24hr&ascending=false&limit=100&offset={off}"
        try:
            markets += fetch_json(url)
        except Exception as exc:
            log(f"polymarket markets fetch failed: {exc}", "WARN")
            break
        if len(markets) < off + 100:
            break
    return markets


def build_poly_map(bs: BotState, wanted: set[str]) -> dict[str, PolyInfo]:
    if time.time() < bs.next_poly_lookup and bs.poly_cache:
        # still refresh books? return cache
        pass
    markets = fetch_poly_markets(500)
    # map symbol -> (market, token)
    found: dict[str, tuple[dict, str]] = {}
    for m in markets:
        tokens = m.get("clobTokenIds")
        if isinstance(tokens, str):
            try:
                tokens = json.loads(tokens)
            except Exception:
                tokens = []
        if not m.get("slug") or not isinstance(tokens, list) or len(tokens) != 2:
            continue
        for side, token in zip(("YES", "NO"), tokens):
            sym = contract_symbol(m["slug"], side, token)
            if sym in wanted:
                found[sym] = (m, token)
    # fetch books for tokens
    tokens_list = [t for (_, t) in found.values()]
    books: dict[str, tuple[float, float]] = {}
    if tokens_list:
        try:
            docs = fetch_json("https://clob.polymarket.com/books", method="POST", data=[{"token_id": t} for t in tokens_list])
            for doc in docs:
                bids = [float(x["price"]) for x in (doc.get("bids") or [])]
                asks = [float(x["price"]) for x in (doc.get("asks") or [])]
                if bids and asks:
                    books[doc["asset_id"]] = (max(bids), min(asks))
        except Exception as exc:
            log(f"polymarket books fetch failed: {exc}", "WARN")
    info: dict[str, PolyInfo] = {}
    for sym, (m, token) in found.items():
        bid_ask = books.get(token)
        bid = bid_ask[0] if bid_ask else None
        ask = bid_ask[1] if bid_ask else None
        # fallback to gamma bestBid/bestAsk
        if bid is None:
            try:
                bid = float(m.get("bestBid")) if m.get("bestBid") is not None else None
            except Exception:
                bid = None
        if ask is None:
            try:
                ask = float(m.get("bestAsk")) if m.get("bestAsk") is not None else None
            except Exception:
                ask = None
        mid = None
        if bid is not None and ask is not None:
            mid = (bid + ask) / 2.0
        elif m.get("lastTradePrice") is not None:
            try:
                mid = float(m.get("lastTradePrice"))
            except Exception:
                mid = None
        # end ts
        end_ts = 0.0
        try:
            if m.get("endDate"):
                end_ts = datetime.fromisoformat(m["endDate"].replace("Z", "+00:00")).timestamp()
        except Exception:
            end_ts = 0.0
        info[sym] = PolyInfo(
            token=token,
            end_ts=end_ts,
            volume=float(m.get("volume24hr") or m.get("volume") or 0.0),
            liquidity=float(m.get("liquidityNum") or 0.0),
            bid=bid,
            ask=ask,
            mid=mid,
            name=m.get("question") or "",
            market_slug=m.get("slug") or "",
        )
    bs.poly_cache = {k: v.__dict__ for k, v in info.items()}
    bs.next_poly_lookup = time.time() + 900
    # store simplified in bs.tokens
    for sym, pi in info.items():
        bs.tokens[sym] = pi.token
    return info


def poly_info_from_cache(bs: BotState, sym: str) -> PolyInfo | None:
    d = bs.poly_cache.get(sym)
    if not d:
        return None
    return PolyInfo(**d)


# ---------------------------------------------------------------------------
# Candidate filtering
# ---------------------------------------------------------------------------
def target_pct(price: float) -> float:
    # returns fraction of equity
    width = MAX_FAVORITE - MIN_FAVORITE
    raw = 2.0 + (1.0 / width) * (price - MIN_FAVORITE)
    raw = max(TARGET_PCT_MIN, min(TARGET_PCT_MAX, raw))
    return raw / 100.0


def spread_ok(pi: PolyInfo) -> bool:
    if pi.bid is None or pi.ask is None:
        return True  # no book; rely on volume proxy
    return (pi.ask - pi.bid) <= MAX_SPREAD


def volume_ok(pi: PolyInfo) -> bool:
    if pi.volume >= MIN_VOLUME:
        return True
    if pi.liquidity >= MIN_VOLUME:
        return True
    return False


def candidate_ok(price: float, end_ts: float, now: float, pi: PolyInfo) -> bool:
    if price is None or not math.isfinite(price):
        return False
    if price < MIN_FAVORITE or price > MAX_FAVORITE:
        return False
    if end_ts and end_ts < now + NEW_ENTRY_MIN_HOURS * 3600:
        return False
    if not volume_ok(pi):
        return False
    if not spread_ok(pi):
        return False
    return True


def theme_of(name: str) -> str:
    low = (name or "").lower()
    for kw in THEME_KEYWORDS:
        if kw in low:
            return kw
    return "other"


def pick_candidates(bs: BotState, instruments: list[dict], poly_map: dict[str, PolyInfo], now: float) -> list[str]:
    # group by event to avoid same underlying
    seen_events: set[str] = set()
    theme_counts: dict[str, int] = {}
    # Build list of (market-level) favorites: for each event_id, choose side with price in band
    # First collect per-market best side
    by_event: dict[str, list[dict]] = {}
    for inst in instruments:
        if not inst.get("tradable") or inst.get("close_only"):
            continue
        sym = inst["symbol"]
        pi = poly_map.get(sym)
        if pi is None or pi.mid is None:
            continue
        price = pi.mid
        # favorite side selection: only consider side whose price in [0.58,0.80]
        if price < MIN_FAVORITE or price > MAX_FAVORITE:
            continue
        if not candidate_ok(price, pi.end_ts, now, pi):
            continue
        eid = inst.get("event_id") or inst.get("name")
        by_event.setdefault(eid, []).append((inst, pi, price))

    # For each event, if both sides somehow in band (unlikely), pick higher price side
    event_candidates: list[tuple[float, dict, PolyInfo, float]] = []
    for eid, lst in by_event.items():
        # dedupe event: choose highest volume / price favorite
        lst.sort(key=lambda x: (x[2], x[1].volume), reverse=True)
        inst, pi, price = lst[0]
        if eid in seen_events:
            continue
        seen_events.add(eid)
        event_candidates.append((pi.volume, inst, pi, price))

    event_candidates.sort(key=lambda x: x[0], reverse=True)

    picks: list[str] = []
    for _, inst, pi, price in event_candidates:
        if len(picks) >= MAX_CONTRACTS:
            break
        th = theme_of(pi.name or inst.get("name", ""))
        if theme_counts.get(th, 0) >= MAX_THEME:
            continue
        # avoid adding duplicate underlying by event already handled
        picks.append(inst["symbol"])
        theme_counts[th] = theme_counts.get(th, 0) + 1
    return picks


# ---------------------------------------------------------------------------
# Guards
# ---------------------------------------------------------------------------
def guard_daily_loss(equity: float, day_start: float) -> bool:
    if day_start <= 0:
        return False
    return equity <= day_start * (1 - 0.01)


def guard_profit_lock(equity: float, day_start: float, day_peak: float) -> bool:
    if day_start <= 0:
        return False
    if equity < day_start * 1.012:
        return False
    giveback = day_peak - equity
    return giveback >= day_start * 0.0035


def guard_peak_drawdown(equity: float, all_time_peak: float) -> bool:
    if all_time_peak <= 0:
        return False
    return equity <= all_time_peak * (1 - 0.02)


def deadline_no_new(now: float) -> bool:
    return now >= DEADLINE - NO_NEW_ENTRIES_BEFORE


def deadline_flatten(now: float) -> bool:
    return now >= DEADLINE - FLATTEN_START_BEFORE


def expiry_guard(end_ts: float, now: float) -> bool:
    return 0 < end_ts <= now + 36 * 3600


# ---------------------------------------------------------------------------
# Order helpers
# ---------------------------------------------------------------------------
def next_seq(bs: BotState) -> int:
    bs.seq += 1
    return bs.seq


def tag(bs: BotState) -> str:
    return f"mf1.{bs.commit8}.{next_seq(bs)}"


def build_buy_payload(symbol: str, notional: float, price: float, tag_id: str) -> dict:
    limit_price = min(round(price + 0.01, 3), 0.82)
    # ensure <=0.82 and >0
    if limit_price > 0.82:
        limit_price = 0.82
    if limit_price <= 0:
        limit_price = 0.01
    return {
        "client_order_id": tag_id,
        "symbol": symbol,
        "asset_class": ASSET_CLASS,
        "side": "buy",
        "type": "limit",
        "notional": f"{notional:.2f}",
        "limit_price": f"{limit_price:.3f}",
        "time_in_force": TIME_IN_FORCE,
    }


def build_sell_payload(symbol: str, qty: str, tag_id: str) -> dict:
    return {
        "client_order_id": tag_id,
        "symbol": symbol,
        "asset_class": ASSET_CLASS,
        "side": "sell",
        "type": "market",
        "qty": qty,
        "time_in_force": TIME_IN_FORCE,
    }


def floor_qty(qty: float) -> str:
    scale = 100
    return f"{math.floor(qty * scale + 1e-9) / scale:.2f}"


# ---------------------------------------------------------------------------
# Main cycle
# ---------------------------------------------------------------------------
def run_cycle(bs: BotState, base_url: str, api_key: str, dry_run: bool = False) -> None:
    ts = datetime.now(timezone.utc).isoformat()
    # account
    try:
        account = api_json(base_url, api_key, "/v1/account")
    except Exception as exc:
        log(f"account fetch failed, retry next cycle: {exc}", "WARN")
        return
    equity = float(account.get("equity") or 0.0)
    if not math.isfinite(equity) or equity <= 0:
        log("equity unavailable, skip cycle", "WARN")
        return
    bs.last_account_ok = time.time()

    # positions
    try:
        pos_list = api_json(base_url, api_key, "/v1/positions")
    except Exception as exc:
        log(f"positions fetch failed: {exc}", "WARN")
        pos_list = {"items": []}
    positions: dict[str, float] = {}
    pos_qty_text: dict[str, str] = {}
    for item in pos_list.get("items", []):
        sym = str(item["symbol"])
        q = float(item.get("qty") or 0.0)
        positions[sym] = q
        pos_qty_text[sym] = str(item.get("qty") or "0")

    # day rollover
    today = utc_date(time.time())
    if bs.current_day != today:
        bs.current_day = today
        bs.day_start_equity = equity
        bs.day_peak_equity = equity
    bs.day_peak_equity = max(bs.day_peak_equity, equity)
    bs.all_time_peak = max(bs.all_time_peak, equity)
    if bs.day_start_equity <= 0:
        bs.day_start_equity = equity

    # stand-down check
    now = time.time()
    stand_down = now < bs.stand_down_until
    guard_fired = False

    # guards
    if guard_daily_loss(equity, bs.day_start_equity):
        log("GUARD daily loss - flatten all")
        flatten_all(bs, base_url, api_key, positions, pos_qty_text, dry_run)
        bs.stand_down_until = max(bs.stand_down_until, _end_of_utc_day(now))
        stand_down = True
        guard_fired = True
    if guard_profit_lock(equity, bs.day_start_equity, bs.day_peak_equity):
        log("GUARD profit lock - flatten all")
        flatten_all(bs, base_url, api_key, positions, pos_qty_text, dry_run)
        bs.stand_down_until = max(bs.stand_down_until, _end_of_utc_day(now))
        stand_down = True
        guard_fired = True
    if guard_peak_drawdown(equity, bs.all_time_peak):
        log("GUARD peak drawdown - flatten all")
        flatten_all(bs, base_url, api_key, positions, pos_qty_text, dry_run)
        bs.stand_down_until = max(bs.stand_down_until, now + 12 * 3600)
        stand_down = True
        guard_fired = True
    if deadline_flatten(now):
        log("GUARD deadline flatten")
        flatten_all(bs, base_url, api_key, positions, pos_qty_text, dry_run)
        bs.stand_down_until = max(bs.stand_down_until, DEADLINE)
        stand_down = True
        guard_fired = True

    # cancel stale open tagged orders before rebalance
    cancel_stale_orders(base_url, api_key, bs, dry_run, guard_cycle=guard_fired or deadline_flatten(now))

    # fetch instruments
    try:
        instruments = fetch_all_instruments(base_url, api_key)
    except Exception as exc:
        log(f"instruments fetch failed: {exc}", "WARN")
        instruments = []

    # poly map
    wanted = set(i["symbol"] for i in instruments)
    poly_map = build_poly_map(bs, wanted)

    # reconcile entries
    for sym, q in positions.items():
        if q > 0 and sym not in bs.entries:
            pi = poly_map.get(sym)
            price = pi.mid if pi else None
            bs.entries[sym] = {"entry_avg": price if price else 0.5, "qty": q}
        elif q > 0 and sym in bs.entries:
            bs.entries[sym]["qty"] = q
        elif q <= 0 and sym in bs.entries:
            del bs.entries[sym]

    # universe refresh (daily)
    if time.time() - bs.last_universe_refresh >= 24 * 3600:
        candidates = pick_candidates(bs, instruments, poly_map, now)
        # add at most MAX_NEW_PER_DAY new
        current_set = set(bs.universe)
        held_set = set(s for s, q in positions.items() if q > 0)
        new_to_add = []
        for c in candidates:
            if c in current_set or c in held_set:
                continue
            if len(new_to_add) >= MAX_NEW_PER_DAY and bs.last_universe_refresh > 0:
                break
            new_to_add.append(c)
        # first run (last_universe_refresh 0): allow up to MAX_CONTRACTS
        if bs.last_universe_refresh == 0:
            for c in candidates:
                if c not in bs.universe and len(bs.universe) < MAX_CONTRACTS:
                    bs.universe.append(c)
        else:
            for c in new_to_add:
                if c not in bs.universe:
                    bs.universe.append(c)
        # cap
        bs.universe = bs.universe[:MAX_CONTRACTS]
        bs.last_universe_refresh = time.time()
        log(f"universe refresh: {bs.universe}")

    # held contracts always managed
    held_symbols = [s for s, q in positions.items() if q > 0]
    manage_list = list(dict.fromkeys(bs.universe + held_symbols))

    # price fetch
    # ensure poly info for manage_list
    for s in manage_list:
        if s not in poly_map:
            # try map
            pass

    # roundtrip processing
    process_pending_roundtrips(bs, base_url, api_key, positions, poly_map, dry_run)

    # fill assurance
    fill_assurance(bs, base_url, api_key, equity, poly_map, manage_list, positions, dry_run)

    # management + rebalance
    rebalance_ok = (time.time() - float(bs.last_rebalance_ts or 0.0)) >= 600
    for sym in manage_list:
        q = positions.get(sym, 0.0)
        pi = poly_map.get(sym)
        price = pi.mid if pi else None
        if price is None:
            log(f"{sym}: no price, hold", "WARN")
            continue
        end_ts = pi.end_ts if pi else 0.0
        entry = bs.entries.get(sym, {})
        entry_avg = float(entry.get("entry_avg", price))
        if entry_avg <= 0:
            entry_avg = price

        # management sells
        if q > 0:
            if price >= 0.94:
                sell_all(bs, base_url, api_key, sym, pos_qty_text.get(sym, floor_qty(q)), dry_run)
                positions[sym] = 0.0
                continue
            if price >= 0.90:
                if time.time() - float(bs.last_trim.get(sym, 0.0)) >= 6 * 3600:
                    half = q / 2.0
                    sell_qty = floor_qty(half)
                    if float(sell_qty) > 0:
                        place_sell(bs, base_url, api_key, sym, sell_qty, dry_run)
                        bs.last_trim[sym] = time.time()
            if price <= entry_avg - 0.14 or price <= 0.42:
                sell_all(bs, base_url, api_key, sym, pos_qty_text.get(sym, floor_qty(q)), dry_run)
                positions[sym] = 0.0
                continue
            if expiry_guard(end_ts, now):
                sell_all(bs, base_url, api_key, sym, pos_qty_text.get(sym, floor_qty(q)), dry_run)
                positions[sym] = 0.0
                continue

        # rebalance buys
        if stand_down:
            continue
        if deadline_no_new(now):
            continue
        if not rebalance_ok:
            continue
        if sym not in bs.universe:
            continue
        # only buy favorites in band
        if price < MIN_FAVORITE or price > MAX_FAVORITE:
            continue
        if end_ts and end_ts < now + NEW_ENTRY_MIN_HOURS * 3600:
            continue
        # gross cap check
        total_mv = sum(positions.get(s, 0.0) * (poly_map[s].mid or 0.5) for s in positions if poly_map.get(s))
        if total_mv / equity >= GROSS_CAP_FRAC:
            continue
        # cash reserve
        if equity - total_mv < equity * CASH_RESERVE_FRAC:
            # still allow small? skip
            pass

        frac = target_pct(price)
        target_notional = equity * frac
        current_value = q * price
        delta = target_notional - current_value
        if delta < MIN_DELTA_TRADE:
            continue
        # place clips <= CLIP_NOTIONAL
        remaining = delta
        while remaining >= MIN_DELTA_TRADE and total_mv + (target_notional - remaining) < equity * GROSS_CAP_FRAC:
            clip = min(CLIP_NOTIONAL, remaining)
            if clip < MIN_DELTA_TRADE:
                break
            if equity - total_mv - clip < equity * CASH_RESERVE_FRAC:
                break
            tag_id = tag(bs)
            payload = build_buy_payload(sym, clip, price, tag_id)
            place_order(bs, base_url, api_key, payload, dry_run)
            if not dry_run:
                time.sleep(1)
            remaining -= clip
            total_mv += clip
            # update entry avg approx
            if sym not in bs.entries:
                bs.entries[sym] = {"entry_avg": price, "qty": q}
            bs.entries[sym]["entry_avg"] = (bs.entries[sym].get("entry_avg", price) * q + price * (clip / price)) / (q + clip / price) if (q + clip / price) > 0 else price

    if rebalance_ok and not stand_down and not deadline_no_new(now):
        bs.last_rebalance_ts = time.time()
    save_state(bs)
    write_heartbeat(bs, equity, manage_list)
    log(f"cycle done equity={equity} universe={len(bs.universe)}")


def fetch_all_instruments(base_url: str, api_key: str) -> list[dict]:
    items = []
    cursor = ""
    while True:
        path = "/v1/instruments?asset_class=prediction&resolution_status=open&limit=500"
        if cursor:
            path += "&cursor=" + urllib.parse.quote(cursor, safe="")
        page = api_json(base_url, api_key, path)
        items += page.get("items", [])
        cursor = page.get("next_cursor") if page.get("has_more") else ""
        if not cursor:
            break
    return items


def flatten_all(bs, base_url, api_key, positions, pos_qty_text, dry_run):
    for sym, q in list(positions.items()):
        if q and q > 0:
            sell_all(bs, base_url, api_key, sym, pos_qty_text.get(sym, floor_qty(q)), dry_run)
            positions[sym] = 0.0


def sell_all(bs, base_url, api_key, sym, qty_str, dry_run):
    if float(qty_str) <= 0:
        return
    tag_id = tag(bs)
    payload = build_sell_payload(sym, qty_str, tag_id)
    place_order(bs, base_url, api_key, payload, dry_run)


def place_sell(bs, base_url, api_key, sym, qty_str, dry_run):
    if float(qty_str) <= 0:
        return
    tag_id = tag(bs)
    payload = build_sell_payload(sym, qty_str, tag_id)
    place_order(bs, base_url, api_key, payload, dry_run)


def place_order(bs: BotState, base_url: str, api_key: str, payload: dict, dry_run: bool) -> None:
    if dry_run:
        log(f"DRY_RUN intended order: {payload}")
        return
    try:
        resp = api_json(base_url, api_key, "/v1/orders", payload=payload, method="POST")
        order = resp.get("order") if isinstance(resp.get("order"), dict) else {}
        receipt = resp.get("receipt") if isinstance(resp.get("receipt"), dict) else {}
        status = order.get("status", "accepted")
        filled = float(order.get("filled_qty") or 0.0)
        if filled > 0 or status in ("filled", "partially_filled"):
            bs.fills_estimate += 1
        log(f"order {payload.get('client_order_id')} {payload.get('side')} {payload.get('symbol')} status={status} filled={filled}")
    except Exception as exc:
        log(f"order refused: {payload.get('client_order_id')} {exc}", "WARN")


def cancel_stale_orders(base_url, api_key, bs, dry_run, guard_cycle: bool = False):
    try:
        page = api_json(base_url, api_key, "/v1/orders?limit=200")
    except Exception as exc:
        log(f"orders fetch failed: {exc}", "WARN")
        return
    items = page.get("items", []) if isinstance(page, dict) else []
    for o in items:
        cid = o.get("client_order_id", "")
        status = o.get("status", "")
        oid = o.get("id")
        if not oid:
            continue
        if not cid.startswith(f"mf1.{bs.commit8}."):
            continue
        if status in ("filled", "cancelled", "rejected", "expired"):
            continue
        # age check
        ts_field = o.get("accepted_at") or o.get("created_at") or o.get("updated_at")
        if ts_field and not guard_cycle:
            try:
                age = time.time() - datetime.fromisoformat(str(ts_field).replace("Z", "+00:00")).timestamp()
            except Exception:
                age = 0.0
            if age < 600:
                continue
        if not ts_field and not guard_cycle:
            continue
        if dry_run:
            log(f"DRY_RUN cancel {oid}")
            continue
        try:
            api_json(base_url, api_key, f"/v1/orders/{oid}", method="DELETE")
            log(f"cancelled stale order {oid}")
        except Exception as exc:
            log(f"cancel failed {oid}: {exc}", "WARN")


def _end_of_utc_day(ts: float) -> float:
    dt = datetime.fromtimestamp(ts, tz=timezone.utc).date()
    next_day = datetime(dt.year, dt.month, dt.day, tzinfo=timezone.utc).timestamp() + 86400
    return next_day


def process_pending_roundtrips(bs, base_url, api_key, positions, poly_map, dry_run):
    now = time.time()
    still = []
    for rt in bs.pending_roundtrips:
        if now >= rt.get("sell_after", 0):
            sym = rt["symbol"]
            qty = rt["qty"]
            pi = poly_map.get(sym)
            price = pi.mid if pi else None
            if price is not None:
                place_sell(bs, base_url, api_key, sym, qty, dry_run)
        else:
            still.append(rt)
    bs.pending_roundtrips = still


def fill_assurance(bs, base_url, api_key, equity, poly_map, manage_list, positions, dry_run):
    now = time.time()
    if now < FILL_ASSURANCE_START:
        return
    if bs.fills_estimate >= 12:
        return
    if now < bs.stand_down_until:
        return
    if deadline_no_new(now) or deadline_flatten(now):
        return
    if now - bs.last_roundtrip < ROUNDTRIP_COOLDOWN:
        return
    # day P&L check
    if bs.day_start_equity > 0 and (equity - bs.day_start_equity) / bs.day_start_equity < -0.003:
        return
    # pick most liquid held/candidate
    cand = None
    best_vol = -1
    for sym in manage_list:
        pi = poly_map.get(sym)
        if pi is None or pi.mid is None:
            continue
        if pi.mid < MIN_FAVORITE or pi.mid > MAX_FAVORITE:
            # still allow held
            if sym not in positions or positions.get(sym, 0) <= 0:
                continue
        if pi.volume > best_vol:
            best_vol = pi.volume
            cand = sym
    if cand is None and manage_list:
        cand = manage_list[0]
    if cand is None:
        return
    pi = poly_map.get(cand)
    price = pi.mid if pi else 0.5
    qty = ROUNDTRIP_NOTIONAL / price if price > 0 else 0
    if qty <= 0:
        return
    tag_id = tag(bs)
    payload = build_buy_payload(cand, ROUNDTRIP_NOTIONAL, price, tag_id)
    place_order(bs, base_url, api_key, payload, dry_run)
    bs.pending_roundtrips.append({"symbol": cand, "qty": floor_qty(qty), "sell_after": now + 60})
    bs.last_roundtrip = now
    log(f"fill assurance roundtrip buy {cand}")


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------
def main() -> int:
    base_url = os.environ.get("PREDICTED_API_URL", "").strip() or os.environ.get("CT_API_URL", "").strip() or "https://api.predicted.gg"
    api_key = os.environ.get("CT_API_KEY", "").strip()
    if not api_key:
        # try agent-secret.json
        for p in [Path("/data/home/makefun/predicted-predictions/agent-secret.json"), Path("agent-secret.json")]:
            if p.exists():
                try:
                    api_key = json.loads(p.read_text()).get("api_key", "")
                    break
                except Exception:
                    pass
    if not api_key:
        raise RuntimeError("Missing CT_API_KEY")
    dry_run = os.environ.get("DRY_RUN", "0") == "1"
    run_once = os.environ.get("ONCE", "") == "1"
    poll_sec = max(10, int(os.environ.get("POLL_INTERVAL_SEC", "60")))
    bs = load_state()
    log(f"starting bot commit8={bs.commit8} dry_run={dry_run}")
    while True:
        try:
            run_cycle(bs, base_url, api_key, dry_run=dry_run)
        except Exception as exc:
            log(f"cycle error: {exc}", "ERROR")
        if run_once:
            break
        time.sleep(poll_sec)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())