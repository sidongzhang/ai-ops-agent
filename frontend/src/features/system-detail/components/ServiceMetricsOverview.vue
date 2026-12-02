<script setup>
import { computed, onBeforeUnmount, ref, watch } from 'vue'
import api from '../../../api'
import { useAuthStore } from '../../../stores/auth'
import PrometheusCatalogCard from './PrometheusCatalogCard.vue'
import MetricTrendChart from './MetricTrendChart.vue'
import { displayMetricValue } from './prometheusMetricNames'

const props = defineProps({ systemId: { type: String, required: true }, active: Boolean })
const auth = useAuthStore()
const canManage = computed(() => ['owner', 'operator'].includes(auth.user?.role))
const canBind = computed(() => auth.user?.role === 'owner')
const base = computed(() => `/systems/${props.systemId}/prometheus-access`)
const services = [
  ['host', '主机'], ['mysql', 'MySQL'], ['mq', 'RabbitMQ'], ['frontend', 'SVOM 前端'],
  ['backend', 'ALGP 后端'], ['worker', 'HXMT Worker'], ['redis', 'Redis'],
  ['containers', '容器资源'],
]
const selection = ref('host')
const isService = computed(() => !['host', 'containers'].includes(selection.value))
const selectedName = computed(() => services.find(([id]) => id === selection.value)[1])
const scope = ref(null), targets = ref([]), bindings = ref({}), results = ref([])
const loading = ref(false), failure = ref(''), failedReads = ref(0), advanced = ref(false)
const choice = ref(''), saving = ref(false), bindingError = ref('')
const editing = ref(false)
let controller
let trendController
const trendKey = ref(''), hours = ref(1), trend = ref(null), trendMessage = ref('')
const sameTarget = (a, b) => a.job === b.job && a.instance === b.instance
const hostMetrics = [
  ['windows_memory_available_bytes', '可用内存'],
  ['windows_logical_disk_free_bytes', '磁盘剩余空间'],
  ['windows_cpu_logical_processor', '逻辑处理器数'],
  ['node_memory_MemAvailable_bytes', '可用内存'],
  ['node_filesystem_avail_bytes', '磁盘剩余空间'],
]
const detailMetrics = {
  mysql: [['mysql_up', '数据库连接状态'], ['mysql_global_status_threads_connected', '当前连接数']],
  mq: [['rabbitmq_queue_messages_ready', '待处理消息'], ['rabbitmq_queue_messages_unacked', '未确认消息'], ['rabbitmq_queue_consumers', '消费者数']],
  frontend: [['probe_success', '页面访问探测'], ['probe_duration_seconds', '探测耗时']],
  backend: [['probe_success', '接口访问探测'], ['probe_duration_seconds', '探测耗时']],
}
const observation = 'algp_resource_running'
const health = 'algp_resource_healthy'
const identity = 'algp_resource_cadvisor_container_identity'
const memory = 'container_memory_working_set_bytes'
const cpu = 'container_cpu_usage_seconds_total'
const currentBinding = computed(() => bindings.value[selection.value])
const readable = computed(() => (scope.value?.targets || []).filter(target =>
  !targets.value.some(row => sameTarget(row.labels, target) && row.health === 'down')))
const bindingOptions = computed(() => results.value.filter(item => item.metric === observation)
  .flatMap(item => item.partial ? [] : item.rows.map(row => ({
    value: JSON.stringify([item.target, row.labels.target_id]),
    label: `${row.labels.target_id} · ${item.target.instance}`,
    disabled: !row.labels.target_id || Object.entries(bindings.value).some(([key, entry]) =>
      key !== selection.value && sameTarget(entry.target, item.target) && entry.target_id === row.labels.target_id),
  }))).filter(option => !option.disabled))

function containerLabel(labels, target) {
  const name = labels.name || labels.id?.split('/').at(-1)?.slice(0, 12) || target.instance
  const matches = results.value.filter(item => item.metric === identity && !item.partial)
    .flatMap(item => item.rows).filter(row =>
      labels.host_id && labels.id && row.labels.host_id === labels.host_id && row.labels.id === labels.id)
  return matches.length === 1 && matches[0].labels.target_id
    ? `${name} · ${matches[0].labels.target_id}` : name
}

const readings = computed(() => results.value.filter(item => item.label).flatMap(item =>
  item.rows.map((row, index) => ({
    key: JSON.stringify([item.target, item.metric, index]),
    label: item.label,
    location: row.labels.queue || row.labels.volume || row.labels.mountpoint ||
      (selection.value === 'containers' ? containerLabel(row.labels, item.target) : '') ||
      (selection.value === 'host' ? item.target.instance : ''),
    value: displayMetricValue(row.samples[0].value, item.metric, item.unit),
    timestamp: row.samples[0].timestamp,
    partial: item.partial,
    metric: item.metric,
    unit: item.unit,
    target: item.target,
    filters: item.filters,
    labels: row.labels,
  }))))
const trendOptions = computed(() => readings.value
  .filter(row => row.metric !== 'windows_cpu_logical_processor')
  .map(row => ({ value: row.key, label: [row.label, row.location].filter(Boolean).join(' · ') })))
const updatedAt = computed(() => readings.value.length
  ? new Date(Math.max(...readings.value.map(row => row.timestamp)) * 1000).toLocaleString()
  : '')
const missingMetrics = computed(() => (detailMetrics[selection.value] || [])
  .filter(([metric]) => !results.value.some(item => item.metric === metric && item.label))
  .map(([, label]) => label))

async function readMetric(target, metric, signal, { label, labels = {} } = {}) {
  try {
    const { data } = await api.post(base.value + '/catalog/query',
      { action: 'read', target, metric, labels }, { signal, timeout: 12000 })
    if (signal.aborted) return
    if (!['samples_available', 'no_current_samples', 'metric_not_found'].includes(data.status)) {
      failedReads.value++
      return
    }
    const rows = (data.rows || []).filter(row => row.samples?.[0]?.status === 'current')
    if (!rows.length) return
    const entry = { target, metric, label, rows, unit: data.result_unit, partial: data.has_more, filters: labels }
    results.value.push(entry)
    return entry
  } catch {
    if (!signal.aborted) failedReads.value++
  }
}

async function readContainers(signal) {
  for (const target of readable.value.filter(target => /cadvisor/i.test(target.job))) {
    if (signal.aborted) return
    await readMetric(target, memory, signal, { label: '容器工作集内存' })
  }
  for (const target of readable.value.filter(target => /windows/i.test(target.job))) {
    if (signal.aborted) return
    await readMetric(target, identity, signal)
  }
}

async function readService(key, signal) {
  const binding = bindings.value[key]
  if (!binding || editing.value) {
    const sources = readable.value.filter(target => /windows|algp-local-resources/i.test(target.job))
    for (const target of sources) {
      if (signal.aborted) break
      await readMetric(target, observation, signal)
    }
    if (!binding) return
  }
  if (!readable.value.some(target => sameTarget(target, binding.target))) return
  const { target, target_id } = binding
  const labels = { target_id }
  const fields = [[health, '服务探活原值'], [observation, '运行状态原值']]
  for (const [metric, label] of fields) {
    if (signal.aborted) return
    await readMetric(target, metric, signal, { label, labels })
  }
  // Business metrics may be scraped by a different exporter. Require the same
  // explicit resource identifier and a single reporting source.
  const specificSources = readable.value.filter(source =>
    sameTarget(source, target) || !/windows|cadvisor|node/i.test(source.job))
  for (const [metric, label] of detailMetrics[key] || []) {
    const entries = []
    for (const source of specificSources) {
      if (signal.aborted) return
      const entry = await readMetric(source, metric, signal, { labels })
      if (entry) entries.push(entry)
    }
    if (entries.length === 1 && !signal.aborted) {
      const entry = entries[0]
      if (entry.rows.length === 1 || key === 'mq' || key === 'frontend' || key === 'backend') {
        entry.label = label
        results.value = [...results.value]
      }
    }
  }
  const mapped = await readMetric(target, identity, signal, { labels })
  const container = mapped?.rows.length === 1 && !mapped.partial ? mapped.rows[0].labels : null
  const sources = readable.value.filter(item => /cadvisor/i.test(item.job))
  if (!container?.host_id || !container.id || !sources.length || signal.aborted) return
  for (const metric of [memory, cpu]) {
    const label = metric === memory ? '容器工作集内存' : '容器累计处理器时间'
    const entries = []
    for (const source of sources) {
      if (signal.aborted) return
      const entry = await readMetric(source, metric, signal, {
        labels: { host_id: container.host_id, id: container.id, ...(metric === cpu ? { cpu: 'total' } : {}) },
      })
      if (entry) entries.push(entry)
    }
    if (entries.length === 1 && entries[0].rows.length === 1 && !entries[0].partial && !signal.aborted) {
      entries[0].label = label
      results.value = [...results.value]
    }
  }
}

async function load() {
  controller?.abort()
  trendController?.abort()
  trendKey.value = ''
  trend.value = null
  trendMessage.value = ''
  const request = new AbortController()
  controller = request
  const { signal } = request
  const key = selection.value
  results.value = []
  failedReads.value = 0
  failure.value = ''
  loading.value = true
  const timer = setTimeout(() => request.abort(), 30000)
  try {
    const options = { signal, timeout: 12000 }
    const [status, mapping, live] = await Promise.all([
      api.get(base.value + '/catalog/status', options),
      api.get(base.value + '/service-bindings', options),
      canManage.value ? api.get(base.value + '/targets', options).catch(() => null) : null,
    ])
    if (signal.aborted) return
    scope.value = status.data.scope
    bindings.value = mapping.data
    targets.value = live?.data?.targets || []
    if (!scope.value) return
    if (canManage.value && live?.data?.status !== 'targets_discovered') {
      failure.value = '暂未取得采集状态，可刷新重试。'
    }
    if (key === 'containers') {
      await readContainers(signal)
      return
    }
    if (key !== 'host') {
      await readService(key, signal)
      return
    }
    for (const target of readable.value) {
      const candidates = hostMetrics.filter(([metric]) => /windows/i.test(target.job)
        ? metric.startsWith('windows_') : /node/i.test(target.job) && metric.startsWith('node_'))
      for (const [metric, label] of candidates) {
        if (signal.aborted) return
        await readMetric(target, metric, signal, { label })
      }
    }
  } catch {
    if (!signal.aborted) failure.value = '暂时读不到监控数据，请刷新重试。'
  } finally {
    clearTimeout(timer)
    if (controller === request) {
      loading.value = false
      if (signal.aborted && props.active) failure.value = '本次读取超时，已取得的数据仍可查看。'
      if (props.active) trendKey.value = trendOptions.value[0]?.value || ''
    }
  }
}

async function loadTrend() {
  trendController?.abort()
  trend.value = null
  trendMessage.value = ''
  const row = readings.value.find(item => item.key === trendKey.value)
  if (!row || loading.value || !props.active) return
  const request = new AbortController()
  trendController = request
  const end = Math.floor(Date.now() / 1000)
  const start = end - hours.value * 3600
  const step = Math.max(60, Math.ceil((end - start) / 299))
  const labels = { ...row.filters }
  for (const key of ['volume', 'mountpoint', 'queue', 'vhost', 'id', 'host_id', 'target_id']) {
    if (row.labels[key] && Object.keys(labels).length < 8) labels[key] = row.labels[key]
  }
  trendMessage.value = '正在读取历史数据…'
  try {
    const { data } = await api.post(base.value + '/catalog/query', {
      action: 'read', target: row.target, metric: row.metric, labels, operation: 'range',
      start, end, step_seconds: step,
    }, { signal: request.signal, timeout: 15000 })
    if (request.signal.aborted) return
    const match = (data.rows || []).find(series =>
      Object.keys(series.labels).length === Object.keys(row.labels).length &&
      Object.entries(row.labels).every(([key, value]) => series.labels[key] === value))
    if (match?.samples.length && !data.has_more) {
      trend.value = { samples: match.samples, start, end, step, metric: row.metric, unit: data.result_unit || row.unit }
      trendMessage.value = ''
    } else {
      trendMessage.value = data.has_more ? '历史结果范围过大，请选择其他指标。' :
        ['metric_not_found', 'no_current_samples', 'samples_available'].includes(data.status)
          ? '所选时间内没有这条指标的历史样本。' : '暂时无法读取趋势。'
    }
  } catch {
    if (!request.signal.aborted) trendMessage.value = '暂时无法读取趋势。'
  }
}

watch([trendKey, hours], loadTrend)

function editBinding() {
  editing.value = true
  load()
}

async function saveBinding() {
  if (!choice.value) return
  const [target, target_id] = JSON.parse(choice.value)
  const key = selection.value
  const systemId = props.systemId
  saving.value = true
  bindingError.value = ''
  try {
    await api.put(base.value + `/service-bindings/${key}`, { target, target_id }, { timeout: 15000 })
    if (props.active && systemId === props.systemId && key === selection.value) {
      editing.value = false
      choice.value = ''
      await load()
    }
  } catch (error) {
    if (systemId === props.systemId && key === selection.value) {
      bindingError.value = error.response?.data?.detail || '无法保存服务对应关系'
    }
  } finally {
    saving.value = false
  }
}

watch(() => [props.active, props.systemId, selection.value, canManage.value], ([active]) => {
  choice.value = ''
  editing.value = false
  bindingError.value = ''
  if (active) load()
  else {
    controller?.abort()
    trendController?.abort()
    controller = null
  }
}, { immediate: true })
onBeforeUnmount(() => {
  controller?.abort()
  trendController?.abort()
  controller = null
})
</script>

<template>
  <a-card title="服务监控" class="service-monitor">
    <template #extra><a-button size="small" :loading="loading" @click="load">刷新</a-button></template>
    <div class="service-picker" aria-label="选择服务">
      <a-button v-for="[key, label] in services" :key="key" :type="selection === key ? 'primary' : 'default'" :disabled="saving"
        :aria-pressed="selection === key" @click="selection = key">{{ label }}</a-button>
    </div>
    <div class="service-heading"><h3>{{ selectedName }}</h3><span v-if="updatedAt">最近返回 {{ updatedAt }}</span></div>
    <a-alert v-if="failure" type="warning" :message="failure" />
    <dl v-if="readings.length" class="service-values">
      <div v-for="row in readings" :key="row.key">
        <dt>{{ row.label }} <small v-if="row.location">{{ row.location }}</small></dt>
        <dd>{{ row.value }} <small v-if="row.partial">部分结果</small></dd>
      </div>
    </dl>
    <p v-if="loading" role="status">正在读取 {{ selectedName }} 的数据…</p>
    <template v-else-if="!failure">
      <p v-if="!scope">需要管理员先确认读取范围。<a-button v-if="canBind" type="link" @click="advanced = true">配置来源</a-button></p>
      <p v-else-if="isService && !currentBinding">
        尚未确认 {{ selectedName }} 的监控归属。
        <a-button type="link" @click="selection = 'containers'">查看已采集的容器资源</a-button>
      </p>
      <p v-else-if="currentBinding && !readable.some(target => sameTarget(target, currentBinding.target))">该服务的指标来源采集失败。</p>
      <p v-else-if="!readings.length">本次没有取得 {{ selectedName }} 的当前指标。</p>
      <p v-if="readings.length && missingMetrics.length">本次未取得 {{ missingMetrics.join('、') }}。</p>
      <p v-if="failedReads">部分指标读取失败，可刷新重试。</p>
    </template>
    <a-button v-if="canBind && currentBinding && !editing && !loading" size="small" @click="editBinding">更改对应关系</a-button>
    <details v-if="canBind && isService && scope && (!currentBinding || editing) && !loading" :open="editing" class="service-binding">
      <summary>配置服务对应关系</summary>
      <p>向服务负责人核对编号后再选择。</p>
      <a-space v-if="bindingOptions.length" wrap>
        <a-select v-model:value="choice" :options="bindingOptions" placeholder="选择已核对的编号" class="binding-picker" />
        <a-button :loading="saving" :disabled="!choice" @click="saveBinding">保存</a-button>
      </a-space>
      <p v-else>本次没有发现可供确认的服务编号。</p>
      <p v-if="bindingError" role="alert">{{ bindingError }}</p>
    </details>
  </a-card>
  <a-card v-if="trendOptions.length && !loading" title="趋势变化" class="service-monitor">
    <div class="trend-controls">
      <a-select v-model:value="trendKey" :options="trendOptions" aria-label="趋势指标" class="trend-picker" />
      <a-radio-group v-model:value="hours" aria-label="趋势时间范围">
        <a-radio-button :value="1">最近 1 小时</a-radio-button>
        <a-radio-button :value="6">6 小时</a-radio-button>
        <a-radio-button :value="24">24 小时</a-radio-button>
      </a-radio-group>
    </div>
    <MetricTrendChart v-if="trend" :series="trend" />
    <p v-else role="status">{{ trendMessage }}</p>
  </a-card>
  <details class="monitor-details" :open="advanced" @toggle="advanced = $event.target.open">
    <summary>采集与数据来源</summary>
    <ul v-if="targets.length">
      <li v-for="row in targets" :key="JSON.stringify(row.labels)">
        {{ row.labels.job }} · {{ row.labels.instance }} · {{ row.health === 'up' ? '采集正常' : row.health === 'down' ? '采集失败' : '未返回采集状态' }}
      </li>
    </ul>
    <p v-if="currentBinding">{{ selectedName }} · {{ currentBinding.target_id }} · {{ currentBinding.target.instance }}</p>
    <PrometheusCatalogCard v-if="advanced" :system-id="systemId" compact @scope-saved="load" />
  </details>
</template>

<style scoped>
.service-monitor { margin:16px 0; }
.service-picker { display:flex; flex-wrap:wrap; gap:8px; margin-bottom:20px; }
.service-heading { display:flex; justify-content:space-between; align-items:baseline; flex-wrap:wrap; gap:4px 12px; }
.service-heading h3 { font-size:16px; margin:0 0 6px; }
.service-heading span, .service-values small { color:var(--text-secondary,#64748b); font-size:12px; }
.service-values { display:grid; grid-template-columns:repeat(auto-fit,minmax(min(100%,190px),1fr)); gap:8px; margin:10px 0; }
.service-values > div { padding:10px 12px; border:1px solid var(--border-color,#e2e8f0); border-radius:8px; overflow-wrap:anywhere; }
.service-values dd { margin:4px 0 0; font-weight:600; font-size:16px; }
.service-values dt small { display:block; }
.monitor-details, .service-binding { margin:12px 0; overflow-wrap:anywhere; }
summary { cursor:pointer; width:fit-content; }
.binding-picker { width:min(440px,65vw); }
.trend-controls { display:flex; gap:8px; flex-wrap:wrap; margin-bottom:16px; }
.trend-picker { width:min(100%, 310px); }
</style>
