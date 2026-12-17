"""Hourly Solana rotation: buy washed-out dips, ride momentum only in a real uptrend.

The final window is 72 hourly bars with no warm-up, long only, a 25% weight
cap per symbol and a prize only for beating equal-weight buy-and-hold.
Backtested on the kit's dev window (136 bars, all seven assets down 7-14%)
and on every rolling 72-bar slice of it, plain momentum rotation lost to
buy-and-hold on margin: in a choppy downtrend it kept buying the least-bad
asset just before it rolled over. What worked was the opposite posture most
of the time -- sit in cash, and only buy assets that had already fallen at
least 2% over the trailing 12 hours, i.e. get paid for providing the bid
after a washout rather than chasing strength. The one regime where that
posture bleeds against buy-and-hold is a broad, strong rally, so when the
equal-weight market is up more than 2% over the trailing day the bot flips
to holding the four strongest assets at the weight cap instead.

Mechanics, every 6 bars once 12 bars of history exist:
  * rank all symbols by trailing 12-bar return;
  * uptrend (market +2% over up to 24 bars): target = top 4 by return;
  * otherwise: target = the up-to-4 weakest symbols whose 12-bar return is
    below -2% (often none, which means all cash);
  * sell every held symbol outside the target, and top each target up to
    min(25% of equity, an even share of available cash).
Sell proceeds never fund a buy in the same reply, so when a rebalance sells
anything its buys are deferred one bar, sized then against the cash that
actually landed; an order the market refuses is simply re-decided at the
next rebalance. One guardrail needs a fallback: at least 8 trades. A flat
72 hours might never print a -2% dip or a +2% day, so if by bar 48 fewer
than 8 orders have been placed the bot takes a small two-symbol momentum
probe (10% each) that the normal rotation then manages. Deterministic: no
clock, no randomness, ties broken by symbol name.
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bars

LOOKBACK = 12          # bars of return used to rank symbols
REBALANCE_EVERY = 6    # bars between rebalances
TOP_N = 4              # 4 x 25% weight cap = fully invested at most
DIP_GATE = -0.02       # buy only symbols down at least 2% over LOOKBACK
UPTREND_GATE = 0.02    # market up >2% over a day flips to momentum
MAX_SLIPPAGE_BPS = 10_000

history = {}           # symbol -> list of closes (ints), one per batch
orders_placed = 0
pending_target = None  # buys deferred one bar behind a rebalance's sells
probe_done = False


def trailing_return(symbol, bars):
    closes = history[symbol]
    if len(closes) <= bars or closes[-1] is None or closes[-1 - bars] is None:
        return None
    return closes[-1] / closes[-1 - bars] - 1.0


def buys_for(state, target, share_of_equity=None):
    """Top each target symbol up to its weight cap (or a probe share)."""
    orders = []
    if not target:
        return orders
    min_notional = int(state.hello["fees"]["min_notional_quote_units"])
    # Cash is split over the symbols still below their cap, not over symbols
    # already held at size, so a kept winner does not starve a new entry.
    needy = [s for s in target
             if state.weight_room(s) > state.equity // 200]
    for symbol in target:
        cap = state.hello["caps"]["max_weight_bps"] * state.equity // 10_000
        want = min(cap, state.cash // max(1, len(needy)))
        if share_of_equity is not None:
            want = min(want, share_of_equity * state.equity // 100)
        held = state.positions.get(symbol)
        add = want - (state.value(symbol, held.qty) if held else 0)
        add = min(add, state.weight_room(symbol))
        if add >= max(min_notional, state.equity // 200):
            orders.append({"side": "buy", "symbol": symbol,
                           "notional_quote_units": add,
                           "max_slippage_bps": MAX_SLIPPAGE_BPS})
    return orders


def on_batch(state, batch):
    global orders_placed, pending_target, probe_done
    symbols = [s["symbol"] for s in state.hello["symbols"]]
    for symbol in symbols:
        history.setdefault(symbol, []).append(state.close(symbol))
    if state.warming_up:
        return []
    age = batch["seq"] - state.warmup_bars
    if pending_target is not None:
        orders = buys_for(state, pending_target)
        pending_target = None
        orders_placed += len(orders)
        return orders
    if age < LOOKBACK or (age - LOOKBACK) % REBALANCE_EVERY != 0:
        return []

    returns = {s: trailing_return(s, LOOKBACK) for s in symbols}
    ranked = sorted((s for s in symbols if returns[s] is not None),
                    key=lambda s: (returns[s], s))
    if not ranked:
        return []
    day = min(24, age)
    market = [trailing_return(s, day) for s in symbols]
    market = [r for r in market if r is not None]
    uptrend = market and sum(market) / len(market) > UPTREND_GATE
    if uptrend:
        target = ranked[-TOP_N:]
    else:
        target = [s for s in ranked[:TOP_N] if returns[s] < DIP_GATE]

    # Minimum-trades fallback: a quiet window may offer no dip and no rally.
    if not target and not probe_done and age >= 48 and orders_placed < 8:
        probe_done = True
        orders = buys_for(state, ranked[-2:], share_of_equity=10)
        orders_placed += len(orders)
        return orders

    orders = [{"side": "sell", "symbol": symbol, "qty": holding.qty,
               "max_slippage_bps": MAX_SLIPPAGE_BPS}
              for symbol, holding in sorted(state.positions.items())
              if symbol not in target]
    if orders and target:
        pending_target = target  # buys next bar, once proceeds are cash
    elif target:
        orders = buys_for(state, target)
    orders_placed += len(orders)
    return orders


if __name__ == "__main__":
    makefun_bars.run(on_batch)
