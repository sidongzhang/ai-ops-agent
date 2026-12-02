<script setup>
import { computed, onMounted, ref } from 'vue'
import { message } from 'ant-design-vue'
import api from '../../../api'
const props = defineProps({ systemId: { type: String, required: true }, restartCapability: Object })
const state = ref({ grants: [], services: [], actions: [], can_manage: false })
const users = ref([])
const busy = ref(false)
const selectedUser = ref()
const selectedTarget = ref('*')
const selectedAction = ref('restart_container')
const labels = { restart_container: '重启容器', restart_systemd: '重启 systemd', run_redis_command: '受控 Redis 运维命令' }
const targets = computed(() => [{ value: '*', label: '整个系统（明确授予所有已登记目标）' }, ...state.value.services.map((s, i) => ({ value: String(i), label: `${s.service} · ${s.resource}` }))])
async function load() {
  busy.value = true
  try { const [{ data }, members] = await Promise.all([api.get(`/systems/${props.systemId}/operation-grants`), api.get('/auth/users')]); state.value = data; users.value = members.data }
  catch (e) { message.error(e.response?.data?.detail || '授权加载失败') }
  finally { busy.value = false }
}
async function save(grants) {
  busy.value = true
  try { const { data } = await api.put(`/systems/${props.systemId}/operation-grants`, { grants }); state.value = data; message.success('运维授权已更新') }
  catch (e) { message.error(e.response?.data?.detail || '授权保存失败') }
  finally { busy.value = false }
}
function add() {
  if (!selectedUser.value) return message.warning('请选择用户')
  const target = selectedTarget.value === '*' ? { service: '*', resource: '*' } : state.value.services[Number(selectedTarget.value)]
  save([...state.value.grants, { user_id: selectedUser.value, ...target, action_type: selectedAction.value }])
}
onMounted(load)
</script>
<template>
  <section class="operation-grants">
    <h3>运维操作授权</h3><p>管理资格不自动获得执行权限。每次操作都需当前用户输入登录密码确认。</p>
    <div v-if="state.can_manage" class="grant-editor">
      <a-select v-model:value="selectedUser" placeholder="授权用户" :options="users.map(u => ({ value: u.id, label: u.email }))" />
      <a-select v-model:value="selectedTarget" :options="targets" />
      <a-select v-model:value="selectedAction" :options="state.actions.map(a => ({ value: a, label: labels[a] || a }))" />
      <a-button :loading="busy" @click="add">添加授权</a-button>
    </div>
    <p v-if="!state.grants.length">暂无明确授权。管理员可在上方授予权限。</p>
    <div v-for="(grant, i) in state.grants" :key="i" class="grant-row">
      <span>{{ users.find(u => u.id === grant.user_id)?.email || grant.user_id }} · {{ grant.service === '*' ? '整个系统' : grant.service }} · {{ grant.resource }} · {{ labels[grant.action_type] || grant.action_type }}</span>
      <a-button v-if="state.can_manage" size="small" danger :disabled="busy" @click="save(state.grants.filter((_, index) => index !== i))">撤销</a-button>
    </div>
  </section>
</template>
<style scoped>
.operation-grants p { color: var(--text-secondary, #667085); font-size: 13px; }
.grant-editor,.grant-row { display:flex; gap:10px; flex-wrap:wrap; align-items:center; margin:12px 0; }
.grant-editor :deep(.ant-select) { min-width:180px; flex:1; }
.grant-row { justify-content:space-between; }
</style>
