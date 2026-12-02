<script setup>
import { computed, onMounted, ref } from 'vue'
import { message } from 'ant-design-vue'
import api from '../../../api'
import { useAuthStore } from '../../../stores/auth'
import PrometheusCatalogCard from './PrometheusCatalogCard.vue'
import ResourceOverview from './ResourceOverview.vue'
import ServiceMetricsOverview from './ServiceMetricsOverview.vue'

const props = defineProps({ systemId: { type: String, required: true }, services: { type: Array, default: () => [] }, active: { type: Boolean, default: true }, prometheusOnly: Boolean })
const auth = useAuthStore()
const canManage = computed(() => ['owner', 'operator'].includes(auth.user?.role))
const canBind = computed(() => auth.user?.role === 'owner')
const state = ref({})
const loading = ref(false)
const error = ref('')
const mysqlChoice = ref(undefined)
const storageChoice = ref('none')
const service = ref(undefined)
const mapping = ref('')
const readings = ref(null)
const series = computed(() => state.value.discovery?.series || {})
const mysqlCandidates = computed(() => series.value.mysql_up || series.value.mysql_global_status_threads_connected || [])
const storageCandidates = computed(() => [
  ...(series.value.windows_logical_disk_size_bytes || []).map(labels => ({ kind: 'windows', labels })),
  ...(series.value.node_filesystem_size_bytes || []).map(labels => ({ kind: 'filesystem', labels })),
])
const mysqlServices = computed(() => props.services.filter(s => s.enabled && (/mysql/i.test(s.name) || Number(s.config?.port) === 3306)))
const statusLabels = { available: '可用', not_collected: '尚未采集', no_matching_series: '无匹配序列', collector_offline: '采集器离线', query_failed: '查询失败', ambiguous_target: '目标不唯一', binding_required: '待确认绑定', stale_sample: '样本过期', clock_skew: '样本时钟异常' }
async function load() {
  try { const { data } = await api.get(`/systems/${props.systemId}/prometheus-access`); state.value = data }
  catch (e) { error.value = e.response?.data?.detail || '配置读取失败' }
}
async function discover() {
  loading.value = true; error.value = ''
  try {
    const { data } = await api.post(`/systems/${props.systemId}/prometheus-access/discover`)
    if (data.status !== 'discovered') { error.value = `${data.detail}；${data.guidance || ''}`; return }
    state.value = { discovery: data, binding: data.binding }
    mysqlChoice.value = undefined; storageChoice.value = 'none'
    message.success('只读发现完成，请确认实例与存储绑定')
  } catch (e) { error.value = e.response?.data?.detail || '发现失败，请检查采集器版本与连接' }
  finally { loading.value = false }
}
async function save() {
  if (mysqlChoice.value === undefined || !service.value) return message.warning('请选择当前系统的MySQL服务和指标实例')
  const disk = storageChoice.value === 'none' ? null : storageCandidates.value[Number(storageChoice.value)]
  if (disk && !mapping.value.trim()) return message.warning('请填写数据目录与此存储位置的对应依据')
  try {
    await api.put(`/systems/${props.systemId}/prometheus-access/binding`, {
      service: service.value, mysql_labels: mysqlCandidates.value[Number(mysqlChoice.value)],
      storage: disk ? { ...disk, mapping_basis: mapping.value } : {},
    })
    message.success('管理员绑定已保存'); await load(); readings.value = null
  } catch (e) { message.error(e.response?.data?.detail || '绑定失败') }
}
async function read(metric = 'overview') {
  loading.value = true
  try { const { data } = await api.get(`/systems/${props.systemId}/prometheus-access/mysql`, { params: { metric } }); readings.value = data }
  catch (e) { error.value = e.response?.data?.detail || '指标读取失败' }
  finally { loading.value = false }
}
onMounted(() => { if (!props.prometheusOnly) load() })
</script>

<template>
  <ServiceMetricsOverview v-if="prometheusOnly" :system-id="systemId" :active="active" />
  <template v-else>
  <ResourceOverview :system-id="systemId" :active="active" />
  <details class="advanced-metrics"><summary>高级详情：指标目录、标签与目标范围</summary>
  <PrometheusCatalogCard :system-id="systemId" />
  <details class="specialized"><summary>标准 MySQL 与存储专用口径（可选）</summary>
  <a-card title="MySQL 实例与存储映射" class="prom-access">
    <p class="muted">只读取本系统采集器连接的Prometheus。先发现，再由管理员确认；连接成功不代表所有指标已采集。</p>
    <a-alert v-if="error" type="warning" :message="error" show-icon />
    <a-space wrap><a-button v-if="canManage" :loading="loading" @click="discover">只读发现目标与指标</a-button><a-button :disabled="!state.binding" :loading="loading" @click="read()">读取已绑定MySQL指标</a-button><a-button :disabled="!state.binding" @click="read('table_size')">表和索引大小</a-button></a-space>
    <p v-if="state.binding" class="muted">已绑定 {{ state.binding.service }}（采集器#{{ state.binding.collector_id }}）：{{ JSON.stringify(state.binding.mysql_labels) }}；存储：{{ state.binding.storage?.kind || '未绑定' }}</p>
    <a-collapse v-if="state.discovery" ghost>
      <a-collapse-panel key="discovery" header="发现结果与管理员确认">
        <p>已发现 {{ state.discovery.targets?.length || 0 }} 个抓取目标；支持指标：{{ state.discovery.metrics?.join('、') || '尚未发现MySQL或磁盘指标' }}</p>
        <a-alert v-if="state.discovery.warnings?.length" type="warning" :message="state.discovery.warnings.join('；')" />
        <template v-if="canBind">
          <a-form layout="vertical" class="binding-form">
            <a-form-item label="当前系统的MySQL服务"><a-select v-model:value="service" :options="mysqlServices.map(s => ({ value:s.name, label:s.name }))" placeholder="选择服务" /></a-form-item>
            <a-form-item label="MySQL指标实例"><a-select v-model:value="mysqlChoice" :options="mysqlCandidates.map((labels,index) => ({ value:index, label:JSON.stringify(labels) }))" placeholder="明确选择一个实例" /></a-form-item>
            <a-form-item label="MySQL数据所在磁盘／卷"><a-select v-model:value="storageChoice" :options="[{value:'none',label:'暂不绑定存储'},...storageCandidates.map((item,index) => ({value:String(index),label:item.kind+' '+JSON.stringify(item.labels)}))]" /></a-form-item>
            <a-form-item v-if="storageChoice !== 'none'" label="目录与存储映射依据"><a-input v-model:value="mapping" placeholder="由业务方确认的数据目录、Docker卷或磁盘对应关系" /></a-form-item>
            <a-button type="primary" @click="save">确认绑定</a-button>
          </a-form>
        </template>
        <p v-if="!mysqlCandidates.length" class="muted">本专用口径未发现标准MySQL指标。自定义指标可从上方目录读取；仅当对方尚未采集所需数据时，才需补充采集配置。</p>
        <p v-if="!storageCandidates.length" class="muted">本专用口径未发现标准磁盘指标，不代表Prometheus没有其他存储指标。上方目录支持自定义指标；数据目录归属仍需确认，不能按名称猜测。</p>
      </a-collapse-panel>
    </a-collapse>
    <template v-if="readings">
      <a-alert v-if="readings.detail" type="info" :message="readings.detail" :description="readings.guidance" />
      <div v-for="(group,key) in readings.metrics || {}" :key="key" class="metric-row">
        <strong>{{ ({connections:'连接数',qps:'查询速率',uptime:'运行时间',storage:'相关存储空间',table_size:'表与索引估算体积'})[key] || key }}</strong>
        <template v-if="group.status"><span>{{ statusLabels[group.status] || group.status }} · {{ group.detail }}</span><p class="muted">{{ group.guidance }}</p></template>
        <template v-else><div v-for="(sample,name) in group" :key="name"><span>{{ name }}：{{ sample.status === 'available' && sample.value !== undefined ? `${sample.value} ${sample.unit}` : statusLabels[sample.status] || sample.status }}</span><p v-if="sample.guidance || sample.detail" class="muted">{{ sample.detail }} {{ sample.guidance }}</p><p v-if="sample.basis" class="muted">{{ sample.basis }}</p><details v-if="sample.rows"><summary>查看表/索引明细{{ sample.has_more ? '（部分结果）' : '' }}</summary><pre>{{ JSON.stringify(sample.rows,null,2) }}</pre></details></div></template>
      </div>
      <p class="muted">磁盘容量、可用空间、表/索引估算体积与数据目录实际占用属于不同口径；缺项不显示成0。</p>
    </template>
  </a-card>
  </details>
  </details>
  </template>
</template>

<style scoped>
.prom-access { margin:16px 0; }.muted { color:var(--text-secondary,#64748b); font-size:12px; overflow-wrap:anywhere; }.ant-space { margin:12px 0; }.binding-form { max-width:740px; }.metric-row { padding:12px 0; border-bottom:1px solid var(--border-color,#e2e8f0); }.metric-row strong { display:block; margin-bottom:8px; }pre { white-space:pre-wrap; overflow-wrap:anywhere; max-height:300px; overflow:auto; }
.advanced-metrics > summary { width: fit-content; cursor: pointer; }
</style>
