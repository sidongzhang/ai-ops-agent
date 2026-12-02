"""HTTP 黑盒探测：状态码与可选 JSON 断言只证明该接口的观测结果。"""
import math
import re
from urllib.parse import urlsplit

import requests

from .base import Connector


def validate_http_health_config(config: dict) -> None:
    """平台写入和采集器执行共用；不解析表达式，不做类型隐式转换。"""
    url = config.get('health_url') or config.get('url')
    try:
        parts = urlsplit(url) if isinstance(url, str) else None
        valid_url = parts and parts.scheme in ('http', 'https') and parts.hostname and not parts.username and not parts.password
        if parts:
            _ = parts.port
    except ValueError:
        valid_url = False
    if not valid_url:
        raise ValueError('健康地址须为 HTTP/HTTPS URL，不能内嵌账号密码')
    codes = config.get('expected_status_codes')
    if codes is not None and (
        not isinstance(codes, list) or not codes or len(codes) > 100
        or any(type(code) is not int or not 200 <= code <= 599 or 300 <= code <= 399 for code in codes)
    ):
        raise ValueError('预期状态码须为非空整数列表（200～599，禁止 3xx 重定向）')
    check = config.get('json_check')
    if check is None:
        return
    if not isinstance(check, dict) or set(check) != {'field', 'equals'}:
        raise ValueError('JSON 校验须且仅包含 field 和 equals')
    field = check['field']
    if not isinstance(field, str) or len(field) > 200 or not re.fullmatch(r'[A-Za-z_][\w-]*(?:\.[A-Za-z_][\w-]*)*', field):
        raise ValueError('JSON 字段须为点分隔的对象字段路径，例如 status 或 components.db.status')
    value = check['equals']
    if type(value) not in (str, int, float, bool, type(None)) or (type(value) is float and not math.isfinite(value)):
        raise ValueError('JSON 预期值须为字符串、数字、布尔值或 null')


class HttpConnector(Connector):
    kind = 'http'

    def health(self) -> tuple:
        config = {**(self.service.get('config') or {}), **self.service}
        try:
            validate_http_health_config(config)
        except ValueError as exc:
            return False, f'HTTP 检查配置错误：{exc}'
        try:
            response = requests.get(config.get('health_url') or config.get('url'), timeout=5, allow_redirects=False)
            code = response.status_code
            detail = f'HTTP {code}  {response.elapsed.total_seconds():.2f}s'
            if 300 <= code <= 399:
                return False, f'{detail}；未跟随重定向，请配置实际健康入口地址'
            codes = config.get('expected_status_codes')
            if not (code in codes if codes is not None else 200 <= code < 300):
                return False, f'{detail}；状态码不符合预期（{codes if codes is not None else "仅 2xx"}）'
            check = config.get('json_check')
            if check is not None:
                try:
                    value = response.json()
                except ValueError:
                    return False, f'{detail}；响应不是有效 JSON'
                for part in check['field'].split('.'):
                    if not isinstance(value, dict) or part not in value:
                        return False, f'{detail}；JSON 缺少字段 {check["field"]}'
                    value = value[part]
                same_type = type(value) is type(check['equals']) or (type(value) in (int, float) and type(check['equals']) in (int, float))
                if not same_type or value != check['equals']:
                    return False, f'{detail}；JSON 字段 {check["field"]} 与预期值不符'
                detail += f'；JSON 字段 {check["field"]} 匹配'
            return True, detail + '；仅代表已配置的接口检查通过'
        except requests.Timeout:
            return False, 'HTTP 请求超时（5 秒）'
        except requests.ConnectionError:
            return False, 'HTTP 连接失败'
        except requests.RequestException:
            return False, 'HTTP 请求失败'
