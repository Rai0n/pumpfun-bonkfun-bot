# Paper mode

`paper.enabled: true` in a bot YAML runs the bot's `trade.entry: migration` intake
(listener, `MigrationResolver`, filters, `mayhem` and `top_holders` checks) against
simulated fills. **It never signs or sends a transaction and holds no wallet.**

## Safety, structurally

- `bot_runner` builds a `paper.trader.PaperTrader`, not a `UniversalTrader`: no
  `Wallet`, no `PlatformAwareBuyer`/`Seller`, no cleanup. `TraderSettings.private_key` is "".
- `paper.guard.PaperSolanaClient` replaces `SolanaClient`:
  `build_and_send_transaction` raises `PaperModeViolation`; its `AsyncClient` runs on
  a provider that refuses every JSON-RPC method outside `READ_ONLY_RPC_METHODS`
  (`sendTransaction`, `simulateTransaction`, `requestAirdrop` and anything new);
  `post_rpc` applies the same allow-list.
- A config with `paper.enabled` and a `private_key` or `keystore` is refused; with
  `paper.enabled` off the same file lacks a `private_key` and does not load.
- `tests/regression/verify_paper_mode.py` proves these offline.

## Fills

Entry waits for the coin's PumpSwap pool, reads it (slippage floor from this read),
waits `latency_min_s`-`latency_max_s`, reads again and fills at that state; the buy
fails (fees only) when the fill is below the floor. Fill = constant product on the pool's
reserves (virtual quote included) after the fee of the pool's market-cap tier,
read from the pump-fees `FeeConfig` (not GlobalConfig's flat 0.30 %: a freshly
graduated coin pays about 1.2 % per side). Plus base and priority fee per
transaction and ATA rent (returned when the account closes, one more tx fee).

## Exits

From `paper.exit_rules`, on the pool's mid price, polled every `poll_interval_s`
with one batched `getMultipleAccounts` (429 handled by `post_rpc`, plus a backoff
when reads fail): stop -30 % for 10 min then -15 %, half sale at +50 %, trailing
stop armed at a +30 % peak and 25 % below it, close after 90 min. Sales fill like buys,
up to 3 attempts.

## Run

`paper/paper-graduated.yaml`; `tools/paper/{start,stop,status}.sh` (copy to a run dir;
state and `trades.jsonl` go to `paper.state_dir`).
