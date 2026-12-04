"""Reject provider tool protocol as a user answer; never parse it into executable calls."""
import copy
import re

_MARKER = re.compile(r'<\s*(?:[|｜]\s*)+DSML(?:\s*[|｜])+', re.IGNORECASE)
INCOMPLETE = '本次查询未完成，模型未生成有效答案。已取得的数据保留在“查看详情”中。'


def contains_tool_protocol(text):
    return bool(_MARKER.search(str(text or '')))


def display_answer(text, *, pending=False):
    if contains_tool_protocol(text):
        return '正在整理查询结果…' if pending else INCOMPLETE
    return str(text or '')


def display_draft(draft):
    if not draft:
        return draft
    result = copy.deepcopy(draft)
    for item in result.get('messages', []):
        item['text'] = display_answer(item.get('text'), pending=True)
    return result
