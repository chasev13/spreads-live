# Spreads — Live

Public, self-updating options spread tracker. No Spaces SDK, no server.

- `index.html` — the page. Reads same-origin `data.json`, renders trade
  cards with payoff charts, and a tap-a-symbol quote + chart sheet
  (1D/5D/1M/3M, breakeven/strikes drawn on the chart).
- `trades.json` — the open trades. Edit this when a trade opens or closes.
- `scripts/fetch_data.py` — fetches delayed Yahoo Finance option chains
  (cookie + crumb flow) and chart series server-side, falls back to CBOE
  delayed chains for legs, writes `data.json`.
- `.github/workflows/update.yml` — runs the fetch every 15 minutes on
  weekdays, gated to 8:30 AM–3:15 PM CT, and commits `data.json`.
  GitHub Pages serves the page from `main`.

Quotes are delayed ~15 minutes. Not investment advice.
