<script setup>
import { computed } from 'vue'
import { useAuthStore } from '../../../stores/auth'

const props = defineProps({
  services: { type: Array, default: () => [] },
  systemLocal: Boolean,
  collectorOnline: Boolean,
  testing: Boolean,
})
const emit = defineEmits(['add', 'manage', 'test', 'enable', 'view'])
const auth = useAuthStore()
const canManage = computed(() => ['owner', 'operator'].includes(auth.user?.role))
const sources = computed(() => props.services.filter(service => {
  const config = service.config || {}
  return service.connector === 'prometheus' || /prometheus/i.test(service.name || '') || Number(config.port) === 9090
}))

function address(source) {
  const config = source.config || {}
  const value = config.url || config.health_url || (config.host ? `http://${config.host}:${config.port || 9090}` : '')
  try {
    const url = new URL(value)
    return `${url.protocol}//${url.host}${url.pathname.replace(/\/$/, '')}`
  } catch { return '尚未填写有效地址' }
}
</script>

<template>
  <a-card class="panel-card monitoring-connection" title="监控连接 · Prometheus">
    <template #extra><a-tag>{{ sources.length ? '已登记来源' : '未配置' }}</a-tag></template>
    <p class="description">用于查看主机、前端、后端、MySQL、消息队列等组件的运行指标和趋势。</p>
    <template v-if="sources.length">
      <div v-for="source in sources" :key="source.id" class="source-row">
        <div class="source-content">
          <strong>{{ source.name }}</strong>
          <p class="source-address">{{ address(source) }}</p>
          <p class="source-meta">
            {{ systemLocal ? '当前方式：平台读取' : '当前方式：采集器转发' }}
            <span v-if="!systemLocal"> · {{ collectorOnline ? '采集器在线' : '采集器未在线' }}</span>
          </p>
        </div>
        <a-tag :color="source.probe_status === 'failed' ? 'error' : 'default'">
          {{ source.probe_status === 'failed' ? '最近测试失败' : source.enabled ? '已启用' : '待测试启用' }}
        </a-tag>
        <a-space wrap>
          <a-button v-if="canManage" :loading="testing" @click="emit('test', source)">测试连接</a-button>
          <a-button v-if="canManage && !source.enabled && source.probe_status === 'passed'" @click="emit('enable', source)">启用监控</a-button>
          <a-button type="primary" @click="emit('view')">查看监控</a-button>
        </a-space>
      </div>
      <a-button v-if="canManage" type="link" class="manage-link" @click="emit('manage')">管理现有来源</a-button>
      <p v-if="!systemLocal" class="field-hint">当前已保存来源沿用采集器通道；此处测试不会自动切换为平台直连。</p>
    </template>
    <div v-else class="empty-source">
      <p>还没有监控来源。添加 Prometheus 后，再选择本系统需要查看的监控目标。</p>
      <a-button v-if="canManage" type="primary" @click="emit('add')">添加 Prometheus 来源</a-button>
      <span v-else>请联系管理员添加监控来源。</span>
    </div>
    <p class="field-hint">运行指标来自 Prometheus；查询业务表、任务明细等内容，请使用下面的数据库连接。</p>
  </a-card>
</template>

<style scoped>
.description { margin: 0 0 16px; color: var(--text-secondary, #64748b); line-height: 1.7; }
.source-row { display: flex; gap: 16px; align-items: center; flex-wrap: wrap; padding: 16px 0; border-top: 1px solid var(--border-color, #e5e7eb); }
.source-content { flex: 1; min-width: 220px; }
.source-address { margin: 6px 0; overflow-wrap: anywhere; }
.source-meta, .field-hint { font-size: 12px; color: var(--text-secondary, #64748b); line-height: 1.7; }
.source-meta { margin: 0; }
.field-hint { margin: 16px 0 0; }
.manage-link { padding-left: 0; }
.empty-source { padding: 20px; border-radius: 12px; background: var(--bg-color, #f7f9fb); }
.empty-source p { margin: 0 0 16px; }
</style>
