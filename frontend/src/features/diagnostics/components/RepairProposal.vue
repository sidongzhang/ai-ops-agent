<script setup>
import { computed, ref } from 'vue'
import { Modal, message } from 'ant-design-vue'
import api from '../../../api'
import UnknownRestartResolution from './UnknownRestartResolution.vue'
const props = defineProps({ repair: Object, systemId: [Number, String], canApprove: { type: Boolean, default: false } })
const emit = defineEmits(['updated', 'target'])
const busy = ref(false)
const workflow = computed(() => props.repair?.workflow)
const labels = { pending: '待审批', approved: '执行及回查中', done: '探活通过', unrecovered: '操作完成，探活未通过', rejected: '已拒绝', expired: '申请已过期', invalidated: '配置已变更，请重新申请', unknown: '执行结果未知', error: '执行失败' }
const executionLabels={queued:'等待派发',sending:'等待接收确认',accepted:'已接收',executing:'执行中',succeeded:'等待回查',verifying:'核实中',unknown:'执行结果未知',completed:'探活通过',unrecovered:'操作完成，探活未通过',failed:'执行失败',expired:'执行已过期',invalidated:'配置已变更'}
const statusLabel=computed(()=>executionLabels[workflow.value?.execution?.phase]||labels[workflow.value?.status]||workflow.value?.status)
async function refresh() {
  if (!workflow.value || busy.value) return
  busy.value = true
  try { const { data } = await api.get(`/systems/${props.systemId}/workflow/${workflow.value.id}`); emit('updated', data) }
  catch (error) { message.error(error?.response?.data?.detail || '更新执行状态失败') }
  finally { busy.value = false }
}
async function decide(approved) {
  busy.value = true
  try {
    const { data } = await api.post(`/systems/${props.systemId}/workflow/${workflow.value.id}/decision`, { approved }, { timeout: 130000 })
    emit('updated', data)
    window.dispatchEvent(new Event('aiops:approvals-changed'))
  } catch (error) { message.error(error?.response?.data?.detail || '结果未确认，请刷新状态；不要重复发起重启'); busy.value = false; await refresh() }
  finally { busy.value = false }
}
function confirm() {
  Modal.confirm({ title: `批准重启 ${workflow.value.target_service}？`,
    content: workflow.value.proposed_action?.impact || '会中断现有连接和请求。重启无法撤销，也不保证修复根因。',
    okText: '批准并执行', okType: 'danger', cancelText: '取消', onOk: () => decide(true) })
}
</script>
<template>
  <section v-if="repair && (workflow || repair.options?.length)" class="repair-card" aria-label="修复申请">
    <template v-if="workflow">
      <header><strong>重启 {{ workflow.target_service }}</strong><span role="status">{{ statusLabel }}</span></header>
      <p class="repair-impact">{{ workflow.proposed_action?.impact }}</p>
      <details><summary>操作详情 · #{{ workflow.id }}</summary>
        <p>执行目标：{{ workflow.target_resource }} · {{ workflow.execution_mode === 'local' ? '平台本机' : '远程采集器' }}</p>
        <p>审批期限：{{ workflow.proposed_action?.execution_policy?.expires_at ? new Date(workflow.proposed_action.execution_policy.expires_at).toLocaleString() : '15分钟' }}</p>
        <p>验证：{{ workflow.proposed_action?.verification }}</p>
        <p v-if="repair.source_report_id">关联诊断 #{{ repair.source_report_id }}</p>
        <template v-if="workflow.execution">
          <p>操作编号：{{ workflow.execution.operation_id }}</p>
          <p>绑定执行方：{{ workflow.execution.collector_id ? `采集器 #${workflow.execution.collector_id}` : '平台本机' }}</p>
          <p>派发期限：{{ new Date(workflow.execution.expires_at).toLocaleString() }}</p>
          <p>开始派发：{{ workflow.execution.sent_at ? new Date(workflow.execution.sent_at).toLocaleString() : '尚未开始' }}</p>
          <pre>{{ workflow.execution.detail }}</pre>
          <p v-if="workflow.execution.verification">回查：{{ workflow.execution.verification }}</p>
          <p v-for="(event,i) in workflow.execution.timeline || []" :key="i">{{ new Date(event.at).toLocaleString() }} · {{ executionLabels[event.phase] || event.phase }}</p>
        </template>
      </details>
      <div class="repair-actions">
        <template v-if="workflow.status === 'pending'">
          <a-button size="small" danger type="primary" :disabled="busy || !canApprove" @click="confirm">批准执行</a-button>
          <a-button size="small" :disabled="busy || !canApprove" @click="decide(false)">拒绝</a-button>
          <small>需要 OPS 审批及该系统重启权限</small>
        </template>
        <a-button size="small" :loading="busy" @click="refresh">刷新状态</a-button>
      </div>
      <p v-if="workflow.status === 'unknown'" class="repair-impact">操作可能已经发生，请人工核实；不会自动重试。</p>
      <UnknownRestartResolution v-if="workflow.status==='unknown' && canApprove" :workflow="workflow" @updated="emit('updated',$event)" />
      <pre v-if="workflow.execution_result && workflow.status !== 'pending' && !workflow.execution">{{ workflow.execution_result }}</pre>
    </template>
    <template v-else-if="repair.options?.length">
      <p>选择服务仅生成待审批申请：</p>
      <div class="repair-actions"><a-button v-for="name in repair.options" :key="name" size="small" @click="emit('target', name)">申请重启 {{ name }}</a-button></div>
    </template>
  </section>
</template>
<style scoped>
.repair-card { margin: 12px 0; padding: 14px; border: 1px solid var(--border-color, #d9e0e8); border-radius: 10px; color: inherit; overflow-wrap: anywhere; }
header, .repair-actions { display: flex; align-items: center; flex-wrap: wrap; gap: 10px; } header { justify-content: space-between; } header span, small { color: #677282; font-size: 12px; }
p { margin: 8px 0; } .repair-impact { color: #9a5b12; font-size: 13px; } details { font-size: 12px; margin: 10px 0; } summary { cursor: pointer; } pre { white-space: pre-wrap; font: inherit; font-size: 13px; margin-bottom: 0; }
</style>
