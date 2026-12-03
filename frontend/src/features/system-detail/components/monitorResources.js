import { displayMetricValue } from './prometheusMetricNames.js'

export const categories = [
  { key: 'all', label: '全部组件', icon: '◈' },
  { key: 'mysql', label: 'MySQL', icon: 'DB' },
  { key: 'redis', label: 'Redis', icon: 'R' },
  { key: 'mq', label: 'RabbitMQ', icon: 'MQ' },
  { key: 'web', label: '前端 / 网关', icon: 'W' },
  { key: 'app', label: '后端 / Worker', icon: 'J' },
  { key: 'host', label: '主机', icon: 'H' },
  { key: 'other', label: '其他组件', icon: '·' },
]

export const categoryFor = key => categories.find(item => item.key === key) || categories.at(-1)
export const currentRows = result => (result?.rows || []).filter(row => row.samples?.[0]?.status === 'current')
const token = (value, word) => new RegExp(`(^|[^a-z0-9])${word}([^a-z0-9]|$)`, 'i').test(value)

export function classify(labels) {
  const value = [labels.name, labels.container, labels.container_name, labels.service,
    labels.component, labels.image, labels.target_id].filter(Boolean).join(' ')
  if (token(value, 'mysql') || token(value, 'mariadb')) return 'mysql'
  if (token(value, 'redis')) return 'redis'
  if (token(value, 'rabbitmq')) return 'mq'
  if (['nginx', 'frontend', 'front', 'gateway', 'web'].some(word => token(value, word))) return 'web'
  if (['worker', 'backend', 'java', 'spring', 'tomcat'].some(word => token(value, word))) return 'app'
  return 'other'
}

export function rowName(labels, fallback = '未命名组件') {
  return (labels.container_label_com_docker_compose_service || labels.name || labels.container_name
    || labels.container || labels.service || labels.target_id || labels.host_id || fallback).replace(/^\//, '')
}

export function dimensionName(labels) {
  const terms = [['queue', '队列'], ['vhost', '虚拟主机'], ['volume', '磁盘'], ['mountpoint', '挂载点'],
    ['device', '设备'], ['cpu', 'CPU'], ['mode', '模式'], ['area', '区域'], ['pool', '内存池'], ['groupname', '进程组']]
  return terms.filter(([key]) => labels[key] !== undefined)
    .map(([key, name]) => `${name} ${labels[key]}`).join(' · ') || '当前值'
}

export function compactValue(value, metric, unit) {
  const formatted = displayMetricValue(value, metric, unit)
  if (!Number.isFinite(value) || /(?:KiB|MiB|GiB|TiB| B)(?:\/秒)?$/.test(formatted)) return formatted
  const suffix = formatted.startsWith(String(value)) ? formatted.slice(String(value).length) : ''
  const number = value !== 0 && Math.abs(value) < 0.001
    ? value.toExponential(2)
    : new Intl.NumberFormat('zh-CN', { maximumFractionDigits: 3 }).format(value)
  return number + suffix
}

export function metricLabel(metric) {
  return ({ container_memory_working_set_bytes: '内存工作集', container_memory_usage_bytes: '内存用量',
    container_cpu_usage_seconds_total: 'CPU 累计时间', node_memory_MemAvailable_bytes: '可用内存',
    node_memory_MemTotal_bytes: '总内存', node_cpu_seconds_total: 'CPU 累计时间',
    mysql_up: '数据库连接状态', mysql_global_status_threads_connected: '当前连接数',
    mysql_global_status_threads_running: '运行线程数', mysql_global_status_uptime: '运行时长',
    redis_up: 'Redis 连接状态', redis_connected_clients: '客户端连接数', redis_memory_used_bytes: '已用内存',
    rabbitmq_queue_messages_ready: '待处理消息', rabbitmq_queue_messages_unacked: '未确认消息',
    rabbitmq_queue_messages: '队列消息总数', rabbitmq_connections: '连接数', rabbitmq_channels: '通道数',
    rabbitmq_queue_consumers: '消费者数', up: '指标采集状态', probe_success: '页面 / 接口探测',
    algp_resource_running: '运行状态', algp_resource_healthy: '健康探测',
  })[metric] || ''
}

export function inventoryAnchors(metrics) {
  const names = metrics.map(item => item.metric)
  const choose = candidates => candidates.find(name => names.includes(name))
  return [choose(['container_memory_working_set_bytes', 'container_cpu_usage_seconds_total']),
    choose(['algp_resource_running', 'algp_resource_healthy', 'algp_resource_memory_used_bytes']),
    choose(['mysql_up', 'mysql_global_status_threads_connected']), choose(['redis_up', 'redis_connected_clients']),
    choose(['rabbitmq_connections', 'rabbitmq_channels', 'rabbitmq_queue_messages', 'rabbitmq_queue_messages_ready']),
    choose(['probe_success', 'jvm_memory_used_bytes', 'process_uptime_seconds']),
  ].filter(Boolean)
}

function metricOptions(metrics, accepts) {
  return metrics.filter(item => accepts(item.metric)).map(item => ({ ...item, label: metricLabel(item.metric) || item.label }))
}

export function buildResources(target, metrics, results) {
  const resources = []
  const add = (mode, kind, name, labels, options, originalLabels = {}) => {
    if (!options.length) return
    const key = JSON.stringify([target.job, target.instance, mode, labels])
    if (resources.some(item => item.key === key)) return
    resources.push({ key, target, mode, kind, name, labels, metrics: options,
      host: originalLabels.host_id || target.instance, originalLabels })
  }
  for (const [metric, result] of results) {
    if (metric.startsWith('container_')) {
      for (const row of currentRows(result)) {
        const labels = row.labels
        // Exact stable labels keep two same-named containers and different hosts separate.
        const identity = labels.id ? { id: labels.id } : labels.name ? { name: labels.name } : labels.container ? { container: labels.container } : null
        if (!identity || labels.id === '/') continue
        if (labels.host_id) identity.host_id = labels.host_id
        add('container', classify(labels), rowName(labels, labels.id), identity,
          metricOptions(metrics, name => name.startsWith('container_')), labels)
      }
    } else if (metric.startsWith('algp_resource_')) {
      for (const row of currentRows(result)) {
        if (!row.labels.target_id) continue
        const identity = { target_id: row.labels.target_id }
        if (row.labels.host_id) identity.host_id = row.labels.host_id
        add('resource', classify(row.labels), rowName(row.labels), identity,
          metricOptions(metrics, name => name.startsWith('algp_resource_')), row.labels)
      }
    } else {
      const kind = metric.startsWith('mysql_') ? 'mysql' : metric.startsWith('redis_') ? 'redis'
        : metric.startsWith('rabbitmq_') ? 'mq' : metric.startsWith('probe_') ? 'web' : 'app'
      if (!currentRows(result).length) continue
      const prefix = { mysql: 'mysql_', redis: 'redis_', mq: 'rabbitmq_', web: 'probe_' }[kind]
      add('service', kind, target.job, {}, metricOptions(metrics, name => prefix ? name.startsWith(prefix)
        : name.startsWith('jvm_') || name.startsWith('process_')))
    }
  }
  const hostMetrics = metricOptions(metrics, name => name.startsWith('node_') || name.startsWith('windows_'))
  if (hostMetrics.length) add('host', 'host', target.instance, {}, hostMetrics)
  if (!resources.length && metrics.length) add('source', 'other', target.job, {}, metrics)
  return resources
}

export async function mapLimited(items, limit, worker) {
  let cursor = 0
  const result = new Array(items.length)
  await Promise.all(Array.from({ length: Math.min(limit, items.length) }, async () => {
    while (cursor < items.length) {
      const index = cursor++
      result[index] = await worker(items[index], index)
    }
  }))
  return result
}
