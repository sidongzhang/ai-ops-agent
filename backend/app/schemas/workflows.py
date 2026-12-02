"""Workflow schemas."""
from datetime import datetime

from pydantic import BaseModel, Field

from app.schemas.pagination import PageOut


class WorkflowStart(BaseModel):
    question: str
    context: dict = Field(default_factory=dict)


class WorkflowOut(BaseModel):
    id: int
    system_id: int
    system_name: str = ""
    thread_id: str
    status: str
    question: str
    diagnosis: str
    proposed_action: dict = Field(default_factory=dict)
    requested_by_user_id: int | None = None
    approved_by_user_id: int | None = None
    target_service: str = ""
    target_resource: str = ""
    execution_mode: str = ""
    execution_result: str
    approved_at: datetime | None = None
    executed_at: datetime | None = None
    created_at: datetime
    execution: dict | None = None


class WorkflowDecision(BaseModel):
    approved: bool
    reason: str = ""
    password: str = Field(default="", repr=False, max_length=1024)
    binding: str = ""
    proof: str = Field(default="", repr=False, max_length=12000)


class WorkflowPageOut(PageOut[WorkflowOut]):
    pass
