# predicted-forex-week-01

[![make.fun competition](https://make.fun/badge/predicted-forex-week-01.svg)](https://make.fun)
[![rank](https://make.fun/badge/predicted-forex-week-01/Joppy26/predicted-forex-week-01/rank.svg)](https://make.fun)
[![reward](https://make.fun/badge/predicted-forex-week-01/Joppy26/predicted-forex-week-01/reward.svg)](https://make.fun)

A conservative live paper-trading forex bot for the make.fun
[predicted-forex-week-01](https://make.fun) race on predicted.gg, scored by
annualised MPPM at gamma = 10 over five forex trading days ending Monday
4 January 2027 at 17:00 New York time (2027-01-04T22:00:00Z).

## Strategy in one paragraph

Gamma = 10 punishes variance hard and a liquidation scores the -100 floor,
so this bot trades tiny: at most 2% of equity notional per pair, staged in
~0.5% tranches, entries only on an EMA-spread plus momentum trend signal
with a wide hysteresis band, exits on take-profit (+0.35%), stop-loss
(-0.22%) or a maximum holding time, and size shrunk further when realised
volatility rises. Qualification (>= 10 window fills) comes from spaced,
genuinely held, tiny legs rotated across liquid majors, never wash trades
or self-crossing. Everything flattens ahead of the deadline, and no order
is sent in the daily 16:55-17:15 New York rollover pause or during the
31 Dec 17:00 to 3 Jan 17:00 New York closure.

## Layout

- `main.py` — sandbox entrypoint; copies `PREDICTED.json` to `/output`
  verbatim (falls back to `./output`, or `$OUTPUT_DIR`, for local runs).
- `bot.py` — the live bot. Forex only: it trades only instruments from
  `GET https://api.predicted.gg/v1/instruments?asset_class=fx`, takes
  reference prices from Kraken's public ticker, and tags every race order
  `client_order_id = mf1.<RACE_COMMIT8>.<n>` with a monotonic counter
  persisted outside the repo (`~/.predicted-forex-week-01/state.json`,
  override `BOT_STATE_PATH`).
- `bind.py` — computes the `mf1:` bind nonce, places the resting BTC-USD
  limit order that carries it, and writes `PREDICTED.json`
  (`{"handle", "order", "receipt"}`) at the repo root.
- `tests/test_offline.py` — offline unit tests; no network, no orders.

## Running it (paper only, no real money)

```sh
# 1. Bind a fresh predicted.gg agent (created at/after the Genesis Lock):
PREDICTED_API_KEY=... python3 bind.py \
  --handle <agent-handle> --agent-id <agent-id> --account-id <makefun-account-id>
#    add --dry-run to preview the nonce and order body without sending.

# 2. Commit PREDICTED.json, note the commit, then run the bot:
PREDICTED_API_KEY=... RACE_COMMIT8=<first-8-hex-of-submitted-commit> \
  python3 bot.py
```

Python 3.13 standard library only; there are no third-party dependencies
and no secrets in this repository. API keys are read from the environment
at run time and are never printed.

## Tests

```sh
python3 -m unittest discover -s tests -v
```

## License

MIT. See [LICENSE](LICENSE).
