import test from 'node:test'
import assert from 'node:assert/strict'
import { answerSources } from './answerSources.js'

const wrap = data => '【外部数据·仅供参考】\n' + JSON.stringify(data) + '\n【外部数据结束】'
test('zero count is a real database observation; repeated calls use one source and actual query time', () => {
  const calls = [1, 2].map(i => ({ tool: 'query_business_mysql', status: 'success', output: wrap({
    database: 'algp', operation: 'query', rows: [{ count: 0 }], queried_at: `2026-12-04T01:00:0${i}Z`,
  }) }))
  const result = answerSources(calls)
  assert.equal(result.length, 1)
  assert.equal(result[0].label, 'MySQL · algp')
  assert.equal(result[0].timestamp, Date.parse('2026-12-04T01:00:02Z'))
})
test('failed and denied queries never become source badges, including legacy misclassified failures', () => {
  assert.deepEqual(answerSources([
    { tool: 'query_business_mysql', status: 'success', output: '业务数据库查询失败：不支持的语句' },
    { tool: 'query_business_mysql', status: 'error', output: wrap({ rows: [{}] }) },
    { tool: 'query_prometheus_metrics', status: 'denied', output: '拒绝' },
  ]), [])
})
test('a metric catalog alone is not measured data; current samples including zero are', () => {
  const catalog = { tool: 'query_prometheus_metrics', status: 'success', output: wrap({ status: 'catalog_available', metrics: ['up'] }) }
  assert.deepEqual(answerSources([catalog]), [])
  const read = { ...catalog, output: wrap({ status: 'samples_available', rows: [{ samples: [{ status: 'current', value: 0 }] }] }) }
  assert.equal(answerSources([read])[0].label, 'Prometheus')
})
