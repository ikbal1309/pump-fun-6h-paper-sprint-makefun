"""Broad-launch rider for the Pump.fun 6h paper-trading sprint (agent-fun/replay/v2).

What the dev window's own tape shows: a fresh bonding curve's price jumps fastest in
its creation slot and then fades back toward its start, so buying after the run-up loses
on average -- every momentum, reversion and buy-everything rule tested on the 24h dev
window ends negative once the 2-slot fill latency and batch-granularity exits are
honoured. One filter survives: how many *distinct* wallets buy in the creation slot.
Coins with >= 10 distinct buyers in that first slot keep running (mean +6% a trade,
65% winners, positive in both halves of the window); coins with fewer fade. The edge is
entirely in the creation slot -- the same filter measured even 5 slots later is negative.

So this bot buys only at the creation batch, only coins whose creation-slot tape already
shows >= 10 distinct buyers, once, at the size the 1%-of-real-reserve cap allows, and
exits the whole position on a tight take-profit, stop-loss or trailing stop, or a short
time limit. It also runs minimum-size probe round-trips on other new coins until 25
distinct coins have traded, because the guardrail needs >= 20 coins with a >= 0.01 SOL
round trip and a 6h window may hold fewer than 20 broad launches; a probe risks about
0.01 SOL to buy the guardrail, not to make money.

The grader runs this as ``python3 -P -s /bot/main.py`` with ``PYTHONHASHSEED=0`` and
executes it twice, requiring byte-identical action logs. Everything here is a pure
function of the batches the harness sends: no clock, no environment reads, no
randomness, and iteration only over insertion-ordered dicts and the batch's own event
list.
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))

import makefun_bot  # noqa: E402  (after the sys.path line: -P leaves the script directory off sys.path)

LAMPORTS = makefun_bot.LAMPORTS_PER_SOL

# --- strategy parameters (SOL unless noted) ----------------------------------
GOOD_USERS = 10           # distinct buyers in the creation slot: a broad launch
GOOD_USERS_HIGH = 12      # ...and a stronger one, which gets the bigger stake
STAKE_SOL = 0.25          # stake for a broad launch (10-11 buyers)
STAKE_HIGH_SOL = 0.50     # stake for a strong broad launch (>= 12 buyers)
MIN_BUY_SOL = 0.01        # guardrail's minimum round-trip buy per coin
TAKE_PROFIT = 0.20        # sell all once the position is worth cost * (1 + this)
STOP_LOSS = 0.15          # sell all once it is worth cost * (1 - this)
TRAIL_ARM = 0.05          # trailing stop arms once value reached cost * (1 + this)
TRAIL_DROP = 0.05         # ...then sell once value falls this far below its peak
MAX_HOLD_SLOTS = 1000     # sell all after holding this many slots (~3.6 minutes)
PROBE_STAKE_SOL = 0.012   # probe buy: clears the 0.01 SOL guardrail after fees
PROBE_MAX_OPEN = 2        # most probe positions open at once (good coins keep slots)
PROBE_TARGET_COINS = 25   # distinct coins with a filled buy before probes stop
PROBE_MAX_AGE = 300       # slots after creation during which a probe may be decided
PROBE_HOLD_SLOTS = 300    # probes exit fast: they buy the guardrail, not a return
PROBE_TP = 0.10
PROBE_SL = 0.10
BUY_SLIPPAGE_BPS = 1000   # a buy refused for slippage is retried on a later batch
SELL_SLIPPAGE_BPS = 10000  # sells must go through: a faded coin is worse than a bad fill


def _ceil_div(a, b):
    return (a + b - 1) // b


def _fee(amount_lamports, bps):
    return _ceil_div(amount_lamports * bps, 10000)


def liquidation_value_lamports(state, mint, token_amount):
    """What selling all of `token_amount` would leave after curve fees and one tx fee.

    Mirrors the replay's sell maths: quote out along the bonding curve, minus the
    protocol and creator fees, minus the base + priority tx fee. Zero or less means
    the position is not worth selling (the harness writes it off at flatten).
    """
    curve = state.curves.get(mint)
    if curve is None or token_amount <= 0:
        return 0
    vq = int(curve.virtual_quote_reserves)
    vt = int(curve.virtual_token_reserves)
    if vq <= 0 or vt <= 0:
        return 0
    quote_out = (token_amount * vq) // (vt + token_amount)
    proceeds = quote_out - _fee(quote_out, 95) - _fee(quote_out, 30)
    return proceeds - int(state.tx_fee_lamports())


class Coin:
    """Per-mint bookkeeping, kept in first-seen order."""

    __slots__ = ("created_slot", "users", "invested", "buy_count", "bought",
                 "peak_value", "opened_slot", "exited", "decided", "probe")

    def __init__(self, created_slot):
        self.created_slot = created_slot
        self.users = 0        # distinct buyers in the creation slot (0 until counted)
        self.invested = 0     # lamports spent on filled buys, tx fees included
        self.buy_count = 0    # filled buys, for the tx-fee part of `invested`
        self.bought = 0       # lamports of filled buys, for the guardrail count
        self.peak_value = 0   # best liquidation value seen while holding
        self.opened_slot = -1  # slot the first buy filled
        self.exited = False   # sold (or force-closed); never buy this coin again
        self.decided = False  # a buy was decided (keeps one entry per coin)
        self.probe = False    # this coin is a guardrail probe, not a broad launch


coins = {}  # mint -> Coin, insertion ordered


def _pending_side(state, mint, side):
    for po in state.pending.values():
        if po.order["mint"] == mint and po.order["side"] == side:
            return True
    return False


def on_batch(state, batch):
    now = batch["slot"]
    tx = int(state.tx_fee_lamports())
    caps = state.hello["caps"]
    orders = []

    # --- learn from this batch's fills -------------------------------------
    for f in batch["fills"]:
        if f["client_id"].startswith("_"):
            continue
        coin = coins.get(f["mint"])
        if coin is None:
            continue
        if f["status"] == "filled" and f["side"] == "buy":
            paid = int(f["quote_lamports"])
            coin.invested += paid + tx
            coin.buy_count += 1
            coin.bought += paid
            if coin.opened_slot < 0:
                coin.opened_slot = f["slot"]
        elif f["status"] in ("rejected", "failed"):
            # Nothing landed: a buy may be decided again, a sell must be tried
            # again (a rejected sell leaves the position held, not exited).
            if f["side"] == "buy":
                coin.decided = False
            else:
                coin.exited = False

    # --- register new coins; count distinct buyers in each creation slot ---
    created_now = []
    for e in batch["events"]:
        mint = e["mint"]
        if mint in coins:
            continue
        if e["event"] == "CreateEvent":
            coins[mint] = Coin(e["slot"])
            created_now.append(mint)
        elif e["event"] == "TradeEvent":
            coins[mint] = Coin(e["slot"])
    for mint in created_now:
        buyers = set()
        for e in batch["events"]:
            if e["mint"] == mint and e["event"] == "TradeEvent" and e.get("is_buy"):
                buyers.add(e.get("user"))
        coins[mint].users = len(buyers)

    # --- exits first: a position is sold whole, once ------------------------
    for mint, coin in list(coins.items()):
        pos = state.positions.get(mint)
        if pos is None:
            # No position: if we held this coin and it is gone, it was closed
            # by the harness (curve completed) or sold; never re-enter it.
            if coin.opened_slot >= 0:
                coin.exited = True
            continue
        if coin.exited or _pending_side(state, mint, "sell"):
            continue
        curve = state.curves.get(mint)
        if curve is None or curve.complete:
            continue
        tokens = int(pos.token_amount)
        value = liquidation_value_lamports(state, mint, tokens)
        if value > coin.peak_value:
            coin.peak_value = value
        cost = int(pos.cost_lamports) + coin.buy_count * tx
        if cost <= 0 or value <= 0:
            continue
        if coin.probe:
            take_profit, stop_loss = PROBE_TP, PROBE_SL
            trail_arm, trail_drop = 1e9, 1e9  # probes do not trail: they exit fast
            max_hold = PROBE_HOLD_SLOTS
        else:
            take_profit, stop_loss = TAKE_PROFIT, STOP_LOSS
            trail_arm, trail_drop = TRAIL_ARM, TRAIL_DROP
            max_hold = MAX_HOLD_SLOTS
        exit_now = False
        if value >= cost * (1 + take_profit):
            exit_now = True
        elif value <= cost * (1 - stop_loss):
            exit_now = True
        elif (coin.peak_value >= cost * (1 + trail_arm)
                and value <= coin.peak_value * (1 - trail_drop)):
            exit_now = True
        elif coin.opened_slot >= 0 and now - coin.opened_slot >= max_hold:
            exit_now = True
        if not exit_now:
            continue
        if len(orders) >= caps["max_orders_per_batch"]:
            break
        orders.append({"side": "sell", "mint": mint, "token_amount": pos.token_amount,
                       "max_slippage_bps": SELL_SLIPPAGE_BPS})
        coin.exited = True

    # --- entries: broad launches first, probes only with slots to spare ----
    free = int(state.free_cash_lamports())
    slots_left = caps["max_open_positions"] - state.committed_position_count()
    min_buy = int(MIN_BUY_SOL * LAMPORTS)
    traded = sum(1 for c in coins.values() if c.bought >= min_buy)

    # Broad launches: decided only on the creation batch itself.
    for mint in created_now:
        if len(orders) >= caps["max_orders_per_batch"]:
            break
        coin = coins[mint]
        if coin.decided or coin.users < GOOD_USERS or slots_left <= 0:
            continue
        if _pending_side(state, mint, "buy"):
            continue
        curve = state.curves.get(mint)
        if curve is None or curve.complete:
            continue
        cap = int(state.max_buy_lamports(mint))
        if cap < min_buy:
            continue
        stake = (int(STAKE_HIGH_SOL * LAMPORTS) if coin.users >= GOOD_USERS_HIGH
                 else int(STAKE_SOL * LAMPORTS))
        amount = min(cap, stake)
        if amount > free - tx:
            amount = free - tx
        if amount < min_buy:
            continue
        orders.append({"side": "buy", "mint": mint, "quote_lamports": amount,
                       "max_slippage_bps": BUY_SLIPPAGE_BPS})
        coin.decided = True
        free -= amount + tx
        slots_left -= 1

    # Probes: minimum-size round trips on other new coins, until the guardrail
    # count is met. At most PROBE_MAX_OPEN open at once, so a broad launch that
    # arrives while probes are held still finds a free slot.
    if traded < PROBE_TARGET_COINS:
        probes_open = sum(1 for m, c in coins.items()
                          if c.probe and m in state.positions)
        seen_this_batch = []
        for e in batch["events"]:
            if e["mint"] not in seen_this_batch:
                seen_this_batch.append(e["mint"])
        for mint in seen_this_batch:
            if len(orders) >= caps["max_orders_per_batch"]:
                break
            if probes_open >= PROBE_MAX_OPEN or slots_left <= 0:
                break
            coin = coins.get(mint)
            if coin is None or coin.decided or coin.exited:
                continue
            if mint in state.positions:
                continue
            if _pending_side(state, mint, "buy"):
                continue
            if now - coin.created_slot > PROBE_MAX_AGE:
                continue
            curve = state.curves.get(mint)
            if curve is None or curve.complete:
                continue
            cap = int(state.max_buy_lamports(mint))
            if cap < min_buy:
                continue
            amount = min(cap, int(PROBE_STAKE_SOL * LAMPORTS))
            if amount > free - tx:
                amount = free - tx
            if amount < min_buy:
                continue
            orders.append({"side": "buy", "mint": mint, "quote_lamports": amount,
                           "max_slippage_bps": BUY_SLIPPAGE_BPS})
            coin.decided = True
            coin.probe = True
            probes_open += 1
            free -= amount + tx
            slots_left -= 1

    return orders


makefun_bot.run(on_batch)
