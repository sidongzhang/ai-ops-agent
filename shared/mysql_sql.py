"""Single-database read-only MySQL query validation, shared by execution hosts."""
import re

_IDENTIFIER = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_FUNCTIONS = frozenset({
    'COUNT', 'SUM', 'MIN', 'MAX', 'AVG', 'COALESCE', 'IFNULL', 'NULLIF', 'ROUND', 'ABS', 'CEIL', 'FLOOR',
    'DATE', 'DATE_FORMAT', 'TIMESTAMPDIFF', 'UNIX_TIMESTAMP', 'FROM_UNIXTIME', 'CONVERT_TZ',
    'YEAR', 'MONTH', 'DAY', 'HOUR', 'LOWER', 'UPPER', 'TRIM', 'LENGTH', 'CHAR_LENGTH', 'CONCAT', 'SUBSTRING',
    'IF', 'CAST', 'CURRENT_DATE', 'CURRENT_TIMESTAMP', 'ROW_NUMBER', 'RANK', 'DENSE_RANK',
    'TS_OR_DS_TO_DATE', 'TIME_TO_STR', 'CONVERT_TIMEZONE',
})


def validate_sql(sql, database, row_limit):
    """Parse and re-render a conservative SELECT subset, scoped to one database."""
    import sqlglot
    from sqlglot import exp

    if not isinstance(sql, str) or not sql.strip() or len(sql) > 12000:
        raise ValueError('请提供不超过12000字符的单条 SELECT')
    # No executable comments, hints, variables, escaping ambiguity or multi-statements.
    if any(s in sql for s in ('/*', '*/', '--', '#', '@', '\\', ';')):
        raise ValueError('查询不接受注释、变量、反斜杠或分号')
    try:
        statements = sqlglot.parse(sql, read='mysql')
    except sqlglot.errors.SqlglotError:
        raise ValueError('无法解析此查询，请使用简单 SELECT') from None
    if len(statements) != 1 or not isinstance(statements[0], exp.Select):
        raise ValueError('只允许单条 SELECT（可以包含非递归 CTE 和子查询）')
    tree = statements[0]
    denied = {'Insert', 'Update', 'Delete', 'Create', 'Drop', 'Alter', 'Command', 'Into', 'Lock',
              'Transaction', 'Commit', 'Rollback', 'Set', 'Use', 'Grant', 'Revoke', 'Parameter',
              'SessionParameter', 'PropertyEQ', 'UserDefinedFunction', 'TableSample'}
    for node in tree.walk():
        if isinstance(node, exp.Dot) and any(isinstance(part, exp.Func) for part in node.walk()):
            raise ValueError('不允许调用库限定函数或存储函数')
        if type(node).__name__ in denied or node.comments:
            raise ValueError('查询包含不支持的写入、锁定或扩展语法')
        if isinstance(node, exp.With) and node.args.get('recursive'):
            raise ValueError('不接受递归查询')
        if isinstance(node, exp.CTE) and not isinstance(node.this, exp.Select):
            raise ValueError('CTE 只允许 SELECT')  # noqa: TRY004 -- invalid SQL content, not an argument type error
        if isinstance(node, exp.Table) and (
            not isinstance(node.this, exp.Identifier) or not _IDENTIFIER.fullmatch(node.name)
            or node.catalog or (node.db and node.db != database)
        ):
            raise ValueError('只允许查询当前业务库中的表或视图')
        # sqlglot models boolean AND/OR as Func too; their child calls are still validated.
        if isinstance(node, exp.Func) and not isinstance(node, exp.Connector):
            name = node.name.upper() if isinstance(node, exp.Anonymous) else node.sql_name().upper()
            if name not in _FUNCTIONS:
                raise ValueError(f'此只读入口不支持函数 {name}')
    for limit in tree.find_all(exp.Limit):
        value = limit.expression
        if not isinstance(value, exp.Literal) or not value.is_int or int(value.this) < 0:
            raise ValueError('LIMIT 必须是非负整数')
    for offset in tree.find_all(exp.Offset):
        value = offset.expression
        if not isinstance(value, exp.Literal) or not value.is_int or not 0 <= int(value.this) <= 10000:
            raise ValueError('OFFSET 必须是0至10000的整数，请优先按时间或主键筛选')
    limit = tree.args.get('limit')
    requested = int(limit.expression.this) if limit else row_limit + 1
    return tree.limit(min(requested, row_limit + 1)).sql(dialect='mysql')
