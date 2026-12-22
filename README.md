# Impact futures records

The hourly prices that settle Seer's impact markets (https://impact-futures.netlify.app), saved before their sources
forget them. Polymarket keeps five-minute prices for about 60 days and Hyperliquid keeps quarter-hour candles for 52.

- `markets/`: one file per market, as its rule page on IPFS describes it.
- `records/`: the hourly odds and prices saved so far for each market. `result` is set once Polymarket closes the market.
- `pins/`: every copy of a record pinned on Kleros' IPFS, newest last, with how many hours of prices it holds.
- `event_beta_answer.py`, `impact_answer.py`, `prices.py`: the script each rule page links, byte for byte.

The `Save prices` workflow runs the script every day at 03:17 UTC and commits the record when it changes. It pins a
copy on the 1st of each month and once the market is decided. When the market is decided its summary shows the answer
to give Reality.eth; answering is done by hand, since it needs a bond.

To check a record, run `python3 event_beta_answer.py markets/<market>.json` with Python 3.12 or later. It reads only
the hours the record is missing, so with a pinned copy in `records/` it gives the same answer.
