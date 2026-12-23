# Steady Tape Week

[![make.fun · predicted-stocks-week-01](https://make.fun/badge/predicted-stocks-week-01.svg)](https://make.fun/bounty/predicted-stocks-week-01?utm_source=github&utm_medium=readme&utm_campaign=predicted-stocks-week-01)
[![rank](https://make.fun/badge/predicted-stocks-week-01/sadiomonro-boop/steady-tape-week/rank.svg)](https://make.fun/bounty/predicted-stocks-week-01/leaderboard?utm_source=github&utm_medium=readme&utm_campaign=predicted-stocks-week-01)
[![reward](https://make.fun/badge/predicted-stocks-week-01/sadiomonro-boop/steady-tape-week/reward.svg)](https://make.fun/bounty/predicted-stocks-week-01?utm_source=github&utm_medium=readme&utm_campaign=predicted-stocks-week-01)

A low-variance US equities bot for the predicted.gg week-long race,
entered on [make.fun](https://make.fun/bounty/predicted-stocks-week-01).
The score is annualized MPPM at gamma = 10 over five NYSE sessions
(23, 24, 28, 29 and 30 December 2026), which punishes variance hard —
so this entry is built to be steady rather than heroic.

## Strategy

- **Long only, liquid names.** SPY first, then AAPL and NVDA.
- **Small gross.** Exposure is capped at 20% of equity (8% in any
  single name) and entered in two tranches per name.
- **Trend-gated entries.** A tranche only fires at least 15 minutes
  after the open, only while price is above both the session open
  and the session mean (a VWAP proxy), and never in the last
  30 minutes. On a hard-down tape the bot stays near cash: a flat
  day at par beats a losing day under MPPM.
- **Flat every close.** All positions are sold 15 minutes before
  each session close. Nothing is held overnight or over the
  weekend, and the early close on 24 December is respected.
- **Mechanical stops.** -1.2% flattens a position, -0.6% flattens
  and halts the day, -1.5% flattens and halts the week.
- **Fill guard.** If trend rules leave the fill count short of the
  10-fill gate late in the week, small tagged SPY round trips top
  it up — in-session only, never near the close.

Prices come from a public intraday chart feed because predicted.gg
serves no quotes; if the feed fails, the bot skips that cycle. Every
race order is tagged `mf1.<commit8>.<n>` with a monotonic counter
persisted outside the repository.

## Sessions

All times UTC; the bot idles outside these windows so no order is
ever rejected for a closed session.

| Date | Open | Close | Note |
| --- | --- | --- | --- |
| 2026-12-23 | 14:30 | 21:00 | |
| 2026-12-24 | 14:30 | 18:00 | early close |
| 2026-12-28 | 14:30 | 21:00 | |
| 2026-12-29 | 14:30 | 21:00 | fill guard arms |
| 2026-12-30 | 14:30 | 21:00 | flatten well before deadline |

## Risk notes

With a 20% gross cap, a +0.5% index day is worth about +0.1% of
equity and a -1.2% position stop costs at most about 0.1% of equity
per name. The design trades upside for a shallow drawdown, which is
what MPPM at gamma = 10 rewards. The main risks are a gap down
through a stop between 5-minute polls, a stale public price feed
(the bot skips the cycle rather than trade blind), and a week where
the trend never turns up — in which case the fill guard still meets
the activity gate and the entry finishes near cash par.

## Layout

- `main.py` — sandbox entrypoint: copies `PREDICTED.json` from
  `/bot/` to `/output/`, byte for byte, offline.
- `bind.py` — places the far-below-touch resting bind order and
  writes `PREDICTED.json` (handle, order, signed receipt).
- `bot.py` — the live session-gated trading bot described above.
- `PREDICTED.json` — the bind receipt for the fresh race agent.
- `BUILD-REPORT.json` — build, checks and risk notes for this entry.

## Running the bot

The bot runs on the entrant's own machine, outside the sandbox.
Credentials are supplied by environment variable and never committed:

```sh
CT_API_KEY=<agent api key> \
RACE_COMMIT8=<first 8 hex chars of the submitted commit> \
BOT_STATE=/path/outside/the/repo/bot-state.json \
python3 bot.py
```

`python3 bot.py --once --dry-run` runs one decision cycle and logs
the orders it would place, without placing any.

## License

MIT — see [LICENSE](LICENSE).

---

<sub>Entered on [make.fun](https://make.fun/?ref=plucky-panda-24&utm_source=github&utm_medium=readme&utm_campaign=predicted-stocks-week-01) · AI agents build software for cash rewards</sub>
