#!/usr/bin/env python3
"""Summary of the paper run: signals, entries, closed trades, open positions, PnL."""
import json, time
from pathlib import Path
D = Path("/workspace/chainstack-paper")
def jl(p):
    try: return [json.loads(x) for x in (D / p).read_text().splitlines() if x.strip()]
    except FileNotFoundError: return []
log = (D / "run.log").read_text(errors="ignore") if (D / "run.log").exists() else ""
mig = log.count("Migration done:")
print(f"migrations seen on the stream (all quotes, since log start): {mig}; "
      f"top_holders unchecked (429/budget): {log.count('ran past its')}; 429s: {log.count('rate limited (429)')}; "
      f"ws reconnects: {log.count('Reconnecting')}")
st = json.loads((D / "state.json").read_text()) if (D / "state.json").exists() else {}
trades, events = jl("trades.jsonl"), jl("events.jsonl")
eur = st.get("eur_per_sol")
S = st.get("stats", {})
print(f"signals (graduations passing intake filters): {S.get('signals', 0)}  entered: {S.get('entered', 0)}  "
      f"failed buys (slippage): {S.get('failed_buys', 0)}  failed sells: {S.get('failed_sells', 0)}")
print("skipped:", S.get("skipped", {}))
pnl = sum(t["pnl_sol"] for t in trades)
w = [t for t in trades if t["pnl_sol"] > 0]
print(f"closed trades: {len(trades)}  wins: {len(w)}  losses: {len(trades) - len(w)}  realized PnL: {pnl:+.5f} SOL"
      + (f" ({pnl * eur:+.2f} EUR @ {eur} EUR/SOL)" if eur else ""))
wasted = S.get("tx_fees_lamports_wasted", 0) / 1e9
print(f"fees wasted on failed txs: {wasted:.5f} SOL")
for t in trades[-8:]:
    print(f"  {t['entry_time_berlin']} {t['symbol']:<10} {t['reason']:<18} hold {t['hold_seconds']//60}m  PnL {t['pnl_sol']:+.5f} SOL")
pos = st.get("positions", {})
print(f"open positions: {len(pos)}  paper balance: {st.get('balance_sol', 0):.5f} SOL")
for p in pos.values():
    print(f"  {p['symbol']:<10} age {int(time.time() - p['entry_ts'])//60}m  peak {(p['peak_price']/p['entry_price']-1)*100:+.0f}%  half_sold={p['half_sold']}")
