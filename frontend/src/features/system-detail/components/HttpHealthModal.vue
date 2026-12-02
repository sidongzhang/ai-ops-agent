<script setup>
import { reactive, ref, watch } from 'vue'
import { message } from 'ant-design-vue'
import api from '../../../api'
import HttpHealthFields from '../../services/HttpHealthFields.vue'
import { buildHttpHealthRule, createHttpHealthDraft } from '../../services/httpHealth'

const props = defineProps({ open: Boolean, systemId: [String, Number], service: Object })
const emit = defineEmits(['update:open', 'saved'])
const draft = reactive(createHttpHealthDraft())
const url = ref('')
const busy = ref(false)
watch(() => props.open, (open) => {
  if (!open) return
  const config = props.service?.config || {}
  Object.assign(draft, createHttpHealthDraft(config))
  url.value = config.health_url || config.url || ''
})
async function save() {
  busy.value = true
  try {
    const config = { health_url: url.value.trim(), ...buildHttpHealthRule(draft) }
    await api.put(`/systems/${props.systemId}/services/${props.service.id}/http-health`, { config })
    message.success('HTTP规则已保存；下次检查生效，未主动发送通知')
    emit('saved')
    emit('update:open', false)
  } catch (error) {
    const detail = error?.response?.data?.detail
    message.error(typeof detail === 'string' ? detail : (detail?.[0]?.msg || error.message || '保存失败'))
  } finally { busy.value = false }
}
</script>

<template>
  <a-modal :open="open" :title="`HTTP健康规则 · ${service?.name || ''}`" :confirm-loading="busy" ok-text="保存规则" @ok="save" @cancel="emit('update:open', false)">
    <p>仅修改健康检查，不修改重启目标或连接凭据。已启用服务保持监控，下次检查按新规则执行，原有告警策略可能发送通知；草稿需重新测试。</p>
    <label>健康检查 URL（从采集器所在网络访问）</label>
    <a-input v-model:value="url" placeholder="https://example.com/health" style="margin-top:8px" />
    <HttpHealthFields :draft="draft" @update:draft="Object.assign(draft, $event)" />
  </a-modal>
</template>
