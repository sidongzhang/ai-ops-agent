"""Bounded automatic retrieval, immutable partial snapshots, no queued threads.

The semaphore is per OS process (including each Celery prefork child), not global.
A timed-out caller does not release the slot of a still-running worker.
"""
import copy
import re
import threading
import time
from dataclasses import dataclass
from .preparation_budget import CURRENT, Deadline, PreparationExpired
from .performance import measured

LIMIT_SECONDS = 5.0
SLOTS = threading.BoundedSemaphore(2)
DOCUMENT_QUESTION = re.compile(r'文档|手册|规程|知识库|历史经验|操作步骤|执行顺序|设计|按照.*流程|规范')

@dataclass(frozen=True)
class Prepared:
    hits: tuple
    metadata: dict
    @property
    def context(self):
        parts=[]
        if self.metadata['state'] in ('partial','unavailable'):
            parts.append('参考资料准备不完整：只可使用下列实际返回的材料；未取得的文档内容不能推测补全，不能声称已查阅。实时状态应以本轮工具取证为准。')
        for hit in self.hits:
            tag='历史经验' if hit.get('memory') else '知识库'
            parts.append(f"[{tag} | {hit['name']}]\n{hit['snippet']}")
        return '\n\n'.join(parts)

class Snapshot:
    def __init__(self, deadline):
        self.lock=threading.Lock(); self.hits=[]; self.phases=[]; self.reasons=[]; self.frozen=False
        self.deadline=Deadline(deadline.expires,self.note)
    def note(self,reason):
        with self.lock:
            if not self.frozen:self.reasons.append(reason)
    def publish(self, hits):
        with self.lock:
            if not self.frozen and time.monotonic() < self.deadline.expires:
                self.hits=copy.deepcopy(hits)
    def phase(self, name, function, publish=False):
        began=time.monotonic()
        with self.lock:
            if self.frozen or began >= self.deadline.expires: raise PreparationExpired()
            item=dict(name=name,status='running',duration_ms=None);self.phases.append(item)
        try:
            result=function()
        except Exception as exc:
            with self.lock:
                if not self.frozen:
                    reason='timeout' if isinstance(exc,(TimeoutError,PreparationExpired)) or 'timeout' in type(exc).__name__.lower() else 'unavailable'
                    item.update(status=reason,duration_ms=round((time.monotonic()-began)*1000,2))
                    self.reasons.append(name+'_'+reason)
            return None
        with self.lock:
            if not self.frozen and time.monotonic() < self.deadline.expires:
                item.update(status='complete',duration_ms=round((time.monotonic()-began)*1000,2))
                if publish:self.hits=copy.deepcopy(result or [])
        return result


def _pipeline(query, system_id, org_id, snapshot, done):
    token=CURRENT.set(snapshot.deadline)
    try:
        from app.agent.diagnostics.knowledge import store
        from app.services.knowledge.memory import search_memories
        from app.agent.diagnostics.knowledge.rerank import rerank_documents
        def keyword():
            hits=store.bm25_hits(query,system_id,limit=store.RERANK_POOL)
            return store._dedupe_hits(hits or store._keyword_hits(query,system_id))
        hits=snapshot.phase('keyword',keyword,publish=True) or []
        def vector():
            return store._vector_hits(query,system_id) if store.ensure_index(system_id) else []
        vectors=snapshot.phase('vector',vector)
        if vectors:
            hits=store._dedupe_hits(store.rrf_fuse(vectors,hits,limit=store.RERANK_POOL*2));snapshot.publish(hits)
        memories=snapshot.phase('memories',lambda:search_memories(org_id=org_id,system_id=int(system_id),query=query,max_results=2))
        if memories:
            hits=hits+[dict(name=f"记忆({m['source']}, 置信度{m['confidence']:.1f}) {m['symptom'][:30]}",
                snippet=f"【{m['validity']}】根因: {m['root_cause']}"+(f" | 处置: {m['remedy']}" if m['remedy'] else ''),score=m['score'],memory=True) for m in memories]
            snapshot.publish(hits)
        ranked=snapshot.phase('rerank',lambda:rerank_documents(query,hits))
        if ranked:snapshot.publish(ranked)
    except PreparationExpired:
        pass
    except Exception:
        with snapshot.lock:
            if not snapshot.frozen:snapshot.reasons.append('preparation_unavailable')
    finally:
        CURRENT.reset(token);done.set();SLOTS.release()


@measured('preparation','knowledge_preparation')
def prepare(query, system_id, *, org_id, cancel_token=None, limit_seconds=LIMIT_SECONDS):
    began=time.monotonic();snapshot=Snapshot(Deadline(began+limit_seconds));done=threading.Event()
    acquired=SLOTS.acquire(blocking=False)
    if acquired:
        # No inherited SQLAlchemy Session or observer: late work can neither
        # mutate the request's report nor close a model/report performance span.
        thread=threading.Thread(target=_pipeline,args=(query,str(system_id),org_id,snapshot,done),daemon=True,name='reference-preparation')
        try:thread.start()
        except Exception:
            SLOTS.release();snapshot.reasons.append('preparation_unavailable');done.set()
        while not done.is_set() and time.monotonic()<snapshot.deadline.expires:
            if getattr(cancel_token,'cancelled',False):break
            done.wait(min(.025,max(0,snapshot.deadline.expires-time.monotonic())))
    with snapshot.lock:
        snapshot.frozen=True
        reasons=list(snapshot.reasons)
        if not acquired:reasons.append('capacity_exhausted')
        if getattr(cancel_token,'cancelled',False):reasons.append('cancelled')
        elif acquired and (not done.is_set() or time.monotonic() >= snapshot.deadline.expires):reasons.append('deadline_exceeded')
        from app.agent.diagnostics.knowledge.store import _apply_budget, MAX_CHARS
        hits=_apply_budget(copy.deepcopy(snapshot.hits),MAX_CHARS)
        phases=copy.deepcopy(snapshot.phases)
    state=('partial' if hits else 'unavailable') if reasons else ('complete' if hits else 'empty')
    return Prepared(tuple(hits),dict(version=1,state=state,limit_ms=round(limit_seconds*1000),
        duration_ms=round((time.monotonic()-began)*1000,2),sources=len(hits),reasons=list(dict.fromkeys(reasons)),
        phases=phases,document_question=bool(DOCUMENT_QUESTION.search(query))))
