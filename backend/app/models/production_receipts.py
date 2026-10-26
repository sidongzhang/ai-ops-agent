"""Durable idempotency for production report intake, independent of HTTP retries."""
from datetime import datetime
from sqlalchemy import Column, ForeignKey, Integer
from sqlmodel import SQLModel, Field
from .common import utcnow


class ProductionReportReceipt(SQLModel, table=True):
    __tablename__ = 'production_report_receipts'
    id: str = Field(primary_key=True, max_length=64)
    org_id: int = Field(index=True)
    system_id: int = Field(index=True)
    request_id: str = Field(max_length=255)
    fingerprint: str = Field(max_length=64)
    message_id: int | None = Field(default=None, sa_column=Column(Integer,
        ForeignKey('system_messages.id', ondelete='SET NULL'), nullable=True))
    created_at: datetime = Field(default_factory=utcnow)
