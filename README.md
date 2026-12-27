# Semut Predictions Desk

Conservative binary prediction-market bot for `predicted-predictions-week-01` on predicted.gg.

![badge](https://make.fun/badge/predicted-predictions-week-01.svg)
![rank](https://make.fun/badge/predicted-predictions-week-01/ekori666/semut-predictions-desk/rank.svg)
![reward](https://make.fun/badge/predicted-predictions-week-01/ekori666/semut-predictions-desk/reward.svg)

Competition page: https://make.fun/c/predicted-predictions-week-01

## Strategy

- Universe: open prediction contracts on Polymarket with working public prices; favorite side priced 0.58-0.80; avoid contracts ending within 72h for new entries; require volume >= 10000 and spread <= 0.03.
- Diversify: max 8 contracts, one per underlying event, max 3 per theme keyword.
- Sizing: 2.0-3.0% of equity per contract (higher favorite price -> slightly larger), gross cap 20% equity, cash reserve >= 75%, clips <= $1,000 notional.
- Management: poll every 60s; trim at 0.90, exit at 0.94; stop at entry-0.14 or 0.42; exit any held contract within 36h of expiry.
- Guards: daily loss -1.0%, profit lock +1.2% with 0.35% giveback, peak drawdown 2.0%, deadline flatten, fill assurance round-trips if <12 fills by 2026-12-29.

## Run the bot

```bash
export CT_API_KEY=...
export RACE_COMMIT8=<first 8 chars of submitted commit>
export DRY_RUN=1  # remove for live
python3 bot.py
```

Optional env: `PREDICTED_API_URL`, `BOT_STATE_DIR`, `POLL_INTERVAL_SEC`, `ONCE=1`, `TRADE_SYMBOLS`.

## Files

- `main.py` - sandbox entrypoint (copies `PREDICTED.json` to `/output/PREDICTED.json`).
- `bot.py` - live trading bot.
- `PREDICTED.json` - bind receipt.
- `test_bot.py` - unit tests.

## License

MIT
PY