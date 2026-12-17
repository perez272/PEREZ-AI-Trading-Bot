from __future__ import annotations

import json
import os
import sqlite3
from datetime import datetime, timezone, timedelta
from pathlib import Path
from typing import Any

from src.alternative_market_data import get_upstox_client
from src.surge_trade_gate import SurgeEvidence, validate_surge
from src.trade_engine import create_trade
from src.active_position_guard import release_contract
from src.upgrade_config import OPTION_MAX_PREMIUM
from src.paper_trade_lifecycle import record_event
from src.spread_checker import is_spread_safe

MAX_EVENT_AGE_SECONDS = 60.0
TIER1_DB = Path(os.getenv("TIER1_OPTION_MEMORY", "data/memory/tier1_option_moves.sqlite3"))
CLAIM_TABLE = "surge_bridge_claims"


def _num(value: Any, default: float = 0.0) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def _quote_value(quote: dict[str, Any], *keys: str) -> float:
    for key in keys:
        value = _num(quote.get(key))
        if value > 0:
            return value
    return 0.0


def _book_prices(quote: dict[str, Any]) -> tuple[float, float]:
    depth = quote.get("depth") or {}
    buys = depth.get("buy") or []
    sells = depth.get("sell") or []
    bid = _num(buys[0].get("price")) if buys and isinstance(buys[0], dict) else 0.0
    ask = _num(sells[0].get("price")) if sells and isinstance(sells[0], dict) else 0.0
    bid = bid or _num(quote.get("bid_price"))
    ask = ask or _num(quote.get("ask_price"))
    return bid, ask


def _event_age(event: dict[str, Any]) -> float:
    raw = event.get("detection_ts") or event.get("observed_ts")
    if not raw:
        return 999999.0
    try:
        ts = datetime.fromisoformat(str(raw).replace("Z", "+00:00"))
        if ts.tzinfo is None:
            ts = ts.replace(tzinfo=timezone.utc)
        age = (datetime.now(timezone.utc) - ts).total_seconds()
        return age if age >= 0 else 999999.0
    except (TypeError, ValueError):
        return 999999.0


def _features(event: dict[str, Any]) -> dict[str, Any]:
    value = event.get("features")
    if isinstance(value, dict):
        return value
    raw = event.get("features_json")
    if raw:
        try:
            value = json.loads(raw)
            return value if isinstance(value, dict) else {}
        except (TypeError, ValueError, json.JSONDecodeError):
            pass
    return {}


def _claim_event(event_id: int) -> bool:
    """Atomically claim an event so main.py and the bridge worker cannot duplicate it."""
    TIER1_DB.parent.mkdir(parents=True, exist_ok=True)
    with sqlite3.connect(TIER1_DB, timeout=5) as db:
        db.execute(f"CREATE TABLE IF NOT EXISTS {CLAIM_TABLE} (event_id INTEGER PRIMARY KEY, claimed_at TEXT NOT NULL)")
        cur = db.execute(f"INSERT OR IGNORE INTO {CLAIM_TABLE}(event_id, claimed_at) VALUES (?, ?)", (int(event_id), datetime.now(timezone.utc).isoformat()))
        return cur.rowcount == 1


def _underlying_move_5m_pct(client: Any, symbol: str) -> float | None:
    """Return a five-minute move only from six fresh, consecutive 1-minute candles."""
    candles = client.get_candles(symbol, interval_minutes=1)
    if not isinstance(candles, list) or len(candles) < 6:
        return None
    try:
        recent = candles[-6:]
        stamps = []
        closes = []
        for row in recent:
            if not isinstance(row, (list, tuple)) or len(row) < 5:
                return None
            stamp = datetime.fromisoformat(str(row[0]).replace("Z", "+00:00"))
            if stamp.tzinfo is None:
                stamp = stamp.replace(tzinfo=timezone(timedelta(hours=5, minutes=30)))
            stamps.append(stamp.astimezone(timezone.utc))
            closes.append(float(row[4]))
        if any(value <= 0 for value in closes):
            return None
        gaps = [(b - a).total_seconds() for a, b in zip(stamps, stamps[1:])]
        if any(gap < 30 or gap > 90 for gap in gaps):
            return None
        age = (datetime.now(timezone.utc) - stamps[-1]).total_seconds()
        if age < -5 or age > 120:
            return None
        return (closes[-1] - closes[0]) / closes[0] * 100.0
    except (TypeError, ValueError, IndexError, OverflowError):
        return None


def _underlying_direction_check(option_type: str, move_5m_pct: float | None) -> tuple[bool, str]:
    """Fail closed unless a fresh underlying move confirms option direction."""
    if move_5m_pct is None:
        return False, "UNDERLYING_CONFIRMATION_UNAVAILABLE"
    if option_type == "CE" and move_5m_pct > 0:
        return True, "UNDERLYING_CONFIRMED"
    if option_type == "PE" and move_5m_pct < 0:
        return True, "UNDERLYING_CONFIRMED"
    return False, "UNDERLYING_NOT_CONFIRMED"


def _release_event(event_id: int) -> None:
    try:
        with sqlite3.connect(TIER1_DB, timeout=5) as db:
            db.execute(f"DELETE FROM {CLAIM_TABLE} WHERE event_id=?", (int(event_id),))
    except Exception:
        pass



def _days_to_expiry_ist(raw_expiry: str) -> int | None:
    from datetime import datetime
    from zoneinfo import ZoneInfo
    raw = str(raw_expiry or "").strip()
    if not raw:
        return None
    today_ist = datetime.now(ZoneInfo("Asia/Kolkata")).date()
    for fmt in ("%Y-%m-%d", "%d-%b-%y", "%d %b %y", "%d/%m/%Y", "%d-%m-%Y"):
        try:
            d = datetime.strptime(raw.upper(), fmt).date()
            return (d - today_ist).days
        except ValueError:
            continue
    return None


def evaluate_pending_surge(event: dict[str, Any]) -> dict[str, Any]:
    """Validate one persisted early event against a fresh Upstox quote."""
    symbol = str(event.get("symbol") or "").upper().strip()
    option_type = str(event.get("option_type") or "").upper().strip()
    instrument_key = str(event.get("instrument_key") or "").strip()
    expiry = str(event.get("expiry") or "").strip()
    strike = _num(event.get("strike"))
    features = _features(event)
    detector_score = _num(event.get("score"))
    volume_ratio = _num(event.get("volume_ratio"), 999.0)
    if detector_score >= 65.0 and volume_ratio < 0.20:
        return {
            "eligible": False,
            "terminal": True,
            "reason": "LEARNED_LOW_VOLUME_GUARD",
            "reasons": ["LEARNED_LOW_VOLUME_GUARD"],
        }
    if _event_age(event) > MAX_EVENT_AGE_SECONDS:
        return {"eligible": False, "terminal": True, "reason": "STALE_EARLY_EVENT", "reasons": ["STALE_EARLY_EVENT"]}
    max_dte = int(__import__("os").environ.get("SURGE_MAX_DAYS_TO_EXPIRY", "2"))
    dte = _days_to_expiry_ist(expiry)
    if dte is None or dte < 0 or dte > max_dte:
        return {"eligible": False, "terminal": True, "reason": "OUTSIDE_EXPIRY_WINDOW", "reasons": ["OUTSIDE_EXPIRY_WINDOW"]}
    client = get_upstox_client()
    if not client.available():
        return {"eligible": False, "terminal": False, "reason": "UPSTOX_UNAVAILABLE", "reasons": ["UPSTOX_UNAVAILABLE"]}
    contract = client.resolve_option_by_instrument_key(symbol, instrument_key, expiry=expiry or None)
    if not contract:
        return {"eligible": False, "terminal": False, "reason": "EXACT_CONTRACT_UNRESOLVED", "reasons": ["EXACT_CONTRACT_UNRESOLVED"]}
    quote = client.get_full_quote(instrument_key)
    if not quote:
        return {"eligible": False, "terminal": False, "reason": "FRESH_OPTION_QUOTE_UNAVAILABLE", "reasons": ["FRESH_OPTION_QUOTE_UNAVAILABLE"]}
    if not is_spread_safe(quote):
        return {"eligible": False, "terminal": True, "reason": "TRADE_BLOCKED_SPREAD", "reasons": ["TRADE_BLOCKED_SPREAD"], "quote": quote}
    ltp = _quote_value(quote, "last_price", "last_traded_price", "ltp")
    volume = _quote_value(quote, "volume", "tradeVolume")
    oi = _quote_value(quote, "oi", "opnInterest")
    iv = _num(features.get("iv"))
    bid, ask = _book_prices(quote)
    spread_pct = ((ask - bid) / ltp * 100.0) if ltp > 0 and bid > 0 and ask >= bid else 999.0
    slippage_pct = ((ask - ltp) / ltp * 100.0) if ltp > 0 and ask > 0 else 999.0
    evidence = SurgeEvidence(
        symbol=symbol, option_type=option_type, instrument_key=instrument_key, expiry=expiry, strike=strike,
        ltp=ltp, bid=bid, ask=ask, volume=volume, oi=oi, iv=iv,
        move_1m_pct=_num(event.get("move_1m_pct")), move_3m_pct=_num(event.get("move_3m_pct")),
        move_5m_pct=_num(event.get("move_5m_pct")), velocity=_num(event.get("velocity")),
        acceleration=_num(event.get("acceleration")), volume_ratio=_num(event.get("volume_ratio")),
        spread_pct=spread_pct, slippage_pct=slippage_pct, detector_score=_num(event.get("score")),
    )
    gate = validate_surge(evidence, OPTION_MAX_PREMIUM)
    underlying_move_5m_pct = _underlying_move_5m_pct(client, symbol)
    underlying_aligned, underlying_reason = _underlying_direction_check(
        option_type, underlying_move_5m_pct
    )
    gate.setdefault("stages", {})["underlying_direction"] = {
        "passed": underlying_aligned,
        "move_5m_pct": underlying_move_5m_pct,
        "option_type": option_type,
        "reason": underlying_reason,
    }
    if not underlying_aligned:
        gate["eligible"] = False
        gate["reasons"].append(underlying_reason)
        gate["decision"] = "NO TRADE"
    return {
        "eligible": bool(gate["eligible"]), "terminal": True,
        "reason": ", ".join(gate["reasons"]) or "SURGE_GATE_PASSED", "reasons": gate["reasons"],
        "gate": gate, "stages": gate.get("stages", {}),
        "contract": contract, "quote": quote, "ltp": ltp, "evidence": evidence,
        "underlying_move_5m_pct": underlying_move_5m_pct,
    }


def create_surge_trade(event: dict[str, Any], capital: float, risk_manager: Any) -> tuple[dict[str, Any] | None, dict[str, Any]]:
    """Create an exact-contract paper trade after surge + risk validation."""
    event_id = int(event.get("id"))
    if not _claim_event(event_id):
        return None, {"eligible": False, "terminal": False, "reason": "EVENT_ALREADY_CLAIMED", "reasons": ["EVENT_ALREADY_CLAIMED"]}
    # A transient provider/validation exception must not strand the event
    # in the claim table forever. Release the claim and let the worker retry.
    try:
        result = evaluate_pending_surge(event)
    except Exception:
        _release_event(event_id)
        raise

    if not result.get("eligible"):
        if not result.get("terminal"):
            _release_event(event_id)
        return None, result
    symbol = str(event.get("symbol") or "").upper().strip()
    option_type = str(event.get("option_type") or "").upper().strip()
    signal = "BUY CE" if option_type == "CE" else "BUY PE"
    allowed, reason, summary = __import__("src.risk_manager", fromlist=["can_open_new_trade"]).can_open_new_trade(3, None, capital)
    if not allowed:
        _release_event(event_id)
        result["eligible"] = False
        result["terminal"] = False
        result["reason"] = f"RISK_BLOCK:{reason}"
        result["reasons"] = [f"RISK_BLOCK:{reason}"]
        return None, result
    import uuid
    trade_id = str(uuid.uuid4())
    lineage_id = str(event.get("lineage_id") or trade_id)

    allowed, reason = risk_manager.can_open_trade(trade_id, lineage_id=lineage_id)
    if not allowed:
        _release_event(event_id)
        result["eligible"] = False
        result["terminal"] = False
        result["reason"] = f"RISK_MANAGER:{reason}"
        result["reasons"] = [result["reason"]]
        return None, result

    contract = dict(result["contract"])
    contract["ltp"] = result["ltp"]
    contract["live_option_quote"] = result["quote"]
    contract["data_source"] = "upstox_surge_fresh_quote"
    trade = create_trade(
        symbol, float(event.get("strike") or 0.0), signal, capital,
        resolved_contract=contract,
        learning_candidate=event,
        strategy="SURGE_EARLY_EXPLOSIVE",
        trade_id=trade_id,
        defer_open_event=True,
    )
    if trade.get("status") != "PAPER TRADE ACTIVE":
        if trade.get("contract"):
            release_contract(trade["contract"], trade.get("trade_id"))
        result["eligible"] = False
        result["terminal"] = True
        result["reason"] = trade.get("reason", trade.get("status", "CREATE_TRADE_FAILED"))
        result["reasons"] = [result["reason"]]
        return None, result
    trade["trade_id"] = trade_id
    trade["lineage_id"] = lineage_id
    trade["strategy"] = "SURGE_EARLY_EXPLOSIVE"
    trade["detected_at"] = str(event.get("detection_ts") or event.get("observed_ts") or trade.get("detected_at") or "")
    # Preserve original SURGE signal evidence for canonical P&L learning.
    trade["event_key"] = event.get("event_key")
    trade["surge_score"] = event.get("score", result["gate"]["score"])
    trade["surge_reasons"] = event.get("reasons", result["gate"]["reasons"])
    trade["surge_move_1m_pct"] = result["evidence"].move_1m_pct
    trade["surge_move_3m_pct"] = result["evidence"].move_3m_pct
    trade["surge_move_5m_pct"] = result["evidence"].move_5m_pct
    trade["option_live_ltp_at_gate"] = result["ltp"]
    try:
        risk_manager.register_entry(trade_id, float(trade["entry"]), lineage_id=lineage_id)
    except Exception as exc:
        release_contract(trade["contract"], trade_id)
        _release_event(event_id)
        result["eligible"] = False
        result["terminal"] = False
        result["reason"] = f"RISK_REGISTRATION_FAILED:{type(exc).__name__}"
        result["reasons"] = [result["reason"]]
        return None, result

    # Promote only after risk registration is durable. Keep PENDING on failure.
    try:
        from src.active_position_guard import mark_claim_active
        mark_claim_active(trade["contract"], trade_id, trade)
    except Exception as exc:
        result["eligible"] = False
        result["terminal"] = False
        result["reason"] = f"CLAIM_ACTIVATION_FAILED:{type(exc).__name__}"
        result["reasons"] = [result["reason"]]
        return None, result

    record_event(trade, "DETECTED", ts=trade["detected_at"] or None,
                 score=trade.get("surge_score"),
                 move_5m_pct=trade.get("surge_move_5m_pct"), event_id=event_id)
    record_event(
        trade, "OPEN", ts=trade["opened_at"], entry=trade["entry"],
        quantity=trade["quantity"], investment=trade["investment"],
        stop_loss=trade["stop_loss"], target1=trade["target1"],
        target2=trade["target2"], detected_at=trade.get("detected_at") or None,
    )
    return trade, result
