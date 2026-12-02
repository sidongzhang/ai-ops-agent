<script setup>
import { computed, ref } from 'vue'

const props = defineProps({ item: { type: Object, required: true } })
const showSource = ref(false)
const report = computed(() => {
  try {
    return JSON.parse(props.item.content) || {}
  } catch {
    return {}
  }
})
const context = computed(() => report.value.context || props.item.related?.context || {})
const data = computed(() => report.value.data || {})
const counts = computed(() => [
  ['活跃流程', data.value.process_counts?.active_in_window],
  ['触发次数', data.value.trigger_count],
  ['关联运行', data.value.run_counts?.distinct_related_runs],
  ['联合分析运行', data.value.analysis_run_count],
  ['关联 TCAT', data.value.tcat_counts?.distinct_related_tcats],
  ['TCAT 数量', data.value.tcat_count],
].filter(([, value]) => Number.isFinite(value)))

const period = computed(() => {
  const start = report.value.window?.start || context.value.window_start
  const end = report.value.window?.end || context.value.window_end
  if (!start || !end) return report.value.period || props.item.related?.period || ''
  const timezone = report.value.window?.timezone || context.value.timezone
  if (timezone !== 'Asia/Shanghai') return [start, end].join(' 至 ')
  const format = (stamp) => {
    const date = new Date(/(?:Z|[+-]\d{2}:\d{2})$/.test(stamp) ? stamp : stamp + '+08:00')
    return Number.isNaN(date.getTime()) ? stamp : new Intl.DateTimeFormat('zh-CN', {
      timeZone: 'Asia/Shanghai', month: 'long', day: 'numeric',
      hour: '2-digit', minute: '2-digit', hourCycle: 'h23',
    }).format(date)
  }
  return format(start) + ' 至 ' + format(end) + '（北京时间）'
})
const incomplete = computed(() => data.value.data_quality?.complete === false ||
  context.value.complete === false || Boolean(props.item.related?.report_warnings?.length))
const summary = computed(() => {
  const value = (props.item.summary || report.value.summary || '').trim()
  return /^[{[]/.test(value) ? '' : value.slice(0, 200)
})
</script>

<template>
  <div class="report-preview">
    <div v-if="period || report.environment || context.environment" class="report-meta">
      <span v-if="period">{{ period }}</span>
      <span v-if="report.environment || context.environment">
        {{ (report.environment || context.environment) === 'TEST' ? '测试环境' : (report.environment || context.environment) }}
      </span>
    </div>
    <p v-if="summary">{{ summary }}</p>
    <div v-else-if="counts.length" class="report-counts" aria-label="报告上报统计">
      <span v-for="[label, value] in counts" :key="label">{{ label }} <strong>{{ value }}</strong></span>
    </div>
    <p v-else>已收到上报报告，可展开查看原文。</p>
    <p v-if="incomplete" class="report-note">报告明细完整性未确认，统计仅反映已上报内容。</p>
    <button v-if="item.content" type="button" class="report-toggle" :aria-expanded="showSource"
      @click="showSource = !showSource">{{ showSource ? '收起原文' : '查看原文' }}</button>
    <pre v-if="showSource">{{ item.content }}</pre>
  </div>
</template>

<style scoped>
.report-preview { margin-top: 8px; min-width: 0; }
.report-preview p { margin: 6px 0; overflow-wrap: anywhere; }
.report-meta, .report-counts { display: flex; flex-wrap: wrap; gap: 4px 16px; }
.report-meta, .report-note { color: var(--text-secondary, #64748b); font-size: 13px; }
.report-counts { margin-top: 8px; }
.report-toggle { border: 0; padding: 4px 0; background: none; color: var(--primary-color, #52748a); cursor: pointer; }
pre { max-height: 240px; overflow: auto; white-space: pre-wrap; overflow-wrap: anywhere; margin: 6px 0 0; }
</style>
