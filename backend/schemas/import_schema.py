from typing import List, Optional

from pydantic import BaseModel


class TransactionPreview(BaseModel):
    date: str
    description: str
    amount: float
    currency: str
    type: str  # 'income' | 'expense' | 'investment'
    kind: Optional[str] = None  # same as type, preferred by the wizard
    category_id: Optional[int] = None
    source_id: Optional[int] = None
    reference: Optional[str] = None
    fingerprint: Optional[str] = None

    # Investment fields. The wizard makes these mandatory for investment rows.
    investment_kind: Optional[str] = None  # 'stock' | 'mutual_fund'
    investment_type_id: Optional[int] = None
    region_id: Optional[int] = None
    transaction_type: Optional[str] = None
    symbol: Optional[str] = None
    instrument_name: Optional[str] = None
    initial_price: Optional[float] = None
    quantity: Optional[float] = None
    dividend_paying: Optional[bool] = None

    learn_keyword: Optional[str] = None


class ImportConfirmRequest(BaseModel):
    user_id: int
    bank_name: Optional[str] = None
    transactions: List[TransactionPreview]


class FailedTransaction(BaseModel):
    row: TransactionPreview
    error: str


class ImportConfirmResponse(BaseModel):
    status: str
    processed: int
    failed: List[FailedTransaction] = []
    learned: int = 0
