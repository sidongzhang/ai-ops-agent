"""References are snapshots of material delivered to the model, never a new search."""
import copy

class KnowledgeText(str):
    def __new__(cls,text,hits):
        value=super().__new__(cls,text)
        value.knowledge_refs=copy.deepcopy(list(hits))
        return value

def references(prepared_hits,tool_calls,max_chars=6000):
    hits=list(prepared_hits)
    for call in tool_calls:
        if call.get('tool')=='search_knowledge_base' and call.get('status')=='success':
            hits.extend(call.get('knowledge_refs') or [])
    result=[];by_name={}
    for hit in hits:
        name=str(hit.get('name') or '')
        snippet=str(hit.get('snippet') or '')
        if not name or not snippet:continue
        if name in by_name:
            item=by_name[name]
            if snippet not in item['content']:
                material=item['content']+'\n\n'+snippet
                item['content']=material[:max_chars];item['truncated']=item['truncated'] or len(material)>max_chars
            continue
        item=dict(name=name,snippet=snippet[:max_chars],score=hit.get('score'),content=snippet[:max_chars],truncated=len(snippet)>max_chars)
        result.append(item);by_name[name]=item
    return result
