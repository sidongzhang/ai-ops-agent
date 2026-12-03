<script setup>
import { computed, onMounted, ref, watch } from 'vue'
import { message } from 'ant-design-vue'
import api from '../../../api'
import { useAuthStore } from '../../../stores/auth'
import { catalogSearchTerm, displayMetricValue, filterMetricOption, metricDisplayName } from './prometheusMetricNames'

const props = defineProps({
  systemId: { type: String, required: true },
  compact: Boolean,
  scopeManaged: Boolean,
})
const emit = defineEmits(['scope-saved'])
const auth = useAuthStore()
const canDiscover = computed(() => !props.scopeManaged && ['owner', 'operator'].includes(auth.user?.role))
const canConfirm = computed(() => auth.user?.role === 'owner')
const base = computed(() => `/systems/${props.systemId}/prometheus-access/catalog`)
const state = ref({}), selected = ref([]), directory = ref(null), samples = ref(null)
const search = ref(''), target = ref(undefined), metric = ref(''), operation = ref('instant'), labels = ref('')
const loading = ref(false), error = ref(''), rangeMinutes = ref(60), step = ref(60)
let generation = 0
const keyOf = labels => JSON.stringify([labels.job, labels.instance])
const targetOptions = computed(() => (state.value.scope?.targets || []).map(t => ({ value: keyOf(t), label: `${t.job} · ${t.instance}` })))
const metricOptions = computed(() => (directory.value?.metrics || []).map(name => ({
  value: name,
  label: metricDisplayName(name),
  title: '',
})))
const statuses = { current: '查询返回值', stale: '返回时间超过5分钟', clock_skew: '返回时钟超前', historical: '历史求值点' }
function reset() { state.value = {}; selected.value = []; directory.value = null; samples.value = null; metric.value = ''; target.value = undefined; error.value = '' }
async function request(action) {
  if (loading.value) return
  const stamp = generation
  loading.value = true; error.value = ''
  try { await action(stamp) } catch (e) { if (stamp === generation) error.value = e.response?.data?.detail || e.message || '查询失败' }
  finally { if (stamp === generation) loading.value = false }
}
async function load() {
  const stamp = generation
  try {
    const { data } = await api.get(`${base.value}/status`)
    if (stamp !== generation) return
    state.value = data
    selected.value = (data.scope?.targets || []).map(keyOf)
    target.value = targetOptions.value[0]?.value
  } catch (e) { if (stamp === generation) error.value = e.response?.data?.detail || '指标配置读取失败' }
}
async function discover() {
  await request(async stamp => {
    const { data } = await api.post(`${base.value}/discover`)
    if (stamp !== generation) return
    if (data.status !== 'targets_discovered') { error.value = data.detail || '目标发现失败'; return }
    state.value = { ...state.value, discovery: data }
    selected.value = (state.value.scope?.targets || []).map(keyOf)
    message.success('已读取目标；请确认哪些属于当前系统')
  })
}
async function confirm() {
  const targets = (state.value.discovery?.targets || []).map(t => t.labels).filter(t => selected.value.includes(keyOf(t)))
  if (!targets.length || targets.length > 10) return message.warning('请选择1～10个属于本系统的目标')
  await request(async stamp => {
    const { data } = await api.put(`${base.value}/scope`, { targets })
    if (stamp !== generation) return
    state.value = { ...state.value, scope: data }; directory.value = null; samples.value = null
    target.value = targetOptions.value[0]?.value
    message.success('目标范围已确认')
    emit('scope-saved')
  })
}
async function find(offset = 0) {
  await request(async stamp => {
    const { data } = await api.get(base.value, { params: { search: catalogSearchTerm(search.value), offset } })
    if (stamp !== generation) return
    if (data.status !== 'catalog_available') { error.value = data.detail || '目录查询失败'; return }
    directory.value = data
  })
}
async function read(name = metric.value) {
  if (!name || !target.value) return message.warning('请选择指标与目标')
  let exactLabels
  try { exactLabels = labels.value.trim() ? JSON.parse(labels.value) : {} } catch { return message.warning('标签筛选须为JSON对象，例如 {"volume":"D:"}') }
  const chosen = (state.value.scope?.targets || []).find(t => keyOf(t) === target.value)
  const body = { action: 'read', metric: name, target: chosen, operation: operation.value, labels: exactLabels }
  if (operation.value === 'range') { body.end = Date.now() / 1000; body.start = body.end - rangeMinutes.value * 60; body.step_seconds = step.value }
  if (['rate', 'increase'].includes(operation.value)) body.window_seconds = 300
  await request(async stamp => {
    const { data } = await api.post(`${base.value}/query`, body)
    if (stamp !== generation) return
    metric.value = name; samples.value = data
    if (!['samples_available', 'no_current_samples', 'metric_not_found'].includes(data.status)) error.value = data.detail || '样本读取失败'
  })
}
onMounted(load)
watch(() => props.systemId, () => { generation++; loading.value = false; reset(); load() })
</script>

<template>
  <a-card :title="compact ? '查找其他指标' : 'Prometheus 指标目录与查询'" class="catalog-card">
    <p v-if="!compact" class="muted">发现已有指标（含自定义指标），按需读取。无需重新添加同一个 Prometheus，也无需对方逐项整理名称。首次由管理员确认目标归属。</p>
    <a-alert v-if="error" type="warning" :message="error" show-icon />
    <a-space wrap>
      <a-button v-if="canDiscover" :loading="loading" @click="discover">{{ compact ? '查看可配置目标' : '发现抓取目标' }}</a-button>
      <span class="muted">{{ state.scope ? `已确认 ${state.scope.targets.length} 个目标` : '尚未确认读取范围' }}</span>
    </a-space>
    <details v-if="state.discovery && !scopeManaged" :open="compact" class="scope-config">
      <summary>目标范围{{ state.discovery.truncated ? '（仅列前100个）' : '' }}</summary>
      <p class="muted">只选择属于本系统的 job／instance。新抓取目标不会自动扩大读取权限；确认不会更改对方采集配置。</p>
      <a-checkbox-group v-if="canConfirm" v-model:value="selected" class="target-list">
        <a-checkbox v-for="item in state.discovery.targets" :key="keyOf(item.labels)" :value="keyOf(item.labels)">{{ item.labels.job }} · {{ item.labels.instance }}（抓取 {{ item.health }}）</a-checkbox>
      </a-checkbox-group>
      <p v-else v-for="item in state.discovery.targets" :key="keyOf(item.labels)">{{ item.labels.job }} · {{ item.labels.instance }}</p>
      <a-button v-if="canConfirm" :disabled="loading" @click="confirm">确认所选目标属于本系统</a-button>
      <p v-if="state.discovery.warnings?.length" class="muted">{{ state.discovery.warnings.join('；') }}</p>
    </details>
    <template v-if="state.scope">
      <a-space wrap>
        <a-input v-model:value="search" aria-label="指标关键词" placeholder="搜索 cpu、内存、磁盘、mysql 或指标名" class="search-input" @press-enter="find()" />
        <a-button :loading="loading" @click="find()">搜索指标</a-button>
      </a-space>
      <template v-if="directory">
        <p v-if="!compact" class="muted">目录共 {{ directory.total_catalog }} 项，本次匹配 {{ directory.total_matches }} 项。名称存在不代表当前有样本；此处只显示一页。</p>
        <a-select v-if="compact && metricOptions.length" :value="metric || undefined" aria-label="选择指标"
          placeholder="选择指标" class="metric-picker" show-search :virtual="false"
          :options="metricOptions" :filter-option="filterMetricOption"
          @change="metric = $event; samples = null">
          <template #option="{ label, value }">
            <a-tooltip v-if="label !== value" placement="bottom" :title="value">
              <span class="metric-option-label">{{ label }}</span>
            </a-tooltip>
            <span v-else class="metric-option-label" :title="value">{{ value }}</span>
          </template>
        </a-select>
        <p v-else-if="compact" class="muted">没有找到匹配的指标。</p>
        <div v-else class="metric-list">
          <button v-for="option in metricOptions" :key="option.value" class="metric-name" :title="option.value"
            :class="{ chosen:metric === option.value }" @click="metric = option.value; samples = null">{{ option.label }}</button>
        </div>
        <a-space><a-button v-if="directory.offset" :disabled="loading" @click="find(Math.max(0,directory.offset - 50))">上一页</a-button><a-button v-if="directory.next_offset !== null" :disabled="loading" @click="find(directory.next_offset)">下一页</a-button></a-space>
      </template>
      <a-form v-if="metric" layout="vertical" class="query-form">
        <p v-if="!compact"><strong>{{ metricDisplayName(metric) }}</strong></p>
        <details v-if="metricDisplayName(metric) !== metric" class="metric-original">
          <summary>查看英文原名</summary>
          <code>{{ metric }}</code>
        </details>
        <a-form-item label="指标目标"><a-select v-model:value="target" :options="targetOptions" /></a-form-item>
        <component :is="compact ? 'details' : 'div'" class="query-options">
          <summary v-if="compact">查询设置<span v-if="operation !== 'instant' || labels.trim()">（已调整）</span></summary>
          <a-form-item label="查询方式"><a-select v-model:value="operation" :options="[{value:'instant',label:'当前值'},{value:'range',label:'时间区间'},{value:'rate',label:'过去5分钟速率（仅Counter）'},{value:'increase',label:'过去5分钟增量（仅Counter）'}]" /></a-form-item>
          <a-form-item label="精确标签筛选（可选）"><a-input v-model:value="labels" placeholder='例如 {"volume":"D:"}；不支持正则或表达式' /></a-form-item>
          <a-space v-if="operation === 'range'" wrap><span>最近分钟</span><a-input-number v-model:value="rangeMinutes" :min="1" :max="1440" /><span>步长秒（最多300点）</span><a-input-number v-model:value="step" :min="15" :max="3600" /></a-space>
        </component>
        <a-button type="primary" :loading="loading" @click="read()">{{ compact ? '查看数据' : '读取样本' }}</a-button>
      </a-form>
      <div v-if="samples" class="sample-result">
        <p v-if="samples.detail">{{ samples.detail }}</p>
        <h3>{{ metricDisplayName(samples.metric || metric) }}</h3>
        <p v-if="samples.status === 'no_current_samples'">所选目标没有当前样本。</p>
        <a-alert v-if="samples.has_more" type="warning" message="仅显示部分序列，请增加标签筛选，不能当作全量合计。" />
        <div v-for="(row,index) in samples.rows || []" :key="index" class="sample-row">
          <template v-if="samples.operation !== 'range'"><strong>{{ displayMetricValue(row.samples[0]?.value, samples.metric || metric, samples.result_unit, samples.operation) }}</strong><span class="muted"> · {{ statuses[row.samples[0]?.status] }} · {{ new Date(row.samples[0]?.timestamp * 1000).toLocaleString() }}</span></template>
          <details v-else><summary>{{ row.samples.length }} 个历史样本</summary><pre>{{ JSON.stringify(row.samples,null,2) }}</pre></details>
          <details><summary>查看标签</summary><pre>{{ JSON.stringify(row.labels, null, 2) }}</pre></details>
        </div>
        <details v-if="samples.metadata?.help || samples.source || samples.warnings?.length">
          <summary>指标说明与来源</summary>
          <p v-if="samples.metadata?.help">{{ samples.metadata.help }}</p>
          <p v-if="samples.source" class="muted">来源：系统 #{{ samples.source.system_id }} · {{ samples.source.mode === 'platform' ? '平台直连' : `采集器 #${samples.source.collector_id}` }}。时间为 Prometheus 的查询求值时间。</p>
          <p v-if="samples.warnings?.length" class="muted">{{ samples.warnings.join('；') }}</p>
        </details>
      </div>
    </template>
  </a-card>
</template>

<style scoped>
.catalog-card { margin:16px 0; }.muted { color:var(--text-secondary,#64748b); font-size:12px; overflow-wrap:anywhere; }.ant-space { margin:12px 0; }.scope-config { margin:12px 0; }.target-list { display:flex; flex-direction:column; gap:10px; margin:12px 0; }.search-input { width:min(420px,65vw); }.metric-list { display:flex; flex-wrap:wrap; gap:8px; max-height:260px; overflow:auto; }.metric-name { color:var(--primary-color,#477f9c); border:1px solid var(--border-color,#d8e0e5); background:var(--bg-card,#fff); border-radius:6px; padding:6px 10px; cursor:pointer; overflow-wrap:anywhere; text-align:left; }.chosen { border-color:currentColor; }.query-form { max-width:740px; margin-top:18px; }.query-form>.ant-btn { display:block; margin-top:10px; }.sample-row { border-top:1px solid var(--border-color,#e2e8f0); padding:8px 0; }pre { white-space:pre-wrap; overflow-wrap:anywhere; max-height:260px; overflow:auto; }
.metric-picker { display: block; width: min(100%, 440px); }
.metric-option-label { display: block; overflow: hidden; text-overflow: ellipsis; }
.metric-original { margin-bottom: 12px; overflow-wrap: anywhere; }
.metric-original > summary { width: fit-content; cursor: pointer; color: var(--text-secondary,#64748b); }
.query-options > summary { cursor: pointer; margin-bottom: 10px; width: fit-content; }
</style>
