"""Restart protocol v2; socket reconnect never replays execution."""
import asyncio
import json
import logging
from restart_journal import RestartJournal, journal_path

log=logging.getLogger(__name__)
_active={}


class RestartProtocol:
    def __init__(self, key):
        self.key=key
        self.journal=None
        try:
            self.journal=RestartJournal(journal_path(key))
            self.journal.cleanup()
        except Exception:
            log.warning('重启记录存储不可用，仅保留只读能力')

    def hello(self):
        try:return {'kind':'restart_hello','version':2,'journal_id':self.journal.identity()}
        except Exception:return {'kind':'restart_hello','version':2,'journal_id':''}

    async def handle(self, data, ws, descriptor, execute):
        cmd=data.get('cmd')
        if cmd not in ('restart_execute','restart_status'):return False
        rid=data.get('request_id','')
        envelope=data.get('args') or {}
        oid=envelope.get('operation_id','')
        async def send(result):
            await ws.send(json.dumps({**result,'operation_id':oid,'journal_id':self.journal.identity(),
                'kind':'restart_progress','request_id':rid}))
        try:
            if self.journal is None:raise RuntimeError('本地持久记录不可用')
            if envelope.get('journal_id')!=self.journal.identity():raise ValueError('执行记录身份已变化，不执行')
            if cmd=='restart_status':
                result=self.journal.get(oid)
                if result['phase'] in ('executing','accepted') and (str(self.journal.path),oid) not in _active:
                    result={'phase':'unknown','detail':'原执行进程未持有此操作，不能确认是否已执行。'}
                await send(result)
                return True
            action=envelope.get('action') or {}
            if action.get('type') not in ('restart_container','restart_systemd'):raise ValueError('不支持的重启操作')
            fresh,result=self.journal.accept(envelope)
            await send(result) # durable receipt before OS execution
            if not fresh:return True
            async def run():
                try:
                    if not self.journal.start(oid,envelope['expires_at']):return
                    # No wait on the network may prevent recording the OS result.
                    try:await send({'phase':'executing','detail':'开始执行已批准的重启'})
                    except Exception:pass
                    def invoke():
                        return execute(action['type'],{**action.get('args',{}),'service':action['service']},descriptor(),authorized_restart=True)
                    outcome=await asyncio.to_thread(invoke)
                    # A negative command result can still have side effects.
                    phase='succeeded' if outcome.get('ok') else 'failed' if outcome.get('denied') else 'unknown'
                    self.journal.finish(oid,phase,json.dumps(outcome.get('result',''),ensure_ascii=False))
                except Exception:
                    try:self.journal.finish(oid,'unknown','执行或结果持久化异常，禁止自动重试')
                    except Exception:pass
                finally:
                    _active.pop((str(self.journal.path),oid),None)
                try:await send(self.journal.get(oid))
                except Exception:pass # durable result will be queried on reconnect
            task=asyncio.create_task(run())
            _active[(str(self.journal.path),oid)]=task
        except Exception as exc:
            try:await ws.send(json.dumps({'ok':False,'phase':'unknown','detail':str(exc)[:250],
                'operation_id':oid,'journal_id':self.hello().get('journal_id',''),
                'kind':'restart_progress','request_id':rid}))
            except Exception:pass
        return True
