#!/usr/bin/env python3
"""
manifold_mm_bot.py (Lean v4) — Dynamic-Spread + Concave AS-lite Market Maker
Standalone pure-stdlib Manifold bot (zero pip installs, LLMs, WebSockets, CSVs, or Polygon keys).
Lean v4 upgrades over v3:
  1. UNWIND_SPREAD_BONUS=0.020 (exit-side spread tightening)
  2. Stale-Inventory Unwind (+0.005 extra exit tightening when held >= 18h, from user_bets)
  3. Close-Date Boost (1.25x ranking score for 14-90d close window)
  4. Toxic Circuit Breaker (+0.015 spread widen if rolling 48h toxic% > 15% with >=3 fills)
Default DRY_RUN=1. Designed for a separate PUBLIC GitHub repo (cron */15).
"""

from __future__ import annotations

import json, math, os, re, sys, time, urllib.error, urllib.parse, urllib.request
from typing import Any

API_BASE = os.environ.get("MANIFOLD_API_BASE", "https://api.manifold.markets").rstrip("/")
API_KEY = os.environ.get("MANIFOLD_API_KEY", "").strip()
DRY_RUN = os.environ.get("DRY_RUN", "1").strip().lower() not in ("0", "false", "no")

SCAN_LIMIT = int(os.environ.get("SCAN_LIMIT", "300"))
MAX_ACTIVE_MARKETS = int(os.environ.get("MAX_ACTIVE_MARKETS", "20"))
MAX_BET_MANA = float(os.environ.get("MAX_BET_MANA", "10.0"))
MM_MAX_ORDER_AMOUNT = float(os.environ.get("MM_MAX_ORDER_AMOUNT", "11.0"))
MAX_NET_INVENTORY_MANA = float(os.environ.get("MAX_NET_INVENTORY_MANA", "10.0"))
COLLISION_POS_SKIP_MANA = float(os.environ.get("COLLISION_POS_SKIP_MANA", "15.0"))
MAX_TOTAL_EXPOSURE = float(os.environ.get("MAX_TOTAL_EXPOSURE", "260.0"))

DYNAMIC_SPREAD = os.environ.get("DYNAMIC_SPREAD", "1").strip().lower() not in ("0", "false", "no")
SPREAD_CALM = float(os.environ.get("SPREAD_CALM", "0.065"))   # 12h swing <= 0.015
SPREAD_MID = float(os.environ.get("SPREAD_MID", "0.080"))     # <= 0.025
SPREAD_HIGH = float(os.environ.get("SPREAD_HIGH", "0.110"))   # <= 0.035
MAX_RECENT_JUMP = float(os.environ.get("MAX_RECENT_JUMP", "0.035"))

AS_SKEW_STRENGTH = float(os.environ.get("AS_SKEW_STRENGTH", "0.025"))
UNWIND_SPREAD_BONUS = float(os.environ.get("UNWIND_SPREAD_BONUS", "0.020"))
STALE_UNWIND_BONUS = float(os.environ.get("STALE_UNWIND_BONUS", "0.005"))
STALE_HOLD_HOURS = float(os.environ.get("STALE_HOLD_HOURS", "18.0"))
CLOSE_BOOST_MULT = float(os.environ.get("CLOSE_BOOST_MULT", "1.25"))
LIQ_SPREAD_ADJ = float(os.environ.get("LIQ_SPREAD_ADJ", "0.008"))

TOXIC_COOLDOWN_HOURS = float(os.environ.get("TOXIC_COOLDOWN_HOURS", "24.0"))
TOXIC_CB_THRESHOLD_PCT = float(os.environ.get("TOXIC_CB_THRESHOLD_PCT", "15.0"))
TOXIC_CB_MIN_FILLS = int(os.environ.get("TOXIC_CB_MIN_FILLS", "3"))
TOXIC_CB_WIDEN = float(os.environ.get("TOXIC_CB_WIDEN", "0.015"))

MAX_BETS_1H = int(os.environ.get("MAX_BETS_1H", "6"))
MAX_WHALE_VOL_SHARE = float(os.environ.get("MAX_WHALE_VOL_SHARE", "0.65"))
MAX_SINGLE_BET_JUMP = float(os.environ.get("MAX_SINGLE_BET_JUMP", "0.025"))
MIN_MARKET_AGE_HOURS = float(os.environ.get("MIN_MARKET_AGE_HOURS", "48.0"))
STALL_LOOKBACK_HOURS = float(os.environ.get("STALL_LOOKBACK_HOURS", "12.0"))

MIN_PROB = float(os.environ.get("MIN_PROB", "0.25"))
MAX_PROB = float(os.environ.get("MAX_PROB", "0.75"))
QUOTE_CLAMP_MIN = float(os.environ.get("QUOTE_CLAMP_MIN", "0.05"))
QUOTE_CLAMP_MAX = float(os.environ.get("QUOTE_CLAMP_MAX", "0.95"))
MIN_TOTAL_SPREAD = float(os.environ.get("MIN_TOTAL_SPREAD", "0.06"))

MIN_LIQUIDITY = float(os.environ.get("MIN_LIQUIDITY", "1500.0"))
MAX_LIQUIDITY = float(os.environ.get("MAX_LIQUIDITY", "8000.0"))
MIN_CLOSE_DAYS = float(os.environ.get("MIN_CLOSE_DAYS", "7.0"))

VOL_LOOKBACK_BETS = int(os.environ.get("VOL_LOOKBACK_BETS", "20"))
VOL_LOOKBACK_HOURS = float(os.environ.get("VOL_LOOKBACK_HOURS", "12.0"))

ORDER_TTL_MIN = int(os.environ.get("ORDER_TTL_MIN", "25"))
MAX_MM_TTL_SIGNATURE_MIN = int(os.environ.get("MAX_MM_TTL_SIGNATURE_MIN", "120"))
REQUEST_MIN_INTERVAL_S = float(os.environ.get("REQUEST_MIN_INTERVAL_S", "0.18"))
HTTP_TIMEOUT_S = int(os.environ.get("HTTP_TIMEOUT_S", "20"))

EXCLUDED_RE = re.compile(
    "|".join([
        r"\b(?:nfl|nba|mlb|nhl|ncaa|mls|wnba|ufc|mma|pga|atp|wta|fifa|uefa)\b",
        r"\b(?:premier league|champions league|super bowl|world series|playoffs?|formula 1|f1)\b",
        r"\b(?:vs\.?|versus|touchdown|quarterback|hat trick|penalties|overtime|score|scores|match|game)\b",
        r"\b(?:breaking|urgent|developing|flash|live update|press conference)\b",
        r"\b(?:today|tonight|tomorrow|this week|next 24h|24 hours|within \d+\s*(?:h|hr|hrs|hour|hours))\b",
        r"\b(?:earnings|cpi|fomc|fed rate|rate decision|interest rate|jobs report|nonfarm|payroll|pce)\b",
        r"\b(?:bitcoin|btc|ethereum|eth|solana|sol|doge|crypto)\b.{0,24}\b(?:price|spot|above|below|close|today)\b",
    ]),
    re.IGNORECASE,
)

_LAST_REQ_TS = 0.0


def log(msg: str) -> None:
    print(msg, flush=True)


def clamp(x: float, lo: float, hi: float) -> float:
    return lo if x < lo else (hi if x > hi else x)


def _pace() -> None:
    global _LAST_REQ_TS
    wait = REQUEST_MIN_INTERVAL_S - (time.monotonic() - _LAST_REQ_TS)
    if wait > 0:
        time.sleep(wait)
    _LAST_REQ_TS = time.monotonic()


def api_request(
    method: str, path: str, params: dict[str, Any] | None = None,
    body: dict[str, Any] | None = None, auth: bool = False,
) -> Any:
    _pace()
    url = f"{API_BASE}{path}"
    if params:
        url += "?" + urllib.parse.urlencode({k: v for k, v in params.items() if v is not None})
    headers = {"Accept": "application/json", "User-Agent": "manifold-mm-bot/4.0"}
    data = None
    if body is not None:
        data = json.dumps(body).encode("utf-8")
        headers["Content-Type"] = "application/json"
    if auth:
        if not API_KEY:
            raise RuntimeError("MANIFOLD_API_KEY is required for authenticated requests")
        headers["Authorization"] = f"Key {API_KEY}"
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=HTTP_TIMEOUT_S) as resp:
            raw = resp.read().decode("utf-8")
            return json.loads(raw) if raw else {}
    except urllib.error.HTTPError as e:
        err_body = ""
        try:
            err_body = e.read().decode("utf-8", errors="replace")[:200]
        except Exception:
            pass
        raise RuntimeError(f"HTTP {e.code} on {method} {path}: {err_body}") from e


def fetch_paginated_markets(scan_limit):
    markets = []
    seen = set()
    page_size = 100

    # Pass 1: top liquidity markets (Manifold caps offset at <= 1000)
    liq_target = min(scan_limit, 1000)
    offset = 0
    while offset < liq_target:
        limit = min(page_size, liq_target - offset)
        params = {
            "filter": "open",
            "contractType": "BINARY",
            "sort": "liquidity",
            "limit": limit,
            "offset": offset,
        }
        page = api_request("GET", "/v0/search-markets", params=params)
        if not isinstance(page, list) or not page:
            break
        for m in page:
            mid = m.get("id")
            if mid and mid not in seen:
                seen.add(mid)
                markets.append(m)
        if len(page) < limit:
            break
        offset += len(page)

    # Pass 2: deeper scan past 1,000 using sort=newest + beforeTime cursor
    before_time = None
    max_extra_pages = 15
    pages_used = 0
    while len(markets) < scan_limit and pages_used < max_extra_pages:
        params = {
            "filter": "open",
            "contractType": "BINARY",
            "sort": "newest",
            "limit": page_size,
        }
        if before_time is not None:
            params["beforeTime"] = before_time
        page = api_request("GET", "/v0/search-markets", params=params)
        if not isinstance(page, list) or not page:
            break
        added = 0
        oldest = None
        for m in page:
            ct = m.get("createdTime")
            if ct is not None and (oldest is None or ct < oldest):
                oldest = ct
            mid = m.get("id")
            if mid and mid not in seen:
                seen.add(mid)
                markets.append(m)
                added += 1
        pages_used += 1
        if len(page) < page_size or oldest is None or (before_time is not None and oldest >= before_time):
            break
        before_time = oldest
        if added == 0 and pages_used >= 3:
            continue

    return markets[:scan_limit]




def is_excluded_by_keywords(question: str) -> bool:
    return bool(EXCLUDED_RE.search(question or ""))


def is_eligible_market_static(m: dict[str, Any], now_ms: int) -> tuple[bool, str]:
    if m.get("outcomeType") != "BINARY":
        return False, "not_binary"
    if m.get("isResolved"):
        return False, "resolved"
    created = m.get("createdTime")
    if created is not None and float(created) > now_ms - MIN_MARKET_AGE_HOURS * 3_600_000.0:
        return False, "too_new"
    close_ts = m.get("closeTime")
    if close_ts is None:
        return False, "no_close"
    if float(close_ts) < now_ms + MIN_CLOSE_DAYS * 86_400_000.0:
        return False, "close_too_soon"
    prob = m.get("probability")
    if prob is None or not (MIN_PROB <= float(prob) <= MAX_PROB):
        return False, "prob_range"
    if not (MIN_LIQUIDITY <= float(m.get("totalLiquidity") or 0.0) <= MAX_LIQUIDITY):
        return False, "liquidity"
    if is_excluded_by_keywords(str(m.get("question") or "")):
        return False, "keyword"
    return True, "ok"


def analyze_recent_bets(
    bets: list[dict[str, Any]], now_ms: int,
    lookback_hours: float = VOL_LOOKBACK_HOURS, max_jump: float = MAX_RECENT_JUMP,
) -> tuple[bool, str, float]:
    cutoff_ms = now_ms - lookback_hours * 3_600_000.0
    stall_ms = now_ms - STALL_LOOKBACK_HOURS * 3_600_000.0
    hour_ms = now_ms - 3_600_000.0
    all_pts: list[float] = []
    bets_1h = bets_stall = 0
    user_vol: dict[str, float] = {}
    total_vol = 0.0
    for b in bets:
        if b.get("isRedemption") or b.get("isAnte"):
            continue
        ts = int(b.get("createdTime") or 0)
        if ts >= stall_ms:
            bets_stall += 1
        if ts >= hour_ms:
            bets_1h += 1
        if ts < cutoff_ms:
            continue
        pb, pa = b.get("probBefore"), b.get("probAfter")
        if pb is None or pa is None:
            continue
        p_b, p_a = float(pb), float(pa)
        amt = abs(float(b.get("amount") or 0.0))
        if abs(p_a - p_b) < 1e-9 and amt == 0.0:
            continue
        if abs(p_a - p_b) > MAX_SINGLE_BET_JUMP + 1e-12:
            return False, "single_jump", abs(p_a - p_b)
        all_pts.extend((p_b, p_a))
        uid = str(b.get("userId") or "")
        if uid and amt > 0.0:
            user_vol[uid] = user_vol.get(uid, 0.0) + amt
            total_vol += amt
    if bets_stall == 0:
        return False, "stalled", 0.0
    if bets_1h >= MAX_BETS_1H:
        return False, "velocity", 0.0
    if total_vol >= 20.0 and user_vol and (max(user_vol.values()) / total_vol) >= MAX_WHALE_VOL_SHARE - 1e-12:
        return False, "whale_conc", (max(all_pts) - min(all_pts)) if all_pts else 0.0
    if not all_pts:
        return True, "ok", 0.0
    swing = max(all_pts) - min(all_pts)
    if swing > max_jump + 1e-12:
        return False, "vol_swing", swing
    return True, "ok", swing


def score_market_candidate(
    total_liquidity: float, swing: float, mid_prob: float, close_days: float | None = None,
) -> float:
    center = max(0.05, 1.0 - 2.0 * abs(mid_prob - 0.50))
    sc = (total_liquidity / (swing + 0.01)) * center
    if close_days is not None and 14.0 <= close_days <= 90.0:
        sc *= CLOSE_BOOST_MULT
    return sc


def should_trigger_toxic_cb(checked: int, toxic_pct: float) -> bool:
    return checked >= TOXIC_CB_MIN_FILLS and toxic_pct > TOXIC_CB_THRESHOLD_PCT


def select_dynamic_spread(
    swing: float, total_liquidity: float = 3500.0, dynamic_enabled: bool = DYNAMIC_SPREAD,
    s_calm: float = SPREAD_CALM, s_mid: float = SPREAD_MID, s_high: float = SPREAD_HIGH,
    liq_adj: float = LIQ_SPREAD_ADJ, cb_widen: float = 0.0,
) -> tuple[str, float]:
    if not dynamic_enabled:
        tier, hs = "FIXED", s_mid
    elif swing <= 0.015 + 1e-12:
        tier, hs = "CALM", s_calm
    elif swing <= 0.025 + 1e-12:
        tier, hs = "MID", s_mid
    else:
        tier, hs = "HIGH", s_high
    if total_liquidity >= 4000.0:
        hs -= liq_adj
    elif total_liquidity <= 3000.0:
        hs += liq_adj
    hs += max(0.0, cb_widen)
    return tier, round(max(0.045, hs), 4)


def compute_quotes(
    mid_prob: float, half_spread: float = SPREAD_MID, net_yes_mana: float = 0.0,
    max_net_inv: float = MAX_NET_INVENTORY_MANA, skew_strength: float = AS_SKEW_STRENGTH,
    unwind_bonus: float = UNWIND_SPREAD_BONUS, hold_hours: float = 0.0,
    stale_bonus: float = STALE_UNWIND_BONUS, stale_hours: float = STALE_HOLD_HOURS,
) -> dict[str, float | None]:
    ratio = clamp(net_yes_mana / max(max_net_inv, 1.0), -1.0, 1.0)
    abs_r = abs(ratio)
    eff_r = (0.6 * ratio) if abs_r < 0.5 else math.copysign(0.3 + (abs_r - 0.5) * 1.5, ratio)
    skew = -skew_strength * eff_r
    eff_unwind = unwind_bonus + (stale_bonus if hold_hours >= stale_hours and abs(net_yes_mana) > 0.5 else 0.0)
    hs_yes = half_spread - (eff_unwind if net_yes_mana < -0.5 else 0.0)
    hs_no = half_spread - (eff_unwind if net_yes_mana > 0.5 else 0.0)
    q_yes: float | None = round(clamp(mid_prob - max(0.03, hs_yes) + skew, QUOTE_CLAMP_MIN, QUOTE_CLAMP_MAX), 2)
    q_no: float | None = round(clamp(mid_prob + max(0.03, hs_no) + skew, QUOTE_CLAMP_MIN, QUOTE_CLAMP_MAX), 2)
    if net_yes_mana >= max_net_inv:
        q_yes = None
    if net_yes_mana <= -max_net_inv:
        q_no = None
    if q_yes is not None and q_yes >= mid_prob:
        q_yes = round(clamp(math.floor((mid_prob - 0.01) * 100.0) / 100.0, QUOTE_CLAMP_MIN, QUOTE_CLAMP_MAX), 2)
        if q_yes >= mid_prob:
            q_yes = None
    if q_no is not None and q_no <= mid_prob:
        q_no = round(clamp(math.ceil((mid_prob + 0.01) * 100.0) / 100.0, QUOTE_CLAMP_MIN, QUOTE_CLAMP_MAX), 2)
        if q_no <= mid_prob:
            q_no = None
    if q_yes is not None and q_no is not None and (q_no - q_yes) < MIN_TOTAL_SPREAD - 1e-9:
        return {"YES": None, "NO": None}
    return {"YES": q_yes, "NO": q_no}


def compute_expires_at_ms(now_ms: int, ttl_min: int = ORDER_TTL_MIN) -> int:
    return int(now_ms + ttl_min * 60_000)


def is_open_limit_order(b: dict[str, Any]) -> bool:
    if b.get("isCancelled") or b.get("isFilled"):
        return False
    order_amt = float(b.get("orderAmount") or 0.0)
    if order_amt <= 0.0 or b.get("limitProb") is None:
        return False
    fills = b.get("fills")
    if isinstance(fills, list) and fills:
        return sum(float(f.get("amount") or 0.0) for f in fills) < order_amt - 0.01
    return float(b.get("amount") or 0.0) < order_amt - 0.01


def is_mm_managed_order(b: dict[str, Any]) -> bool:
    if not is_open_limit_order(b) or float(b.get("orderAmount") or 0.0) > MM_MAX_ORDER_AMOUNT + 1e-6:
        return False
    created = float(b.get("createdTime") or 0.0)
    expires = b.get("expiresAt")
    if expires is None or created <= 0.0:
        return False
    return 0.0 < ((float(expires) - created) / 60_000.0) <= MAX_MM_TTL_SIGNATURE_MIN


def remaining_order_mana(b: dict[str, Any]) -> float:
    order_amt = float(b.get("orderAmount") or 0.0)
    fills = b.get("fills")
    if isinstance(fills, list) and fills:
        return max(0.0, order_amt - sum(float(f.get("amount") or 0.0) for f in fills))
    return max(0.0, order_amt - float(b.get("amount") or 0.0))


def compute_positions_and_hold_hours(bets: list[dict[str, Any]], now_ms: int) -> tuple[dict[str, float], dict[str, float]]:
    by_mkt: dict[str, list[tuple[int, float]]] = {}
    for b in bets:
        if b.get("isRedemption") or b.get("isAnte"):
            continue
        cid = str(b.get("contractId") or "")
        amt = float(b.get("amount") or 0.0)
        if not cid or amt == 0.0:
            continue
        outcome = str(b.get("outcome") or "").upper()
        signed = amt if outcome == "YES" else (-amt if outcome == "NO" else 0.0)
        if signed == 0.0:
            continue
        by_mkt.setdefault(cid, []).append((int(b.get("createdTime") or 0), signed))

    net_pos: dict[str, float] = {}
    hold_hours: dict[str, float] = {}
    for cid, evs in by_mkt.items():
        evs.sort(key=lambda t: t[0])
        bal = 0.0
        opened_ts: int | None = None
        for ts, signed in evs:
            prev = bal
            bal += signed
            if abs(bal) < 0.5:
                opened_ts = None
            elif opened_ts is None or (prev * bal < 0):
                opened_ts = ts
        net_pos[cid] = bal
        if abs(bal) >= 0.5 and opened_ts is not None:
            hold_hours[cid] = max(0.0, (now_ms - opened_ts) / 3_600_000.0)
    return net_pos, hold_hours


def _is_toxic_mm_fill(b: dict[str, Any], cutoff_ms: float) -> bool:
    if float(b.get("createdTime") or 0.0) < cutoff_ms:
        return False
    order_amt = float(b.get("orderAmount") or 0.0)
    lp_raw = b.get("limitProb")
    if lp_raw is None or order_amt <= 0.0 or order_amt > MM_MAX_ORDER_AMOUNT + 1e-6 or not (b.get("fills") or []):
        return False
    lp = float(lp_raw)
    pa = float(b.get("probAfter") if b.get("probAfter") is not None else lp)
    outcome = str(b.get("outcome") or "").upper()
    return (outcome == "YES" and pa < lp - 0.02) or (outcome == "NO" and pa > lp + 0.02)


def get_toxic_cooldown_markets(
    user_bets: list[dict[str, Any]], now_ms: int, cooldown_hours: float = TOXIC_COOLDOWN_HOURS,
) -> set[str]:
    cutoff = now_ms - cooldown_hours * 3_600_000.0
    return {str(b["contractId"]) for b in user_bets if b.get("contractId") and _is_toxic_mm_fill(b, cutoff)}


def estimate_toxic_fills(user_bets: list[dict[str, Any]], now_ms: int, window_hours: float = 48.0) -> tuple[int, int]:
    cutoff = now_ms - window_hours * 3_600_000.0
    checked = toxic = 0
    for b in user_bets:
        if float(b.get("createdTime") or 0.0) < cutoff:
            continue
        order_amt = float(b.get("orderAmount") or 0.0)
        if b.get("limitProb") is None or order_amt <= 0.0 or order_amt > MM_MAX_ORDER_AMOUNT + 1e-6 or not (b.get("fills") or []):
            continue
        checked += 1
        if _is_toxic_mm_fill(b, cutoff):
            toxic += 1
    return checked, toxic


def should_skip_market_for_collision(abs_pos_mana: float, has_foreign_open_order: bool) -> bool:
    return (abs_pos_mana > COLLISION_POS_SKIP_MANA) or has_foreign_open_order


def run_bot() -> int:
    t0 = time.monotonic()
    now_ms = int(time.time() * 1000)
    log(
        f"START manifold_mm_bot v4 | dry_run={DRY_RUN} | scan={SCAN_LIMIT}->{MAX_ACTIVE_MARKETS} "
        f"tiers=({SPREAD_CALM:.3f}/{SPREAD_MID:.3f}/{SPREAD_HIGH:.3f}) jump<={MAX_RECENT_JUMP:.3f} "
        f"skew={AS_SKEW_STRENGTH:.3f}(concave) unwind=-{UNWIND_SPREAD_BONUS:.3f} "
        f"stale=-{STALE_UNWIND_BONUS:.3f}>={STALE_HOLD_HOURS:.0f}h boost={CLOSE_BOOST_MULT:.2f}x(14-90d) "
        f"cb=+{TOXIC_CB_WIDEN:.3f}(>{TOXIC_CB_THRESHOLD_PCT:.0f}%/>={TOXIC_CB_MIN_FILLS}) "
        f"liq_adj=±{LIQ_SPREAD_ADJ:.3f} max_bet=M{MAX_BET_MANA:.1f} max_exp=M{MAX_TOTAL_EXPOSURE:.1f} ttl={ORDER_TTL_MIN}m"
    )

    user_id = ""
    balance = 0.0
    user_bets: list[dict[str, Any]] = []
    if API_KEY:
        try:
            me = api_request("GET", "/v0/me", auth=True)
            user_id = str(me.get("id") or "")
            balance = float(me.get("balance") or 0.0)
            log(f"ME: user={me.get('username', '?')} balance=M{balance:.2f}")
            if user_id:
                user_bets = api_request("GET", "/v0/bets", params={"userId": user_id, "limit": 300})
        except Exception as e:
            log(f"WARN: /v0/me or user bets failed: {e}")
            if not DRY_RUN:
                return 1
    else:
        log("INFO: MANIFOLD_API_KEY not set — running public-only DRY_RUN scan.")

    open_mm_orders: list[dict[str, Any]] = []
    foreign_open_markets: set[str] = set()
    for b in user_bets:
        if not is_open_limit_order(b):
            continue
        cid = str(b.get("contractId") or "")
        if is_mm_managed_order(b):
            open_mm_orders.append(b)
        elif cid:
            foreign_open_markets.add(cid)

    net_pos, hold_hours = compute_positions_and_hold_hours(user_bets, now_ms)
    active_pos_count = sum(1 for v in net_pos.values() if abs(v) >= 1.0)
    cooldown_mkts = get_toxic_cooldown_markets(user_bets, now_ms, TOXIC_COOLDOWN_HOURS)
    toxic_checked, toxic_hits = estimate_toxic_fills(user_bets, now_ms)
    toxic_pct = (100.0 * toxic_hits / toxic_checked) if toxic_checked > 0 else 0.0
    cb_active = should_trigger_toxic_cb(toxic_checked, toxic_pct)
    cb_widen = TOXIC_CB_WIDEN if cb_active else 0.0
    if cb_active:
        log(f"[CB_ACTIVE] 48h toxic={toxic_hits}/{toxic_checked} ({toxic_pct:.1f}% > {TOXIC_CB_THRESHOLD_PCT:.1f}%) widening all spreads +{TOXIC_CB_WIDEN:.3f}")

    cancelled = 0
    for b in open_mm_orders:
        bid, cid = str(b.get("id") or ""), str(b.get("contractId") or "")
        if not bid:
            continue
        if DRY_RUN:
            log(f"[DRY_CANCEL] id={bid} mkt={cid} amt=M{remaining_order_mana(b):.2f}")
            cancelled += 1
        else:
            try:
                api_request("POST", f"/v0/bet/cancel/{bid}", auth=True)
                cancelled += 1
                log(f"[CANCEL] id={bid} mkt={cid}")
            except Exception as e:
                log(f"WARN: cancel failed id={bid}: {e}")

    raw_markets = fetch_paginated_markets(SCAN_LIMIT)
    stats: dict[str, Any] = {
        "scanned": len(raw_markets), "eligible": 0, "skipped_kw": 0, "skipped_age": 0,
        "skipped_cool": 0, "skipped_coll": 0, "skipped_vol": 0, "skipped_vel": 0,
        "skipped_whale": 0, "skipped_stall": 0, "quoted": 0, "exposure": 0.0,
    }
    candidates: list[tuple[float, dict[str, Any], float]] = []

    for m in raw_markets:
        ok, reason = is_eligible_market_static(m, now_ms)
        if not ok:
            if reason == "keyword":
                stats["skipped_kw"] += 1
            elif reason == "too_new":
                stats["skipped_age"] += 1
            continue
        cid = str(m.get("id") or "")
        if not cid:
            continue
        if cid in cooldown_mkts:
            stats["skipped_cool"] += 1
            continue
        pos_mana = net_pos.get(cid, 0.0)
        if should_skip_market_for_collision(abs(pos_mana), cid in foreign_open_markets):
            stats["skipped_coll"] += 1
            continue
        try:
            recent = api_request("GET", "/v0/bets", params={"contractId": cid, "limit": VOL_LOOKBACK_BETS})
            if not isinstance(recent, list):
                recent = []
        except Exception as e:
            log(f"WARN: bets fetch failed mkt={cid}: {e}")
            continue
        ok_b, b_reason, swing = analyze_recent_bets(recent, now_ms, VOL_LOOKBACK_HOURS, MAX_RECENT_JUMP)
        if not ok_b:
            if b_reason in ("vol_swing", "single_jump"):
                stats["skipped_vol"] += 1
            elif b_reason == "velocity":
                stats["skipped_vel"] += 1
            elif b_reason == "whale_conc":
                stats["skipped_whale"] += 1
            elif b_reason == "stalled":
                stats["skipped_stall"] += 1
            continue
        close_days = (float(m["closeTime"]) - now_ms) / 86_400_000.0
        sc = score_market_candidate(float(m.get("totalLiquidity") or 0.0), swing, float(m["probability"]), close_days)
        candidates.append((sc, m, swing))

    candidates.sort(key=lambda t: t[0], reverse=True)
    stats["eligible"] = len(candidates)
    tier_counts = {"CALM": 0, "MID": 0, "HIGH": 0, "FIXED": 0}
    expires_at = compute_expires_at_ms(now_ms, ORDER_TTL_MIN)
    active_markets_quoted = 0

    for sc, m, swing in candidates:
        if active_markets_quoted >= MAX_ACTIVE_MARKETS or stats["exposure"] + MAX_BET_MANA > MAX_TOTAL_EXPOSURE:
            break
        cid = str(m.get("id") or "")
        liq = float(m.get("totalLiquidity") or 0.0)
        mid = float(m["probability"])
        pos_mana = net_pos.get(cid, 0.0)
        held_h = hold_hours.get(cid, 0.0)
        tier, hs = select_dynamic_spread(swing, liq, cb_widen=cb_widen)
        tier_counts[tier] = tier_counts.get(tier, 0) + 1
        quotes = compute_quotes(mid, hs, pos_mana, MAX_NET_INVENTORY_MANA, AS_SKEW_STRENGTH, UNWIND_SPREAD_BONUS, held_h)
        placed_any = False
        stale_tag = " STALE" if held_h >= STALE_HOLD_HOURS and abs(pos_mana) > 0.5 else ""

        for side in ("YES", "NO"):
            lp = quotes[side]
            if lp is None:
                continue
            if stats["exposure"] + MAX_BET_MANA > MAX_TOTAL_EXPOSURE:
                break
            if not DRY_RUN and balance > 0 and stats["exposure"] + MAX_BET_MANA > balance * 0.90:
                break
            q_short = str(m.get("question") or "")[:44]
            if DRY_RUN:
                log(
                    f"[DRY_QUOTE] {side:<3s} {tier:<4s}{stale_tag} sw={swing:.3f} hs={hs:.3f} sc={sc:.0f} "
                    f"mkt={cid} mid={mid:.2f} lim={lp:.2f} amt=M{MAX_BET_MANA:.1f} net={pos_mana:+.1f} | {q_short}"
                )
                stats["quoted"] += 1
                stats["exposure"] += MAX_BET_MANA
                placed_any = True
            else:
                payload = {
                    "amount": round(MAX_BET_MANA, 2), "contractId": cid,
                    "outcome": side, "limitProb": lp, "expiresAt": expires_at,
                }
                try:
                    resp = api_request("POST", "/v0/bet", body=payload, auth=True)
                    log(
                        f"[QUOTE] {side:<3s} {tier:<4s}{stale_tag} sw={swing:.3f} hs={hs:.3f} sc={sc:.0f} "
                        f"id={resp.get('betId', '?')} mkt={cid} mid={mid:.2f} lim={lp:.2f} "
                        f"amt=M{MAX_BET_MANA:.1f} net={pos_mana:+.1f} | {q_short}"
                    )
                    stats["quoted"] += 1
                    stats["exposure"] += MAX_BET_MANA
                    placed_any = True
                except Exception as e:
                    log(f"WARN: quote failed {side} mkt={cid}: {e}")
        if placed_any:
            active_markets_quoted += 1

    log(
        f"DONE ({time.monotonic() - t0:.1f}s): scanned={stats['scanned']} eligible={stats['eligible']} "
        f"tiers=(C:{tier_counts['CALM']},M:{tier_counts['MID']},H:{tier_counts['HIGH']}) cb={int(cb_active)} "
        f"skip=(kw:{stats['skipped_kw']},age:{stats['skipped_age']},cool:{stats['skipped_cool']},"
        f"coll:{stats['skipped_coll']},vol:{stats['skipped_vol']},vel:{stats['skipped_vel']},"
        f"whale:{stats['skipped_whale']},stall:{stats['skipped_stall']}) "
        f"pos={active_pos_count} open_mm={len(open_mm_orders)} cancel={cancelled} "
        f"foreign={len(foreign_open_markets)} quoted={stats['quoted']} mkts={active_markets_quoted} "
        f"exp=M{stats['exposure']:.1f}/M{MAX_TOTAL_EXPOSURE:.1f} "
        f"toxic={toxic_hits}/{toxic_checked} ({toxic_pct:.1f}%) dry_run={DRY_RUN}"
    )
    return 0


def run_self_test() -> None:
    now_ms = 1_800_000_000_000
    assert select_dynamic_spread(0.010, 3500.0) == ("CALM", 0.065)
    assert select_dynamic_spread(0.020, 4500.0) == ("MID", 0.072)
    assert select_dynamic_spread(0.030, 2500.0) == ("HIGH", 0.118)
    assert select_dynamic_spread(0.010, 3500.0, cb_widen=TOXIC_CB_WIDEN) == ("CALM", 0.08)
    assert should_trigger_toxic_cb(3, 33.3) is True and should_trigger_toxic_cb(2, 50.0) is False
    assert abs(score_market_candidate(3000, 0.01, 0.50, 30.0) / score_market_candidate(3000, 0.01, 0.50, 10.0) - CLOSE_BOOST_MULT) < 1e-9
    q_fresh = compute_quotes(0.50, 0.080, net_yes_mana=6.0, max_net_inv=10.0, hold_hours=0.0)
    q_stale = compute_quotes(0.50, 0.080, net_yes_mana=6.0, max_net_inv=10.0, hold_hours=20.0)
    assert q_stale["NO"] is not None and q_fresh["NO"] is not None and q_stale["NO"] <= q_fresh["NO"]
    assert compute_quotes(0.50, 0.080, net_yes_mana=10.0, max_net_inv=10.0)["YES"] is None
    assert compute_quotes(0.50, 0.080, net_yes_mana=-10.0, max_net_inv=10.0)["NO"] is None
    assert is_excluded_by_keywords("Will the Chiefs win the NFL game?")
    assert not is_excluded_by_keywords("Will fusion power hit grid before 2032?")
    assert should_skip_market_for_collision(16.0, False) and should_skip_market_for_collision(5.0, True)
    log(f"SELF-TEST OK | v4 {SCAN_LIMIT}->{MAX_ACTIVE_MARKETS}xM{MAX_BET_MANA:.0f} | fresh={q_fresh} stale={q_stale}")


if __name__ == "__main__":
    if "--self-test" in sys.argv:
        run_self_test()
        sys.exit(0)
    sys.exit(run_bot())
