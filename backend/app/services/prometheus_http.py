"""Bounded HTTP reads of one administrator-configured Prometheus endpoint."""
import base64
import ipaddress
import json
import socket
import ssl
import tempfile
import threading
import time
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit

import requests
from requests.adapters import HTTPAdapter

SLOTS = threading.BoundedSemaphore(4)
ALLOWED_PATHS = {'targets', 'query', 'query_range', 'label/__name__/values', 'targets/metadata'}


class ConnectionFailure(ValueError):
    def __init__(self, code, detail):
        self.code = code
        super().__init__(detail)


def normalize_url(value):
    value = value.strip().rstrip('/')
    try:
        parsed = urlsplit(value)
        port = parsed.port
    except ValueError:
        raise ValueError('地址或端口格式不正确，请填写完整的 http:// 或 https:// 地址') from None
    if parsed.scheme not in {'http', 'https'} or not parsed.hostname:
        raise ValueError('请填写完整的 Prometheus 地址，例如 https://monitor.example.com/prometheus')
    if parsed.username or parsed.password or parsed.query or parsed.fragment:
        raise ValueError('地址中不要包含账号密码、查询条件或 #；认证请填写在认证设置中')
    if port is not None and not 1 <= port <= 65535:
        raise ValueError('端口须在 1～65535 之间')
    if any(ord(c) < 33 for c in value) or '\\' in value or '%' in parsed.path:
        raise ValueError('地址包含不支持的空格、转义字符或编码路径')
    if any(segment in {'.', '..'} for segment in parsed.path.split('/')):
        raise ValueError('地址不能包含相对路径')
    path = parsed.path
    for suffix in ('/api/v1/query_range', '/api/v1/query', '/api/v1', '/-/ready', '/-/healthy', '/graph'):
        if path.endswith(suffix):
            path = path[:-len(suffix)]
            break
    return urlunsplit((parsed.scheme, parsed.netloc, path.rstrip('/'), '', ''))


def resolve_endpoint(url):
    parsed = urlsplit(normalize_url(url))
    try:
        records = socket.getaddrinfo(parsed.hostname, parsed.port or (443 if parsed.scheme == 'https' else 80),
                                     type=socket.SOCK_STREAM)
    except socket.gaierror:
        raise ConnectionFailure('dns_failed', '无法解析域名，请检查拼写，以及64服务器是否能使用对方的内网DNS') from None
    addresses = []
    for record in records:
        address = record[4][0]
        ip = ipaddress.ip_address(address)
        checked = ip.ipv4_mapped if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped else ip
        if checked.is_loopback or checked.is_link_local or checked.is_unspecified or checked.is_multicast or checked.is_reserved:
            raise ConnectionFailure('address_not_allowed', '请使用对方服务器可访问的地址；不能填写 localhost、回环、链路本地或保留地址')
        if address not in addresses:
            addresses.append(address)
    if not addresses:
        raise ConnectionFailure('dns_failed', '该地址没有可连接的网络地址')
    return addresses[0]


class _TLSAdapter(HTTPAdapter):
    def __init__(self, hostname):
        self.hostname = hostname
        super().__init__(max_retries=0)

    def init_poolmanager(self, connections, maxsize, block=False, **kwargs):
        # Connect to the already-validated IP while verifying the original hostname.
        super().init_poolmanager(connections, maxsize, block=block,
                                 assert_hostname=self.hostname, server_hostname=self.hostname, **kwargs)


class Transport:
    def __init__(self, config):
        self.url = normalize_url(config['base_url'])
        self.config = config
        self.session = requests.Session()
        self.session.trust_env = False
        self.temp = None
        self.verify = True
        if config.get('auth_type') == 'basic':
            credentials = f"{config['username']}:{config['password']}".encode('utf-8')
            self.session.headers['Authorization'] = 'Basic ' + base64.b64encode(credentials).decode('ascii')
        elif config.get('auth_type') == 'bearer':
            self.session.headers['Authorization'] = 'Bearer ' + config['token']
        if urlsplit(self.url).scheme == 'https':
            self.session.mount('https://', _TLSAdapter(urlsplit(self.url).hostname))

    def __enter__(self):
        if self.config.get('ca_pem'):
            self.temp = tempfile.TemporaryDirectory(prefix='aiops-prometheus-ca-')
            path = Path(self.temp.name) / 'ca.pem'
            path.write_text(self.config['ca_pem'])
            path.chmod(0o600)
            self.verify = str(path)
        return self

    def __exit__(self, *args):
        self.session.close()
        if self.temp:
            self.temp.cleanup()

    def get(self, url, path, params=None):
        if normalize_url(url) != self.url or path not in ALLOWED_PATHS:
            raise ConnectionFailure('invalid_request', '仅允许读取本次配置的 Prometheus 查询接口')
        if not SLOTS.acquire(timeout=2):
            raise ConnectionFailure('busy', '平台正在处理其他监控查询，请稍后重试')
        try:
            parsed = urlsplit(self.url)
            ip = resolve_endpoint(self.url)
            host = f'[{ip}]' if ':' in ip else ip
            if parsed.port:
                host += ':' + str(parsed.port)
            pinned = urlunsplit((parsed.scheme, host, parsed.path + '/api/v1/' + path, '', ''))
            began = time.monotonic()
            try:
                with self.session.get(pinned, params=params, headers={'Host': parsed.netloc},
                                      timeout=(3, 8), allow_redirects=False, stream=True, verify=self.verify) as response:
                    if response.status_code in {401, 403}:
                        raise ConnectionFailure('authentication_failed', '认证未通过，请检查账号、密码、Token或对方接口的访问权限')
                    if 300 <= response.status_code < 400:
                        raise ConnectionFailure('redirected', '该地址跳转到了其他页面，请填写实际查询接口地址，不填写登录页或跳转地址')
                    if response.status_code == 404:
                        raise ConnectionFailure('endpoint_not_found', '未找到 Prometheus 查询接口，请核对端口和路径前缀')
                    if response.status_code != 200:
                        raise ConnectionFailure('http_error', f'对方监控接口返回 HTTP {response.status_code}，请联系对方检查服务')
                    raw = bytearray()
                    for chunk in response.iter_content(65536):
                        raw.extend(chunk)
                        if len(raw) > 2 * 1024 * 1024 or time.monotonic() - began > 12:
                            raise ConnectionFailure('response_too_large', '返回数据过多或耗时过长，请缩小监控目标或查询区间')
                    try:
                        payload = json.loads(raw)
                    except (ValueError, UnicodeError):
                        raise ConnectionFailure('not_prometheus', '返回内容不是 Prometheus 数据，请检查是否误填了网站首页或登录页') from None
                if not isinstance(payload, dict) or payload.get('status') != 'success':
                    raise ConnectionFailure('query_failed', '对方未成功执行监控查询，请核对接口和查询权限')
                warnings = payload.get('warnings') or []
                if not isinstance(warnings, list):
                    raise ConnectionFailure('invalid_response', '监控接口返回的数据格式不符合预期')
                return payload.get('data'), [str(w)[:300] for w in warnings[:5]]
            except requests.exceptions.SSLError:
                raise ConnectionFailure('certificate_failed', 'HTTPS证书校验未通过，请核对域名，或在高级设置中提供对方的CA证书') from None
            except requests.exceptions.Timeout:
                raise ConnectionFailure('timeout', '连接或查询超时，请确认64服务器能够访问该地址，并检查对方防火墙和访问白名单') from None
            except requests.exceptions.RequestException:
                raise ConnectionFailure('connection_failed', '无法连接该监控接口，请核对地址、端口及64服务器到对方的网络') from None
        finally:
            SLOTS.release()


def validate_ca(value):
    if value:
        try:
            ssl.create_default_context(cadata=value)
        except (ssl.SSLError, ValueError):
            raise ValueError('CA证书格式不正确，请提供 PEM 格式证书（以 BEGIN CERTIFICATE 开头）') from None
