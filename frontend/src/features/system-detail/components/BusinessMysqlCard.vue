<script setup>
import { computed, reactive, ref, watch } from 'vue'
import { message } from 'ant-design-vue'
import api from '../../../api'
import { useAuthStore } from '../../../stores/auth'

const props = defineProps({ systemId: { type: String, required: true } })
const emit = defineEmits(['diagnose', 'status-change'])
const auth = useAuthStore()
const canManage = computed(() => auth.user?.role === 'owner')
const canQuery = computed(() => ['owner', 'operator'].includes(auth.user?.role))
const saved = ref({ configured: false, ready: false })
const editing = ref(false)
const busy = ref(false)
const loading = ref(false)
const loadFailed = ref(false)
const tables = ref(null)
const form = reactive({ jdbc_url: '', username: '', password: '', enabled: true, tls_enabled: true,
  ca_pem: '', client_cert_pem: '', client_private_key: '', clear_client_certificate: false })

function resetForm() {
  const data = saved.value
  Object.assign(form, { jdbc_url: data.jdbc_url || '', username: data.username || '', password: '',
    enabled: data.enabled ?? true, tls_enabled: data.tls_enabled ?? true, ca_pem: data.ca_pem || '',
    client_cert_pem: data.client_cert_pem || '', client_private_key: '', clear_client_certificate: false })
}

async function load() {
  const id = props.systemId
  loading.value = true
  loadFailed.value = false
  tables.value = null
  try {
    const { data } = await api.get(`/systems/${id}/business-mysql`)
    if (id !== props.systemId) return
    saved.value = data
    emit('status-change', data)
    resetForm()
    editing.value = !data.configured
  } catch {
    if (id === props.systemId) loadFailed.value = true
  } finally { if (id === props.systemId) loading.value = false }
}
watch(() => props.systemId, load, { immediate: true })

function payload() {
  const data = { ...form, jdbc_url: form.jdbc_url.trim(), username: form.username.trim() }
  if (!data.password) delete data.password
  if (!data.client_private_key) delete data.client_private_key
  return data
}

async function testConnection(saveFirst = false) {
  const id = props.systemId
  if (saveFirst && (!form.jdbc_url.trim() || !form.username.trim() || (!form.password && !saved.value.has_password))) {
    return message.warning('请填写连接地址、只读账号和密码')
  }
  busy.value = true
  tables.value = null
  try {
    if (saveFirst) {
      const { data } = await api.put(`/systems/${id}/business-mysql`, payload())
      if (id !== props.systemId) return
      saved.value = data
      emit('status-change', data)
      form.password = ''
      form.client_private_key = ''
    }
    const { data } = await api.post(`/systems/${id}/business-mysql/test`)
    if (id !== props.systemId) return
    message[data.ok ? 'success' : 'error'](data.detail)
    await load()
    if (!data.ok) editing.value = canManage.value
  } catch (error) {
    if (id === props.systemId) message.error(typeof error?.response?.data?.detail === 'string' ? error.response.data.detail : '连接操作失败，请核对配置后重试')
  } finally { if (id === props.systemId) busy.value = false }
}

async function readTables(offset = 0) {
  const id = props.systemId
  busy.value = true
  try {
    const { data } = await api.post(`/systems/${id}/business-mysql/query`, { operation: 'tables', offset })
    if (id === props.systemId) tables.value = data
  } catch (error) { message.error(error?.response?.data?.detail || '读取表目录失败，请核对账号权限') }
  finally { if (id === props.systemId) busy.value = false }
}

async function remove() {
  busy.value = true
  try {
    await api.delete(`/systems/${props.systemId}/business-mysql`)
    await load()
    message.success('数据库连接已移除')
  } catch (error) { message.error(error?.response?.data?.detail || '移除失败') }
  finally { busy.value = false }
}
</script>

<template>
  <a-card class="panel-card database-card" title="数据库连接 · MySQL" :loading="loading">
    <template #extra>
      <a-tag v-if="saved.ready" color="success">可查询</a-tag>
      <a-tag v-else-if="saved.configured && !saved.enabled">已停用</a-tag>
      <a-tag v-else-if="saved.last_test?.ok === false" color="error">连接失败</a-tag>
      <a-tag v-else>{{ saved.configured ? '待测试' : '未配置' }}</a-tag>
    </template>
    <p class="description">为当前系统添加 MySQL 连接，测试通过后即可在 AI 诊断中直接询问业务数据。</p>
    <a-alert v-if="loadFailed" type="error" message="数据库连接配置加载失败，请重试。" show-icon>
      <template #action><a-button size="small" @click="load">重新加载</a-button></template>
    </a-alert>
    <template v-else>
      <a-alert v-if="saved.last_test" :type="saved.last_test.ok ? 'success' : 'error'" show-icon
        :message="saved.last_test.detail" class="test-result">
        <template #description>
          {{ saved.last_test.tested_at ? new Date(saved.last_test.tested_at).toLocaleString() : '' }}
          <span v-if="saved.last_test.server_version"> · MySQL {{ saved.last_test.server_version }}</span>
        </template>
      </a-alert>
      <a-form v-if="editing && canManage" layout="vertical" :disabled="busy" class="connection-form">
        <a-form-item label="连接地址" required>
          <a-input v-model:value="form.jdbc_url" placeholder="jdbc:mysql://数据库主机:3306/业务库" autocomplete="off" />
          <div class="field-hint">请填写平台后端能够访问的地址；Docker 内部名称不能直接当作跨服务器地址。</div>
        </a-form-item>
        <div class="credentials-row">
          <a-form-item label="只读账号" required><a-input v-model:value="form.username" placeholder="数据库只读账号" autocomplete="off" /></a-form-item>
          <a-form-item label="密码" :required="!saved.has_password">
            <a-input-password v-model:value="form.password" :placeholder="saved.has_password ? '已保存，留空保持原密码' : '数据库密码'" autocomplete="new-password" />
          </a-form-item>
        </div>
        <a-form-item><a-checkbox v-model:checked="form.tls_enabled">使用 TLS 加密连接（验证服务器证书）</a-checkbox></a-form-item>
        <details v-if="form.tls_enabled" class="certificate-settings">
          <summary>证书设置（按需填写）</summary>
          <p class="field-hint">使用平台信任的证书时可留空。自签名或内部 CA 请粘贴 CA 证书；连接主机名须匹配服务器证书。</p>
          <a-form-item label="CA 证书（PEM）"><a-textarea v-model:value="form.ca_pem" :rows="4" placeholder="-----BEGIN CERTIFICATE-----" /></a-form-item>
          <details>
            <summary>客户端证书（仅双向 TLS 需要）</summary>
            <a-form-item label="客户端证书"><a-textarea v-model:value="form.client_cert_pem" :rows="3" /></a-form-item>
            <a-form-item label="客户端私钥"><a-textarea v-model:value="form.client_private_key" :rows="3" :placeholder="saved.has_client_private_key ? '已保存，留空保持原私钥' : '仅双向 TLS 需要'" autocomplete="off" /></a-form-item>
            <a-checkbox v-if="saved.has_client_private_key" v-model:checked="form.clear_client_certificate">移除已保存的客户端证书和私钥</a-checkbox>
          </details>
        </details>
        <a-form-item><a-checkbox v-model:checked="form.enabled">测试通过后允许 Agent 只读查询</a-checkbox></a-form-item>
        <a-space wrap>
          <a-button type="primary" :loading="busy" @click="testConnection(true)">保存并测试连接</a-button>
          <a-button v-if="saved.configured" :disabled="busy" @click="resetForm(); editing = false">取消修改</a-button>
        </a-space>
      </a-form>
      <div v-else-if="saved.configured" class="saved-connection">
        <p class="connection-address">{{ saved.jdbc_url }}</p>
        <p class="description">账号：{{ saved.username }} · {{ saved.tls_enabled ? 'TLS 加密' : '未启用 TLS' }} · 平台直接查询</p>
        <a-space wrap>
          <a-button v-if="canManage" :disabled="busy" @click="editing = true; tables = null">修改连接</a-button>
          <a-button v-if="canQuery" :loading="busy" @click="testConnection(false)">测试连接</a-button>
          <a-button v-if="canQuery && saved.ready" :loading="busy" @click="readTables()">查看数据表</a-button>
          <a-button v-if="saved.ready" type="primary" @click="emit('diagnose')">去 AI 诊断提问</a-button>
          <a-popconfirm v-if="canManage" title="移除此系统保存的数据库连接？不会删除对方数据库。" @confirm="remove">
            <a-button danger :disabled="busy">移除连接</a-button>
          </a-popconfirm>
        </a-space>
      </div>
      <p v-else-if="!canManage" class="description">请联系组织 owner 为此系统添加数据库连接。</p>
      <div v-if="tables" class="tables-preview">
        <p>已读取 {{ tables.database }} 的 {{ tables.returned_count }} 条表目录{{ tables.truncated ? '（部分结果）' : '' }}。</p>
        <ul><li v-for="row in tables.rows" :key="row.table_name"><strong>{{ row.comment || row.table_name }}</strong><span v-if="row.comment"> · {{ row.table_name }}</span></li></ul>
        <a-button v-if="tables.next_offset != null" :loading="busy" @click="readTables(tables.next_offset)">查看下一页</a-button>
        <p class="field-hint">现在可以问“最近有哪些业务记录？”；Agent 会先核对表结构，再按问题查询。</p>
      </div>
      <p class="footer-hint">密码加密保存，Agent 不接触连接凭据。查询仅限当前业务库；配置修改后须重新测试。</p>
    </template>
  </a-card>
</template>

<style scoped>
.description, .field-hint, .footer-hint { color: var(--text-secondary, #64748b); }
.description { margin: 0 0 16px; line-height: 1.7; }
.field-hint { font-size: 12px; margin-top: 6px; line-height: 1.7; }
.footer-hint { font-size: 12px; margin: 20px 0 0; }
.test-result { margin-bottom: 20px; }
.connection-form { max-width: 800px; }
.credentials-row { display: grid; grid-template-columns: 1fr 1fr; gap: 20px; }
.certificate-settings { margin-bottom: 20px; }
summary { cursor: pointer; margin-bottom: 12px; }
.connection-address { overflow-wrap: anywhere; font-weight: 600; }
.tables-preview { margin-top: 24px; padding-top: 16px; border-top: 1px solid var(--border-color, #e5e7eb); }
.tables-preview ul { max-height: 280px; overflow-y: auto; padding-left: 20px; }
.tables-preview li { margin: 8px 0; overflow-wrap: anywhere; }
.tables-preview li span { color: var(--text-secondary, #64748b); }
@media (max-width: 640px) { .credentials-row { grid-template-columns: 1fr; gap: 0; } }
</style>
