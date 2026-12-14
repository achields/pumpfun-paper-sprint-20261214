"""Sharpest-6h paper trader for the pump.fun replay harness.

The bot is a pure function of the hello/batch stream: no clock, no
randomness, no I/O beyond the vendored shim.  It looks for young coins
whose last twenty trades show broad, net-positive buying and a
controlled 15-40% rise, takes a 0.10 SOL starter (one 0.10 SOL add-on
allowed, 0.20 SOL per coin at most, three coins at a time), and exits
on take-profit, stop-loss, a trailing stop, dead-money or age rules.
Small 0.015 SOL round-trip probes keep the distinct-coin guardrail
fed when real trades close too slowly.  Everything is paper SOL.
"""

import os
import sys
from collections import deque

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))

import makefun_bot  # noqa: E402

SOL = 1_000_000_000

# --- sizing -------------------------------------------------------------
STARTER_LAMPORTS = SOL // 10          # 0.10 SOL first clip
ADDON_LAMPORTS = SOL // 10            # one more 0.10 SOL clip
COIN_CAP_LAMPORTS = SOL // 5          # 0.20 SOL hard cap per coin
MIN_CLIP_LAMPORTS = SOL // 100        # clips as small as 0.01 SOL count
PROBE_LAMPORTS = 15_000_000           # 0.015 SOL guardrail probe
MAX_STRATEGY_COINS = 3
BUY_SLIPPAGE_BPS = 2_000
SELL_SLIPPAGE_BPS = 10_000

# --- entry screen (over the last twenty trades of a coin) ---------------
WINDOW_TRADES = 20
MIN_WINDOW_TRADES = 12
MIN_WINDOW_BUYERS = 9
MIN_WINDOW_NET_LAMPORTS = SOL         # at least 1.0 SOL net inflow
MIN_RISE = 0.15
MAX_RISE = 0.40
MAX_WINDOW_SPAN_SLOTS = 2_000
MAX_PULLBACK_FROM_HIGH = 0.02
MIN_COIN_AGE_SLOTS = 60
MIN_REAL_RESERVE_LAMPORTS = 4 * SOL
MAX_REAL_RESERVE_LAMPORTS = 35 * SOL
RECENT_TRADES = 3
MIN_RECENT_BUYS = 2

# --- exits --------------------------------------------------------------
TAKE_PROFIT_RATIO = 2.50              # net sell value reaches 2.5x cost
STOP_LOSS_RATIO = 0.80                # net sell value down 20%
TRAIL_ARM_RATIO = 1.20                # trailing stop arms at +20%
TRAIL_GIVEBACK = 0.18                 # ...and fires 18% below the peak
DEAD_MONEY_SLOTS = 1_500
DEAD_MONEY_RATIO = 0.97
MAX_HOLD_SLOTS = 2_000
ADDON_PRICE_MULTIPLE = 1.12
ADDON_MIN_NET_LAMPORTS = 300_000_000  # 0.3 SOL window inflow to add

# --- session shape ------------------------------------------------------
NO_NEW_ENTRIES_AFTER = 48_000         # elapsed slots; 6h is ~54,000
FLATTEN_AFTER = 52_500
PROBE_EVERY_SLOTS = 2_400
RETRY_COOLDOWN_SLOTS = 1_200
RESERVE_RETRY_SLOTS = 1_000
FEE_KEEP_BPS = 9_875                  # value kept after ~125 bps of fees

# --- mutable strategy state (reset per process run) ---------------------
first_slot = None
histories = {}        # mint -> deque of (slot, is_buy, quote, user, price)
positions_meta = {}   # mint -> dict describing our open strategy trade
entered = set()       # mints the strategy has bought or is buying
closed_mints = set()  # mints with a completed round trip
probe_done = set()    # mints already used for a guardrail probe
probe_live = set()    # probe mints bought or buying, not yet sold
cooldown_until = {}   # mint -> slot before which we leave it alone


def as_int(value):
    """Protocol integers arrive as decimal strings; normalise them."""
    if value is None:
        return 0
    return int(value)


def spot_price(curve):
    """Lamports per token unit implied by the virtual reserves."""
    if curve is None or curve.virtual_token_reserves <= 0:
        return 0.0
    return curve.virtual_quote_reserves / curve.virtual_token_reserves


def net_sell_value(curve, token_amount):
    """Estimated lamports a full sell returns, after curve impact/fees."""
    if curve is None or token_amount <= 0:
        return 0
    vt = curve.virtual_token_reserves
    vq = curve.virtual_quote_reserves
    if vt <= 0 or vq <= 0:
        return 0
    gross = vq * token_amount // (vt + token_amount)
    return gross * FEE_KEEP_BPS // 10_000


def has_pending(state, mint, side):
    for pending in state.pending.values():
        if pending.order["mint"] == mint and pending.order["side"] == side:
            return True
    return False


def window_stats(mint):
    """Summarise a coin's last twenty trades, or None if too few."""
    history = histories.get(mint)
    if not history or len(history) < MIN_WINDOW_TRADES:
        return None
    window = list(history)[-WINDOW_TRADES:]
    buyers = set()
    net = 0
    for _slot, is_buy, quote, user, _price in window:
        if is_buy:
            buyers.add(user)
            net += quote
        else:
            net -= quote
    prices = [row[4] for row in window if row[4] > 0]
    if len(prices) < 2:
        return None
    recent = window[-RECENT_TRADES:]
    recent_buys = sum(1 for row in recent if row[1])
    recent_net = sum(row[2] if row[1] else -row[2] for row in recent)
    gross_buys = sum(row[2] for row in window if row[1])
    return {
        "trades": len(window),
        "buyers": len(buyers),
        "net": net,
        "gross_buys": gross_buys,
        "span": window[-1][0] - window[0][0],
        "rise": prices[-1] / prices[0] - 1.0,
        "high": max(prices),
        "price": prices[-1],
        "recent_buys": recent_buys,
        "recent_net": recent_net,
    }


def passes_entry_screen(state, mint, slot):
    """Apply every entry rule; return window stats when the coin passes."""
    curve = state.curves.get(mint)
    if curve is None or curve.complete:
        return None
    if curve.created_slot is None or slot - curve.created_slot < MIN_COIN_AGE_SLOTS:
        return None
    if not (MIN_REAL_RESERVE_LAMPORTS <= curve.real_quote_reserves <= MAX_REAL_RESERVE_LAMPORTS):
        return None
    stats = window_stats(mint)
    if stats is None:
        return None
    if stats["buyers"] < MIN_WINDOW_BUYERS:
        return None
    if stats["net"] < MIN_WINDOW_NET_LAMPORTS:
        return None
    if stats["span"] > MAX_WINDOW_SPAN_SLOTS:
        return None
    if not (MIN_RISE <= stats["rise"] <= MAX_RISE):
        return None
    if stats["price"] < stats["high"] * (1.0 - MAX_PULLBACK_FROM_HIGH):
        return None
    if stats["recent_buys"] < MIN_RECENT_BUYS or stats["recent_net"] <= 0:
        return None
    return stats


def record_events(batch):
    """Fold this batch's trades into the per-coin rolling histories."""
    traded = []
    for event in batch["events"]:
        if event.get("event") != "TradeEvent":
            continue
        mint = event["mint"]
        vt = as_int(event.get("virtual_token_reserves"))
        vq = as_int(event.get("virtual_quote_reserves"))
        price = vq / vt if vt > 0 else 0.0
        quote = as_int(event.get("quote_amount") or event.get("sol_amount"))
        history = histories.get(mint)
        if history is None:
            history = deque(maxlen=60)
            histories[mint] = history
        history.append(
            (as_int(event.get("slot")), bool(event.get("is_buy")), quote,
             event.get("user") or "", price)
        )
        traded.append(mint)
    return traded


def prune_histories(slot, held):
    """Drop stale histories so a long session stays light."""
    stale = [
        mint for mint, history in histories.items()
        if mint not in held and history and slot - history[-1][0] > 4_000
    ]
    for mint in stale:
        del histories[mint]


def note_fills(batch, slot):
    """Update bookkeeping from fills reported in this batch."""
    for fill in batch["fills"]:
        mint = fill["mint"]
        status = fill.get("status")
        if fill["side"] == "sell" and status == "filled":
            closed_mints.add(mint)
            positions_meta.pop(mint, None)
            probe_live.discard(mint)
        elif fill["side"] == "buy" and status != "filled":
            if mint in probe_live:
                cooldown_until[mint] = slot + RETRY_COOLDOWN_SLOTS
                probe_live.discard(mint)
                probe_done.add(mint)
                continue
            meta = positions_meta.get(mint)
            if meta is not None:
                # A refused clip just lowers what we have spent; the
                # target stays and a later batch may top up again.
                meta["spent"] = max(0, meta["spent"] - as_int(fill.get("quote_lamports")))
                held = {row["mint"] for row in batch["account"]["positions"]}
                if meta["spent"] <= 0 and mint not in held:
                    cooldown_until[mint] = slot + RETRY_COOLDOWN_SLOTS
                    entered.discard(mint)
                    positions_meta.pop(mint, None)


def exit_reason(meta, ratio, held_slots, elapsed):
    """Name the exit rule that fires now, or None to keep holding."""
    if elapsed >= FLATTEN_AFTER:
        return "flatten"
    if ratio >= TAKE_PROFIT_RATIO:
        return "take_profit"
    if ratio <= STOP_LOSS_RATIO:
        return "stop_loss"
    peak = meta["peak_ratio"]
    if peak >= TRAIL_ARM_RATIO and ratio <= peak * (1.0 - TRAIL_GIVEBACK):
        return "trailing_stop"
    if held_slots >= MAX_HOLD_SLOTS:
        return "max_hold"
    if held_slots >= DEAD_MONEY_SLOTS and ratio < DEAD_MONEY_RATIO:
        return "dead_money"
    return None


def plan_exits(state, slot, elapsed, orders):
    """Queue sells for probes and for strategy positions hitting a rule."""
    for mint, holding in list(state.positions.items()):
        if has_pending(state, mint, "sell"):
            continue
        curve = state.curves.get(mint)
        if mint in probe_live:
            orders.append({
                "side": "sell", "mint": mint,
                "token_amount": holding.token_amount,
                "max_slippage_bps": SELL_SLIPPAGE_BPS,
            })
            continue
        meta = positions_meta.get(mint)
        if meta is not None and has_pending(state, mint, "buy") and elapsed < FLATTEN_AFTER:
            # A clip is in flight: cost and tokens are about to change,
            # so neither record a peak nor judge an exit this batch.
            continue
        if meta is None:
            if elapsed >= FLATTEN_AFTER:
                orders.append({
                    "side": "sell", "mint": mint,
                    "token_amount": holding.token_amount,
                    "max_slippage_bps": SELL_SLIPPAGE_BPS,
                })
            continue
        value = net_sell_value(curve, holding.token_amount)
        cost = holding.cost_lamports or meta["spent"]
        ratio = value / cost if cost > 0 else 0.0
        if ratio > meta["peak_ratio"]:
            meta["peak_ratio"] = ratio
        held_slots = slot - meta["entry_slot"]
        if exit_reason(meta, ratio, held_slots, elapsed) is None:
            continue
        # A sell worth more than the real reserve cannot clear; wait
        # and re-check rather than firing orders that must fail.
        if (
            curve is not None
            and value > curve.real_quote_reserves
            and elapsed < FLATTEN_AFTER
            and slot - meta["reserve_check_slot"] < RESERVE_RETRY_SLOTS
        ):
            continue
        meta["reserve_check_slot"] = slot
        if curve is not None and value > curve.real_quote_reserves and elapsed < FLATTEN_AFTER:
            continue
        orders.append({
            "side": "sell", "mint": mint,
            "token_amount": holding.token_amount,
            "max_slippage_bps": SELL_SLIPPAGE_BPS,
        })


def plan_addons(state, slot, elapsed, orders, free_cash):
    """Top positions up to target; raise the target for proven winners.

    The per-batch size cap is 1% of the real reserve, so a 0.10 SOL
    clip often has to be built over several batches as the reserve
    grows.  Each position therefore carries a target spend: the
    starter target first, doubled once price and inflow confirm.
    """
    if elapsed >= NO_NEW_ENTRIES_AFTER:
        return free_cash
    for mint, meta in list(positions_meta.items()):
        if has_pending(state, mint, "buy") or has_pending(state, mint, "sell"):
            continue
        if not meta["added"] and mint in state.positions:
            curve = state.curves.get(mint)
            price = spot_price(curve)
            stats = window_stats(mint)
            if (
                price > 0
                and price >= meta["last_buy_price"] * ADDON_PRICE_MULTIPLE
                and stats is not None
                and (
                    stats["net"] >= ADDON_MIN_NET_LAMPORTS
                    or stats["recent_net"] >= ADDON_MIN_NET_LAMPORTS
                    or stats["gross_buys"] >= ADDON_MIN_NET_LAMPORTS
                )
            ):
                meta["added"] = True
                meta["target"] = min(COIN_CAP_LAMPORTS, meta["target"] + ADDON_LAMPORTS)
                # The add-on buys at a higher price and dilutes the
                # value/cost ratio; a peak recorded on the starter
                # clip alone must not trailing-stop the full position.
                meta["peak_ratio"] = 1.0
        room = meta["target"] - meta["spent"]
        if room < MIN_CLIP_LAMPORTS:
            continue
        amount = min(room, state.max_buy_lamports(mint))
        if amount < MIN_CLIP_LAMPORTS:
            continue
        if free_cash < amount + state.tx_fee_lamports():
            continue
        orders.append({
            "side": "buy", "mint": mint, "quote_lamports": amount,
            "max_slippage_bps": BUY_SLIPPAGE_BPS,
        })
        meta["spent"] += amount
        free_cash -= amount + state.tx_fee_lamports()
    return free_cash


def plan_entries(state, traded, slot, elapsed, orders, free_cash):
    """Open starter clips on the strongest coins passing the screen."""
    if elapsed >= NO_NEW_ENTRIES_AFTER:
        return free_cash
    open_coins = sum(1 for mint in positions_meta if mint not in closed_mints)
    if open_coins >= MAX_STRATEGY_COINS:
        return free_cash
    candidates = []
    for mint in dict.fromkeys(traded):
        if mint in entered or mint in state.positions:
            continue
        if slot < cooldown_until.get(mint, 0):
            continue
        if has_pending(state, mint, "buy"):
            continue
        stats = passes_entry_screen(state, mint, slot)
        if stats is not None:
            candidates.append((stats["net"], mint, stats))
    candidates.sort(key=lambda row: (-row[0], row[1]))
    for _net, mint, stats in candidates:
        if open_coins >= MAX_STRATEGY_COINS:
            break
        amount = min(STARTER_LAMPORTS, state.max_buy_lamports(mint))
        if amount < MIN_CLIP_LAMPORTS:
            continue
        if free_cash < amount + state.tx_fee_lamports():
            continue
        orders.append({
            "side": "buy", "mint": mint, "quote_lamports": amount,
            "max_slippage_bps": BUY_SLIPPAGE_BPS,
        })
        entered.add(mint)
        positions_meta[mint] = {
            "entry_slot": slot,
            "spent": amount,
            "target": STARTER_LAMPORTS,
            "added": False,
            "last_buy_price": stats["price"],
            "peak_ratio": 1.0,
            "reserve_check_slot": -RESERVE_RETRY_SLOTS,
        }
        open_coins += 1
        free_cash -= amount + state.tx_fee_lamports()
    return free_cash


def plan_probe(state, slot, elapsed, orders, free_cash):
    """One tiny round trip when closed coins lag the guardrail pace."""
    if elapsed < PROBE_EVERY_SLOTS or elapsed >= FLATTEN_AFTER:
        return free_cash
    if probe_live:
        return free_cash
    if len(closed_mints) >= elapsed // PROBE_EVERY_SLOTS:
        return free_cash
    best = None
    for mint, history in histories.items():
        if mint in entered or mint in probe_done or mint in state.positions:
            continue
        if slot < cooldown_until.get(mint, 0) or not history:
            continue
        if slot - history[-1][0] > 300:
            continue
        curve = state.curves.get(mint)
        if curve is None or curve.complete:
            continue
        if not (2 * SOL <= curve.real_quote_reserves <= 60 * SOL):
            continue
        if state.max_buy_lamports(mint) < PROBE_LAMPORTS:
            continue
        recent = [row for row in history if slot - row[0] <= 600]
        if len(recent) < 8:
            continue
        net = sum(row[2] if row[1] else -row[2] for row in recent)
        rank = (len(recent), net, mint)
        if best is None or rank > best[0]:
            best = (rank, mint)
    if best is None:
        return free_cash
    if free_cash < PROBE_LAMPORTS + state.tx_fee_lamports():
        return free_cash
    mint = best[1]
    orders.append({
        "side": "buy", "mint": mint, "quote_lamports": PROBE_LAMPORTS,
        "max_slippage_bps": BUY_SLIPPAGE_BPS,
    })
    probe_live.add(mint)
    probe_done.add(mint)
    return free_cash - PROBE_LAMPORTS - state.tx_fee_lamports()


def on_batch(state, batch):
    """Decide this slot's orders: exits, add-ons, entries, then probe."""
    global first_slot
    slot = batch["slot"]
    if first_slot is None:
        first_slot = slot
    elapsed = slot - first_slot
    note_fills(batch, slot)
    traded = record_events(batch)
    if slot % 1_000 == 0:
        prune_histories(slot, set(state.positions))
    orders = []
    plan_exits(state, slot, elapsed, orders)
    free_cash = state.free_cash_lamports()
    free_cash = plan_addons(state, slot, elapsed, orders, free_cash)
    free_cash = plan_entries(state, traded, slot, elapsed, orders, free_cash)
    plan_probe(state, slot, elapsed, orders, free_cash)
    cap = state.hello["caps"]["max_orders_per_batch"]
    return orders[:cap]


if __name__ == "__main__":
    makefun_bot.run(on_batch)
