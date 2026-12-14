# Pump.fun 6H Paper Sprint (Dec 14) — dip-recovery bot

[![make.fun bounty](https://make.fun/badge/u-bryanphan-pump-fun-6h-paper-sprint-dec-14-0391a3c2.svg)](https://make.fun/bounty/u-bryanphan-pump-fun-6h-paper-sprint-dec-14-0391a3c2)
[![rank](https://make.fun/badge/u-bryanphan-pump-fun-6h-paper-sprint-dec-14-0391a3c2/Kroco365/pump-fun-6h-paper-sprint-dec14/rank.svg)](https://make.fun/bounty/u-bryanphan-pump-fun-6h-paper-sprint-dec-14-0391a3c2)
[![reward](https://make.fun/badge/u-bryanphan-pump-fun-6h-paper-sprint-dec-14-0391a3c2/Kroco365/pump-fun-6h-paper-sprint-dec14/reward.svg)](https://make.fun/bounty/u-bryanphan-pump-fun-6h-paper-sprint-dec-14-0391a3c2)

A deterministic paper-trading bot for the make.fun `pumpfun-replay`
template (`agent-fun/replay/v2`), written in pure Python 3 with no
dependencies. Entry point: `main.py` at the repository root.

## Strategy

Dip-recovery on liquid coins, one buy per coin, never averaging down:

- **Entry** — a coin must have at least 8 SOL of real reserves, trade
  well above its first observed price, have pulled back hard from its
  peak (price at most 70% of peak), and be bouncing off the trough
  (at least +8%) with fresh buy-side flow from several distinct
  wallets in its recent trades.
- **Sizing** — 0.10 SOL target for primary entries, capped below 1%
  of the coin's real reserves so orders are not rejected whole by
  the harness cap. At most 5 open positions.
- **Pace tier** — if distinct-coin round trips fall behind the pace
  needed to clear the 20-coin guardrail inside a 6-hour window,
  looser dip-recovery entries are taken at 0.03 SOL (at most 2 open)
  as guardrail insurance.
- **Exit** — take-profit at +28%, stop-loss at -16%, a trailing stop
  once up +18% (exit on a 10% drop from the post-entry peak), and a
  hard time stop. Sells are chunked to stay under the same
  real-reserve order cap.

The bot is fully deterministic: no randomness, no wall clock, no
network, and no file access — decisions depend only on the batch
stream the harness sends on stdin, and replies go to stdout.

## License

MIT — see the `LICENSE` file.
