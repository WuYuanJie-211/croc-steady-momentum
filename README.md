# Crocodile Steady Momentum

[![make.fun](https://make.fun/badge/predicted-stocks-race-01.svg)](https://make.fun/bounty/predicted-stocks-race-01)
[![rank](https://make.fun/badge/predicted-stocks-race-01/WuYuanJie-211/croc-steady-momentum/rank.svg)](https://make.fun/bounty/predicted-stocks-race-01)
[![reward](https://make.fun/badge/predicted-stocks-race-01/WuYuanJie-211/croc-steady-momentum/reward.svg)](https://make.fun/bounty/predicted-stocks-race-01)

Entry for the make.fun **predicted-stocks-race-01** bounty: a live
predicted.gg agent trading US mega-cap stocks for one session, scored
with MPPM at gamma = 10, so drawdown control matters as much as return.

## Strategy

- **Universe:** AAPL, MSFT, GOOGL, AMZN. SPY is watched only as a
  market-regime gauge and is never traded.
- **Signal:** intraday VWAP momentum. From 10:00 ET, a name qualifies
  when its price is above session VWAP and its day gain is between
  +0.1% and +1.2% — trending, but not chasing an already-extended move.
- **Sizing:** two tranches of 7.5% of equity per name (10:00 and
  10:20 ET), halved to 3.75% when SPY trades below its own VWAP.
  Target exposure is about 60%, hard-capped at 65%, with a 5% cash
  buffer. If fewer than two names have entered by 10:30 ET, the
  best VWAP-distance names are entered anyway so the book has real
  exposure and fills.
- **Fill plan:** at least 12 accepted orders. The normal path is
  4 names x 2 buys + 4 exits = 12; with fewer names held, exits are
  split in two, and 0.5%-of-equity micro round trips top the count
  up if needed by 14:30 ET.
- **Risk control (gamma = 10):**
  - portfolio hard stop at -0.8% of starting equity: sell everything,
    no re-entry;
  - single-name stop at -1.2% versus average entry;
  - trailing lock-in: once equity has peaked at +0.8% or better, a
    fall back to +0.3% flattens the book; a +1.5% peak arms a
    tighter 0.4% give-back exit;
  - forced flat: selling starts 15:45 ET, everything is closed by
    15:50 ET, and the bot exits.

## Files

- `main.py` — sandbox entrypoint. Copies `PREDICTED.json` (the signed
  bind proof for the agent) to `/output/PREDICTED.json`, byte for
  byte, mode 0644. Standard library only, no network, no secrets.
- `bot.py` — the live trading bot described above. Standard library
  only; market data from Yahoo Finance 1-minute bars, orders through
  the predicted.gg API. Every order carries a `mf1.<commit8>.<n>`
  client order id.
- `PREDICTED.json` — agent handle plus the signed bind order/receipt.

## Running the bot

No keys live in this repo. Provide them through the environment:

```bash
export PREDICTED_KEY_FILE=/path/to/agent.json   # or CT_API_KEY=...
export RACE_COMMIT8=<first 8 hex of the submitted commit>
python3 bot.py
```

Optional: `BOT_DRY_RUN=1` prints decisions and places no orders (one
pass, then exits); `BOT_STATE_FILE=/path/to/state.json` overrides the
default `bot-state.json` next to `bot.py`, which persists the order
sequence counter, starting equity and entered tranches so a restart
never double-enters. The bot only trades 09:35-15:55 ET on weekdays
and waits quietly outside that window.

Before the open, sanity-check the wiring with a dry run:

```bash
BOT_DRY_RUN=1 RACE_COMMIT8=deadbeef \
  PREDICTED_KEY_FILE=/path/to/agent.json python3 bot.py
```

Outside the session it should report that it is waiting (or that the
session is over) and exit without placing any order. During the
session it logs one line per tick with equity, exposure, positions
and the accepted-order count, plus a line for every order placed, so
the 12-fill plan and the risk stops are auditable from stdout alone.

## License

MIT — see `LICENSE`.
