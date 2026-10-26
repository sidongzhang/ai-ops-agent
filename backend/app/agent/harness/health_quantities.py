"""Recognize a narrow set of probe quantities, not arbitrary business numbers.

Only fresh matching health-count claims, explicitly named probe latency and a
saved Prometheus up-vector count can exempt an answer from the data-tool check.
Any unrecognized quantity retains the conservative data-evidence requirement.
"""
import ast
import re
from datetime import datetime, timezone
from decimal import Decimal


def health_quantities_supported(answer, calls, checks, quantity_pattern, *, now=None):
    from .freshness import ttl_seconds
    from .health_claims import stamp

    text = re.sub(r'[*`]', '', answer or '')
    quantities = list(quantity_pattern.finditer(text))
    if not quantities:
        return False
    spans = []
    for check in checks:
        claim = check.get('claim')
        if check.get('status') == 'matches_tool_text' and claim:
            spans.extend((m.start(), m.end()) for m in re.finditer(re.escape(claim), text))
    now = now or datetime.now(timezone.utc)
    for call in calls or []:
        if not isinstance(call, dict) or call.get('tool') not in ('list_services', 'check_service') or call.get('status') != 'success':
            continue
        h = call.get('health_observation') or {}
        dt = stamp(h.get('observed_at') or call.get('observed_at'))
        if dt is None or not 0 <= (now - dt).total_seconds() <= ttl_seconds(call['tool']):
            continue
        output = str(call.get('output') or '')
        if '本次诊断已查过相同参数' in output:
            continue
        for line in output.splitlines():
            row = re.match(r'^\s*(.+?):\s*(.*?)\s*✅\s*$', line)
            if not row:
                continue
            name, body = row.groups()
            # Explicit latency tied to the same named service, not an arbitrary
            # duration elsewhere in the answer. Unit conversion is deterministic.
            timings = re.findall(r'(?<![\d.])(\d+(?:\.\d+)?)\s*(ms|s|秒)(?![A-Za-z])', body)
            for match in re.finditer(re.escape(name) + r'[^。；\n]{0,80}?(?:耗时|响应时间)\s*[为是：:]?\s*(\d+(?:\.\d+)?)\s*(ms|s|秒)(?![A-Za-z])', text):
                value = Decimal(match[1]) / (1000 if match[2] == 'ms' else 1)
                if any(value == Decimal(n) / (1000 if unit == 'ms' else 1) for n, unit in timings):
                    spans.append((match.start(1), match.end(2)))
            # list_services carries Prometheus probe output, even though the
            # outer tool name is not query_prometheus. Do not infer other metrics.
            vector = re.search(r'\bup\s*=>\s*(\[[0-9.,\s]+\])', body)
            if name == 'Prometheus' and vector:
                try:
                    values = ast.literal_eval(vector[1])
                except (ValueError, SyntaxError):
                    continue
                if not isinstance(values, list) or not values or not all(type(v) in (int, float) and v == 1 for v in values):
                    continue
                for match in re.finditer(r'Prometheus\s*[:：]?\s*(\d+)\s*个\s*(?:target|抓取目标|监控目标)[^。；\n]{0,30}', text, re.I):
                    if int(match[1]) == len(values):
                        # Exempt just the target count; other quantities in the
                        # same sentence must still have their own evidence.
                        end = match.start(1) + len(match[1])
                        count = quantity_pattern.search(text, match.start(1), match.end())
                        if count and count.start() == match.start(1):
                            end = count.end()
                        spans.append((match.start(1), end))
    return bool(quantities) and all(any(a <= q.start() and q.end() <= b for a, b in spans) for q in quantities)
