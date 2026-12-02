"""Paper trader: buys graduated coins in simulation and never sends anything.

It reuses the bot's own intake (the `logs` listener, `MigrationResolver`, the
name/creator filters and the `mayhem` and `top_holders` checks), so a coin is
taken up exactly as `trade.entry: migration` would take it. Where the bot would
build and send a transaction, the paper trader instead:

1. reads the pool, quotes the buy from its reserves at that moment (slippage
   floor from this read),
2. waits a random 1-2 s (a real transaction's latency), reads the pool again
   and fills at *that* state; the buy fails, costing only the fees, when the
   fill lands below the slippage floor,
3. fills sales the same way, retrying a failed one up to `MAX_SELL_ATTEMPTS`.

Each fill is constant product plus the fee of the pool's current market-cap
tier (the pump-fees `FeeConfig`), then priority fee, base fee and ATA rent.
"""

import asyncio
import contextlib
import json
import os
import random
import time
from datetime import datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import aiohttp

from core.pubkeys import resolve_quote_mint
from interfaces.core import Platform, TokenInfo
from monitoring.listener_factory import ListenerFactory
from paper import amm
from paper.engine import (
    ExitRules,
    Leg,
    Position,
    decide,
    lamports_to_sol,
    realized_pnl_lamports,
)
from paper.guard import PaperSolanaClient, throwaway_keypair
from platforms.launchlab_presets import traded_platform_configs
from platforms.pumpfun.pumpswap_market import FEE_CONFIG, PumpSwapMarket
from trading.checks import CheckContext, CheckPipeline, ConfiguredCheck
from trading.intake import TokenIntake
from trading.migration import MigrationResolver
from trading.settings import TraderSettings
from utils.logger import get_logger

logger = get_logger(__name__)

BERLIN = ZoneInfo("Europe/Berlin")
MAX_SELL_ATTEMPTS = 3
FEE_CONFIG_REFRESH_S = 120.0
TOKEN_2022_PROGRAM = "TokenzQdBNbLqP5VEhdkAS6EPFLC1PHnBqCXEpPxuEb"
ATA_RENT_LAMPORTS = {False: 2_039_280, True: 2_074_080}
SOL_LAMPORTS = amm.LAMPORTS_PER_SOL


def berlin(ts: float) -> str:
    """An epoch time as an ISO string in Europe/Berlin."""
    return datetime.fromtimestamp(ts, BERLIN).isoformat(timespec="seconds")


def _append_jsonl(path: Path, record: dict[str, Any]) -> None:
    with path.open("a") as f:
        f.write(json.dumps(record, ensure_ascii=False) + "\n")


class PaperConfig:
    """The `paper:` section of a bot YAML, with defaults."""

    def __init__(self, cfg: dict[str, Any]) -> None:
        paper = cfg.get("paper") or {}
        self.state_dir = Path(paper.get("state_dir", "paper-state")).expanduser()
        self.balance = round(paper.get("balance_sol", 0.5) * SOL_LAMPORTS)
        self.trade_size = round(paper.get("trade_size_sol", 0.05) * SOL_LAMPORTS)
        self.max_positions = int(paper.get("max_positions", 3))
        self.poll_interval = float(paper.get("poll_interval_s", 5))
        self.latency = (
            float(paper.get("latency_min_s", 1.0)),
            float(paper.get("latency_max_s", 2.0)),
        )
        self.base_fee = round(paper.get("base_fee_sol", 0.000005) * SOL_LAMPORTS)
        self.priority_fee = round(paper.get("priority_fee_sol", 0.0001) * SOL_LAMPORTS)
        self.rent_reclaimed = bool(paper.get("ata_rent_reclaimed", True))
        self.rugcheck = bool(paper.get("rugcheck", False))
        self.buy_slippage = float(cfg["trade"]["buy_slippage"])
        self.sell_slippage = float(cfg["trade"]["sell_slippage"])
        rules = paper.get("exit_rules") or {}
        self.rules = ExitRules(**rules)

    @property
    def tx_fee(self) -> int:
        """Lamports one transaction costs: base fee plus priority fee."""
        return self.base_fee + self.priority_fee


class PaperTrader:
    """Runs the bot's migration entry against simulated fills."""

    def __init__(
        self,
        settings: TraderSettings,
        cfg: dict[str, Any],
        *,
        checks: list[ConfiguredCheck] | None = None,
    ) -> None:
        self.settings = settings
        self.paper = PaperConfig(cfg)
        self.client = PaperSolanaClient(settings.rpc_endpoint, max_rps=settings.max_rps)
        # Never signs; only here so the log can say the wallet holds nothing.
        self.keypair = throwaway_keypair()
        self.market = PumpSwapMarket(self.client)
        self.platform = Platform.PUMP_FUN
        amounts = {resolve_quote_mint("sol"): settings.buy_amount}
        allowed = {resolve_quote_mint("sol")}
        check_context = CheckContext(client=self.client)
        self.checks = CheckPipeline(list(checks or []), check_context)
        self._has_chain_checks = self.checks.has(reads_chain=True)
        self.intake = TokenIntake(
            settings,
            ListenerFactory.create_listener(
                listener_type=settings.listener_type,
                wss_endpoint=settings.wss_endpoint,
                geyser_endpoint=None,
                geyser_api_token=None,
                geyser_auth_type="x-token",
                platforms=[self.platform],
                platform_configs=None,
            ),
            amounts,
            allowed,
            pool_resolver=MigrationResolver(
                self.client,
                platform_configs=traded_platform_configs(self.platform, None),
            ),
            checks=checks,
            check_context=check_context,
        )
        # State
        d = self.paper.state_dir
        d.mkdir(parents=True, exist_ok=True)
        self.trades_path = d / "trades.jsonl"
        self.events_path = d / "events.jsonl"
        self.state_path = d / "state.json"
        self.balance = self.paper.balance
        self.positions: dict[str, Position] = {}
        self.stats: dict[str, Any] = {
            "signals": 0,
            "entered": 0,
            "skipped": {},
            "failed_buys": 0,
            "failed_sells": 0,
            "tx_fees_lamports_wasted": 0,
            "started": time.time(),
        }
        self.eur_per_sol: float | None = None
        self._fee_tiers: list[amm.FeeTier] = []
        self._fee_tiers_at = 0.0
        self._pending = 0
        self._selling: set[str] = set()
        self._tasks: set[asyncio.Task] = set()
        self._seen: set[str] = set()
        self._http: aiohttp.ClientSession | None = None
        self._load_state()

    # --- persistence -------------------------------------------------------

    def _load_state(self) -> None:
        if not self.state_path.exists():
            return
        try:
            data = json.loads(self.state_path.read_text())
            self.balance = data["balance_lamports"]
            self.positions = {
                k: Position.from_dict(v) for k, v in data["positions"].items()
            }
            self.stats.update(data.get("stats", {}))
            self._seen = set(data.get("seen", []))
            logger.info(
                f"Resumed paper state: {len(self.positions)} open position(s), "
                f"balance {lamports_to_sol(self.balance):.5f} SOL"
            )
        except (OSError, ValueError, KeyError, TypeError):
            logger.exception("Could not read the paper state; starting fresh")

    def _save_state(self) -> None:
        data = {
            "balance_lamports": self.balance,
            "balance_sol": lamports_to_sol(self.balance),
            "positions": {k: p.to_dict() for k, p in self.positions.items()},
            "stats": self.stats,
            "seen": sorted(self._seen)[-500:],
            "eur_per_sol": self.eur_per_sol,
            "updated": berlin(time.time()),
        }
        tmp = self.state_path.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, indent=1))
        os.replace(tmp, self.state_path)

    def _event(self, kind: str, **fields: Any) -> None:
        _append_jsonl(
            self.events_path, {"time": berlin(time.time()), "event": kind, **fields}
        )

    def _skip(self, reason_key: str, token: TokenInfo, detail: str) -> None:
        skipped = self.stats["skipped"]
        skipped[reason_key] = skipped.get(reason_key, 0) + 1
        logger.info(f"Paper: skipping {token.symbol} - {detail}")
        self._event(
            "skip",
            mint=str(token.mint),
            symbol=token.symbol,
            reason=reason_key,
            detail=detail,
        )
        self._save_state()

    # --- market data ---------------------------------------------------------

    async def _refresh_fee_tiers(self) -> None:
        if (
            self._fee_tiers
            and time.monotonic() - self._fee_tiers_at < FEE_CONFIG_REFRESH_S
        ):
            return
        response = await self.client.post_rpc(
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "getAccountInfo",
                "params": [
                    str(FEE_CONFIG),
                    {"encoding": "base64", "commitment": "confirmed"},
                ],
            }
        )
        import base64

        value = ((response or {}).get("result") or {}).get("value")
        if not value:
            if not self._fee_tiers:
                raise RuntimeError("fee config unreadable")  # noqa: TRY003
            return
        self._fee_tiers = amm.parse_fee_tiers(base64.b64decode(value["data"][0]))
        self._fee_tiers_at = time.monotonic()

    async def _pool_accounts(self, token: TokenInfo) -> dict[str, str]:
        """Pool, vault addresses and token program of the coin's canonical pool."""
        await self.market._resolve(token)  # noqa: SLF001 - caches the pool's accounts
        pool = self.market._pools[token.mint]  # noqa: SLF001
        return {
            "pool": str(pool.address),
            "base_vault": str(pool.base_account),
            "quote_vault": str(pool.quote_account),
            "token_2022": str(pool.base_program) == TOKEN_2022_PROGRAM,
        }

    async def _read_pools(
        self, pools: dict[str, dict[str, Any]]
    ) -> dict[str, amm.PoolSnapshot | None]:
        """One `getMultipleAccounts` for every pool given; None where unreadable."""
        import base64
        import struct

        if not pools:
            return {}
        await self._refresh_fee_tiers()
        mints = list(pools)
        keys: list[str] = []
        for m in mints:
            keys += [pools[m]["pool"], pools[m]["base_vault"], pools[m]["quote_vault"]]
        response = await self.client.post_rpc(
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "getMultipleAccounts",
                "params": [keys, {"encoding": "base64", "commitment": "confirmed"}],
            }
        )
        values = ((response or {}).get("result") or {}).get("value")
        out: dict[str, amm.PoolSnapshot | None] = dict.fromkeys(mints)
        if not values or len(values) != len(keys):
            return out
        for i, m in enumerate(mints):
            try:
                pool_v, base_v, quote_v = values[3 * i : 3 * i + 3]
                pool_data = base64.b64decode(pool_v["data"][0])
                base = struct.unpack_from(
                    "<Q", base64.b64decode(base_v["data"][0]), 64
                )[0]
                quote = struct.unpack_from(
                    "<Q", base64.b64decode(quote_v["data"][0]), 64
                )[0]
                virtual = int.from_bytes(pool_data[245:261], "little", signed=True)
                snap = amm.PoolSnapshot(base, quote + virtual, 0)
                fee = amm.fee_bps_for(self._fee_tiers, snap.market_cap_lamports)
                out[m] = amm.PoolSnapshot(base, quote + virtual, fee)
            except (TypeError, KeyError, ValueError, struct.error):
                out[m] = None
        return out

    async def _snapshot(
        self, mint: str, accounts: dict[str, Any]
    ) -> amm.PoolSnapshot | None:
        return (await self._read_pools({mint: accounts})).get(mint)

    # --- entry -----------------------------------------------------------------

    def _spawn(self, coro) -> None:  # noqa: ANN001
        task = asyncio.create_task(coro)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def _on_coin(self, token: TokenInfo) -> None:
        """Intake handler: a graduated coin the filters accepted. Never blocks."""
        self.stats["signals"] += 1
        self._event("signal", mint=str(token.mint), symbol=token.symbol)
        self._spawn(self._enter(token))

    async def _enter(self, token: TokenInfo) -> None:
        try:
            await self._enter_inner(token)
        except Exception:
            logger.exception(f"Paper entry for {token.symbol} failed")
            self._event("error", mint=str(token.mint), symbol=token.symbol)
        finally:
            self._save_state()

    async def _rugcheck(self, mint: str) -> tuple[str | None, dict[str, Any]]:
        """(reason to skip or None, details). Fails open: an outage skips nothing."""
        try:
            if self._http is None:
                self._http = aiohttp.ClientSession(
                    timeout=aiohttp.ClientTimeout(total=6)
                )
            url = f"https://api.rugcheck.xyz/v1/tokens/{mint}/report/summary"
            async with self._http.get(url) as r:
                if r.status != 200:
                    return None, {"rugcheck": f"http {r.status}"}
                data = await r.json()
        except Exception as e:  # noqa: BLE001
            return None, {"rugcheck": f"unavailable: {type(e).__name__}"}
        risks = data.get("risks") or []
        danger = [x.get("name") for x in risks if x.get("level") == "danger"]
        info = {
            "rugcheck_score": data.get("score_normalised"),
            "rugcheck_danger": danger,
        }
        if danger:
            return "rugcheck danger: " + ", ".join(map(str, danger)), info
        return None, info

    async def _enter_inner(self, token: TokenInfo) -> None:
        mint = str(token.mint)
        if mint in self.positions or mint in self._seen:
            return
        if len(self.positions) + self._pending >= self.paper.max_positions:
            self._skip("max_positions", token, "max concurrent positions reached")
            return
        self._pending += 1
        try:
            self._seen.add(mint)
            if self._has_chain_checks:
                reason = await self.checks.reason(token, reads_chain=True)
                if reason:
                    self._skip("check", token, reason)
                    return
            extra: dict[str, Any] = {}
            if self.paper.rugcheck:
                reason, extra = await self._rugcheck(mint)
                if reason:
                    self._skip("rugcheck", token, reason)
                    return
            accounts = await self._pool_accounts(token)
            quote_snap = await self._snapshot(mint, accounts)
            if quote_snap is None or quote_snap.base_reserve <= 0:
                self._skip("no_pool_read", token, "pool not readable")
                return
            size = self.paper.trade_size
            if self.balance < size + self.paper.tx_fee + ATA_RENT_LAMPORTS[True]:
                self._skip("balance", token, "paper balance too low")
                return
            expected, _ = amm.buy_quote(quote_snap, size)
            min_out = int(expected * (1 - self.paper.buy_slippage))
            await asyncio.sleep(random.uniform(*self.paper.latency))  # noqa: S311
            fill_snap = await self._snapshot(mint, accounts)
            if fill_snap is None:
                self._skip("no_pool_read", token, "pool unreadable at fill time")
                return
            out, net = amm.buy_quote(fill_snap, size)
            if out < min_out or out <= 0:
                self.balance -= self.paper.tx_fee
                self.stats["failed_buys"] += 1
                self.stats["tx_fees_lamports_wasted"] += self.paper.tx_fee
                move = fill_snap.price / quote_snap.price - 1
                self._event(
                    "buy_failed_slippage",
                    mint=mint,
                    symbol=token.symbol,
                    price_move_pct=round(move * 100, 2),
                )
                logger.info(
                    f"Paper: buy of {token.symbol} failed, price moved "
                    f"{move:+.1%} in {self.paper.latency[1]}s (> slippage)"
                )
                return
            rent = ATA_RENT_LAMPORTS[bool(accounts["token_2022"])]
            now = time.time()
            exec_price = (net / SOL_LAMPORTS) / (out / 10**amm.TOKEN_DECIMALS)
            pos = Position(
                mint=mint,
                symbol=token.symbol,
                name=token.name,
                entry_ts=now,
                entry_price=exec_price,
                tokens_initial=out,
                tokens_raw=out,
                cost_lamports=size,
                fee_bps_entry=fill_snap.fee_bps,
                market_cap_sol_entry=fill_snap.market_cap_lamports / SOL_LAMPORTS,
                peak_price=fill_snap.price,
                tx_fee_lamports=self.paper.tx_fee,
                rent_lamports=rent,
                extra={**accounts, **extra, "signal_price": quote_snap.price},
            )
            self.balance -= size + self.paper.tx_fee + rent
            self.positions[mint] = pos
            self.stats["entered"] += 1
            self._event(
                "buy",
                mint=mint,
                symbol=token.symbol,
                price=exec_price,
                fee_bps=fill_snap.fee_bps,
                tokens=out,
                market_cap_sol=pos.market_cap_sol_entry,
            )
            logger.info(
                f"Paper BUY {token.symbol}: {lamports_to_sol(size):.4f} SOL at "
                f"{exec_price:.3e} (fee {fill_snap.fee_bps / 100:.2f}%, mcap "
                f"{pos.market_cap_sol_entry:,.0f} SOL)"
            )
        finally:
            self._pending -= 1

    # --- monitoring and exits ------------------------------------------------

    async def _poll_loop(self) -> None:
        backoff = 0.0
        while True:
            await asyncio.sleep(self.paper.poll_interval + backoff)
            try:
                pools = {m: p.extra for m, p in self.positions.items()}
                snaps = await self._read_pools(pools)
                if pools and all(s is None for s in snaps.values()):
                    backoff = min(backoff * 2 + 2, 30)
                    logger.warning(
                        f"Paper: pool reads failing, backing off {backoff:.0f}s"
                    )
                    continue
                backoff = 0.0
                now = time.time()
                for mint, snap in snaps.items():
                    pos = self.positions.get(mint)
                    if pos is None or snap is None or mint in self._selling:
                        continue
                    action = decide(pos, snap.price, now, self.paper.rules)
                    if action:
                        self._selling.add(mint)
                        self._spawn(
                            self._sell(pos, action.reason, action.fraction, snap)
                        )
                self._save_state()
            except Exception:
                logger.exception("Paper poll failed")
                backoff = min(backoff * 2 + 2, 30)

    async def _sell(
        self, pos: Position, reason: str, fraction: float, ref: amm.PoolSnapshot
    ) -> None:
        try:
            tokens = (
                pos.tokens_raw
                if fraction >= 1.0
                else min(pos.tokens_raw, int(pos.tokens_initial * fraction))
            )
            attempts = 0
            while attempts < MAX_SELL_ATTEMPTS:
                attempts += 1
                min_out = int(
                    amm.sell_quote(ref, tokens) * (1 - self.paper.sell_slippage)
                )
                await asyncio.sleep(random.uniform(*self.paper.latency))  # noqa: S311
                snap = await self._snapshot(pos.mint, pos.extra)
                self.balance -= self.paper.tx_fee
                pos.tx_fee_lamports += self.paper.tx_fee
                if snap is None:
                    self.stats["failed_sells"] += 1
                    continue
                out = amm.sell_quote(snap, tokens)
                if out < min_out:
                    self.stats["failed_sells"] += 1
                    self.stats["tx_fees_lamports_wasted"] += self.paper.tx_fee
                    ref = snap
                    continue
                self.balance += out
                pos.tokens_raw -= tokens
                pos.legs.append(
                    Leg(time.time(), reason, tokens, out, snap.price, attempts)
                )
                if fraction < 1.0:
                    pos.half_sold = True
                logger.info(
                    f"Paper SELL {pos.symbol} ({reason}): "
                    f"{lamports_to_sol(out):.5f} SOL at {snap.price:.3e}"
                )
                self._event(
                    "sell",
                    mint=pos.mint,
                    symbol=pos.symbol,
                    reason=reason,
                    sol_out=lamports_to_sol(out),
                    price=snap.price,
                    attempts=attempts,
                )
                if pos.tokens_raw <= 0:
                    self._close(pos, reason)
                return
            logger.warning(
                f"Paper: sell of {pos.symbol} failed {attempts}x; retrying later"
            )
        finally:
            self._selling.discard(pos.mint)
            self._save_state()

    def _close(self, pos: Position, reason: str) -> None:
        if self.paper.rent_reclaimed:
            self.balance += pos.rent_lamports - self.paper.tx_fee  # close-account tx
            pos.tx_fee_lamports += self.paper.tx_fee
        pnl = realized_pnl_lamports(pos, rent_reclaimed=self.paper.rent_reclaimed)
        pnl_sol = lamports_to_sol(pnl)
        record = {
            "mint": pos.mint,
            "symbol": pos.symbol,
            "name": pos.name,
            "entry_time_berlin": berlin(pos.entry_ts),
            "entry_price_sol": pos.entry_price,
            "entry_market_cap_sol": round(pos.market_cap_sol_entry, 2),
            "entry_fee_pct": pos.fee_bps_entry / 100,
            "cost_sol": lamports_to_sol(pos.cost_lamports),
            "exits": [
                {
                    "time_berlin": berlin(leg.ts),
                    "reason": leg.reason,
                    "tokens_raw": leg.tokens_raw,
                    "sol_out": lamports_to_sol(leg.quote_out_lamports),
                    "price_sol": leg.price,
                    "price_vs_entry_pct": round(
                        (leg.price / pos.entry_price - 1) * 100, 1
                    ),
                    "attempts": leg.attempts,
                }
                for leg in pos.legs
            ],
            "reason": reason,
            "hold_seconds": round(pos.legs[-1].ts - pos.entry_ts),
            "peak_vs_entry_pct": round((pos.peak_price / pos.entry_price - 1) * 100, 1),
            "tx_fees_sol": lamports_to_sol(pos.tx_fee_lamports),
            "ata_rent_reclaimed": self.paper.rent_reclaimed,
            "pnl_sol": pnl_sol,
            "pnl_eur": round(pnl_sol * self.eur_per_sol, 4)
            if self.eur_per_sol
            else None,
            "eur_per_sol": self.eur_per_sol,
            "paper": True,
            **{k: v for k, v in pos.extra.items() if k.startswith("rugcheck")},
        }
        _append_jsonl(self.trades_path, record)
        self.positions.pop(pos.mint, None)
        logger.info(f"Paper CLOSED {pos.symbol}: {reason}, PnL {pnl_sol:+.5f} SOL")

    # --- run -------------------------------------------------------------------

    async def _refresh_eur_rate(self) -> None:
        while True:
            try:
                if self._http is None:
                    self._http = aiohttp.ClientSession(
                        timeout=aiohttp.ClientTimeout(total=6)
                    )
                url = "https://api.coingecko.com/api/v3/simple/price?ids=solana&vs_currencies=eur"
                async with self._http.get(url) as r:
                    self.eur_per_sol = float((await r.json())["solana"]["eur"])
            except Exception as e:  # noqa: BLE001
                logger.warning(f"EUR rate unavailable: {type(e).__name__}")
            await asyncio.sleep(1800)

    async def start(self) -> None:
        """Listen for migrations and run until the listener ends or is cancelled."""
        logger.info(
            "PAPER MODE: nothing is signed or sent. Throwaway wallet "
            f"{self.keypair.pubkey()} holds 0 SOL."
        )
        logger.info(
            f"Paper balance {lamports_to_sol(self.balance):.4f} SOL, size "
            f"{lamports_to_sol(self.paper.trade_size):.4f} SOL, max "
            f"{self.paper.max_positions} positions"
        )
        background = [
            asyncio.create_task(self._poll_loop()),
            asyncio.create_task(self._refresh_eur_rate()),
        ]
        try:
            await self.intake.run_migrations(self._on_coin)
        finally:
            for t in background:
                t.cancel()
            for t in background:
                with contextlib.suppress(asyncio.CancelledError):
                    await t
            self._save_state()
            if self._http is not None:
                await self._http.close()
            await self.client.close()

    @property
    def stopped_on_error(self) -> bool:
        """Whether the listener ended on an error."""
        return self.intake.stopped_on_error
