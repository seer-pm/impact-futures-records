"""Hourly average prices from the three places the settlement rules read.

Uniswap v3 and Swapr pools store a running total of their price, so an hour's average is the difference
between two reads at past blocks. That needs an archive node and no set-up on the pool.

Polymarket and Hyperliquid publish prices at fixed instants. Polymarket keeps its five-minute prices for about
60 days and Hyperliquid its quarter-hour candles for 52, so a longer reading has to be saved as it goes.
"""

import json
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Sequence
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path
from statistics import fmean as mean

HOUR = 3600
DAY = 24 * HOUR
WORKERS = 12
TOKEN0_CALL = "0x0dfe1681"
POLYMARKET_HISTORY = "https://data-api.polymarket.com/v2/prices-history"
POLYMARKET_MARKETS = "https://gamma-api.polymarket.com/markets"
HYPERLIQUID = "https://api.hyperliquid.xyz/info"


def parse_time(text: str) -> int:
    moment = int(datetime.fromisoformat(text).timestamp())
    assert moment % HOUR == 0, f"{text} is not a whole hour"
    return moment


def request_json(url: str, body: dict | None = None):
    """GET, or POST if there is a body, retrying while the server is busy."""
    data = json.dumps(body).encode() if body else None
    headers = {"content-type": "application/json", "user-agent": "impact-answer"}
    for attempt in range(8):
        try:
            with urllib.request.urlopen(urllib.request.Request(url, data, headers), timeout=40) as reply:
                return json.load(reply)
        except urllib.error.HTTPError as exception:
            if exception.code != 429 and exception.code < 500:
                raise
            error = exception
        except OSError as exception:
            error = exception
        time.sleep(1 + attempt)
    raise RuntimeError(f"{url} failed: {error}")


# ---- pools ----


class Chain:
    def __init__(self, name: str):
        config = json.loads((Path(__file__).parent.parent / "config.json").read_text())["chains"][name]
        self.url = config["rpc"]
        self.running_total_selector = config["running_total_selector"]

    def call(self, method: str, params: list):
        for attempt in range(8):
            message = request_json(self.url, {"jsonrpc": "2.0", "id": 1, "method": method, "params": params})
            if "result" in message:
                return message["result"]
            time.sleep(1 + attempt)
        raise RuntimeError(f"{method} {params} failed: {message['error']}")

    def timestamp(self, block: int) -> int:
        return int(self.call("eth_getBlockByNumber", [hex(block), False])["timestamp"], 16)

    def last_block_at(self, moment: int) -> tuple[int, int]:
        """The last block at or before `moment`, with its timestamp."""
        after = int(self.call("eth_blockNumber", []), 16)
        after_time = self.timestamp(after)
        if moment > after_time:
            raise ValueError(f"{moment} is in the future")
        step = 100_000
        seconds_per_block = (after_time - self.timestamp(after - step)) / step
        before = after - int((after_time - moment) / seconds_per_block) - 1
        before_time = self.timestamp(before)
        while before_time > moment:
            after, after_time = before, before_time
            before -= max(1, int(2 * (before_time - moment) / seconds_per_block))
            before_time = self.timestamp(before)
        while after - before > 1:
            guess = before + int((after - before) * (moment - before_time) / (after_time - before_time))
            middle = min(after - 1, max(before + 1, guess))
            for block in (middle, middle + 2, middle - 2):  # bracket the guess from both sides
                if before < block < after:
                    block_time = self.timestamp(block)
                    if block_time <= moment:
                        before, before_time = block, block_time
                    else:
                        after, after_time = block, block_time
        return before, before_time

    def blocks_around(self, hours: Sequence[int]) -> dict[int, tuple[int, int]]:
        """The last block at or before each end of each hour, with its timestamp."""
        moments = sorted({hour + end for hour in hours for end in (0, HOUR)})
        with ThreadPoolExecutor(WORKERS) as workers:
            return dict(zip(moments, workers.map(self.last_block_at, moments)))

    def running_total(self, pool: str, block: int) -> int:
        """The pool's running total of its tick (the logarithm of its price) times seconds, at a block."""
        zero_seconds_ago = f"{32:064x}{1:064x}{0:064x}"  # the argument [0]
        call = {"to": pool, "data": self.running_total_selector + zero_seconds_ago}
        reply = self.call("eth_call", [call, hex(block)])[2:]
        if not reply:
            raise ValueError(f"pool {pool} did not exist yet at block {block}")
        words = [reply[i : i + 64] for i in range(0, len(reply), 64)]
        total = int(words[int(words[0], 16) // 32 + 1], 16)
        return total - 2**256 if total >= 2**255 else total

    def hourly_prices(self, source: dict, hours: Sequence[int], blocks: dict[int, tuple[int, int]]) -> list[float]:
        """Average price of `source["asset"]` in the pool's other token, over each hour."""
        token0 = "0x" + self.call("eth_call", [{"to": source["pool"], "data": TOKEN0_CALL}, "latest"])[-40:]
        direction = 1 if token0.lower() == source["asset"].lower() else -1
        moments = sorted({hour + end for hour in hours for end in (0, HOUR)})
        with ThreadPoolExecutor(WORKERS) as workers:
            reads = workers.map(lambda moment: self.running_total(source["pool"], blocks[moment][0]), moments)
            totals = dict(zip(moments, reads))
        return [
            1.0001
            ** (direction * (totals[hour + HOUR] - totals[hour]) / (blocks[hour + HOUR][1] - blocks[hour][1]))
            for hour in hours
        ]


# ---- Polymarket and Hyperliquid ----


def polymarket_market(market_id: int) -> dict:
    return request_json(f"{POLYMARKET_MARKETS}/{market_id}")


def polymarket_hours(market_id: int, hours: Sequence[int]) -> list[float | None]:
    """Average of the five-minute prices of a market's Yes in each hour, or None if Polymarket has none. Its history
    has holes: several markets miss 6 to 23 hours between 15 and 17 December 2026."""
    yes_token = json.loads(polymarket_market(market_id)["clobTokenIds"])[0]
    prices = {}
    for start in range(min(hours), max(hours) + HOUR, 14 * DAY):  # one request covers at most 15 days
        end = min(start + 14 * DAY, max(hours) + HOUR)
        query = {"token_id": yes_token, "start": start, "end": end, "bucketSeconds": 300}
        for row in request_json(f"{POLYMARKET_HISTORY}?{urllib.parse.urlencode(query)}")["data"]:
            prices[row["timestamp"]] = float(row["price"])
    in_each_hour = [[prices[t] for t in range(hour, hour + HOUR, 300) if t in prices] for hour in hours]
    return [mean(found) if found else None for found in in_each_hour]


def hyperliquid_hours(coin: str, hours: Sequence[int]) -> list[float]:
    """Average of a perpetual's price at the four quarters of each hour, the opens of its quarter-hour candles.
    Raises KeyError if one is missing."""
    window = {"coin": coin, "interval": "15m", "startTime": min(hours) * 1000, "endTime": (max(hours) + HOUR) * 1000}
    candles = request_json(HYPERLIQUID, {"type": "candleSnapshot", "req": window})
    opens = {candle["t"] // 1000: float(candle["o"]) for candle in candles}
    return [mean(opens[quarter] for quarter in range(hour, hour + HOUR, 900)) for hour in hours]
