"""Persistence helpers for monitored systems and their services."""
from sqlalchemy import delete, inspect, text
from sqlalchemy.exc import IntegrityError
from sqlmodel import SQLModel, Session, select

from ..models.systems import MonitoredSystem, Service


def get_system_for_org(session: Session, system_id: int, org_id: int) -> MonitoredSystem | None:
    return session.exec(
        select(MonitoredSystem).where(
            MonitoredSystem.id == system_id,
            MonitoredSystem.org_id == org_id,
        )
    ).first()


def get_system_by_key(session: Session, org_id: int, key: str) -> MonitoredSystem | None:
    return session.exec(
        select(MonitoredSystem).where(
            MonitoredSystem.org_id == org_id,
            MonitoredSystem.key == key,
        )
    ).first()


def list_systems_for_org(session: Session, org_id: int) -> list[MonitoredSystem]:
    return list(
        session.exec(select(MonitoredSystem).where(MonitoredSystem.org_id == org_id))
    )


def list_services_for_system(session: Session, system_id: int) -> list[Service]:
    return list(session.exec(select(Service).where(Service.system_id == system_id)))


def list_enabled_services_for_system(session: Session, system_id: int) -> list[Service]:
    return list(
        session.exec(
            select(Service).where(
                Service.system_id == system_id,
                Service.enabled.is_(True),
            )
        )
    )


def get_service_for_system(session: Session, system_id: int, service_id: int) -> Service | None:
    service = session.get(Service, service_id)
    if not service or service.system_id != system_id:
        return None
    return service


def delete_system_for_org(session: Session, system_id: int, org_id: int) -> bool:
    system = session.exec(select(MonitoredSystem).where(
        MonitoredSystem.id == system_id, MonitoredSystem.org_id == org_id,
    ).with_for_update()).first()
    if not system:
        return False
    metadata = SQLModel.metadata
    reports = metadata.tables['diagnosis_reports']
    executions = metadata.tables['restart_executions']
    workflows = metadata.tables['action_workflows']
    report_scope = (reports.c.system_id == system_id, reports.c.org_id == org_id)
    if session.execute(select(reports.c.id).where(
        *report_scope, reports.c.status.in_(('running', 'queued')),
    ).limit(1)).first():
        raise ValueError('该系统还有正在处理的诊断，请等任务结束后再销毁。')
    if session.execute(select(executions.c.id).where(
        executions.c.system_id == system_id, executions.c.org_id == org_id,
        executions.c.phase.in_(('queued', 'sending', 'accepted', 'executing', 'succeeded', 'verifying', 'unknown')),
        executions.c.acknowledged_by.is_(None),
    ).limit(1)).first():
        raise ValueError('该系统还有未结束或结果未确认的运维操作，请先处理。')
    workflow_scope = (workflows.c.system_id == system_id, workflows.c.org_id == org_id)
    if session.execute(select(workflows.c.id).where(
        *workflow_scope, workflows.c.status.in_(('approved', 'executing', 'unknown')),
    ).limit(1)).first():
        raise ValueError('该系统还有未结束或结果未确认的运维操作，请先处理。')

    report_ids = select(reports.c.id).where(*report_scope)
    try:
        inspector = inspect(session.connection())
        for name in ('checkpoint_writes', 'checkpoint_blobs', 'checkpoints'):
            if inspector.has_table(name):
                session.execute(text(
                    f'DELETE FROM {name} WHERE thread_id IN '
                    '(SELECT thread_id FROM action_workflows WHERE system_id = :sid AND org_id = :oid)'
                ), {'sid': system_id, 'oid': org_id})
        # Child records without system_id must be removed before their reports.
        for name in ('diagnosis_job', 'diagnosis_performance', 'diagnosis_run_state'):
            table = metadata.tables[name]
            session.execute(delete(table).where(table.c.report_id.in_(report_ids)))
        # SQLModel order follows foreign keys. Reversing it deletes dependents
        # before parents, including messages referenced by external reports.
        for table in reversed(metadata.sorted_tables):
            if table.name == 'services' or 'system_id' not in table.c:
                continue
            scope = [table.c.system_id == system_id]
            if 'org_id' in table.c:
                scope.append(table.c.org_id == org_id)
            session.execute(delete(table).where(*scope))
        if inspector.has_table('knowledge_chunks'):
            session.execute(text('DELETE FROM knowledge_chunks WHERE system_id = :sid'), {'sid': system_id})
        session.delete(system)
        session.commit()
    except IntegrityError as exc:
        session.rollback()
        if getattr(exc.orig, 'pgcode', None) != '23503' and getattr(exc.orig, 'sqlite_errorname', None) != 'SQLITE_CONSTRAINT_FOREIGNKEY':
            raise
        constraint = getattr(getattr(exc.orig, 'diag', None), 'constraint_name', None)
        if constraint == 'system_messages_system_id_fkey':
            raise ValueError('该系统仍有关联的历史消息，无法销毁。请先确认这些记录是否需要保留。') from exc
        if constraint == 'collectors_system_id_fkey':
            raise ValueError('该系统仍有关联的采集器，请先到采集器管理处理。') from exc
        raise ValueError('该系统仍有关联记录，无法销毁。请先确认这些记录是否需要保留。') from exc
    return True
