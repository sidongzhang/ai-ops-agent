"""MySQL connection-address syntax only, not a Java JDBC runtime."""
import re
from urllib.parse import urlsplit


def parse_address(value):
    if not isinstance(value, str) or not value.startswith('jdbc:mysql://'):
        raise ValueError('连接地址请填写 jdbc:mysql://主机:端口/业务库')
    try:
        url = urlsplit(value[5:])
        port = url.port or 3306
    except ValueError:
        raise ValueError('MySQL连接地址或端口无效') from None
    database = url.path.removeprefix('/')
    if (not url.hostname or url.username or url.password or url.query or url.fragment
            or not 1 <= port <= 65535 or not re.fullmatch(r'[A-Za-z_][A-Za-z0-9_]*', database)
            or any(c.isspace() for c in value)):
        raise ValueError('仅支持单个MySQL地址及库名；账号、密码和TLS请在独立字段配置，不写进连接地址')
    return {'host': url.hostname, 'port': port, 'database': database}
