from dataclasses import dataclass, field


@dataclass(slots=True)
class BookSide:
    bid: float | None = None
    ask: float | None = None
    bid_size: float | None = None
    ask_size: float | None = None
    spread: float | None = None


@dataclass(slots=True)
class Market:
    condition_id: str
    coin: str
    title: str
    slug: str | None
    start_timestamp: int
    end_timestamp: int
    up_token_id: str
    down_token_id: str


@dataclass(slots=True)
class Portfolio:
    condition_id: str
    coin: str
    up_qty: float = 0.0
    down_qty: float = 0.0
    up_spent: float = 0.0
    down_spent: float = 0.0
    last_trade_timestamp: float = 0.0
    trade_count: int = 0
    finalized: bool = False
    metadata: dict = field(default_factory=dict)

    @property
    def total_spent(self) -> float:
        return self.up_spent + self.down_spent

    @property
    def pnl_if_up(self) -> float:
        return self.up_qty - self.total_spent

    @property
    def pnl_if_down(self) -> float:
        return self.down_qty - self.total_spent

    @property
    def worst_pnl(self) -> float:
        return min(self.pnl_if_up, self.pnl_if_down)

    @property
    def best_pnl(self) -> float:
        return max(self.pnl_if_up, self.pnl_if_down)
