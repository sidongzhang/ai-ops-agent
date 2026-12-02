"""Bound report bytes before JSON validation, including chunked requests."""
from starlette.responses import JSONResponse

MAX_REPORT_BYTES = 10 * 1024 * 1024


class ReportSizeLimit:
    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        path = scope.get('path', '')
        is_report = path.startswith(('/openapi/v1/production/', '/openapi/v1/reports/'))
        if scope['type'] != 'http' or scope.get('method') != 'POST' or not is_report:
            return await self.app(scope, receive, send)
        headers = dict(scope.get('headers', []))
        try:
            too_big = int(headers.get(b'content-length', b'0')) > MAX_REPORT_BYTES
        except ValueError:
            too_big = True
        chunks, size = [], 0
        while not too_big:
            event = await receive()
            if event['type'] == 'http.disconnect':
                return
            size += len(event.get('body', b''))
            too_big = size > MAX_REPORT_BYTES
            if too_big:
                break
            chunks.append(event)
            if not event.get('more_body'):
                break
        if too_big:
            return await JSONResponse({'detail': '报告请求体超过10MiB，未接收、未截断'}, status_code=413)(scope, receive, send)
        async def replay():
            return chunks.pop(0) if chunks else await receive()
        return await self.app(scope, replay, send)
