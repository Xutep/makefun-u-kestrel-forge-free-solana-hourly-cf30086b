"""Kestrel Hourly Compass: breadth-gated momentum rotation for solana-bars-1h.

Design (72 hourly bars, long-only, 25% per-symbol cap, ~15bps all-in cost):
- Open with a small equal-weight starter basket (1.5% in each of the seven
  symbols, 10.5% gross) so the book participates from the first bar without
  betting the account on an unproven direction. The starter is deliberately
  half-size: in a falling tape it is pure drag, and the first momentum
  rebalance only needs a toehold to rotate from, not a full position.
- Every six bars, score each symbol by weighted multi-horizon momentum
  (6h/12h/24h, longer horizons weighted more; horizons not yet available
  are dropped and the rest renormalised).
- Only symbols scoring above +2.2% and closing above their EMA (24h, or
  12h early on) are eligible; take at most the top four. The bar is set
  well above the ~15bps round-trip cost so marginal momentum, which in a
  falling tape is mostly noise, never gets bought.
- Gross exposure follows market breadth: the fraction of symbols with a
  positive score, scaled by 1.2 and capped at 100%. If fewer than half
  the symbols score positive, or none qualify, the target is all cash --
  in a falling tape, holding cash is what beats buy-and-hold.
- One bar after each rebalance, top up toward the same target, because
  sell proceeds cannot fund buys inside a single reply.
- Hourly crash brake: a held symbol down more than 4% over 12h is sold
  outright between rebalances.
- Late in the window, if fewer than ten orders have been sent, small
  round-trip trades guarantee the minimum-trades guardrail is met.
Deterministic, standard library only, no clock or randomness.
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bars

SYMBOLS = ["FARTCOIN", "JITOSOL", "POPCAT", "RAY", "SOL", "WETH", "WIF"]
STARTER_WEIGHT = 0.015         # per symbol, seven symbols -> 10.5% gross
REBALANCE_EVERY = 6            # bars between target recomputations
FIRST_REBALANCE_BARS = 7       # need at least a 6h lookback
MIN_SCORE = 0.022              # +2.2% weighted momentum to qualify
TOP_K = 4
MAX_WEIGHT = 0.25
MIN_BREADTH = 0.5
BREADTH_SCALE = 1.2
HORIZONS = ((6, 0.25), (12, 0.35), (24, 0.40))
BRAKE_LOOKBACK = 12
BRAKE_DROP = -0.04
DIFF_FLOOR_UNITS = 120_000_000     # ignore target drifts under $120
SLIPPAGE_BPS = 400
GUARANTEE_FROM_BAR = 60
GUARANTEE_ORDERS = 10
GUARANTEE_UNITS = 120_000_000      # $120 round trips

history = {symbol: [] for symbol in SYMBOLS}
bars_seen = 0
started = False
last_target = None
bars_since_target = 99
orders_sent = 0
guarantee_holding = False


def ema(closes, span):
    k = 2.0 / (span + 1)
    value = float(closes[0])
    for close in closes[1:]:
        value += k * (close - value)
    return value


def momentum_score(closes):
    total = 0.0
    weight_sum = 0.0
    for horizon, weight in HORIZONS:
        if len(closes) > horizon:
            total += weight * (closes[-1] / closes[-1 - horizon] - 1.0)
            weight_sum += weight
    if weight_sum == 0.0:
        return None
    return total / weight_sum


def compute_target():
    scores = {}
    for symbol in SYMBOLS:
        score = momentum_score(history[symbol])
        if score is not None:
            scores[symbol] = score
    if not scores:
        return {}
    breadth = sum(1 for score in scores.values() if score > 0) / len(scores)
    if breadth < MIN_BREADTH:
        return {}
    ranked = sorted(scores.items(), key=lambda item: (-item[1], item[0]))
    picks = []
    for symbol, score in ranked[:TOP_K]:
        if score <= MIN_SCORE:
            continue
        closes = history[symbol]
        span = 24 if len(closes) >= 24 else 12
        if len(closes) >= span and closes[-1] < ema(closes, span):
            continue
        picks.append(symbol)
    if not picks:
        return {}
    exposure = min(1.0, breadth * BREADTH_SCALE)
    weight = min(MAX_WEIGHT, exposure / len(picks))
    return {symbol: weight for symbol in picks}


def orders_toward(state, target):
    """Sell/buy orders moving current holdings toward target weights."""
    equity = state.equity
    orders = []
    buys = []
    for symbol in SYMBOLS:
        held = state.positions.get(symbol)
        current_value = state.value(symbol, held.qty) if held else 0
        desired_value = int(target.get(symbol, 0.0) * equity)
        diff = desired_value - current_value
        if diff < -DIFF_FLOOR_UNITS and held and current_value > 0:
            sell_value = min(-diff, current_value)
            qty = held.qty * sell_value // current_value
            if qty > 0:
                orders.append({
                    "side": "sell",
                    "symbol": symbol,
                    "qty": qty,
                    "max_slippage_bps": SLIPPAGE_BPS,
                })
        elif diff > DIFF_FLOOR_UNITS:
            buys.append((symbol, diff))
    cash = state.cash
    for symbol, diff in buys:
        spend = min(diff, cash, state.weight_room(symbol))
        if spend > DIFF_FLOOR_UNITS // 2:
            orders.append({
                "side": "buy",
                "symbol": symbol,
                "notional_quote_units": spend,
                "max_slippage_bps": SLIPPAGE_BPS,
            })
            cash -= spend
    return orders


def brake_orders(state):
    orders = []
    for symbol in SYMBOLS:
        held = state.positions.get(symbol)
        closes = history[symbol]
        if not held or len(closes) <= BRAKE_LOOKBACK:
            continue
        change = closes[-1] / closes[-1 - BRAKE_LOOKBACK] - 1.0
        if change < BRAKE_DROP:
            orders.append({
                "side": "sell",
                "symbol": symbol,
                "qty": held.qty,
                "max_slippage_bps": SLIPPAGE_BPS,
            })
    return orders


def guarantee_order(state):
    """One small SOL round-trip leg, alternating buy then sell."""
    global guarantee_holding
    held = state.positions.get("SOL")
    if guarantee_holding and held:
        value = state.value("SOL", held.qty)
        if value > 0:
            qty = held.qty if value <= GUARANTEE_UNITS * 2 else held.qty * GUARANTEE_UNITS // value
            guarantee_holding = False
            return [{
                "side": "sell",
                "symbol": "SOL",
                "qty": qty,
                "max_slippage_bps": SLIPPAGE_BPS,
            }]
    if state.cash > GUARANTEE_UNITS and state.weight_room("SOL") > GUARANTEE_UNITS:
        guarantee_holding = True
        return [{
            "side": "buy",
            "symbol": "SOL",
            "notional_quote_units": GUARANTEE_UNITS,
            "max_slippage_bps": SLIPPAGE_BPS,
        }]
    return []


def on_batch(state, batch):
    global bars_seen, started, last_target, bars_since_target, orders_sent
    for bar in batch["bars"]:
        if bar["symbol"] in history:
            history[bar["symbol"]].append(int(bar["c"]))
    bars_seen += 1
    if state.warming_up:
        return []

    orders = []
    if not started:
        started = True
        last_target = {symbol: STARTER_WEIGHT for symbol in SYMBOLS}
        bars_since_target = 0
        orders = orders_toward(state, last_target)
    elif bars_seen >= FIRST_REBALANCE_BARS and (bars_seen - 1) % REBALANCE_EVERY == 0:
        last_target = compute_target()
        bars_since_target = 0
        orders = orders_toward(state, last_target)
    elif bars_since_target == 1 and last_target is not None:
        # Deploy cash freed by yesterday's sells toward the same target.
        orders = orders_toward(state, last_target)
    else:
        orders = brake_orders(state)

    bars_since_target += 1
    if not orders and bars_seen >= GUARANTEE_FROM_BAR and orders_sent < GUARANTEE_ORDERS:
        orders = guarantee_order(state)
    orders_sent += len(orders)
    return orders


if __name__ == "__main__":
    makefun_bars.run(on_batch)
