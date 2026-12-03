<script setup>
import { computed, onBeforeUnmount, ref, watch } from 'vue'
import api from '../../../api'
import MetricTrendChart from './MetricTrendChart.vue'
import PrometheusCatalogCard from './PrometheusCatalogCard.vue'
import { categories, categoryFor, currentRows, dimensionName, compactValue,
  inventoryAnchors, buildResources, mapLimited } from './monitorResources'

const props = defineProps({ systemId: { type: String, required: true }, active: Boolean })
const emit = defineEmits(['configure'])
const connection = ref({}), resources = ref([]), sources = ref([])
const category = ref('all'), search = ref(''), chosen = ref(''), metric = ref('')
const inventoryLoading = ref(false), reading = ref(false), error = ref(''), inventoryError = ref('')
const readings = ref(null), advanced = ref(false), hours = ref(1), trendRow = ref('0')
const trend = ref(null), trendLoading = ref(false), trendError = ref('')
let inventoryController, readController, trendController
const base = computed(() => `/systems/${props.systemId}/prometheus-connection`)
const catalog = computed(() => `/systems/${props.systemId}/prometheus-access/catalog/query`)
const selected = computed(() => resources.value.find(item => item.key === chosen.value))
const options = computed(() => selected.value?.metrics || [])
const selection = computed(() => options.value.find(item => item.metric === metric.value))
const rows = computed(() => currentRows(readings.value))
const unavailable = computed(() => sources.value.filter(item => item.status !== 'available'))
const visible = computed(() => resources.value.filter(item => {
  const query = search.value.trim().toLowerCase()
  const haystack = [item.name, categoryFor(item.kind).label, item.host, item.target.job, item.kind === 'mq' ? 'mq 消息队列' : ''].join(' ').toLowerCase()
  return (category.value === 'all' || item.kind === category.value) && (!query || haystack.includes(query))
}))
const modeName = item => ({ container: '容器资源', host: '主机资源', resource: '资源监控', service: '服务指标', source: '采集指标' })[item?.mode] || '监控数据'
const count = key => resources.value.filter(item => key === 'all' || item.kind === key).length
const clock = timestamp => new Date(timestamp * 1000).toLocaleString('zh-CN', { hour12: false })
const value = row => compactValue(row.samples[0].value, metric.value, readings.value?.result_unit)
const isCounter = computed(() => /_total$/.test(metric.value))
const needsBusinessMetrics = computed(() => selected.value?.mode === 'container' && ['mysql', 'redis', 'mq'].includes(selected.value.kind))

async function query(target, name, signal, labels = {}, extra = {}) {
  const { data } = await api.post(catalog.value, { action: 'read', target, metric: name, labels, ...extra }, { signal, timeout: 20000 })
  return data
}

async function inspectTarget(target, signal) {
  try {
    const health = await query(target, 'up', signal)
    const sample = currentRows(health)[0]?.samples[0]
    if (!sample || sample.value !== 1) return { target, status: sample?.value === 0 ? 'down' : 'unavailable', resources: [],
      detail: health.detail || (sample?.value === 0 ? 'Prometheus 当前采集失败' : '暂未取得当前采集状态') }
    const { data } = await api.get(base.value + '/metrics', { params: target, signal, timeout: 15000 })
    const results = new Map()
    let partial = false
    for (const name of inventoryAnchors(data.metrics)) {
      if (signal.aborted) return { target, status: 'unavailable', resources: [] }
      const result = await query(target, name, signal)
      results.set(name, result)
      partial ||= Boolean(result.has_more)
    }
    return { target, status: 'available', resources: buildResources(target, data.metrics, results), partial }
  } catch (e) {
    return { target, status: 'unavailable', resources: [], detail: e.response?.data?.detail || '查询未完成，可刷新重试' }
  }
}

async function load() {
  inventoryController?.abort(); readController?.abort(); trendController?.abort()
  const controller = new AbortController(); inventoryController = controller
  inventoryLoading.value = true; inventoryError.value = ''; readings.value = null; trend.value = null
  try {
    const { data } = await api.get(base.value, { signal: controller.signal, timeout: 15000 })
    if (controller.signal.aborted) return
    connection.value = data
    if (!data.ready) { resources.value = []; sources.value = []; return }
    const results = await mapLimited(data.selected_targets || [], 2, target => inspectTarget(target, controller.signal))
    if (controller.signal.aborted) return
    sources.value = results
    resources.value = results.flatMap(item => item.resources).sort((a, b) => {
      const rank = kind => categories.findIndex(item => item.key === kind)
      return rank(a.kind) - rank(b.kind) || a.name.localeCompare(b.name)
    })
    if (!resources.value.some(item => item.key === chosen.value)) chosen.value = visible.value[0]?.key || ''
    else if (!options.value.some(item => item.metric === metric.value)) metric.value = options.value[0]?.metric || ''
  } catch (e) {
    if (!controller.signal.aborted) inventoryError.value = e.response?.data?.detail || '暂时无法读取监控连接，请刷新重试。'
  } finally { if (inventoryController === controller) inventoryLoading.value = false }
}

async function read() {
  readController?.abort(); trendController?.abort()
  const controller = new AbortController(); readController = controller
  readings.value = null; trend.value = null; trendRow.value = '0'; error.value = ''; reading.value = false
  const item = selected.value
  if (!item || !metric.value || !props.active || inventoryLoading.value) return
  reading.value = true
  try {
    const data = await query(item.target, metric.value, controller.signal, item.labels)
    if (controller.signal.aborted) return
    readings.value = data
    if (data.status !== 'samples_available' || !rows.value.length) error.value = data.detail || '这项指标暂时没有当前样本，请选择其他指标或稍后刷新。'
  } catch (e) { if (!controller.signal.aborted) error.value = e.response?.data?.detail || '读取未完成，请刷新重试。' }
  finally { if (readController === controller) reading.value = false }
}

async function loadTrend() {
  trendController?.abort()
  const controller = new AbortController(); trendController = controller
  trend.value = null; trendError.value = ''; trendLoading.value = false
  const row = rows.value[Number(trendRow.value)], item = selected.value
  if (!item || !row || !props.active || inventoryLoading.value || reading.value) return
  const end = Math.floor(Date.now() / 1000), start = end - hours.value * 3600
  const step = Math.max(60, Math.ceil((end - start) / 299))
  const labels = Object.fromEntries(Object.entries(row.labels).filter(([key]) => !['__name__', 'job', 'instance'].includes(key)))
  if (Object.keys(labels).length > 8) { trendError.value = '该序列标签较多，可在高级指标查询中进一步筛选。'; return }
  trendLoading.value = true
  try {
    const data = await query(item.target, metric.value, controller.signal, labels, { operation: 'range', start, end, step_seconds: step })
    if (controller.signal.aborted) return
    const match = (data.rows || []).find(candidate => Object.keys(candidate.labels).length === Object.keys(row.labels).length
      && Object.entries(row.labels).every(([key, val]) => candidate.labels[key] === val))
    if (match?.samples?.length) trend.value = { samples: match.samples, start, end, step, metric: metric.value, unit: data.result_unit }
    else trendError.value = data.detail || '所选时段没有这条指标的历史样本。'
  } catch { if (!controller.signal.aborted) trendError.value = '趋势读取未完成，请重试或选择其他时段。' }
  finally { if (trendController === controller) trendLoading.value = false }
}

watch(visible, list => { if (!list.some(item => item.key === chosen.value)) chosen.value = list[0]?.key || '' })
watch(chosen, () => { metric.value = options.value[0]?.metric || '' })
watch([chosen, metric, inventoryLoading], () => { if (!inventoryLoading.value) read() })
watch([hours, trendRow, reading, inventoryLoading], () => { if (!reading.value && !inventoryLoading.value) loadTrend() })
watch(() => props.active, active => {
  if (active) load()
  else { inventoryController?.abort(); readController?.abort(); trendController?.abort() }
}, { immediate: true })
onBeforeUnmount(() => { inventoryController?.abort(); readController?.abort(); trendController?.abort() })
</script>

<template>
  <section class="component-monitor" aria-label="组件监控">
    <header class="monitor-heading">
      <div><h2>组件监控</h2><p>先选组件，再看资源、状态与趋势。</p></div>
      <div class="heading-actions"><a-button type="text" @click="emit('configure')">连接设置</a-button><a-button :loading="inventoryLoading" @click="load">刷新监控</a-button></div>
    </header>
    <a-alert v-if="inventoryError" type="warning" :message="inventoryError" show-icon />
    <a-empty v-if="!connection.ready && !inventoryLoading" description="先连接 Prometheus 并接入监控对象。"><a-button type="primary" @click="emit('configure')">配置监控连接</a-button></a-empty>
    <template v-else>
      <nav class="category-tabs" aria-label="组件类型">
        <button v-for="item in categories" :key="item.key" type="button" :class="{ active: category === item.key }" :aria-pressed="category === item.key" :title="`当前数据中识别到 ${count(item.key)} 项；未识别到不代表服务未部署或停止`" @click="category = item.key">
          {{ item.label }}<span>{{ count(item.key) }}</span>
        </button>
      </nav>
      <div class="inventory-summary"><span v-if="inventoryLoading">正在读取已接入的监控数据…</span><span v-else>发现 {{ resources.length }} 个组件 · {{ sources.length }} 个采集目标</span><span v-if="unavailable.length" class="source-warning">{{ unavailable.length }} 个目标暂未取得数据</span></div>
      <div class="monitor-layout">
        <aside class="resource-browser" aria-label="选择监控组件">
          <label class="resource-search"><span aria-hidden="true">⌕</span><input v-model="search" type="search" placeholder="搜索组件，例如 mysql、redis" aria-label="搜索组件" /></label>
          <div class="resource-count">{{ categoryFor(category).label }}<span>{{ visible.length }} 项</span></div>
          <div class="resource-list">
            <button v-for="item in visible" :key="item.key" type="button" :class="['resource-choice', { selected: item.key === chosen }]" :aria-pressed="item.key === chosen" @click="chosen = item.key">
              <span :class="['resource-icon', item.kind]">{{ categoryFor(item.kind).icon }}</span><span class="resource-copy"><strong :title="item.name">{{ item.name }}</strong><small>{{ categoryFor(item.kind).label }} · {{ modeName(item) }}</small></span><span v-if="item.key === chosen" class="choice-arrow" aria-hidden="true">›</span>
            </button>
            <p v-if="!visible.length" class="empty-list">{{ inventoryLoading ? '正在发现组件…' : '没有找到匹配组件' }}</p>
          </div>
        </aside>
        <main class="resource-panel">
          <template v-if="selected">
            <header class="resource-heading"><span :class="['resource-icon large', selected.kind]">{{ categoryFor(selected.kind).icon }}</span><div><div class="resource-title"><h3>{{ categoryFor(selected.kind).label }}</h3><span class="mode-label">{{ modeName(selected) }}</span></div><p class="resource-identity">{{ selected.name }}</p><p class="resource-host">{{ selected.host }}</p></div></header>
            <p v-if="needsBusinessMetrics" class="coverage-note">当前查看的是此容器的资源指标。{{ selected.kind === 'mq' ? '队列消息数' : selected.kind === 'mysql' ? '数据库连接数' : 'Redis 客户端连接数' }}等服务指标未从此来源取得。</p>
            <div class="metric-picker" aria-label="选择查看指标"><span class="section-caption">查看指标</span><div class="metric-buttons"><button v-for="item in options" :key="item.metric" type="button" :class="{ active: metric === item.metric }" :title="item.metric" :aria-pressed="metric === item.metric" @click="metric = item.metric">{{ item.label }}</button></div></div>
            <a-alert v-if="error" type="info" :message="error" show-icon />
            <div v-if="reading" class="loading-state"><a-spin /><span>正在读取 {{ selection?.label }}…</span></div>
            <template v-else-if="rows.length">
              <div v-if="rows.length === 1" class="current-reading"><span class="reading-label">{{ selection?.label }}</span><strong :title="String(rows[0].samples[0].value)">{{ value(rows[0]) }}</strong><small>查询于 {{ clock(rows[0].samples[0].timestamp) }}</small></div>
              <div v-else class="reading-table"><div class="reading-table-heading"><span>{{ selection?.label }}</span><span>当前值</span></div><button v-for="(row, index) in rows" :key="index" type="button" :class="{ selected: trendRow === String(index) }" @click="trendRow = String(index)"><span>{{ dimensionName(row.labels) }}</span><strong :title="String(row.samples[0].value)">{{ value(row) }}</strong></button></div>
              <p v-if="isCounter" class="metric-note">这是累计值，按原指标含义展示。CPU 累计时间不代表 CPU 使用率。</p>
              <p v-if="readings?.has_more" class="metric-note">当前展示部分序列，可在高级指标查询中缩小范围。</p>
              <section class="trend-section" aria-label="指标趋势"><div class="trend-heading"><div><h4>趋势变化</h4><span v-if="rows.length > 1">{{ dimensionName(rows[Number(trendRow)]?.labels || {}) }}</span></div><a-radio-group v-model:value="hours" button-style="solid" size="small"><a-radio-button :value="1">近1小时</a-radio-button><a-radio-button :value="6">近6小时</a-radio-button><a-radio-button :value="24">近24小时</a-radio-button></a-radio-group></div><div v-if="trendLoading" class="loading-state"><a-spin /><span>正在读取趋势…</span></div><MetricTrendChart v-else-if="trend" :series="trend" /><p v-else class="metric-note">{{ trendError || '暂无趋势数据' }}</p></section>
              <details class="technical-details"><summary>查看原始指标与标签</summary><dl><div><dt>指标名称</dt><dd>{{ metric }}</dd></div><div><dt>采集目标</dt><dd>{{ selected.target.job }} · {{ selected.target.instance }}</dd></div><div><dt>原始数值</dt><dd>{{ rows[Number(trendRow)]?.samples[0]?.value }}</dd></div><div v-for="(val, key) in rows[Number(trendRow)]?.labels" :key="key"><dt>{{ key }}</dt><dd>{{ val }}</dd></div></dl></details>
            </template>
          </template>
          <div v-else class="empty-panel"><span class="empty-symbol">◈</span><h3>{{ inventoryLoading ? '正在读取监控组件' : '当前范围内没有匹配组件' }}</h3><p>{{ search ? '试试其他名称，或清空搜索条件。' : '组件根据当前指标和容器标签分类。没有识别到，不代表服务没有部署。' }}</p><button v-if="category !== 'all' || search" type="button" class="reset-filter" @click="category = 'all'; search = ''">查看全部组件</button></div>
        </main>
      </div>
      <details class="source-details"><summary>采集连接情况<span v-if="unavailable.length"> · {{ unavailable.length }} 个目标需要检查</span></summary><div v-for="item in sources" :key="JSON.stringify(item.target)" class="source-row"><div><strong>{{ item.target.job }}</strong><small>{{ item.target.instance }}</small></div><span :class="{ warning: item.status !== 'available' }">{{ item.status === 'available' ? '已取得数据' : item.detail || '暂无数据' }}</span><small v-if="item.partial">部分序列未列出，可用高级指标查询进一步筛选。</small></div></details>
      <details class="advanced-query" :open="advanced" @toggle="advanced = $event.target.open"><summary>高级指标查询</summary><PrometheusCatalogCard v-if="advanced" :system-id="systemId" :scope-managed="true" /></details>
    </template>
  </section>
</template>

<style scoped>
.component-monitor { --monitor-accent:var(--primary-color,#55788a); width:100%; min-width:0; color:var(--text-primary,#172033); }
.monitor-heading { display:flex; justify-content:space-between; gap:16px; align-items:center; margin:0 0 22px; }.heading-actions { display:flex; gap:6px; flex-shrink:0; }.monitor-heading h2 { margin:0 0 6px; font-size:22px; font-weight:650; }.monitor-heading p { margin:0; font-size:14px; color:var(--text-secondary,#64748b); }
.category-tabs { display:flex; flex-wrap:wrap; gap:8px; }.category-tabs button { display:flex; align-items:center; gap:9px; border:1px solid var(--border-color,#dfe5eb); background:var(--panel-bg,#fff); padding:10px 14px; border-radius:9px; cursor:pointer; font:inherit; font-size:14px; color:var(--text-primary,#334155); }.category-tabs button span { font-size:12px; color:var(--text-secondary,#64748b); background:var(--body-bg,#f1f5f9); border-radius:5px; padding:0 6px; }.category-tabs button.active { border-color:var(--monitor-accent); color:var(--monitor-accent); background:color-mix(in srgb,var(--monitor-accent) 7%, white); font-weight:600; }
.inventory-summary { display:flex; flex-wrap:wrap; gap:16px; font-size:12px; color:var(--text-secondary,#64748b); margin:16px 0; }.source-warning { color:#9a6700; }
.monitor-layout { display:grid; grid-template-columns:270px minmax(0,1fr); gap:20px; align-items:start; min-width:0; }.resource-browser,.resource-panel { min-width:0; border:1px solid var(--border-color,#e2e8f0); border-radius:12px; background:var(--panel-bg,#fff); }.resource-browser { padding:14px 0 8px; }.resource-search { display:flex; align-items:center; margin:0 12px; padding:8px 10px; border:1px solid var(--border-color,#dfe5eb); border-radius:8px; gap:6px; }.resource-search>span { font-size:22px; color:var(--text-secondary,#64748b); line-height:1; }.resource-search input { min-width:0; width:100%; padding:0; border:0; outline:0; font:inherit; font-size:12px; color:inherit; background:transparent; }.resource-search:focus-within { outline:2px solid var(--monitor-accent); outline-offset:1px; }.resource-count { display:flex; justify-content:space-between; padding:16px 16px 10px; font-size:12px; color:var(--text-secondary,#64748b); }.resource-list { max-height:560px; overflow-y:auto; padding:0 7px; }.resource-choice { display:flex; align-items:center; width:100%; text-align:left; border:1px solid transparent; background:transparent; padding:12px 9px; gap:10px; border-radius:8px; cursor:pointer; color:inherit; font:inherit; }.resource-choice:hover { background:var(--body-bg,#f8fafc); }.resource-choice.selected { background:color-mix(in srgb,var(--monitor-accent) 9%,white); border-color:color-mix(in srgb,var(--monitor-accent) 25%,white); }.resource-icon { display:inline-flex; flex:0 0 32px; width:32px; height:32px; align-items:center; justify-content:center; background:#edf1f6; color:#64748b; font-size:11px; font-weight:700; border-radius:8px; }.resource-icon.mysql { background:#e9f2fb; color:#3875a2; }.resource-icon.redis { background:#fff0eb; color:#b55039; }.resource-icon.mq { background:#fff2df; color:#b67c25; }.resource-icon.host { background:#eaf4ed; color:#4c8062; }.resource-icon.web { background:#edf1ff; color:#687bb2; }.resource-icon.app { background:#f0edfa; color:#806ca9; }.resource-copy { min-width:0; flex:1; }.resource-copy strong { display:block; overflow:hidden; text-overflow:ellipsis; white-space:nowrap; font-size:13px; font-weight:600; }.resource-copy small { display:block; margin-top:4px; font-size:11px; color:var(--text-secondary,#64748b); }.choice-arrow { color:var(--monitor-accent); font-size:22px; }.empty-list { padding:16px; font-size:13px; color:var(--text-secondary,#64748b); }
.resource-panel { padding:24px; }.resource-heading { display:flex; gap:14px; align-items:flex-start; margin-bottom:20px; }.resource-heading>div { min-width:0; }.resource-icon.large { flex-basis:46px; width:46px; height:46px; border-radius:12px; font-size:15px; }.resource-title { display:flex; align-items:center; flex-wrap:wrap; gap:10px; }.resource-title h3 { font-size:22px; font-weight:650; margin:0; }.mode-label { font-size:11px; padding:3px 8px; border-radius:5px; background:var(--body-bg,#f1f5f9); color:var(--text-secondary,#64748b); }.resource-identity { font-size:14px; margin:7px 0 0; overflow-wrap:anywhere; }.resource-host { font-size:12px; color:var(--text-secondary,#64748b); margin:4px 0 0; overflow-wrap:anywhere; }.coverage-note { padding:10px 12px; border-radius:7px; background:var(--body-bg,#f7f9fb); color:var(--text-secondary,#64748b); font-size:12px; line-height:1.8; margin:0 0 22px; }
.section-caption { display:block; font-size:12px; color:var(--text-secondary,#64748b); margin-bottom:10px; }.metric-buttons { display:flex; gap:8px; flex-wrap:wrap; margin-bottom:22px; }.metric-buttons button { border:1px solid var(--border-color,#e2e8f0); background:transparent; border-radius:7px; color:inherit; padding:8px 12px; font:inherit; font-size:13px; cursor:pointer; }.metric-buttons button.active { background:var(--monitor-accent); border-color:var(--monitor-accent); color:white; }
.current-reading { padding:20px 22px; background:var(--body-bg,#f7f9fb); border:1px solid var(--border-color,#e2e8f0); border-radius:10px; display:flex; flex-direction:column; gap:9px; }.reading-label { color:var(--text-secondary,#64748b); font-size:13px; }.current-reading strong { font-size:36px; letter-spacing:-.6px; font-weight:650; font-variant-numeric:tabular-nums; line-height:1.3; overflow-wrap:anywhere; }.current-reading small { font-size:11px; color:var(--text-secondary,#64748b); }.metric-note { font-size:12px; line-height:1.8; color:var(--text-secondary,#64748b); margin:12px 0; }.loading-state { display:flex; gap:12px; align-items:center; justify-content:center; min-height:130px; font-size:13px; color:var(--text-secondary,#64748b); }
.reading-table { max-height:300px; overflow-y:auto; border:1px solid var(--border-color,#e2e8f0); border-radius:8px; }.reading-table-heading,.reading-table button { display:flex; justify-content:space-between; gap:20px; padding:11px 14px; }.reading-table-heading { font-size:12px; color:var(--text-secondary,#64748b); background:var(--body-bg,#f8fafc); }.reading-table button { width:100%; border:0; border-top:1px solid var(--border-color,#e2e8f0); background:transparent; text-align:left; cursor:pointer; font:inherit; color:inherit; font-size:13px; }.reading-table button.selected { background:color-mix(in srgb,var(--monitor-accent) 8%,white); }.reading-table button>span { min-width:0; overflow-wrap:anywhere; }.reading-table strong { white-space:nowrap; font-variant-numeric:tabular-nums; }
.trend-section { margin-top:26px; padding-top:22px; border-top:1px solid var(--border-color,#e2e8f0); }.trend-heading { display:flex; justify-content:space-between; align-items:center; gap:12px; flex-wrap:wrap; margin-bottom:20px; }.trend-heading h4 { font-size:15px; margin:0; }.trend-heading span { display:block; margin-top:4px; font-size:12px; color:var(--text-secondary,#64748b); }.technical-details { margin-top:24px; padding-top:16px; border-top:1px solid var(--border-color,#e2e8f0); }.technical-details summary,.source-details summary,.advanced-query summary { font-size:12px; cursor:pointer; color:var(--text-secondary,#64748b); }.technical-details dl { font-size:12px; margin:14px 0 0; }.technical-details dl>div { display:grid; grid-template-columns:100px minmax(0,1fr); gap:12px; padding:7px 0; border-bottom:1px solid var(--border-color,#f1f5f9); }.technical-details dt { color:var(--text-secondary,#64748b); }.technical-details dd { margin:0; overflow-wrap:anywhere; font-family:ui-monospace,monospace; }
.empty-panel { text-align:center; min-height:360px; padding:70px 20px; display:flex; flex-direction:column; align-items:center; justify-content:center; }.empty-symbol { font-size:36px; color:#94a3b8; }.empty-panel h3 { font-size:17px; margin:18px 0 8px; }.empty-panel p { font-size:13px; color:var(--text-secondary,#64748b); line-height:1.8; max-width:380px; }.reset-filter { font:inherit; font-size:13px; border:0; background:transparent; color:var(--monitor-accent); cursor:pointer; }.source-details,.advanced-query { margin-top:20px; padding:16px 0 0; border-top:1px solid var(--border-color,#e2e8f0); }.source-row { display:flex; gap:12px; flex-wrap:wrap; justify-content:space-between; font-size:12px; align-items:center; padding:12px 0; border-bottom:1px solid var(--border-color,#e2e8f0); }.source-row strong,.source-row small { display:block; overflow-wrap:anywhere; }.source-row>div { min-width:0; }.source-row small { color:var(--text-secondary,#64748b); margin-top:4px; }.source-row>span { color:#4c8062; }.source-row>span.warning { color:#9a6700; }
@media(max-width:900px) { .monitor-layout { grid-template-columns:230px minmax(0,1fr); gap:14px; }.resource-panel { padding:18px; }.category-tabs button { padding:9px 11px; } }
@media(max-width:680px) { .monitor-layout { grid-template-columns:minmax(0,1fr); }.resource-list { max-height:220px; }.resource-panel { padding:18px 16px; }.category-tabs { gap:6px; }.category-tabs button { padding:8px 10px; font-size:12px; gap:6px; }.monitor-heading h2 { font-size:20px; }.monitor-heading p { font-size:12px; }.current-reading strong { font-size:30px; }.technical-details dl>div { grid-template-columns:80px minmax(0,1fr); }.resource-host { font-size:11px; }.monitor-heading { gap:10px; }.reading-table strong { font-size:12px; } }
</style>
