"""Compute the answer to a Seer impact market that reads a pair of conditional markets.

    uv run scripts/impact_answer.py markets/eip-8363.json

RULE.md states the rule in the words the market's question links to. In short: from a start fixed in advance, take the
first 24 hours in which the event was still uncertain. The answer is the median of the hourly price if the event
happens compared with the hourly price if it doesn't. If 24 such hours never come, the market pays its own price from
the last 24 uncertain hours before the start, when the reading was still likely.
"""

import json
import sys
from collections.abc import Sequence
from dataclasses import asdict, dataclass
from decimal import ROUND_HALF_UP, Decimal
from pathlib import Path
from statistics import median

from prices import DAY, HOUR, Chain, parse_time, polymarket_hours

HOURS_NEEDED = 24
NO_IMPACT = {"percent": 100.0, "dollars": 0.0}


# ---- the rule ----


@dataclass(frozen=True)
class Hour:
    """Average prices over one whole hour. `yes_probability` is None if the market names no source for it, or if
    Polymarket has no price in that hour."""

    start: int
    start_block: int
    end_block: int
    if_yes: float
    if_no: float
    yes_probability: float | None


def is_counted(yes_probability: float | None, band: Sequence[float] | None) -> bool:
    """Known as soon as the hour ends, so nobody has to look ahead to tell which hours count. Without a band they all
    do."""
    return band is None or (yes_probability is not None and band[0] <= yes_probability <= band[1])


def answer_from_hours(hours: list[Hour], unit: str, price_scale: float) -> float:
    """Median comparison of the two branches. A price that is lower if the event happens gives 0 dollars."""
    assert len(hours) == HOURS_NEEDED
    if unit == "percent":
        return median(100 * hour.if_yes / hour.if_no for hour in hours)
    if unit == "dollars":
        return max(0.0, price_scale * median(hour.if_yes - hour.if_no for hour in hours))
    raise ValueError(f"unknown unit {unit!r}")


def answer_paying(up_prices: list[float], lower: float, upper: float) -> float:
    """The answer at which UP pays the median of its own hourly prices."""
    return lower + (upper - lower) * median(up_prices)


def for_reality(answer: float) -> dict:
    """The number to type into Reality.eth, to two decimals, and the same number as the contract stores it."""
    rounded = Decimal(repr(answer)).quantize(Decimal("0.01"), ROUND_HALF_UP)
    return {"answer": str(rounded), "reality_answer": f"0x{int(rounded * 10**18):064x}"}


# ---- reading the markets ----


def yes_probabilities(chain: Chain, source: dict, hours: Sequence[int], blocks: dict) -> list[float | None]:
    """`source` is a Polymarket market or a pool of the event's YES token."""
    if "polymarket" in source:
        return polymarket_hours(source["polymarket"], hours)
    return chain.hourly_prices(source, hours, blocks)


def read_hours(chain: Chain, market: dict, starts: Sequence[int]) -> list[Hour]:
    blocks = chain.blocks_around(starts)
    if_yes = chain.hourly_prices(market["price_if_yes"], starts, blocks)
    if_no = chain.hourly_prices(market["price_if_no"], starts, blocks)
    event = market.get("yes_probability")
    probabilities = yes_probabilities(chain, event, starts, blocks) if event else [None] * len(starts)
    return [
        Hour(start, blocks[start][0], blocks[start + HOUR][0], *prices)
        for start, *prices in zip(starts, if_yes, if_no, probabilities)
    ]


def own_price_before(chain: Chain, market: dict, end: int) -> list[float]:
    """This market's own UP price in the last 24 hours before `end` that count, reading back a day at a time."""
    own_chain = Chain(market["impact_market"]["chain"])
    first_hour = parse_time(market["first_hour"])
    prices: list[float] = []
    while len(prices) < HOURS_NEEDED and end > first_hour:
        day = range(max(first_hour, end - DAY), end, HOUR)
        probabilities = yes_probabilities(chain, market["yes_probability"], day, chain.blocks_around(day))
        own = own_chain.hourly_prices(market["impact_market"], day, own_chain.blocks_around(day))
        counted = [price for price, chance in zip(own, probabilities) if is_counted(chance, market["band"])]
        prices = counted + prices
        end = day.start
    return prices[-HOURS_NEEDED:]


def settle(market: dict) -> dict:
    chain = Chain(market["chain"])
    reading_starts, reading_ends = parse_time(market["reading_starts"]), parse_time(market["reading_ends"])
    hours = read_hours(chain, market, range(reading_starts, reading_ends, HOUR))
    counted = [hour for hour in hours if is_counted(hour.yes_probability, market.get("band"))][:HOURS_NEEDED]

    paid_own_price = len(counted) < HOURS_NEEDED
    if not paid_own_price:
        answer = answer_from_hours(counted, market["unit"], market.get("price_scale", 1))
    elif own_prices := own_price_before(chain, market, reading_starts):
        answer = answer_paying(own_prices, market["impact_market"]["lower"], market["impact_market"]["upper"])
    else:
        answer = NO_IMPACT[market["unit"]]
    return for_reality(answer) | {
        "paid_own_price": paid_own_price,
        "counted_hours": [asdict(hour) for hour in counted],
    }


if __name__ == "__main__":
    print(json.dumps(settle(json.loads(Path(sys.argv[1]).read_text())), indent=1))
