"""Platform-hosted MySQL driver. No collector, shell command or JVM involved."""
import json
import os
import re
import ssl
import tempfile
import threading
from datetime import date, datetime, timezone
from decimal import Decimal

import pymysql

from app.core.shared_path import ensure_shared_path

ensure_shared_path()
from mysql_source import parse_address  # noqa: E402
from mysql_sql import validate_sql  # noqa: E402

_SLOTS = threading.BoundedSemaphore(2)
_IDENTIFIER = re.compile(r'^[A-Za-z_][A-Za-z0-9_]*$')


def connect(config):
    target = parse_address(config['jdbc_url'])
    context = None
    if config.get('tls_enabled', True):
        try:
            context = ssl.create_default_context(cadata=config.get('ca_pem') or None)
            context.minimum_version = ssl.TLSVersion.TLSv1_2
            cert, key = config.get('client_cert_pem'), config.get('client_private_key')
            if bool(cert) != bool(key):
                raise ValueError('客户端证书与私钥必须同时配置')
            if cert:
                # SSLContext loads PEM material into memory; files are immediately removed.
                with tempfile.TemporaryDirectory(prefix='aiops-mysql-tls-') as directory:
                    paths = []
                    for name, value in [('client.pem', cert), ('client.key', key)]:
                        path = os.path.join(directory, name)
                        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
                        with os.fdopen(fd, 'w') as out:
                            out.write(value)
                        paths.append(path)
                    context.load_cert_chain(*paths)
        except ssl.SSLError:
            raise ValueError('TLS证书格式、CA或客户端私钥不正确') from None
    conn = pymysql.connect(**target, user=config['username'], password=config['password'],
        ssl=context, ssl_disabled=context is None, charset='utf8mb4',
        connect_timeout=5, read_timeout=6, write_timeout=5, autocommit=False,
        local_infile=False, cursorclass=pymysql.cursors.SSDictCursor)
    if context is not None and not isinstance(conn._sock, ssl.SSLSocket):
        conn.close()
        raise ValueError('服务器没有建立TLS连接，请核对数据库TLS配置')
    return conn


def public_error(exc):
    """Do not return driver exception strings containing SQL, secrets or server paths."""
    if isinstance(exc, (ssl.SSLError, ssl.CertificateError)):
        return 'TLS验证失败，请核对CA证书及连接主机名是否与服务器证书一致'
    code = exc.args[0] if exc.args and isinstance(exc.args[0], int) else None
    if code == 1045:
        return '数据库认证失败，请检查只读账号、密码和允许登录的来源地址'
    if code in {1044, 1142, 1143}:
        return '数据库账号没有读取所选业务库或表的权限'
    if code == 1049:
        return '业务库不存在，请检查连接地址中的库名'
    if code in {2002, 2003}:
        return '平台无法连接数据库，请检查地址、端口和网络；Docker内部名称需从平台所在网络可访问'
    if code == 1146:
        return '查询的表不存在，请先查看本库表目录'
    if code == 1054:
        return '查询字段不存在，请先查看相关表结构'
    if code == 1064:
        return '查询语法不正确，请根据实际表结构调整只读查询'
    if code in {1317, 3024, 2013} or isinstance(exc, TimeoutError):
        return '数据库查询超时或连接中断，请缩小查询范围；本次没有自动重试'
    if isinstance(exc, ValueError):
        return str(exc)
    return '数据库连接或查询失败，请核对网络、TLS与只读账号配置'


def value_for_json(value):
    if isinstance(value, (datetime, date)):
        return value.isoformat(), False
    if isinstance(value, Decimal):
        return str(value), False
    if isinstance(value, bytes):
        return {'omitted': 'binary', 'bytes': len(value)}, True
    if isinstance(value, str) and len(value) > 2000:
        return value[:2000], True
    if value is None or isinstance(value, (str, int, float, bool)):
        return value, False
    return str(value)[:2000], True


# Fixed, non-sensitive server observations. User SQL still stays inside its business database.
_STATUS_SQL = "SHOW GLOBAL STATUS WHERE Variable_name IN ('Threads_connected','Threads_running','Max_used_connections','Questions','Queries','Slow_queries','Uptime','Connections','Aborted_connects','Aborted_clients')"
_VARIABLES_SQL = "SHOW GLOBAL VARIABLES WHERE Variable_name IN ('max_connections','slow_query_log','long_query_time','log_output','performance_schema')"


_STATUS_DESCRIPTIONS = {
    'Slow_queries': '超过执行时长阈值的累计查询数；慢日志关闭仍会计数，不能据此判断这些查询发生在关闭前；不是慢日志行数，也不代表今日次数或全部性能问题。',
    'Aborted_connects': '失败的连接尝试累计数，不是连接中断次数。',
    'Aborted_clients': '客户端未正常关闭等原因造成的连接中断累计数。',
    'Threads_connected': '该MySQL实例当前连接数，包含本次查询连接，不是algp单库连接数。',
    'Questions': '客户端执行的语句累计数，需两次快照计算速率，不是当前QPS。',
    'Queries': '服务器执行的语句累计数，包含存储程序内语句；不是当前QPS。',
    'Uptime': 'MySQL服务器已运行的秒数。',
    'slow_query_log': '当前慢SQL日志开关；关闭时不写入慢SQL正文，但慢查询计数仍可增加。',
    'long_query_time': '当前慢查询时长阈值（秒），不是所有性能问题的判断标准；不证明历史阈值始终未变。',
}


def read_server_status(cursor):
    rows = []
    for kind, sql in [('status', _STATUS_SQL), ('variable', _VARIABLES_SQL)]:
        cursor.execute(sql)
        for item in cursor.fetchmany(25):
            rows.append({'kind': kind, 'name': item['Variable_name'], 'value': item['Value'],
                         'description': _STATUS_DESCRIPTIONS.get(item['Variable_name'], '')})
    return rows


def execute(config, body, *, testing=False):
    target = parse_address(config['jdbc_url'])
    database = target['database']
    maximum = 100
    params = None
    if testing or body.operation == 'connection':
        sql = 'SELECT 1 AS connection_ok, DATABASE() AS database_name, VERSION() AS server_version'
    elif body.operation == 'status':
        sql = ''  # Executed only by read_server_status's fixed statements below.
    elif body.operation == 'tables':
        sql = ('SELECT TABLE_NAME AS table_name, TABLE_TYPE AS table_type, TABLE_COMMENT AS comment '
               'FROM information_schema.TABLES WHERE TABLE_SCHEMA=%s')
        params = (database,)
        if body.table:
            keyword = body.table.replace('!', '!!').replace('%', '!%').replace('_', '!_')
            sql += " AND TABLE_NAME LIKE %s ESCAPE '!'"
            params += ('%' + keyword + '%',)
        sql += ' ORDER BY TABLE_NAME LIMIT %s OFFSET %s'
        params += (maximum + 1, body.offset)
    elif body.operation == 'schema':
        if not _IDENTIFIER.fullmatch(body.table):
            raise ValueError('请选择本业务库中的一个表名')
        sql = ('SELECT c.COLUMN_NAME AS column_name, c.COLUMN_TYPE AS column_type, c.IS_NULLABLE AS nullable, '
               'c.COLUMN_KEY AS column_key, c.COLUMN_COMMENT AS comment, '
               'k.REFERENCED_TABLE_NAME AS referenced_table, k.REFERENCED_COLUMN_NAME AS referenced_column '
               'FROM information_schema.COLUMNS c LEFT JOIN information_schema.KEY_COLUMN_USAGE k '
               'ON k.TABLE_SCHEMA=c.TABLE_SCHEMA AND k.TABLE_NAME=c.TABLE_NAME AND k.COLUMN_NAME=c.COLUMN_NAME '
               'AND k.REFERENCED_TABLE_SCHEMA=c.TABLE_SCHEMA '
               'WHERE c.TABLE_SCHEMA=%s AND c.TABLE_NAME=%s ORDER BY c.ORDINAL_POSITION LIMIT %s OFFSET %s')
        params = (database, body.table, maximum + 1, body.offset)
    else:
        sql = validate_sql(body.sql, database, maximum)
    if not _SLOTS.acquire(blocking=False):
        raise ValueError('平台已有数据库查询正在执行，请稍后查询；本次没有自动重试')
    conn = None
    cursor = None
    try:
        conn = connect(config)
        cursor = conn.cursor()
        cursor.execute('SET SESSION MAX_EXECUTION_TIME=5000')
        cursor.execute("SET SESSION sql_mode='STRICT_TRANS_TABLES,NO_BACKSLASH_ESCAPES'")
        cursor.execute("SET SESSION time_zone='+00:00'")
        cursor.execute('START TRANSACTION READ ONLY')
        if not testing and body.operation == 'status':
            rows = read_server_status(cursor)
            columns, cut = ['kind', 'name', 'value', 'description'], False
        else:
            cursor.execute(sql, params)
            if cursor.description and len(cursor.description) > 80:
                raise ValueError('查询列数过多，请只选择回答问题需要的字段')
            columns = [str(column[0]) for column in cursor.description or []]
            raw = cursor.fetchmany(maximum + 1)
            rows, cut, size = [], len(raw) > maximum, 0
            for row in raw[:maximum]:
                rendered = {}
                for key, value in row.items():
                    rendered[key], shortened = value_for_json(value)
                    cut |= shortened
                size += len(json.dumps(rendered, ensure_ascii=False).encode('utf-8'))
                if size > 48000:
                    cut = True
                    break
                rows.append(rendered)
        result = {'operation': 'test' if testing else body.operation, 'database': database,
            'rows': rows, 'columns': columns, 'returned_count': len(rows), 'truncated': cut,
            'queried_at': datetime.now(timezone.utc).isoformat(), 'session_timezone': 'UTC',
            'execution_location': 'platform', 'tls_enabled': config.get('tls_enabled', True),
            'note': '仅查询当前系统配置的业务库；DATETIME字段时区按业务说明核对；失败尝试不等于最终失败任务'}
        if not testing and body.operation == 'status':
            result['note'] = '服务器级即时状态；连接数包含本次查询连接。Questions、Queries、Slow_queries、Connections为累计计数，不能当作今日次数或当前QPS；QPS需比较同一服务器两次快照并核对计数重置。此入口不读取慢SQL正文、错误日志、文件路径或其他账号信息。'
        if not testing and body.operation in {'tables', 'schema'}:
            result['next_offset'] = body.offset + len(rows) if len(raw) > len(rows) else None
        return result
    except Exception as exc:
        raise ValueError(public_error(exc)) from None
    finally:
        try:
            if cursor:
                try:
                    cursor.close()  # SELECT and metadata results are capped at 101 rows.
                except Exception:
                    pass
            if conn:
                conn.close()
        finally:
            _SLOTS.release()
