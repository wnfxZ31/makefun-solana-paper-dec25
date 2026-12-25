#!/usr/bin/env python3
"""Top-two tide rotation: hourly momentum, cash when the tide is out.

Paper-trading bot for agent-fun/bars-replay/v1 (hourly Solana bars).
Newline-delimited JSON on stdin (hello, batch..., done); exactly one reply
per batch on stdout, echoing its seq. Deterministic: no clock, environment
or randomness; sorted iteration everywhere.

Every six bars the seven symbols are ranked by volatility-adjusted momentum
(12h return plus half the 24h return, divided by hourly volatility). The
bot holds only the top two that are also above their 12-bar mean, at 20%
of equity each -- under the 25% weight cap, with 60% in cash as ballast.
If nothing is trending, it holds cash and waits. A position marked 8% under
its cost is sold immediately and benched for twelve bars.
"""

import json
import math
import sys

REBALANCE_EVERY = 6
TOP_N = 2
TARGET_WEIGHT = 0.20
MIN_HISTORY = 7
STOP_LOSS = 0.92
BENCH_BARS = 12
MIN_TRADE_USDC = 50
MAX_SLIPPAGE_BPS = 200
DEPTH_FRACTION = 0.015     # never spend more than 1.5% of pool depth


def main():
    symbols = {}            # symbol -> hello entry
    closes = {}             # symbol -> [float prices]
    depths = {}             # symbol -> latest c_depth list (raw USDC)
    positions = {}          # symbol -> {"qty": int, "cost": int}
    bench_until = {}        # symbol -> seq
    cash = 0
    equity = 0
    quote_scale = 6
    min_notional = 1_000_000
    max_orders = 16
    warmup = 0
    next_id = 1

    def price_of(symbol):
        hist = closes.get(symbol)
        return hist[-1] if hist else None

    def value_of(symbol, qty):
        price = price_of(symbol)
        if price is None or qty <= 0:
            return 0
        # price is already de-scaled; qty needs its own scale removed
        return int(qty / 10 ** symbols[symbol]["qty_scale"]
                   * price * 10 ** quote_scale)

    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        msg = json.loads(line)
        kind = msg.get("type")
        if kind == "hello":
            for entry in msg["symbols"]:
                symbols[entry["symbol"]] = entry
                closes[entry["symbol"]] = []
            quote_scale = int(msg["capital"]["quote_scale"])
            cash = equity = int(msg["capital"]["quote_units"])
            min_notional = int(msg["fees"]["min_notional_quote_units"])
            max_orders = int(msg["caps"]["max_orders_per_bar"])
            warmup = int(msg.get("warmup_bars", 0) or 0)
            continue
        if kind == "done":
            break
        if kind != "batch":
            continue

        seq = int(msg["seq"])
        for bar in msg.get("bars", []):
            symbol = bar["symbol"]
            if symbol not in symbols:
                continue
            scale = 10 ** symbols[symbol]["price_scale"]
            closes[symbol].append(int(bar["c"]) / scale)
            if bar.get("c_depth"):
                depths[symbol] = [int(d) for d in bar["c_depth"]]

        account = msg.get("account", {})
        cash = int(account.get("cash_quote_units", cash) or 0)
        equity = int(account.get("equity_quote_units", equity) or 0)
        positions = {
            pos["symbol"]: {"qty": int(pos["qty"]),
                            "cost": int(pos["cost_quote_units"])}
            for pos in account.get("positions", [])
        }

        orders = []

        def sell(symbol, qty):
            nonlocal next_id
            if qty <= 0 or len(orders) >= max_orders:
                return False
            orders.append({
                "side": "sell",
                "client_id": "o%d" % next_id,
                "symbol": symbol,
                "qty": str(qty),
                "max_slippage_bps": MAX_SLIPPAGE_BPS,
            })
            next_id += 1
            return True

        def buy(symbol, amount):
            nonlocal next_id, cash
            depth = depths.get(symbol)
            if depth:
                # depth is raw USDC (6 decimals); convert the cap to quote units
                cap_raw = min(depth) * DEPTH_FRACTION
                cap = int(cap_raw * 10 ** quote_scale / 1_000_000)
                amount = min(amount, cap)
            amount = min(amount, cash)
            if amount < max(min_notional,
                            MIN_TRADE_USDC * 10 ** quote_scale):
                return False
            if len(orders) >= max_orders:
                return False
            orders.append({
                "side": "buy",
                "client_id": "o%d" % next_id,
                "symbol": symbol,
                "notional_quote_units": str(amount),
                "max_slippage_bps": MAX_SLIPPAGE_BPS,
            })
            next_id += 1
            cash -= amount
            return True

        warming = warmup > 0 and seq < warmup
        if not warming and equity > 0:
            # stop-loss first, on any bar
            stopped = set()
            for symbol in sorted(positions):
                if bench_until.get(symbol, -1) > seq:
                    continue    # stop already sent; fill lands next bar
                pos = positions[symbol]
                if pos["cost"] > 0 and \
                        value_of(symbol, pos["qty"]) < STOP_LOSS * pos["cost"]:
                    if sell(symbol, pos["qty"]):
                        stopped.add(symbol)
                        bench_until[symbol] = seq + BENCH_BARS

            if seq % REBALANCE_EVERY == 0:
                scored = []
                for symbol in sorted(symbols):
                    hist = closes[symbol]
                    if len(hist) < MIN_HISTORY:
                        continue
                    if bench_until.get(symbol, -1) > seq:
                        continue
                    def ret(hours):
                        back = min(hours, len(hist) - 1)
                        return hist[-1] / hist[-1 - back] - 1.0
                    rets = [hist[i] / hist[i - 1] - 1.0
                            for i in range(max(1, len(hist) - 24), len(hist))]
                    mean = sum(rets) / len(rets)
                    vol = math.sqrt(sum((r - mean) ** 2 for r in rets)
                                    / len(rets))
                    momentum = ret(12) + 0.5 * ret(24)
                    mean12 = sum(hist[-12:]) / len(hist[-12:])
                    if momentum <= 0 or hist[-1] <= mean12:
                        continue
                    scored.append((momentum / (vol + 0.002), symbol))
                scored.sort(key=lambda item: (-item[0], item[1]))
                targets = {symbol: TARGET_WEIGHT
                           for _, symbol in scored[:TOP_N]}

                # trim or exit anything outside the target book
                for symbol in sorted(positions):
                    if symbol in stopped:
                        continue
                    pos = positions[symbol]
                    value = value_of(symbol, pos["qty"])
                    target_value = int(targets.get(symbol, 0.0) * equity)
                    if value > target_value + 0.05 * equity:
                        excess = value - target_value
                        qty = pos["qty"] if target_value == 0 else \
                            int(pos["qty"] * excess / value)
                        sell(symbol, qty)

                # top up targets with cash on hand (sells settle next bar)
                for symbol in sorted(targets):
                    held = value_of(symbol,
                                    positions.get(symbol, {}).get("qty", 0))
                    want = int(targets[symbol] * equity) - held
                    if want > 0.03 * equity:
                        buy(symbol, want)

        sys.stdout.write(json.dumps(
            {"type": "reply", "seq": seq, "orders": orders},
            separators=(",", ":")) + "\n")
        sys.stdout.flush()


if __name__ == "__main__":
    main()
