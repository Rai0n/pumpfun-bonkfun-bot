"""Paper positions: exit rules and accounting, with no I/O.

Prices are mid prices (SOL per whole token) read from the pool. A rule fires on
the mid price; the sale itself is then filled from the reserves at fill time,
with fees and price impact, so a rule that fires late or in a thin pool pays
for it in the fill.
"""

from dataclasses import asdict, dataclass, field
from typing import Any

from paper.amm import LAMPORTS_PER_SOL


@dataclass(frozen=True)
class ExitRules:
    """Our exit rules; fractions are 0.30 for 30 %."""

    stop_early: float = 0.30
    early_window_s: float = 600.0
    stop_late: float = 0.15
    half_sell_at: float = 0.50
    trail_start: float = 0.30
    trail_gap: float = 0.25
    max_hold_s: float = 90 * 60.0


@dataclass(frozen=True)
class Exit:
    """A sale a rule asks for: `fraction` of the tokens still held."""

    reason: str
    fraction: float  # of the remaining tokens; 1.0 sells everything


@dataclass
class Leg:
    """One simulated sale."""

    ts: float
    reason: str
    tokens_raw: int
    quote_out_lamports: int
    price: float
    attempts: int = 1


@dataclass
class Position:
    """One open paper position."""

    mint: str
    symbol: str
    name: str
    entry_ts: float
    entry_price: float  # execution price, fees excluded
    tokens_initial: int
    tokens_raw: int
    cost_lamports: int  # what the buy spent, fees included
    fee_bps_entry: int
    market_cap_sol_entry: float
    peak_price: float
    half_sold: bool = False
    tx_fee_lamports: int = 0
    rent_lamports: int = 0
    legs: list[Leg] = field(default_factory=list)
    extra: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        """JSON-ready form for the state file."""
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "Position":
        """Inverse of `to_dict`."""
        data = dict(data)
        data["legs"] = [Leg(**leg) for leg in data.get("legs", [])]
        return cls(**data)

    @property
    def proceeds_lamports(self) -> int:
        """Quote received from every sale so far."""
        return sum(leg.quote_out_lamports for leg in self.legs)


def decide(pos: Position, price: float, now: float, rules: ExitRules) -> Exit | None:
    """The sale the rules ask for at `price`, if any; updates the peak.

    Order: stop loss, trailing stop, the 90-minute rule, then the half sale.
    """
    pos.peak_price = max(pos.peak_price, price)
    entry = pos.entry_price
    age = now - pos.entry_ts
    stop = rules.stop_early if age < rules.early_window_s else rules.stop_late
    if price <= entry * (1 - stop):
        return Exit(f"stop_loss_{int(stop * 100)}", 1.0)
    if pos.peak_price >= entry * (1 + rules.trail_start) and price <= pos.peak_price * (
        1 - rules.trail_gap
    ):
        return Exit("trailing_stop", 1.0)
    if age >= rules.max_hold_s:
        return Exit("max_hold_90min", 1.0)
    if not pos.half_sold and price >= entry * (1 + rules.half_sell_at):
        return Exit("half_sell_+50%", 0.5)
    return None


def realized_pnl_lamports(pos: Position, *, rent_reclaimed: bool) -> int:
    """Profit after every fee; ATA rent is a loss only when not reclaimed."""
    rent_loss = 0 if rent_reclaimed else pos.rent_lamports
    return pos.proceeds_lamports - pos.cost_lamports - pos.tx_fee_lamports - rent_loss


def lamports_to_sol(lamports: int) -> float:
    """Lamports as SOL."""
    return lamports / LAMPORTS_PER_SOL
