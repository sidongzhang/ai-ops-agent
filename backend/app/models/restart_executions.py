"""One durable execution authority per approved restart workflow."""
from datetime import datetime
from sqlalchemy import Column, JSON, Index, text
from sqlmodel import SQLModel, Field
from .common import utcnow


class RestartExecution(SQLModel,table=True):
    __tablename__='restart_executions'
    __table_args__=(Index('uq_restart_active_resource','resource',unique=True,
        postgresql_where=text("phase IN ('queued','sending','accepted','executing','succeeded','verifying','unknown') AND acknowledged_by IS NULL"),
        sqlite_where=text("phase IN ('queued','sending','accepted','executing','succeeded','verifying','unknown') AND acknowledged_by IS NULL")),)
    id:str=Field(primary_key=True)
    workflow_id:int=Field(foreign_key='action_workflows.id',unique=True,index=True)
    org_id:int=Field(index=True)
    system_id:int=Field(index=True)
    collector_id:int|None=Field(default=None,index=True)
    journal_id:str
    binding:str
    resource:str=Field(index=True)
    phase:str=Field(default='queued',index=True)
    envelope:dict=Field(default_factory=dict,sa_column=Column(JSON))
    detail:str=''
    verification:str=''
    acknowledged_by:int|None=None
    acknowledgment:str=''
    created_at:datetime=Field(default_factory=utcnow)
    expires_at:datetime
    sent_at:datetime|None=None
    updated_at:datetime=Field(default_factory=utcnow)
