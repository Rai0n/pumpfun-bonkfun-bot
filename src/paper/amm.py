"""PumpSwap pool arithmetic for paper fills: constant product plus the fee tier."""

import struct
from dataclasses import dataclass

BPS = 10_000
TOKEN_DECIMALS = 6
LAMPORTS_PER_SOL = 1_000_000_000
#: Every pump.fun coin mints 1e9 whole tokens; the fee tier is picked by market cap.
PUMP_SUPPLY_RAW = 1_000_000_000 * 10**TOKEN_DECIMALS

# FeeConfig (pump-fees program) after the 8-byte discriminator: bump u8, admin,
# flat_fees (3 x u64), then Vec<FeeTier{market_cap_lamports_threshold u128,
# lp u64, protocol u64, creator u64}>.
_FEE_CONFIG_FLAT_OFFSET = 8 + 1 + 32
_FEE_TIER_SIZE = 16 + 24


@dataclass(frozen=True)
class FeeTier:
    """Fee bps charged once a pool's market cap reaches `threshold_lamports`."""

    threshold_lamports: int
    lp_bps: int
    protocol_bps: int
    creator_bps: int

    @property
    def total_bps(self) -> int:
        """All fees a trade pays, in basis points."""
        return self.lp_bps + self.protocol_bps + self.creator_bps


def parse_fee_tiers(data: bytes) -> list[FeeTier]:
    """The pump-fees `FeeConfig`'s market-cap tiers, ascending by threshold."""
    offset = _FEE_CONFIG_FLAT_OFFSET + 24
    (count,) = struct.unpack_from("<I", data, offset)
    offset += 4
    tiers = []
    for _ in range(count):
        threshold = int.from_bytes(data[offset : offset + 16], "little")
        lp, protocol, creator = struct.unpack_from("<QQQ", data, offset + 16)
        tiers.append(FeeTier(threshold, lp, protocol, creator))
        offset += _FEE_TIER_SIZE
    return sorted(tiers, key=lambda t: t.threshold_lamports)


def fee_bps_for(tiers: list[FeeTier], market_cap_lamports: int) -> int:
    """Total fee bps at `market_cap_lamports`: the highest tier it has reached."""
    chosen = tiers[0]
    for tier in tiers:
        if market_cap_lamports >= tier.threshold_lamports:
            chosen = tier
    return chosen.total_bps


@dataclass(frozen=True)
class PoolSnapshot:
    """A pool's reserves at one moment, with the fee a trade then pays.

    `quote_reserve` includes the pool's virtual quote reserves, as PumpSwap's
    pricing does. Amounts are raw (lamports, token base units).
    """

    base_reserve: int
    quote_reserve: int
    fee_bps: int

    @property
    def price(self) -> float:
        """Mid price in SOL per whole token (no fee, no price impact)."""
        if self.base_reserve <= 0:
            return 0.0
        return (self.quote_reserve / LAMPORTS_PER_SOL) / (
            self.base_reserve / 10**TOKEN_DECIMALS
        )

    @property
    def market_cap_lamports(self) -> int:
        """Market cap in lamports at the mid price, the key of the fee tier."""
        if self.base_reserve <= 0:
            return 0
        return self.quote_reserve * PUMP_SUPPLY_RAW // self.base_reserve


def buy_quote(pool: PoolSnapshot, quote_in: int) -> tuple[int, int]:
    """Tokens a `buy_exact_quote_in` of `quote_in` lamports delivers.

    The fee comes out of `quote_in`; the rest swaps along x*y=k.

    Returns:
        (raw tokens out, lamports that reach the pool after fees)
    """
    net = quote_in * BPS // (BPS + pool.fee_bps)
    out = pool.base_reserve * net // (pool.quote_reserve + net)
    return out, net


def sell_quote(pool: PoolSnapshot, base_in: int) -> int:
    """Lamports a `sell` of `base_in` raw tokens pays out, after the fee."""
    if base_in <= 0:
        return 0
    gross = pool.quote_reserve * base_in // (pool.base_reserve + base_in)
    return gross - gross * pool.fee_bps // BPS
