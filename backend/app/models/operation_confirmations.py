"""Persist only confirmation metadata; never passwords or reusable credentials."""
from datetime import datetime
from sqlalchemy import Column, JSON
from sqlmodel import SQLModel, Field
from .common import utcnow


class OperationConfirmation(SQLModel, table=True):
    __tablename__ = 'operation_confirmations'
    id: str = Field(primary_key=True)
    workflow_id: int = Field(foreign_key='action_workflows.id', unique=True, index=True)
    org_id: int = Field(index=True)
    system_id: int = Field(index=True)
    source: str
    actor_id: str
    binding: str
    claims: dict = Field(default_factory=dict, sa_column=Column(JSON))
    created_at: datetime = Field(default_factory=utcnow)
    expires_at: datetime


class OperationPasswordGuard(SQLModel, table=True):
    __tablename__ = 'operation_password_guards'
    user_id: int = Field(primary_key=True, foreign_key='users.id')
    failures: int = 0
    window_start: datetime = Field(default_factory=utcnow)
