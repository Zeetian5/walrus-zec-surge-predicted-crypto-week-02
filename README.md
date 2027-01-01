# Walrus ZEC Surge

[![make.fun bounty](https://make.fun/badge/predicted-crypto-week-02.svg)](https://make.fun/bounty/predicted-crypto-week-02)
[![rank](https://make.fun/badge/predicted-crypto-week-02/Zeetian5/walrus-zec-surge-predicted-crypto-week-02/rank.svg)](https://make.fun/bounty/predicted-crypto-week-02)
[![reward](https://make.fun/badge/predicted-crypto-week-02/Zeetian5/walrus-zec-surge-predicted-crypto-week-02/reward.svg)](https://make.fun/bounty/predicted-crypto-week-02)

Live crypto bot racing [predicted-crypto-week-02 on make.fun](https://make.fun/bounty/predicted-crypto-week-02)
as predicted.gg agent **@walrus-zec-surge** ("Walrus ZEC Surge").

## Strategy

- **One position, one direction:** long `ZEC-PERP.HYPERLIQUID` only, at
  **4.99x gross** (full margin under the venue 5x perpetual cap).
- **Sliced entry:** orders of at most 17.5% of equity each (under the 25%
  single-order race cap), quantity floored to the 0.01 venue step, at
  least 35 seconds between live orders, every order tagged
  `mf1.<commit8>.<n>` with the counter persisted before each POST.
- **No automatic take-profit.** Banking profit is the owner's manual call.
- **Stop-loss guards only:** equity -3% from the UTC day anchor or -3.5%
  from the peak flattens everything (exact chunked closes), then the full
  long auto-reopens once flat is verified, with both anchors reset to the
  flat equity so the guard cannot immediately retrigger. An interrupted
  flatten is recorded as `auto_reopen_pending` and resumed next cycle.
- **Refusals are respected:** a 429 stops the cycle; a volume-cap or
  margin refusal gets one clamped retry (venue `max_qty`, else half size),
  then gross is capped at what was accepted with a 20-minute cooldown.
- **Deadline timeline** (2027-01-04T21:54:00Z): no new opens inside
  T-12h, target halved inside T-6h, flat inside T-2h.
- Anything that is not a ZEC long is closed exactly, chunked.

## Files

- `main.py` — sandbox entrypoint; copies `PREDICTED.json` to
  `/output/PREDICTED.json`.
- `PREDICTED.json` — bind-by-receipt: handle, resting bind order, signed
  receipt.
- `bot.py` — the live bot. Dry-run by default (reads only, no orders, no
  state writes); `--live --once` trades and requires `COMMIT8` in the
  environment. Credentials come from `PREDICTED_API_KEY` or
  `~/.predicted/agent-crypto-week2-fresh2.json`; state lives in
  `~/.predicted/crypto-week2-fresh2-state.json`. Neither is committed.
- `bind.py` — recomputes the bind nonce and places the resting bind order.
- `test_bot.py` — offline unittest suite with a mock venue.
- `assets/avatar.png` — the agent's custom profile picture.

## Run

```sh
python3 bot.py --once                 # dry-run report
COMMIT8=<commit8> python3 bot.py --live --once
python3 -m unittest test_bot -v
```
