<script setup>
import {computed,onBeforeUnmount,ref,watch} from 'vue'
import api from '../../../api'
import MetricTrendChart from './MetricTrendChart.vue'
import PrometheusCatalogCard from './PrometheusCatalogCard.vue'
import {displayMetricValue} from './prometheusMetricNames'
const props = defineProps({systemId:{type:String,required:true},active:Boolean})
const emit = defineEmits(['configure'])
const connection=ref({}), targets=ref([]), chosen=ref(''), metrics=ref([]), metric=ref('')
const readings=ref(null), error=ref(''), advanced=ref(false)
const infoPending=ref(false), metricsPending=ref(false), readPending=ref(false)
const loading=computed(() => infoPending.value || metricsPending.value || readPending.value)
const hours=ref(1), trendRow=ref(''), trend=ref(null), trendLoading=ref(false), trendError=ref('')
let mainController,metricsController,readController,trendController
const base=computed(() => `/systems/${props.systemId}/prometheus-connection`)
const catalog=computed(() => `/systems/${props.systemId}/prometheus-access/catalog/query`)
const target=computed(() => chosen.value ? JSON.parse(chosen.value) : null)
const selection=computed(() => metrics.value.find(item => item.metric===metric.value))
const rows=computed(() => (readings.value?.rows || []).filter(row => row.samples?.[0]?.status==='current'))
const location=labels => Object.entries(labels).filter(([key]) => !['__name__','job','instance'].includes(key)).map(([key,value]) => `${({cpu:'处理器',mode:'模式',volume:'磁盘',mountpoint:'挂载点',queue:'队列',vhost:'虚拟主机',groupname:'进程组'})[key] || key}：${value}`).join(' · ') || target.value?.instance
async function load() {
  mainController?.abort();const controller=new AbortController();mainController=controller
  infoPending.value=true;error.value=''
  try {
    const {data}=await api.get(base.value,{signal:controller.signal});if(controller.signal.aborted)return
    connection.value=data;targets.value=(data.selected_targets || []).map(item => ({value:JSON.stringify(item),label:`${item.job} · ${item.instance}`}))
    if(!targets.value.some(item => item.value===chosen.value))chosen.value=targets.value[0]?.value || ''
    else await loadMetrics()
  }catch{if(!controller.signal.aborted)error.value='暂时无法读取监控连接，请刷新重试。'}
  finally{if(mainController===controller)infoPending.value=false}
}
async function loadMetrics() {
  metricsController?.abort();readController?.abort();trendController?.abort();const controller=new AbortController();metricsController=controller
  metrics.value=[];readings.value=null;trend.value=null;metric.value='';error.value=''
  metricsPending.value=false
  if(!target.value || !props.active)return
  metricsPending.value=true
  try {
    const {data}=await api.get(base.value+'/metrics',{params:target.value,signal:controller.signal,timeout:15000})
    if(controller.signal.aborted)return
    metrics.value=data.metrics
    if(!metrics.value.length)error.value=`该对象有 ${data.total_metrics} 种指标，暂未匹配内置展示项，可展开“查看其他指标”。`
    metric.value=metrics.value[0]?.metric || ''
  }catch(e){if(!controller.signal.aborted)error.value=e.response?.data?.detail || '指标读取失败，请检查连接后刷新。'}
  finally{if(metricsController===controller)metricsPending.value=false}
}
async function read() {
  readController?.abort();trendController?.abort();const controller=new AbortController();readController=controller
  readings.value=null;trend.value=null;trendRow.value='';error.value=''
  readPending.value=false
  if(!target.value || !metric.value || !props.active)return
  readPending.value=true
  try {
    const {data}=await api.post(catalog.value,{action:'read',target:target.value,metric:metric.value},{signal:controller.signal,timeout:20000})
    if(controller.signal.aborted)return
    readings.value=data
    if(data.status!=='samples_available')error.value=data.detail || '当前没有这项指标的样本，暂时无法展示。'
    else if(!rows.value.length)error.value='取得了历史或时钟异常的样本，当前值暂不展示。'
    trendRow.value=rows.value.length ? '0' : ''
  }catch(e){if(!controller.signal.aborted)error.value=e.response?.data?.detail || '读取未完成，请刷新重试。'}
  finally{if(readController===controller)readPending.value=false}
}
async function loadTrend() {
  trendController?.abort();const controller=new AbortController();trendController=controller
  trend.value=null;trendError.value='';trendLoading.value=false
  const row=rows.value[Number(trendRow.value)]
  if(trendRow.value==='' || !row || !props.active || loading.value)return
  const end=Math.floor(Date.now()/1000),start=end-hours.value*3600,step=Math.max(60,Math.ceil((end-start)/299))
  const labels=Object.fromEntries(Object.entries(row.labels).filter(([key]) => !['__name__','job','instance'].includes(key)))
  if(Object.keys(labels).length>8){trendError.value='该序列标签较多，请从其他指标入口缩小范围。';return}
  trendLoading.value=true
  try {
    const {data}=await api.post(catalog.value,{action:'read',target:target.value,metric:metric.value,labels,operation:'range',start,end,step_seconds:step},{signal:controller.signal,timeout:20000})
    if(controller.signal.aborted)return
    const match=(data.rows || []).find(item => Object.keys(item.labels).length===Object.keys(row.labels).length && Object.entries(row.labels).every(([key,value]) => item.labels[key]===value))
    if(match?.samples?.length)trend.value={samples:match.samples,start,end,step,metric:metric.value,unit:data.result_unit}
    else trendError.value=data.detail || '所选时间内没有这条指标的历史数据。'
  }catch{if(!controller.signal.aborted)trendError.value='趋势读取未完成，请选择其他时段或刷新。'}
  finally{if(trendController===controller)trendLoading.value=false}
}
watch(() => props.active,active => {if(active)load();else{mainController?.abort();metricsController?.abort();readController?.abort();trendController?.abort()}},{immediate:true})
watch(chosen,loadMetrics);watch(metric,read);watch([hours,trendRow,loading],([,,pending]) => {if(!pending)loadTrend()})
onBeforeUnmount(() => {mainController?.abort();metricsController?.abort();readController?.abort();trendController?.abort()})
</script>
<template>
  <a-card class="panel-card" title="监控数据">
    <template #extra><a-button :loading="loading" @click="load">刷新</a-button></template>
    <a-empty v-if="!connection.ready && !loading" description="先连接 Prometheus 并接入监控对象。"><a-button type="primary" @click="emit('configure')">配置监控连接</a-button></a-empty>
    <template v-else-if="connection.ready">
      <p class="muted">已接入 {{ targets.length }} 个监控对象 · 平台直接从对方 Prometheus 读取</p>
      <div class="selectors"><a-form-item label="监控对象"><a-select v-model:value="chosen" :options="targets" :disabled="loading" show-search option-filter-prop="label" /></a-form-item><a-form-item label="查看指标"><a-select v-model:value="metric" :disabled="loading" placeholder="选择指标"><a-select-option v-for="item in metrics" :key="item.metric" :value="item.metric" :title="item.metric">{{ item.label }}</a-select-option></a-select></a-form-item></div>
      <p v-if="selection" class="metric-name">{{ selection.label }} <code :title="selection.metric">{{ selection.metric }}</code></p>
      <a-alert v-if="error" type="info" :message="error" show-icon />
      <a-spin v-if="loading" class="loader" />
      <div v-else class="values"><article v-for="(row,index) in rows" :key="index"><span>{{ location(row.labels) }}</span><strong>{{ displayMetricValue(row.samples[0].value,metric,readings.result_unit) }}</strong><small>{{ new Date(row.samples[0].timestamp*1000).toLocaleString() }}</small></article></div>
      <p v-if="readings?.has_more" class="muted">本次显示部分序列，可在其他指标入口进一步筛选。</p>
      <section v-if="rows.length" class="trend"><div class="trend-heading"><h4>趋势变化</h4><a-radio-group v-model:value="hours" button-style="solid" size="small"><a-radio-button :value="1">近1小时</a-radio-button><a-radio-button :value="6">近6小时</a-radio-button><a-radio-button :value="24">近24小时</a-radio-button></a-radio-group></div><a-select v-if="rows.length>1" v-model:value="trendRow" :options="rows.map((row,index) => ({value:String(index),label:location(row.labels)}))" class="trend-select" /><a-spin v-if="trendLoading" class="loader" /><MetricTrendChart v-else-if="trend" :series="trend" /><p v-else class="muted">{{ trendError || '选择一条监控序列查看趋势。' }}</p></section>
      <p class="muted">采集状态、页面探测与业务运行状态含义不同。累计时间显示原值，不直接当作CPU使用率。</p>
    </template>
  </a-card>
  <details v-if="connection.ready" class="other" :open="advanced" @toggle="advanced=$event.target.open"><summary>查看其他指标</summary><PrometheusCatalogCard v-if="advanced" :system-id="systemId" :scope-managed="true" /></details>
</template>
<style scoped>
.muted,small {font-size:12px;color:var(--text-secondary,#64748b);line-height:1.8}.selectors {display:grid;grid-template-columns:1fr 1fr;gap:16px}.selectors .ant-select {width:100%}.metric-name {display:flex;gap:8px;flex-wrap:wrap;align-items:center}.metric-name code {font-size:11px;color:var(--text-secondary,#64748b);overflow-wrap:anywhere}.values {display:grid;grid-template-columns:repeat(auto-fit,minmax(190px,1fr));gap:12px;margin-top:16px}.values article {padding:16px;border:1px solid var(--border-color,#e2e8f0);border-radius:10px;background:var(--body-bg,#f8fafc);min-width:0}.values span {font-size:12px;color:var(--text-secondary,#64748b);overflow-wrap:anywhere}.values strong {display:block;font-size:24px;margin:10px 0;overflow-wrap:anywhere}.trend {margin-top:24px;padding-top:16px;border-top:1px solid var(--border-color,#e2e8f0)}.trend-heading {display:flex;justify-content:space-between;align-items:center;flex-wrap:wrap;gap:12px;margin-bottom:16px}.trend-heading h4 {margin:0}.trend-select {width:100%;margin-bottom:16px}.loader {display:block;padding:24px;text-align:center}.other {margin:20px 0}.other summary {cursor:pointer;color:var(--primary,#55788a);margin-bottom:16px}@media(max-width:680px){.selectors{grid-template-columns:1fr;gap:0}}
</style>
