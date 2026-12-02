"""Immutable, tenant-scoped source reports. AI answers are never source facts."""
from datetime import datetime

from sqlalchemy import Column, JSON, UniqueConstraint
from sqlmodel import Field, SQLModel

from .common import utcnow


class ExternalReport(SQLModel, table=True):
    __tablename__ = 'external_reports'
    __table_args__ = (UniqueConstraint('org_id', 'system_id', 'request_id', name='uq_external_report_source'),)
    id: str = Field(primary_key=True)
    org_id: int = Field(foreign_key='orgs.id', index=True)
    system_id: int = Field(foreign_key='systems.id', index=True)
    request_id: str = Field(max_length=255)
    report_type: str = Field(index=True)
    title: str = ''
    summary: str = ''
    window_start: datetime | None = Field(default=None, index=True)
    window_end: datetime | None = Field(default=None, index=True)
    generated_at: datetime | None = None
    timezone: str = ''
    received_at: datetime = Field(default_factory=utcnow, index=True)
    fingerprint: str
    payload: dict = Field(default_factory=dict, sa_column=Column(JSON))
    warnings: list = Field(default_factory=list, sa_column=Column(JSON))
    supersedes_id: str | None = Field(default=None, foreign_key='external_reports.id', unique=True)
    message_id: int | None = Field(default=None, foreign_key='system_messages.id', unique=True)
    migrated: bool = False
