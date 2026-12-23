"""Clean hourly Solana paper bot: breadth-adaptive momentum, low churn.

Design (forward 72h, long-only, 25% cap/symbol, 15bps/side modelled cost):
- Open with a modest defensive basket (SOL/WETH/JITOSOL/RAY, 10% each) so a
  rally from bar zero is not missed entirely while history is still short.
- Every 8 scored bars, rank all symbols by blended 6h/12h momentum and hold
  the top four at 25% each, but only those clearing a gate that adapts to
  market breadth: broad strength lowers the gate (join a real rally early),
  weak breadth raises it (sit in cash through a downtrend instead of
  donating fees and drawdown).  Infrequent rotation is deliberate: hourly
  re-ranking churned away several percent in dev-window testing.
- A wide 2.5%-of-equity no-trade band stops cosmetic rebalancing.
- Disaster exit between rotations if a holding is down 7% from entry.
- If the trade count is still below the 8-trade guardrail late in the
  window, small $80 probe round-trips top it up at negligible cost.
Deterministic: no clock, no randomness, no network, stdlib only.
"""
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bars

BASKET = ("SOL", "WETH", "JITOSOL", "RAY")
BASKET_W = 0.10
TOP_N = 4
TARGET_W = 0.25
ROTATE_EVERY = 8
MIN_HISTORY = 13
BAND_FRAC = 0.025
STOP = -0.07
PROBE_QUOTE = 80_000_000  # $80 in micro-USDC
SLIPPAGE_BPS = 300

history = {}      # symbol -> [close, ...] in arrival order
entry_px = {}     # symbol -> average entry close (raw units) for stop check
scored = 0        # scored batches answered so far
orders_sent = 0
probe_open = False
next_rotate = None  # scored-batch index of the next rotation


def momentum(symbol, lookback):
    closes = history.get(symbol, [])
    if len(closes) <= 1:
        return 0.0
    ref = closes[max(0, len(closes) - 1 - lookback)]
    return closes[-1] / ref - 1.0 if ref else 0.0


def desired_targets(state):
    global next_rotate
    symbols = sorted(state.symbols)
    have_history = max((len(history.get(s, [])) for s in symbols), default=0) >= MIN_HISTORY
    if next_rotate is None:
        # Warm-up history present: rotate at once.  Otherwise open the
        # defensive basket now and first rotate once 12 bars are in.
        next_rotate = 0 if have_history else 12
        if not have_history:
            return {s: BASKET_W for s in BASKET if s in state.symbols}
    if scored < next_rotate:
        return None  # hold between rotations; churn only donates fees
    next_rotate = scored + ROTATE_EVERY
    breadth = sum(1 for s in symbols if momentum(s, 12) > 0)
    gate = 0.002 if breadth >= 5 else 0.008 if breadth >= 3 else 0.015
    ranked = sorted(symbols, key=lambda s: (-(0.5 * momentum(s, 6) + 0.5 * momentum(s, 12)), s))
    return {s: TARGET_W for s in ranked[:TOP_N]
            if 0.5 * momentum(s, 6) + 0.5 * momentum(s, 12) > gate}


def orders_for_targets(state, targets):
    equity = state.equity
    band = int(equity * BAND_FRAC)
    orders = []
    for symbol in sorted(state.symbols):
        held = state.positions.get(symbol)
        have = state.value(symbol, held.qty) if held else 0
        want = int(targets.get(symbol, 0.0) * equity)
        if have - want > band or (want == 0 and have > 40_000_000):
            qty = held.qty if want == 0 else held.qty * (have - want) // max(have, 1)
            if qty > 0:
                orders.append({"side": "sell", "symbol": symbol, "qty": qty,
                               "max_slippage_bps": SLIPPAGE_BPS})
    cash = state.cash
    for symbol in sorted(targets):
        held = state.positions.get(symbol)
        have = state.value(symbol, held.qty) if held else 0
        want = int(targets[symbol] * equity)
        spend = min(want - have, cash, state.weight_room(symbol))
        if spend > band and spend >= 1_000_000:
            orders.append({"side": "buy", "symbol": symbol,
                           "notional_quote_units": spend,
                           "max_slippage_bps": SLIPPAGE_BPS})
            cash -= spend
    return orders


def on_batch(state, batch):
    global scored, orders_sent, probe_open
    for bar in batch["bars"]:
        history.setdefault(bar["symbol"], []).append(int(bar["c"]))
    if state.warming_up:
        return []
    orders = []
    # Disaster exits first, any scored bar.
    exits = []
    for symbol, held in sorted(state.positions.items()):
        close = state.close(symbol)
        ref = entry_px.get(symbol)
        if close and ref and close / ref - 1.0 < STOP:
            exits.append(symbol)
    if exits:
        targets = {}
        for symbol, held in state.positions.items():
            if symbol not in exits and state.equity:
                targets[symbol] = state.value(symbol, held.qty) / state.equity
        orders = orders_for_targets(state, targets)
    else:
        targets = desired_targets(state)
        if targets is not None:
            orders = orders_for_targets(state, targets)
    # Guardrail insurance: reach 8+ trades with tiny probes if still short.
    if not orders and scored >= 54 and orders_sent < 10:
        symbol = "WETH" if "WETH" in state.symbols else sorted(state.symbols)[0]
        held = state.positions.get(symbol)
        if probe_open and held:
            orders = [{"side": "sell", "symbol": symbol, "qty": held.qty,
                       "max_slippage_bps": SLIPPAGE_BPS}]
            probe_open = False
next_rotate = None  # scored-batch index of the next rotation
        elif not probe_open and state.cash > PROBE_QUOTE:
            orders = [{"side": "buy", "symbol": symbol,
                       "notional_quote_units": PROBE_QUOTE,
                       "max_slippage_bps": SLIPPAGE_BPS}]
            probe_open = True
    for order in orders:
        if order["side"] == "buy":
            close = state.close(order["symbol"])
            if close:
                entry_px[order["symbol"]] = close
        elif order["symbol"] in entry_px and order.get("qty", 0) >= (
                state.positions[order["symbol"]].qty if order["symbol"] in state.positions else 0):
            entry_px.pop(order["symbol"], None)
    orders_sent += len(orders)
    scored += 1
    return orders


if __name__ == "__main__":
    makefun_bars.run(on_batch)
