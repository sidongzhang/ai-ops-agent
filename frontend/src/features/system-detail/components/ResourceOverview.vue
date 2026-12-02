<script setup>
import { computed, onMounted, onBeforeUnmount, ref, watch } from 'vue'
import { message } from 'ant-design-vue'
import api from '../../../api'
import { useAuthStore } from '../../../stores/auth'

const props = defineProps({ systemId: { type: String, required: true }, active: { type: Boolean, default: true } })
const auth = useAuthStore()
const state = ref(null), loading = ref(false), error = ref(''), previous = ref(false)
const expanded = ref([]), trends = ref({}), trendLoading = ref({}), choices = ref({}), mapping = ref({})
let generation = 0, overviewController = null
const trendControllers = new Set()
const names = { algp_resource_cpu_percent: 'CPU观测', algp_resource_cpu_count: '处理器数量观测', algp_resource_memory_used_bytes: '已用内存观测', algp_resource_memory_total_bytes: '总内存观测', algp_resource_disk_used_percent: '磁盘观测', algp_resource_running: '运行标志原值', algp_resource_healthy: '探活标志原值', algp_resource_collection_ok: '采集标志原值' }
const labels = { reading: '读取中', complete: '本次读取结束', no_samples: '本次未取得资源样本', partial: '本次仅取得部分数据', unavailable: '读取不可用', busy: '已有查询进行中', mapping_required: '资源对应待确认', unsupported_profile: '尚未适配此来源', available: '已取得', stale: '返回时间过期', clock_skew: '时钟异常', samples_available: '有样本', no_current_samples: '无匹配样本', metric_not_found: '目录未发现此指标', query_failed: '查询失败', collector_offline: '采集器不可达' }
const resources = computed(() => state.value?.resources || [])
const canMap = computed(() => auth.user?.role === 'owner')
function number(value) { return Number.isFinite(value) ? value.toLocaleString(undefined, { maximumFractionDigits: 3 }) : '无有效数值' }
function date(value) { return value ? new Date(value).toLocaleString() : '未取得' }
function obsKey(o) { return JSON.stringify([o.metric, o.labels]) }
function mapped(r) { return ['matched', 'confirmed', 'host'].includes(r.mapping_status) }
function summary(r) {
  return r.observations.filter(o => ['algp_resource_cpu_percent','algp_resource_memory_used_bytes','algp_resource_disk_used_percent'].includes(o.metric))
    .map(o => `${names[o.metric]}${o.labels.volume ? ' '+o.labels.volume : ''}：${number(o.samples.at(-1)?.value)} ${o.unit || '（原值，单位待确认）'}`).join(' · ')
}
async function consume(body, controller, receive) {
  const response = await fetch(`${api.defaults.baseURL || ''}/systems/${props.systemId}/resource-overview/stream`, {
    method: 'POST', signal: controller.signal,
    headers: { 'Content-Type': 'application/json', Authorization: `Bearer ${auth.token}` }, body: JSON.stringify(body),
  })
  if (!response.ok) {
    let detail = '资源读取失败'
    try { const json = await response.json(); detail = typeof json.detail === 'string' ? json.detail : detail } catch { /* keep generic error */ }
    throw new Error(detail)
  }
  if (!response.body) throw new Error('浏览器未提供流式响应')
  const reader = response.body.getReader(), decoder = new TextDecoder()
  let pending = '', settled = false
  try {
    while (true) {
      const { done, value } = await reader.read()
      pending += decoder.decode(value, { stream: !done })
      const frames = pending.split('\n\n'); pending = frames.pop() || ''
      for (const frame of frames) {
        if (!frame.startsWith('data: ')) continue
        const data = JSON.parse(frame.slice(6)); receive(data)
        if (data.status !== 'reading') settled = true
      }
      if (done) break
    }
    if (!settled) throw new Error('连接中断，本次读取未完成；已取得内容保留，不自动重试')
  } finally { reader.releaseLock() }
}
async function load(refresh = false) {
  if (loading.value) return
  const stamp = ++generation
  for (const controller of trendControllers) controller.abort()
  trendControllers.clear(); trendLoading.value = {}; trends.value = {}
  overviewController?.abort(); overviewController = new AbortController()
  const controller = overviewController
  loading.value = true; error.value = ''; previous.value = !!state.value
  const timer = setTimeout(() => controller.abort(), 35000)
  try {
    await consume({ refresh }, controller, data => {
      if (stamp !== generation) return
      state.value = data; previous.value = false
    })
  } catch (e) {
    if (stamp === generation) error.value = e.name === 'AbortError' ? '本次等待已结束；已取得项保留，未取得项不当作0' : e.message
  } finally { clearTimeout(timer); if (stamp === generation) loading.value = false }
}
async function confirm(r) {
  const choice = mapping.value[r.key] || {}
  if (!choice.service || !choice.basis?.trim()) return message.warning('请选择对应服务并填写依据')
  try {
    await api.put(`/systems/${props.systemId}/resource-overview/mapping`, { target: r.target, target_id: r.target_id, service_id: choice.service, basis: choice.basis })
    message.success('映射已保存，请刷新概览；不会新增操作权限')
  } catch (e) { message.error(e.response?.data?.detail || '映射确认失败') }
}
function setMapping(key, field, value) { mapping.value[key] = { ...(mapping.value[key] || {}), [field]: value } }
async function trend(r) {
  if (loading.value || Object.values(trendLoading.value).some(Boolean)) return message.info('请先等待当前资源查询结束，避免叠加')
  const stamp = generation, choice = choices.value[r.key] || { metric: 'cpu', hours: 1 }
  const controller = new AbortController(); trendControllers.add(controller); trendLoading.value[r.key] = true
  const timer = setTimeout(() => controller.abort(), 35000)
  try {
    await consume({ service: r.mapping_status === 'host' ? '主机' : r.name, metric: choice.metric || 'cpu', hours: choice.hours || 1 }, controller, data => {
      if (stamp === generation) trends.value[r.key] = data
    })
  } catch (e) { if (stamp === generation) message.warning(e.name === 'AbortError' ? '趋势等待超时，已取得结果保留' : e.message) }
  finally { clearTimeout(timer); trendControllers.delete(controller); if (stamp === generation) trendLoading.value[r.key] = false }
}
function setChoice(key, field, value) { choices.value[key] = { ...(choices.value[key] || { metric: 'cpu', hours: 1 }), [field]: value } }
function graph(o, result) {
  const points = o.samples || []
  if (!points.length) return { lines: [], low: '', high: '' }
  const values = points.map(p => p.value), low = Math.min(...values), high = Math.max(...values)
  const start = result.window?.start ?? points[0].timestamp, end = result.window?.end ?? points.at(-1).timestamp
  const segments = []; let current = [], previousStamp = null
  for (const p of points) {
    if (previousStamp !== null && p.timestamp - previousStamp > result.step_seconds * 1.5) { segments.push(current); current = [] }
    current.push(`${45 + (p.timestamp - start) / Math.max(1, end - start) * 500},${125 - (p.value - low) / Math.max(1e-12, high - low) * 100}`)
    previousStamp = p.timestamp
  }
  segments.push(current)
  return { lines: segments.map(s => s.join(' ')), low: number(low), high: number(high), start: new Date(start * 1000).toLocaleString(), end: new Date(end * 1000).toLocaleString() }
}
onMounted(() => { if (props.active) load() })
watch(() => props.active, active => {
  if (active) load()
  else { generation++; overviewController?.abort(); for (const c of trendControllers) c.abort(); loading.value = false; trendLoading.value = {} }
})
watch(() => props.systemId, () => { generation++; overviewController?.abort(); for (const c of trendControllers) c.abort(); loading.value = false; state.value = null; mapping.value = {}; expanded.value = []; if (props.active) load() })
onBeforeUnmount(() => { generation++; overviewController?.abort(); for (const c of trendControllers) c.abort() })
</script>

<template>
  <a-card class="resource-overview" title="主机与服务资源">
    <template #extra><a-button :loading="loading" :disabled="Object.values(trendLoading).some(Boolean)" @click="load(true)">刷新资源</a-button></template>
    <p class="muted">读取当前系统已确认的远程指标，不连接业务数据库。资源数值、运行／探活标志与完整业务健康是不同口径。</p>
    <a-alert v-if="error" type="warning" :message="error" />
    <p v-if="previous" class="muted">以下为上次读取结果，正在更新；不是新取得的数据。</p>
    <p v-if="state" class="read-status">{{ labels[state.status] || state.status }}<span v-if="state.pending"> · {{ state.pending }} 项本次尚未取得</span><span v-if="loading"> · 已取得项会逐项显示</span></p>
    <p v-if="state?.detail" class="muted">{{ state.detail }}</p>
    <a-collapse v-model:activeKey="expanded" ghost>
      <a-collapse-panel v-for="r in resources" :key="r.key">
        <template #header><strong>{{ r.name }}</strong><span class="muted"> · {{ mapped(r) ? '已对应资源' : '对应关系待确认' }} · {{ r.observations.length }} 项观测</span><div class="muted">{{ summary(r) }}</div></template>
        <p class="muted">{{ r.basis }} · {{ r.target.job }} / {{ r.target.instance }} · {{ r.target_id }}</p>
        <p v-if="r.observations.some(o => o.semantics === 'unconfirmed')" class="semantics">来源说明不足，以下保留原值；单位及统计口径待确认，不据此判断是否超限。</p>
        <div class="observations">
          <div v-for="o in r.observations" :key="obsKey(o)" class="observation">
            <span>{{ names[o.metric] || o.metric }}{{ o.labels.volume ? ` · ${o.labels.volume}` : '' }}</span>
            <strong>{{ number(o.samples.at(-1)?.value) }} <small>{{ o.unit || '原值，单位待确认' }}</small></strong>
            <span class="muted">{{ labels[o.status] || o.status }} · {{ o.cached ? '缓存原读取' : '读取' }} {{ date(o.read_at) }}{{ o.partial ? ' · 部分序列' : '' }}</span>
          </div>
        </div>
        <template v-if="!mapped(r) && canMap">
          <a-space wrap><a-select class="service-choice" :value="mapping[r.key]?.service" :options="(state.services || []).map(s => ({value:s.id,label:s.name}))" placeholder="确认对应服务" @update:value="setMapping(r.key,'service',$event)" /><a-input :value="mapping[r.key]?.basis" placeholder="对应依据（不是按相似名字猜测）" @update:value="setMapping(r.key,'basis',$event)" /><a-button :disabled="loading" @click="confirm(r)">确认资源映射</a-button></a-space>
        </template>
        <a-space v-if="mapped(r)" wrap>
          <a-select class="trend-choice" :value="choices[r.key]?.metric || 'cpu'" :options="[{value:'cpu',label:'CPU趋势'},{value:'memory',label:'内存趋势'},{value:'disk',label:'主机磁盘趋势'}]" @update:value="setChoice(r.key,'metric',$event)" />
          <a-select class="hours-choice" :value="choices[r.key]?.hours || 1" :options="[1,6,24].map(h => ({value:h,label:`最近${h}小时`}))" @update:value="setChoice(r.key,'hours',$event)" /><a-button :disabled="loading" :loading="trendLoading[r.key]" @click="trend(r)">读取趋势</a-button>
        </a-space>
        <template v-if="trends[r.key]">
          <p class="muted">{{ labels[trends[r.key].status] || trends[r.key].status }} · {{ trends[r.key].detail }} · 按 {{ trends[r.key].step_seconds || '未知' }} 秒步长求值；不代表每步新采集，未返回点不补零、不连线。</p>
          <template v-for="tr in trends[r.key].resources || []" :key="tr.key">
            <div v-for="o in tr.observations" :key="obsKey(o)" class="trend">
              <strong>{{ names[o.metric] || o.metric }} {{ o.labels.volume || '' }}</strong><p class="muted">来源 {{ tr.target.job }} / {{ tr.target.instance }} · {{ tr.target_id }} · 纵轴：{{ o.unit || '原值（单位待确认）' }}；横轴：求值时间</p>
              <svg v-if="o.samples.length" viewBox="0 0 560 150" role="img" :aria-label="`${tr.name} ${names[o.metric]}历史趋势，单位${o.unit || '未知'}`"><text x="0" y="20">{{ graph(o,trends[r.key]).high }}</text><text x="0" y="135">{{ graph(o,trends[r.key]).low }}</text><path d="M45 20V125H545" class="axis" /><polyline v-for="(line,i) in graph(o,trends[r.key]).lines" :key="i" :points="line" class="series" /></svg>
              <p class="muted">{{ graph(o,trends[r.key]).start }} ～ {{ graph(o,trends[r.key]).end }} · {{ o.samples.length }} 个返回点{{ o.partial ? ' · 部分序列' : '' }}</p>
            </div>
          </template>
        </template>
      </a-collapse-panel>
    </a-collapse>
    <details v-if="state?.checks?.length" class="checks"><summary>取数明细与缺项</summary><p v-for="(c,i) in state.checks" :key="i" class="muted">{{ c.metric }} · {{ c.target.instance }} · {{ labels[c.status] || c.status }} {{ c.detail }}{{ c.partial ? '（部分）' : '' }}</p></details>
    <p v-if="state" class="muted">最近本次读取：{{ date(state.finished_at || state.started_at) }} · 系统 #{{ state.source.system_id }} · 采集器 #{{ state.source.collector_id }}。页面不持续轮询，离开即停止等待。</p>
  </a-card>
</template>

<style scoped>
.resource-overview { margin:16px 0; }.muted { color:var(--text-secondary,#64748b); font-size:12px; overflow-wrap:anywhere; }.read-status { font-weight:600; }.semantics { color:var(--text-secondary,#64748b); border-left:2px solid var(--border-color,#d6dce2); padding-left:10px; }.observations { display:grid; grid-template-columns:repeat(auto-fit,minmax(220px,1fr)); gap:16px; margin:16px 0; }.observation { display:flex; flex-direction:column; gap:5px; }.observation strong { font-size:16px; overflow-wrap:anywhere; }.observation small { font-size:12px; font-weight:400; }.service-choice { min-width:180px; }.trend-choice { min-width:140px; }.hours-choice { min-width:125px; }.checks { margin:12px 0; }.trend { margin:16px 0; max-width:760px; }svg { width:100%; max-height:220px; }svg text { fill:var(--text-secondary,#64748b); font-size:10px; }.axis { stroke:var(--border-color,#cbd5e1); fill:none; }.series { stroke:var(--primary-color,#477f9c); fill:none; stroke-width:1.8; }
</style>
