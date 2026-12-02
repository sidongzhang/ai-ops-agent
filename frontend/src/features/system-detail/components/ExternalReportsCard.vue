<script setup>
import { onMounted, ref } from 'vue'
import { message } from 'ant-design-vue'
import api from '../../../api'

const props = defineProps({ systemId: { type: String, required: true } })
const reports = ref([])
const page = ref(0)
const nextPage = ref(null)
const loading = ref(false)
const selected = ref(null)
const detail = ref(null)
const path = ref('')
const offset = ref(0)
const textOffset = ref(0)
const includeHistory = ref(false)
async function load(reset = false) {
  if (reset) page.value = 0
  loading.value = true
  try {
    const { data } = await api.get(`/systems/${props.systemId}/reports`, { params: { offset: page.value, include_history: includeHistory.value } })
    reports.value = data.reports || []
    nextPage.value = data.next_offset
  } catch (error) { message.error(error.response?.data?.detail || '报告目录读取失败') }
  finally { loading.value = false }
}
async function read(row = selected.value, nextOffset = 0, nextTextOffset = 0) {
  selected.value = row
  offset.value = nextOffset
  textOffset.value = nextTextOffset
  try {
    const { data } = await api.get(`/systems/${props.systemId}/reports`, { params: { report_id: row.id, data_path: path.value, offset: nextOffset, text_offset: nextTextOffset } })
    detail.value = data
  } catch (error) { message.error(error.response?.data?.detail || '报告读取失败') }
}
function choose(row) { path.value = ''; read(row) }
function followPath(value) { path.value = value; read() }
onMounted(() => load())
</script>

<template>
  <a-card title="外部上报报告" class="source-reports">
    <template #extra><a-button size="small" :loading="loading" @click="load(true)">刷新</a-button></template>
    <p class="muted">由业务方主动上报；原始内容作为问答依据，非实时数据库，也不代表平台独立核验。</p>
    <a-checkbox v-model:checked="includeHistory" @change="load(true)">包含旧版本</a-checkbox>
    <a-empty v-if="!reports.length && !loading" description="尚未收到可查询报告" />
    <div v-for="row in reports" :key="row.id" class="report-row">
      <div><strong>{{ row.title }}</strong><div class="muted">{{ row.window_start || '起点未提供' }} ～ {{ row.window_end || '终点未提供' }} UTC</div><div>{{ row.summary }}</div></div>
      <a-button size="small" @click="choose(row)">查看原始内容</a-button>
    </div>
    <div class="paging"><a-button size="small" :disabled="!page" @click="page = Math.max(0, page - 50); load()">上一页</a-button><a-button size="small" :disabled="nextPage === null" @click="page = nextPage; load()">下一页</a-button></div>
    <a-modal :open="Boolean(selected)" title="原始上报报告" width="850px" :footer="null" @cancel="selected = null; detail = null">
      <template v-if="detail">
        <p>{{ detail.report?.citation }} · 生成：{{ detail.report?.generated_at || '未提供' }} UTC</p>
        <p v-if="detail.report?.schema_version" class="muted">协议：{{ detail.report.schema_version }} · 来源环境：{{ detail.report.environment }} · 状态口径：{{ detail.report.status_basis }} · 快照：{{ detail.report.snapshot_at || '未提供' }}</p>
        <a-button v-if="detail.report?.schema_version" size="small" @click="followPath('/data_quality')">查看数据质量与缺失说明</a-button>
        <a-alert v-if="detail.superseded_by" type="warning" message="这是旧版本，请查看更正版" show-icon />
        <a-alert v-if="detail.report?.warnings?.length" type="info" :message="detail.report.warnings.join('；')" show-icon />
        <div class="path-bar"><a-input v-model:value="path" placeholder="JSON路径，如 /events；留空查看顶层" @press-enter="read()" /><a-button @click="read()">读取</a-button></div>
        <div v-if="detail.data && !Array.isArray(detail.data)" class="paths"><template v-for="(value, key) in detail.data" :key="key"><a-button v-if="value?.path" size="small" @click="followPath(value.path)">{{ key }}（{{ value.length }}项）</a-button></template></div>
        <pre>{{ JSON.stringify(detail.data ?? detail, null, 2) }}</pre>
        <p v-if="detail.body" class="body">{{ detail.body }}</p>
        <p class="muted">{{ detail.coverage }}。当前页不代表全部明细。</p>
        <div class="paging"><a-button v-if="detail.next_offset !== null && detail.next_offset !== undefined" @click="read(selected, detail.next_offset, textOffset)">下一页明细</a-button><a-button v-if="detail.next_text_offset !== null && detail.next_text_offset !== undefined" @click="read(selected, offset, detail.next_text_offset)">继续正文</a-button></div>
      </template>
    </a-modal>
  </a-card>
</template>

<style scoped>
.source-reports { margin:16px 0; }.muted { color:var(--text-secondary,#64748b); font-size:12px; }.report-row { display:flex; gap:16px; justify-content:space-between; align-items:center; padding:12px 0; border-bottom:1px solid var(--border-color,#e2e8f0); }.paging,.path-bar,.paths { display:flex; gap:8px; margin-top:12px; flex-wrap:wrap; }.path-bar input { flex:1; min-width:180px; }pre { white-space:pre-wrap; overflow-wrap:anywhere; max-height:380px; overflow:auto; padding:12px; background:var(--bg-secondary,#f6f8fa); }.body { white-space:pre-wrap; overflow-wrap:anywhere; }
</style>
