function bodyOf(call) {
  let body = String(call.output || '')
  if (body.startsWith('【外部数据·') && body.includes('\n')) body = body.slice(body.indexOf('\n') + 1)
  return body.split('【外部数据结束】')[0].trim()
}

export function answerSources(calls = []) {
  const sources = new Map()
  for (const call of calls) {
    if (call.status !== 'success') continue
    const body = bodyOf(call)
    if (!body || /^(业务数据库查询失败|指标查询不可用|工具访问被拒绝|MCP 工具返回错误|工具执行失败)/.test(body)) continue
    let data
    try { data = JSON.parse(body) } catch { data = null }
    let key, label
    if (call.tool === 'query_business_mysql' && data && Array.isArray(data.rows)) {
      key = `mysql:${data.database || ''}`
      label = data.database ? `MySQL · ${data.database}` : '业务数据库'
    } else if (call.tool === 'query_prometheus_metrics' && data?.status === 'samples_available'
      && data.rows?.some(row => row.samples?.some(sample => ['current', 'historical'].includes(sample.status)))) {
      key = 'prometheus'; label = 'Prometheus'
    } else if (call.tool === 'search_knowledge_base' && !body.includes('知识库中暂无相关记录')) {
      key = 'knowledge'; label = '知识库检索'
    } else if (call.tool === 'mcp_call') {
      key = 'custom'; label = '已配置工具'
    } else if (call.tool === 'query_uploaded_reports' && data) {
      key = 'reports'; label = '上报报告'
    } else continue
    const stamp = Date.parse(data?.queried_at || call.observed_at || '')
    const previous = sources.get(key)
    sources.set(key, { key, label, timestamp: Number.isFinite(stamp) ? Math.max(stamp, previous?.timestamp || 0) : previous?.timestamp })
  }
  return [...sources.values()]
}
