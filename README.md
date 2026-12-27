# High Caller: Bitcoin test

A page that says whether Bitcoin is leaning up or down on Kalshi's 15-minute market, updated every 15 seconds.

It is a test. It uses $10 pretend bets, places no real ones, and hasn't been proven to make money.

- `index.html`: the page
- `tracker.py`: checks the market every 15 seconds and keeps the record
- `model.json`: the weights behind our chance, learned from a year of Bitcoin prices
- `data/`: every read and every pick, graded with Kalshi's own results. Since December 26, 2026 the live picks are limit orders placed 4 to 8 minutes in (`limits.csv`). Before that they were the `purple` rows in `picks.csv`, which keep running quietly for comparison
- `data/picks_before_live_prices.csv`: the first 11 pretend bets, left out of the record because Kalshi was sending prices that were up to a minute old
