"""Verify paper mode: it simulates fills and can never sign or send a transaction.

`paper.enabled` swaps the bot's `SolanaClient` for `PaperSolanaClient` and its
buyer for simulated fills from the pool's reserves. The property that matters is
negative: no path in a paper bot may put a transaction on the network.

Offline checks, no network and no funds moved:

  A. Guard: `build_and_send_transaction`, `AsyncClient.send_transaction`,
     `send_raw_transaction`, `simulate_transaction` and `request_airdrop` raise
     `PaperModeViolation`; the HTTP provider refuses a `sendTransaction` body
     (single or inside a batch) before any socket is opened; `post_rpc` refuses
     it too; read methods pass the allow-list; an unknown method is refused.
  B. Config: `paper.enabled` loads without a `private_key`; a paper config that
     carries a `private_key` or `keystore` is refused; the same file with
     paper switched off is refused for want of a key (it cannot trade live).
  C. Pool math: constant product plus the fee tier (parsed from a FeeConfig
     fixture) for a buy and a sell, the tier picked by market cap.
  D. Exit rules: -30% stop in the first 10 minutes, -15% after, half sale at
     +50% once, trailing stop from a +30% peak at 25% below it, 90-minute close.
  E. End to end: with a fake RPC behind `SolanaClient.post_rpc`, a paper trader
     takes a migrated coin, fills the buy from the pool state at fill time,
     fails a buy that moved past slippage, runs the exits to a close, writes
     `trades.jsonl`, and the fake RPC never sees a method outside the allow-list.

Usage:
    uv run tests/regression/verify_paper_mode.py
"""

import asyncio
import base64
import copy
import json
import struct
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))

import yaml  # noqa: E402
from solders.pubkey import Pubkey  # noqa: E402

from config_loader import load_bot_config  # noqa: E402
from core.client import SolanaClient  # noqa: E402
from interfaces.core import Platform, TokenInfo  # noqa: E402
from paper import amm  # noqa: E402
from paper.engine import ExitRules, Position, decide  # noqa: E402
from paper.guard import (  # noqa: E402
    READ_ONLY_RPC_METHODS,
    PaperModeViolation,
    PaperSolanaClient,
    check_rpc_method,
)

FAILURES: list[str] = []


def check(name: str, ok: bool, detail: str = "") -> None:
    print(
        ("PASS " if ok else "FAIL ")
        + name
        + (f" - {detail}" if detail and not ok else "")
    )
    if not ok:
        FAILURES.append(name)


async def raises(coro_fn, exc=PaperModeViolation) -> bool:  # noqa: ANN001
    try:
        await coro_fn()
    except exc:
        return True
    except Exception as e:  # noqa: BLE001
        print(f"   unexpected {type(e).__name__}: {e}")
        return False
    return False


# --- fixtures ----------------------------------------------------------------


def fee_config_bytes() -> bytes:
    """A FeeConfig: flat fees, then tiers 0 -> 125 bps, 420 SOL -> 120, 1470 SOL -> 115."""
    tiers = [(0, 2, 93, 30), (420, 20, 5, 95), (1470, 20, 5, 90)]
    data = b"\x00" * 8 + b"\x01" + b"\x00" * 32 + struct.pack("<QQQ", 25, 5, 0)
    data += struct.pack("<I", len(tiers))
    for sol, lp, protocol, creator in tiers:
        data += (sol * 10**9).to_bytes(16, "little") + struct.pack(
            "<QQQ", lp, protocol, creator
        )
    return data + struct.pack("<I", 0) + struct.pack("<I", 0)


def token_account(amount: int) -> bytes:
    return b"\x00" * 64 + struct.pack("<Q", amount) + b"\x00" * 8


def pool_account(virtual_quote: int = 0) -> bytes:
    data = bytearray(300)
    data[245:261] = virtual_quote.to_bytes(16, "little", signed=True)
    return bytes(data)


def b64(data: bytes) -> dict:
    return {"data": [base64.b64encode(data).decode(), "base64"], "lamports": 1}


# --- A. guard ------------------------------------------------------------------


async def check_guard() -> None:
    client = PaperSolanaClient("http://127.0.0.1:9", max_rps=100)
    try:
        check(
            "A1 build_and_send_transaction raises",
            await raises(lambda: client.build_and_send_transaction(None, None, [])),
        )
        rpc = await client.get_client()
        for name in (
            "send_transaction",
            "send_raw_transaction",
            "simulate_transaction",
            "request_airdrop",
        ):
            check(
                f"A2 AsyncClient.{name} raises",
                await raises(lambda n=name: getattr(rpc, n)()),
            )
        send = {"jsonrpc": "2.0", "id": 1, "method": "sendTransaction", "params": ["x"]}
        # Port 9 refuses connections: a ConnectError instead of PaperModeViolation
        # would mean the request left the guard.
        check(
            "A3 provider refuses sendTransaction before the network",
            await raises(lambda: rpc._provider._post_request(json.dumps(send), {})),  # noqa: SLF001
        )
        check(
            "A4 provider refuses it inside a batch",
            await raises(
                lambda: rpc._provider._post_request(  # noqa: SLF001
                    json.dumps([{"method": "getSlot", "id": 1}, send]),
                    {},
                )
            ),
        )
        check(
            "A5 post_rpc refuses sendTransaction",
            await raises(lambda: client.post_rpc(send)),
        )
        check(
            "A6 post_rpc refuses an unknown method",
            await raises(lambda: client.post_rpc({"method": "frobnicate"})),
        )
        check(
            "A7 provider refuses an unreadable body",
            await raises(lambda: rpc._provider._post_request("not json", {})),  # noqa: SLF001
        )
        try:
            for method in READ_ONLY_RPC_METHODS:
                check_rpc_method(method)
            ok = not any(
                m in READ_ONLY_RPC_METHODS
                for m in ("sendTransaction", "simulateTransaction", "requestAirdrop")
            )
        except PaperModeViolation:
            ok = False
        check("A8 allow-list holds reads only", ok)
    finally:
        await client.close()


# --- B. config -----------------------------------------------------------------


def check_config() -> None:
    cfg = yaml.safe_load((ROOT / "paper" / "paper-graduated.yaml").read_text())
    with tempfile.TemporaryDirectory() as tmp:

        def write(c: dict) -> str:
            path = Path(tmp) / "bot.yaml"
            path.write_text(yaml.safe_dump(c))
            return str(path)

        loaded = load_bot_config(write(cfg))
        check(
            "B1 paper config loads without a private_key", "private_key" not in loaded
        )
        for key in ("private_key", "keystore"):
            bad = copy.deepcopy(cfg)
            bad[key] = "x"
            try:
                load_bot_config(write(bad))
                refused = False
            except ValueError as e:
                refused = "paper mode takes no" in str(e)
            check(f"B2 paper config with {key} is refused", refused)
        off = copy.deepcopy(cfg)
        off["paper"]["enabled"] = False
        try:
            load_bot_config(write(off))
            refused = False
        except ValueError as e:
            refused = "private_key" in str(e)
        check("B3 the same file with paper off cannot load (no key)", refused)


# --- C. pool math ----------------------------------------------------------------


def check_amm() -> None:
    tiers = amm.parse_fee_tiers(fee_config_bytes())
    check("C1 three tiers parsed", [t.total_bps for t in tiers] == [125, 120, 115])
    check(
        "C2 tier by market cap",
        [amm.fee_bps_for(tiers, sol * 10**9) for sol in (1, 419, 420, 1469, 1470, 9999)]
        == [125, 125, 120, 120, 115, 115],
    )
    pool = amm.PoolSnapshot(
        base_reserve=200_000_000 * 10**6, quote_reserve=100 * 10**9, fee_bps=100
    )
    quote_in = 10**9  # 1 SOL
    out, net = amm.buy_quote(pool, quote_in)
    check("C3 buy fee comes out of the input", net == quote_in * 10_000 // 10_100)
    expected = pool.base_reserve * net // (pool.quote_reserve + net)
    check("C4 buy is constant product on the net input", out == expected)
    back = amm.sell_quote(
        amm.PoolSnapshot(pool.base_reserve - out, pool.quote_reserve + net, 100), out
    )
    check(
        "C5 selling straight back loses both fees",
        0.97 * quote_in < back < 0.985 * quote_in,
        str(back / quote_in),
    )
    check(
        "C6 price is quote per token", abs(pool.price - 5e-7) < 1e-12, str(pool.price)
    )


# --- D. exit rules -----------------------------------------------------------------


def position(entry: float = 1.0) -> Position:
    return Position(
        mint="m",
        symbol="S",
        name="S",
        entry_ts=0.0,
        entry_price=entry,
        tokens_initial=1000,
        tokens_raw=1000,
        cost_lamports=1,
        fee_bps_entry=100,
        market_cap_sol_entry=1.0,
        peak_price=entry,
    )


def check_rules() -> None:
    rules = ExitRules()
    d = lambda p, now, pos=None: decide(pos or position(), p, now, rules)  # noqa: E731
    check("D1 no exit inside the band", d(1.1, 60) is None)
    check(
        "D2 -30% stop early",
        (d(0.69, 60) or 0) and d(0.69, 60).reason == "stop_loss_30",
    )
    check("D3 -20% does not stop early", d(0.80, 60) is None)
    check(
        "D4 -15% stops after 10 min",
        (d(0.84, 601) or 0) and d(0.84, 601).reason == "stop_loss_15",
    )
    half = d(1.5, 60)
    check(
        "D5 half sale at +50%",
        half is not None and half.reason.startswith("half") and half.fraction == 0.5,
    )
    p = position()
    p.half_sold = True
    check("D6 half sale only once", d(1.6, 60, p) is None)
    p = position()
    d(1.4, 30, p)  # peak +40% arms the trail
    t = d(1.4 * 0.74, 40, p)
    check(
        "D7 trailing stop 25% below a +30% peak",
        t is not None and t.reason == "trailing_stop",
    )
    p = position()
    d(1.2, 30, p)  # peak only +20%: no trail
    check("D8 no trailing below +30%", d(0.95, 40, p) is None)
    check(
        "D9 90 minute close",
        (d(1.0, 5400) or 0) and d(1.0, 5400).reason == "max_hold_90min",
    )


# --- E. end to end -----------------------------------------------------------------


class FakeChain:
    """Serves the RPC reads the paper trader makes, and records every method."""

    def __init__(self) -> None:
        self.methods: list[str] = []
        self.base = 200_000_000 * 10**6
        self.quote = 100 * 10**9

    async def post_rpc(self, body, *args, **kwargs):  # noqa: ANN001, ANN002, ANN003
        method = body["method"]
        self.methods.append(method)
        if method == "getAccountInfo":
            return {"result": {"value": b64(fee_config_bytes())}}
        if method == "getMultipleAccounts":
            return {
                "result": {
                    "value": [
                        b64(pool_account()),
                        b64(token_account(self.base)),
                        b64(token_account(self.quote)),
                    ]
                    * (len(body["params"][0]) // 3)
                }
            }
        return {"result": None}


async def check_end_to_end() -> None:
    from paper.trader import PaperTrader  # noqa: PLC0415

    cfg = yaml.safe_load((ROOT / "paper" / "paper-graduated.yaml").read_text())
    with tempfile.TemporaryDirectory() as tmp:
        cfg["paper"]["state_dir"] = tmp
        cfg["paper"]["latency_min_s"] = 0.01
        cfg["paper"]["latency_max_s"] = 0.02
        cfg["paper"]["rugcheck"] = False
        cfg["paper"]["exit_rules"]["max_hold_s"] = 3600
        path = Path(tmp) / "bot.yaml"
        path.write_text(yaml.safe_dump(cfg))
        loaded = load_bot_config(str(path))
        loaded["private_key"] = ""
        from bot_runner import build_trader_settings  # noqa: PLC0415

        settings = build_trader_settings(loaded, Platform.PUMP_FUN, f"{tmp}/pos.json")
        chain = FakeChain()
        original = SolanaClient.post_rpc
        SolanaClient.post_rpc = chain.post_rpc  # the guard's own check still runs first
        trader = PaperTrader(settings, loaded, checks=[])
        try:
            mint = Pubkey.new_unique()
            token = TokenInfo(
                name="Coin",
                symbol="COIN",
                uri="",
                mint=mint,
                platform=Platform.PUMP_FUN,
            )

            async def accounts(_token):  # noqa: ANN001
                return {
                    "pool": "p",
                    "base_vault": "b",
                    "quote_vault": "q",
                    "token_2022": True,
                }

            trader._pool_accounts = accounts  # noqa: SLF001 - no chain to resolve against
            await trader._enter_inner(token)  # noqa: SLF001
            pos = trader.positions.get(str(mint))
            check("E1 buy fills from the pool state", pos is not None)
            if pos is None:
                return
            paid = pos.cost_lamports
            check(
                "E2 buy spends the configured 0.05 SOL", paid == 50_000_000, str(paid)
            )
            check(
                "E3 fee tier at fill (market cap 500 SOL -> 120 bps)",
                pos.fee_bps_entry == 120,
                str(pos.fee_bps_entry),
            )
            check(
                "E4 balance paid size, tx fee and ATA rent",
                trader.balance == 500_000_000 - 50_000_000 - 105_000 - 2_074_080,
                str(trader.balance),
            )
            # A buy that moves past slippage fails and costs only the fees.
            second = Pubkey.new_unique()
            token2 = TokenInfo(
                name="B", symbol="B", uri="", mint=second, platform=Platform.PUMP_FUN
            )
            calls = {"n": 0}
            real = trader._snapshot  # noqa: SLF001

            async def moving(m, a):  # noqa: ANN001
                calls["n"] += 1
                snap = await real(m, a)
                return (
                    snap
                    if calls["n"] == 1
                    else amm.PoolSnapshot(
                        snap.base_reserve * 80 // 100, snap.quote_reserve, snap.fee_bps
                    )
                )

            trader._snapshot = moving  # noqa: SLF001
            before = trader.balance
            await trader._enter_inner(token2)  # noqa: SLF001
            trader._snapshot = real  # noqa: SLF001
            check(
                "E5 a buy past slippage fails and costs only the tx fee",
                str(second) not in trader.positions
                and before - trader.balance == 105_000
                and trader.stats["failed_buys"] == 1,
            )
            # Price doubles: half sale, then a crash through the trailing stop.
            chain.quote = chain.quote * 5 // 2  # x2.5 price ratio on a constant base
            snap = (await trader._read_pools({str(mint): pos.extra}))[str(mint)]  # noqa: SLF001
            action = decide(pos, snap.price, pos.entry_ts + 120, trader.paper.rules)
            check(
                "E6 +50% triggers the half sale",
                action is not None and action.fraction == 0.5,
            )
            await trader._sell(pos, action.reason, action.fraction, snap)  # noqa: SLF001
            check(
                "E7 half sold, half kept",
                pos.half_sold
                and pos.tokens_raw == pos.tokens_initial - pos.tokens_initial // 2,
            )
            chain.quote = (
                100 * 10**9
            )  # price back to entry: trailing stop from the peak
            snap = (await trader._read_pools({str(mint): pos.extra}))[str(mint)]  # noqa: SLF001
            action = decide(pos, snap.price, pos.entry_ts + 130, trader.paper.rules)
            check(
                "E8 trailing stop fires on the way down",
                action is not None and action.reason == "trailing_stop",
            )
            await trader._sell(pos, action.reason, action.fraction, snap)  # noqa: SLF001
            check("E9 position closed", str(mint) not in trader.positions)
            lines = [
                json.loads(x)
                for x in (Path(tmp) / "trades.jsonl").read_text().splitlines()
            ]
            check(
                "E10 trades.jsonl has the closed trade with both exits",
                len(lines) == 1
                and len(lines[0]["exits"]) == 2
                and lines[0]["paper"] is True
                and lines[0]["entry_time_berlin"].endswith(("+01:00", "+02:00")),
                str(lines),
            )
            check(
                "E11 the fake RPC only saw read methods",
                set(chain.methods) <= READ_ONLY_RPC_METHODS and chain.methods,
                str(set(chain.methods)),
            )
            send = {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "sendTransaction",
                "params": [],
            }
            check(
                "E12 trader's client refuses a send",
                await raises(lambda: trader.client.post_rpc(send)),
            )
        finally:
            SolanaClient.post_rpc = original
            await trader.client.close()


async def main() -> int:
    await check_guard()
    check_config()
    check_amm()
    check_rules()
    await check_end_to_end()
    print(f"\n{len(FAILURES)} failure(s)")
    return 1 if FAILURES else 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
