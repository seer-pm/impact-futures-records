"""Compute the answer to an impact market that needs no conditional market, only an event's odds and an asset's price.

    uv run scripts/event_beta_answer.py markets/huang-leaves-nvda.json

RULE-EVENT-BETA.md states the rule. In short: a guess of the answer is fixed before the reading starts. Each move of
the odds is compared with the asset's move over a window that starts a few hours earlier and ends a few hours later, so
it doesn't matter which of the two reacts first. What the guess fails to predict is added up and corrects it. The
answer is right on average whatever the guess was, and a good guess keeps it steady.

Polymarket and Hyperliquid forget their prices after about 60 and 52 days. Every run therefore adds the hours since the
last one to records/, so run it at least once a month until the event is decided.
"""

import json
import sys
import time
from datetime import datetime
from itertools import accumulate, pairwise
from pathlib import Path
from statistics import median

from impact_answer import for_reality
from prices import HOUR, hyperliquid_hours, parse_time, polymarket_hours, polymarket_market

HOURS_BEFORE = 48  # recorded before the reading starts, longer than any hole seen in Polymarket's history


def compared_moves(
    odds: list[float | None], asset: list[float], start: int, reach: int
) -> list[tuple[int, float, float]]:
    """For every hour after `start`: the hour, the odds' move times the asset's, and the odds' move times their own.

    The second factor is taken over a window that reaches `reach` hours further on both sides. If the hours before have
    no odds, the move runs from the last hour that has some, and so does the window. Hours before the first known odds
    count as having those. Both lists are hourly. `odds` ends with the result, 0 or 1, and `asset` runs `reach` hours
    past it.
    """
    first = next(price for price in odds if price is not None)
    filled = list(accumulate(odds, lambda last, now: last if now is None else now, initial=first))[1:]
    latest = filled + [odds[-1]] * reach
    known = [hour for hour in range(start, len(odds)) if odds[hour] is not None]
    moves = []
    for previous, hour in pairwise(known):
        before, after = previous - reach, hour + reach
        change = odds[hour] - odds[previous]
        moves.append((hour, change * (asset[after] - asset[before]), change * (latest[after] - latest[before])))
    return moves


def corrected_guess(odds: list[float | None], asset: list[float], start: int, reach: int, guess: float) -> float:
    """The asset's price if the event happens, in percent of its price if it doesn't.

    The odds are expected to make p (1 - p) of squared movement on their way to 0 or 1. Dividing by that, and not by
    the movement they made, is what makes the answer right on average for any guess.
    """
    odds_before = median(price for price in odds[:start] if price is not None)
    guessed_change = guess / 100 - 1
    missed = sum(
        with_asset / asset[start] - guessed_change * with_odds
        for _, with_asset, with_odds in compared_moves(odds, asset, start, reach)
    )
    return guess + 100 * missed / (odds_before * (1 - odds_before))


def updated_record(path: Path, market: dict) -> dict:
    """The saved hourly prices, extended to now. They begin `HOURS_BEFORE` the reading. `result` is None until
    Polymarket resolves the event. An hour without odds is None, and is asked for again on the next run."""
    first_hour = parse_time(market["reading_starts"]) - HOURS_BEFORE * HOUR
    now = int(time.time()) // HOUR * HOUR
    record = json.loads(path.read_text()) if path.exists() else {"odds": [], "asset": [], "result": None}
    event = polymarket_market(market["yes_probability"]["polymarket"])
    odds_end = asset_end = now
    if event["closed"]:
        resolved = int(datetime.fromisoformat(event["closedTime"]).timestamp()) // HOUR * HOUR
        odds_end, asset_end = resolved, min(now, resolved + (1 + market["reach_hours"]) * HOUR)
        record["result"] = float(json.loads(event["outcomePrices"])[0])
    for name, read, source, end in (
        ("odds", polymarket_hours, market["yes_probability"]["polymarket"], odds_end),
        ("asset", hyperliquid_hours, market["asset"]["hyperliquid"], asset_end),
    ):
        hours, saved = range(first_hour, end, HOUR), record[name]
        saved += [None] * (len(hours) - len(saved))
        if None in saved:
            first = saved.index(None)
            found = read(source, hours[first:])
            saved[first:] = [new if old is None else old for old, new in zip(saved[first:], found)]
    path.parent.mkdir(exist_ok=True)
    path.write_text(json.dumps(record))
    return record


if __name__ == "__main__":
    market_path = Path(sys.argv[1])
    market = json.loads(market_path.read_text())
    reach = market["reach_hours"]
    record = updated_record(market_path.parent.parent / "records" / market_path.name, market)
    if record["result"] is None or len(record["asset"]) < len(record["odds"]) + 1 + reach:
        print(f"Not decided yet. {len(record['odds'])} hours of odds and {len(record['asset'])} of prices saved.")
    else:
        odds = record["odds"] + [record["result"]]
        answer = corrected_guess(odds, record["asset"], HOURS_BEFORE, reach, market["guess"])
        print(json.dumps(for_reality(max(0.0, answer)), indent=1))
