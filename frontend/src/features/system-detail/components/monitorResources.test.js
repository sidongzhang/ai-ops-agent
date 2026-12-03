import test from 'node:test'
import assert from 'node:assert/strict'
import { classify, buildResources, compactValue, dimensionName, mapLimited } from './monitorResources.js'

const target = { job: 'cadvisor', instance: 'source:8080' }
const metrics = [{ metric: 'container_memory_working_set_bytes', label: 'memory' },
  { metric: 'container_cpu_usage_seconds_total', label: 'CPU' }, { metric: 'mysql_up', label: 'DB up' }]
const row = labels => ({ labels, samples: [{ status: 'current', timestamp: 1, value: 0 }] })
const inventory = rows => new Map([['container_memory_working_set_bytes', { rows }]])

test('recognizes explicit component names or images, leaves ambiguous db and hashed images alone', () => {
  assert.equal(classify({ name: 'svom65-redis-1' }), 'redis')
  assert.equal(classify({ name: 'dsjudge-db', image: 'registry/library/mysql:8.4' }), 'mysql')
  assert.equal(classify({ name: 'svom65-rabbitmq-1', image: 'sha256:abcdef' }), 'mq')
  assert.equal(classify({ name: 'db', image: 'sha256:abcdef' }), 'other')
  assert.equal(classify({ name: 'redissomething' }), 'other')
})

test('retains same-named containers as separate exact IDs without assigning business metrics', () => {
  const result = buildResources(target, metrics, inventory([
    row({ name: 'mysql', id: '/docker/a', host_id: 'A' }), row({ name: 'mysql', id: '/docker/b', host_id: 'A' }),
    row({ name: 'mysql', id: '/', host_id: 'A' }),
  ]))
  assert.equal(result.length, 2)
  assert.notEqual(result[0].key, result[1].key)
  assert.deepEqual(result[0].labels, { id: '/docker/a', host_id: 'A' })
  assert.deepEqual(result[0].target, target)
  assert.ok(result[0].metrics.every(item => item.metric.startsWith('container_')))
  assert.equal(result[0].kind, 'mysql')
})

test('rejects stale inventory rows and keeps source and host identities apart', () => {
  const hostMetrics = [{ metric: 'node_memory_MemAvailable_bytes', label: '可用内存' }]
  const a = buildResources(target, hostMetrics, new Map())[0]
  const b = buildResources({ ...target, instance: 'different:9100' }, hostMetrics, new Map())[0]
  assert.notEqual(a.key, b.key)
  assert.equal(a.kind, 'host')
  const stale = row({ name: 'mysql', id: '/docker/stale' }); stale.samples[0].status = 'historical'
  assert.ok(!buildResources(target, metrics, inventory([stale])).some(item => item.mode === 'container'))
})

test('separates resource identifiers by host and preserves zero service values', () => {
  const custom = [{ metric: 'algp_resource_running', label: '运行' }]
  const result = buildResources(target, custom, new Map([['algp_resource_running', { rows: [
    row({ target_id: 'mysql', host_id: 'A' }), row({ target_id: 'mysql', host_id: 'B' }),
  ] }]]))
  assert.equal(result.length, 2)
  assert.notEqual(result[0].key, result[1].key)
  assert.deepEqual(result[0].labels, { target_id: 'mysql', host_id: 'A' })
  assert.equal(buildResources(target, [{ metric: 'mysql_up', label: 'up' }], new Map([['mysql_up', { rows: [row({})] }]]))[0].kind, 'mysql')
})

test('compact display keeps zero, readable units and tiny nonzero values; hides technical label noise', () => {
  assert.equal(compactValue(0, 'container_memory_working_set_bytes'), '0 B')
  assert.equal(compactValue(1024 ** 3, 'container_memory_working_set_bytes'), '1 GiB')
  assert.equal(compactValue(76792.18366445, 'container_cpu_usage_seconds_total'), '76,792.184 秒')
  assert.notEqual(compactValue(0.000001, 'unknown'), '0')
  assert.equal(dimensionName({ id: '/docker/long', image: 'long', name: 'mysql', cpu: 'total' }), 'CPU total')
})

test('discovery executes at most two sources at once and preserves result ordering', async () => {
  let active = 0, maximum = 0
  const result = await mapLimited([1, 2, 3, 4], 2, async item => {
    active++; maximum = Math.max(maximum, active)
    await new Promise(resolve => setTimeout(resolve, 5))
    active--; return item * 2
  })
  assert.equal(maximum, 2)
  assert.deepEqual(result, [2, 4, 6, 8])
})
