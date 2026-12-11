from datetime import datetime
from typing import Literal, Optional

from pydantic import BaseModel

AssetClass = Literal["stock", "etf", "crypto", "forex", "option", "future"]
Side = Literal["long", "short"]


class TradeCreate(BaseModel):
    asset_class: AssetClass
    symbol: str
    side: Side
    quantity: float
    entry_date: str
    entry_price: float
    stop_price: Optional[float] = None
    target_price: Optional[float] = None
    fees: float = 0
    setup_tag: Optional[str] = None
    notes: Optional[str] = None


class TradeClose(BaseModel):
    exit_date: str
    exit_price: float
    mistake_tag: Optional[str] = None
    notes: Optional[str] = None


class TradeUpdate(BaseModel):
    quantity: Optional[float] = None
    entry_price: Optional[float] = None
    stop_price: Optional[float] = None
    target_price: Optional[float] = None
    setup_tag: Optional[str] = None
    mistake_tag: Optional[str] = None
    notes: Optional[str] = None


class ManualPrice(BaseModel):
    symbol: str
    asset_class: AssetClass
    price: float


class JournalEntryCreate(BaseModel):
    trade_id: Optional[int] = None
    entry_date: Optional[str] = None
    prompt_key: Optional[str] = None
    response_text: str
