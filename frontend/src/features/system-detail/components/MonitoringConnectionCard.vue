<script setup>
import { computed, onMounted, reactive, ref } from 'vue'
import { message } from 'ant-design-vue'
import api from '../../../api'
import { useAuthStore } from '../../../stores/auth'
const props = defineProps({ systemId: { type:String, required:true } })
const emit = defineEmits(['connected','view'])
const auth = useAuthStore()
const canManage = computed(() => auth.user?.role === 'owner')
const base = computed(() => `/systems/${props.systemId}/prometheus-connection`)
const form = reactive({base_url:'',auth_type:'none',username:'',password:'',token:'',ca_pem:''})
const saved = ref({}), editing = ref(true), loading = ref(false), error = ref(''), selected = ref([]), choosing = ref(false)
const choices = computed(() => (saved.value.targets || []).map(row => ({...row,value:JSON.stringify(row.labels)})))
const statusLabel = computed(() => saved.value.ready ? '已连接' : saved.value.tested ? '请选择监控对象' : saved.value.configured ? '待测试' : '未连接')
const requestText = '请提供：\n1. 运维平台64服务器能访问的 Prometheus 完整地址，包含端口和路径前缀。\n2. 认证方式：无需认证、用户名密码，或访问Token。\n3. 若为自签名HTTPS，提供CA证书。\n4. 确认已允许平台服务器通过内网、VPN或已开放接口访问。\n无需部署采集器。凭据可直接填写到平台认证设置。'
function apply(data) {
  saved.value = data; choosing.value = false
  Object.assign(form,{base_url:data.base_url || '',auth_type:data.auth_type || 'none',username:data.username || '',password:'',token:'',ca_pem:data.ca_pem || ''})
  editing.value = !data.configured
  selected.value = (data.selected_targets || []).map(target => JSON.stringify(target))
}
function dirty() { editing.value = true; error.value = '' }
async function load() {
  loading.value = true
  try { const {data} = await api.get(base.value); apply(data) }
  catch { error.value = '配置暂时无法读取，请刷新页面重试。' }
  finally { loading.value = false }
}
async function test() {
  if (loading.value) return
  if (!form.base_url.trim()) return message.warning('请先填写 Prometheus 地址')
  loading.value = true; error.value = ''
  try {
    if (editing.value || !saved.value.configured) {
      const payload = {base_url:form.base_url.trim(),auth_type:form.auth_type,username:form.username.trim(),ca_pem:form.ca_pem}
      if (form.password) payload.password = form.password
      if (form.token) payload.token = form.token
      const {data} = await api.put(base.value,payload); apply(data); emit('connected',data)
    }
    const {data} = await api.post(base.value+'/test',null,{timeout:30000}); apply(data); emit('connected',data)
    if (!data.ok) { error.value = data.detail; return }
    choosing.value = true
    if (!selected.value.length && choices.value.length <= 50) selected.value = choices.value.map(row => row.value)
    if (!choices.value.length) error.value = '接口连接成功，但没有发现监控目标。请对方确认已经配置指标采集。'
    else message.success('连接成功，请确认下方监控对象')
  } catch(e) { error.value = typeof e.response?.data?.detail === 'string' ? e.response.data.detail : '测试未完成，请核对地址和网络后重试。' }
  finally { loading.value = false }
}
async function connect() {
  if (loading.value) return
  if (!selected.value.length || selected.value.length > 50) return message.warning('请选择1～50个监控对象')
  loading.value = true; error.value = ''
  try {
    const {data} = await api.post(base.value+'/connect',{targets:selected.value.map(value => JSON.parse(value))})
    apply(data); emit('connected',data); message.success('已接入，可以查看监控数据了')
  } catch(e) { error.value = e.response?.data?.detail || '接入未完成，请重新测试连接。' }
  finally { loading.value = false }
}
async function disconnect() {
  loading.value = true
  try { const {data} = await api.delete(base.value); apply(data); emit('connected',data) }
  catch(e) { error.value = e.response?.data?.detail || '断开失败，请重试。' }
  finally { loading.value = false }
}
async function copyRequest() {
  try { await navigator.clipboard.writeText(requestText); message.success('已复制，可以发给对方') }
  catch { message.info('可手动复制下面的说明。') }
}
onMounted(load)
</script>
<template>
  <a-card class="panel-card monitoring-connection" title="监控连接 · Prometheus">
    <template #extra><a-tag :color="saved.ready ? 'success' : 'default'">{{ statusLabel }}</a-tag></template>
    <p class="intro">连接对方已有的 Prometheus，读取主机和各组件的监控数据，无需安装采集器。</p>
    <div class="steps"><span :class="{done:saved.configured}">1 填写地址</span><span :class="{done:saved.tested}">2 测试连接</span><span :class="{done:saved.ready}">3 接入监控</span></div>
    <a-alert v-if="error" class="notice" type="warning" :message="error" show-icon />
    <div v-if="saved.ready && !editing" class="connected-summary"><div><strong>监控连接已就绪</strong><p>{{ saved.base_url }}</p><small>已接入 {{ saved.selected_targets?.length }} 个对象 · 平台直接查询</small></div><a-button type="primary" @click="emit('view')">查看监控</a-button></div>
    <a-space v-if="saved.ready && !editing && canManage" wrap><a-button @click="editing = true">修改连接</a-button><a-button :loading="loading" @click="test">重新测试 / 调整对象</a-button><a-popconfirm title="断开此监控连接？" @confirm="disconnect"><a-button type="text" danger>断开连接</a-button></a-popconfirm></a-space>
    <a-form v-if="canManage && (!saved.ready || editing)" :model="form" layout="vertical" @finish="test">
      <a-form-item label="Prometheus 地址" required extra="请填写64服务器能访问的完整地址，保留端口和路径前缀；不要填写 localhost。"><a-input v-model:value="form.base_url" size="large" placeholder="例如 https://monitor.example.com/prometheus" :disabled="loading" @change="dirty" /></a-form-item>
      <a-form-item label="认证方式"><a-radio-group v-model:value="form.auth_type" :disabled="loading" @change="dirty"><a-radio-button value="none">无需认证</a-radio-button><a-radio-button value="basic">用户名和密码</a-radio-button><a-radio-button value="bearer">访问 Token</a-radio-button></a-radio-group></a-form-item>
      <div v-if="form.auth_type === 'basic'" class="auth-fields"><a-form-item label="用户名" required><a-input v-model:value="form.username" autocomplete="off" :disabled="loading" @change="dirty" /></a-form-item><a-form-item label="密码" required><a-input-password v-model:value="form.password" autocomplete="new-password" :disabled="loading" :placeholder="saved.has_password ? '同一地址修改时留空保留原密码' : '填写访问密码'" @change="dirty" /></a-form-item></div>
      <a-form-item v-if="form.auth_type === 'bearer'" label="访问 Token" required><a-input-password v-model:value="form.token" autocomplete="new-password" :disabled="loading" :placeholder="saved.has_token ? '同一地址修改时留空保留原Token' : '粘贴Token，不需要Bearer前缀'" @change="dirty" /></a-form-item>
      <details><summary>HTTPS 证书设置（可选）</summary><a-form-item label="对方的 CA 证书" extra="自签名或内部CA的HTTPS接口才需要；普通HTTPS留空。"><a-textarea v-model:value="form.ca_pem" :rows="4" :disabled="loading" placeholder="-----BEGIN CERTIFICATE-----" @change="dirty" /></a-form-item></details>
      <a-space class="form-actions"><a-button type="primary" html-type="submit" :loading="loading">测试连接</a-button><a-button v-if="saved.ready" @click="load">取消修改</a-button></a-space>
    </a-form>
    <p v-if="!canManage && !saved.ready" class="muted">请联系本组织管理员配置监控连接。</p>
    <section v-if="saved.tested && !editing && choices.length && canManage && (!saved.ready || choosing)" class="targets"><strong>发现 {{ saved.total_targets }} 个监控对象</strong><p class="muted">选择属于当前系统的对象，再完成接入。采集状态不等同于业务健康。</p><p v-if="saved.truncated" class="muted">当前展示前100个对象，请选择本系统需要的范围。</p><div class="selection"><a-button type="link" :disabled="choices.length > 50" @click="selected = choices.map(row => row.value)">全选</a-button><a-button type="link" @click="selected = []">清空</a-button><span>已选 {{ selected.length }} 个</span></div><a-checkbox-group v-model:value="selected" class="target-list"><label v-for="row in choices" :key="row.value" class="target-row"><a-checkbox :value="row.value" /><span><strong>{{ row.labels.job }}</strong><small>{{ row.labels.instance }}</small></span><a-tag :color="row.health === 'up' ? 'success' : row.health === 'down' ? 'error' : 'default'">{{ row.health === 'up' ? '采集正常' : row.health === 'down' ? '采集失败' : '待确认' }}</a-tag></label></a-checkbox-group><a-button type="primary" class="form-actions" :disabled="!selected.length || selected.length > 50" :loading="loading" @click="connect">接入所选 {{ selected.length }} 个对象</a-button></section>
    <details class="handoff"><summary>不知道地址？查看需要对方提供的信息</summary><pre>{{ requestText }}</pre><a-button size="small" @click="copyRequest">复制给对方</a-button></details>
  </a-card>
</template>
<style scoped>
.intro,.muted {color:var(--text-secondary,#64748b);line-height:1.7}.muted,small {font-size:12px;color:var(--text-secondary,#64748b)}.steps {display:flex;flex-wrap:wrap;gap:8px;margin:16px 0 24px}.steps span {padding:6px 12px;border-radius:20px;background:var(--body-bg,#f1f5f9);font-size:12px;color:var(--text-secondary,#64748b)}.steps .done {color:var(--primary,#55788a);background:color-mix(in srgb,var(--primary,#55788a) 12%,transparent)}.notice {margin-bottom:16px}.auth-fields {display:grid;grid-template-columns:1fr 1fr;gap:16px}details {margin:12px 0}summary {cursor:pointer;color:var(--primary,#55788a)}details .ant-form-item {margin-top:12px}.form-actions {margin-top:16px}.connected-summary {display:flex;justify-content:space-between;align-items:center;flex-wrap:wrap;gap:16px;padding:20px;border-radius:12px;background:var(--body-bg,#f8fafc);margin-bottom:16px}.connected-summary p {margin:6px 0;overflow-wrap:anywhere}.targets {margin-top:24px;padding-top:20px;border-top:1px solid var(--border-color,#e2e8f0)}.selection {display:flex;align-items:center;font-size:12px}.target-list {width:100%;display:flex;flex-direction:column;max-height:300px;overflow:auto;border:1px solid var(--border-color,#e2e8f0);border-radius:10px}.target-row {display:flex;gap:12px;align-items:center;padding:12px;border-bottom:1px solid var(--border-color,#e2e8f0);cursor:pointer}.target-row>span {flex:1;min-width:0}.target-row strong,.target-row small {display:block;overflow-wrap:anywhere}.target-row small {margin-top:3px}.handoff {margin-top:24px;padding-top:16px;border-top:1px solid var(--border-color,#e2e8f0)}pre {white-space:pre-wrap;font:inherit;font-size:12px;line-height:1.8}@media(max-width:600px){.auth-fields{grid-template-columns:1fr;gap:0}}
</style>
