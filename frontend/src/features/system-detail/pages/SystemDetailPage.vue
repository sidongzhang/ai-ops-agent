<script setup>
import { confirmOperation } from '../../diagnostics/confirmOperation'
import { computed, defineAsyncComponent, nextTick, onMounted, ref } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import { Modal, message } from 'ant-design-vue'
import api from '../../../api'
import ReportMessagePreview from '../components/ReportMessagePreview.vue'
import ExternalReportsCard from '../components/ExternalReportsCard.vue'
import PrometheusAccessCard from '../components/PrometheusAccessCard.vue'
import BusinessMysqlCard from '../components/BusinessMysqlCard.vue'
import MonitoringConnectionCard from '../components/MonitoringConnectionCard.vue'
import DirectPrometheusMonitor from '../components/DirectPrometheusMonitor.vue'
const AddServiceModal = defineAsyncComponent(() => import('../components').then((module) => module.AddServiceModal))
const DiagnosticTemplatesCard = defineAsyncComponent(() => import('../components').then((module) => module.DiagnosticTemplatesCard))
const MetricsTab = defineAsyncComponent(() => import('../components').then((module) => module.MetricsTab))
const NotifyConfigCard = defineAsyncComponent(() => import('../components').then((module) => module.NotifyConfigCard))
const ServicesConfigCard = defineAsyncComponent(() => import('../components').then((module) => module.ServicesConfigCard))
const SystemTokensCard = defineAsyncComponent(() => import('../components').then((module) => module.SystemTokensCard))
const CollectorDownloadCard = defineAsyncComponent(() => import('../components').then((module) => module.CollectorDownloadCard))
const MonitoringConfigCard = defineAsyncComponent(() => import('../components').then((module) => module.MonitoringConfigCard))
const RemoteActionsCard = defineAsyncComponent(() => import('../components').then((module) => module.RemoteActionsCard))
const RestartPolicyCard = defineAsyncComponent(() => import('../components').then((module) => module.RestartPolicyCard))
const ServiceLogsCard = defineAsyncComponent(() => import('../components').then((module) => module.ServiceLogsCard))
const KnowledgeBaseCard = defineAsyncComponent(() => import('../components').then((module) => module.KnowledgeBaseCard))
const AuditLogList = defineAsyncComponent(() => import('../../../components/AuditLogList.vue'))
const DiagnosisPanel = defineAsyncComponent(() => import('../../diagnostics').then((module) => module.DiagnosisPanel))
import { useMetricsPolling } from '../../monitoring'
import { useNotifyConfig } from '../../notifications'
import { SERVICE_COLORS } from '../../services'

const addSvcOpen = ref(false)
const addSvcPreset = ref('nginx')
const connectionTestingId = ref(null)
const diagnosisDraftQuestion = ref('')
const serviceActionLoading = ref({
  enable: null,
  restart: null,
})

function openAddSvc(preset = 'nginx') {
  addSvcPreset.value = typeof preset === 'string' ? preset : 'nginx'
  addSvcOpen.value = true
}

function openDiagnoseWithQuestion(question) {
  diagnosisDraftQuestion.value = question || ''
  activeTab.value = 'diagnose'
}

async function deleteService(svcId, svcName) {
  try {
    await api.delete(`/systems/${props.id}/services/${svcId}`)
    message.success(`已删除「${svcName}」`)
    await loadSystem()
  } catch (e) {
    message.error(e?.response?.data?.detail || '删除失败')
  }
}

async function testService(service) {
  connectionTestingId.value = service.id
  try {
    const { data } = await api.post(`/systems/${props.id}/services/${service.id}/test`)
    message[data.ok ? 'success' : 'error'](data.ok ? `「${service.name}」测试通过` : `测试未通过：${data.detail}`)
    await loadSystem()
  } catch (error) {
    message.error(error?.response?.data?.detail || '服务测试失败')
  } finally { connectionTestingId.value = null }
}

async function enableService(service) {
  serviceActionLoading.value.enable = service.id
  try {
    await api.post(`/systems/${props.id}/services/${service.id}/enable`)
    message.success(`服务「${service.name}」已启用监控`)
    await loadSystem()
  } catch (error) {
    message.error(error?.response?.data?.detail || '启用服务失败')
  } finally {
    serviceActionLoading.value.enable = null
  }
}

async function enableUnavailableService(service) {
  serviceActionLoading.value.enable = service.id
  try {
    await api.post(`/systems/${props.id}/services/${service.id}/enable-monitoring-unavailable`)
    message.warning(`已将「${service.name}」纳入监控；当前测试失败状态会持续告警，待服务恢复后重新测试。`)
    await loadSystem()
  } catch (error) {
    message.error(error?.response?.data?.detail || '纳入监控失败')
  } finally {
    serviceActionLoading.value.enable = null
  }
}

async function restartService(service) {
  const target = system.value?.restart_capability?.services?.find((item) => item.name === service.name)
  const targetText = target?.container || target?.systemd_unit || service.name
  Modal.confirm({
    title: `申请重启「${service.name}」？`,
    content: `为 ${targetText} 生成重启申请；本次不会执行，之后需输入当前账号密码确认。`,
    okText: '生成申请',
    cancelText: '取消',
    okButtonProps: { danger: true },
    async onOk() {
      serviceActionLoading.value.restart = service.id
      try {
        const { data } = await api.post(`/systems/${props.id}/services/restart`, {
          service: service.name,
        })
        message.success(data?.detail || `已生成重启申请`)
        if (data.workflow_id) {
          const result = await confirmOperation(props.id, data.workflow_id)
          if (result) message.info(result.execution_result || '操作状态已更新')
        }
        await Promise.all([loadSystem(), runHealth(), loadSystemAudit()])
      } catch (error) {
        message.error(error?.response?.data?.detail || '重启申请失败')
        throw error
      } finally {
        serviceActionLoading.value.restart = null
      }
    },
  })
}

const props = defineProps({ id: { type: String, required: true } })
const router = useRouter()
const route = useRoute()

const activeTab = ref('overview')
const connectionsSectionRef = ref(null)
const databaseSectionRef = ref(null)
const integrationSectionRef = ref(null)
const prometheusSectionRef = ref(null)
const advancedSettingsOpen = ref(false)
const databaseStatus = ref(null)
const servicesSectionRef = ref(null)
const collectorSectionRef = ref(null)
const monitoringSectionRef = ref(null)
const remoteActionsSectionRef = ref(null)

const system = ref(null)
const dailyReportEnabled = ref(false)
const dailyReportLoading = ref(false)
const health = ref(null)
const healthLoading = ref(false)
const systemMessages = ref([])
const messageActionId = ref(null)
const auditLogs = ref([])
const auditLoading = ref(false)
const systemMessageStatusText = {
  unread: '未读',
  read: '已读',
  acknowledged: '已确认',
}
const enabledServicesCount = computed(() => system.value?.services?.filter((service) => service.enabled).length || 0)
const registeredServices = computed(() => system.value?.services || [])
const hasRegisteredService = (matcher) => registeredServices.value.some((service) => matcher(service))
const hasHttpServices = computed(() => hasRegisteredService((service) => service.connector === 'http'))
const directPrometheus = computed(() => system.value?.collector_enabled === false || system.value?.infra?.prometheus_mode === 'platform' || system.value?.infra?.prometheus_connection?.mode === 'platform' || Boolean(system.value && !system.value.local && !system.value.collector_configured))
const hasPrometheusService = computed(() => Boolean(system.value?.infra?.prometheus_connection) || hasRegisteredService((service) => {
  const config = service.config || {}
  const name = String(service.name || '').toLowerCase()
  return service.connector === 'prometheus' || name.includes('prometheus') || Number(config.port) === 9090
}))
const hasRedisService = computed(() => hasRegisteredService((service) => {
  const config = service.config || {}
  const name = String(service.name || '').toLowerCase()
  return service.connector === 'tcp' && (name.includes('redis') || Number(config.port) === 6379)
}))
const hasKafkaService = computed(() => hasRegisteredService((service) => {
  const config = service.config || {}
  const name = String(service.name || '').toLowerCase()
  return service.connector === 'tcp' && (name.includes('kafka') || Number(config.port) === 9092)
}))
const hasMysqlService = computed(() => hasRegisteredService((service) => {
  const config = service.config || {}
  const name = String(service.name || '').toLowerCase()
  return service.connector === 'tcp' && (name.includes('mysql') || Number(config.port) === 3306)
}))
const hasRestartTargets = computed(() => (system.value?.restart_capability?.services || []).some((item) => item.restartable))
const hasRemoteOpsCapabilities = computed(() => !directPrometheus.value && (hasRestartTargets.value || hasRedisService.value || hasKafkaService.value))
const hasMetricsCapabilities = computed(() => (
  hasPrometheusService.value || hasRedisService.value || hasKafkaService.value || hasMysqlService.value || hasHttpServices.value
))
const hasAnyServices = computed(() => registeredServices.value.length > 0)
const databaseReady = computed(() => {
  if (databaseStatus.value !== null) return Boolean(databaseStatus.value.ready)
  const config = system.value?.infra?.database_connection || {}
  return Boolean(config.enabled && config.last_test?.ok && config.last_test.revision === config.revision)
})
const showCollectorCard = computed(() => !system.value?.local && !directPrometheus.value)
const notifyChannelsSummary = computed(() => {
  const channels = system.value?.notify?.channels || []
  if (!channels.length) return '仅站内'
  return channels.join(' / ')
})
const overviewSummaryCards = computed(() => {
  if (!system.value) return []
  return [
    {
      label: '服务总数',
      value: system.value.services.length,
      detail: enabledServicesCount.value ? `${enabledServicesCount.value} 个已启用监控` : '尚未启用监控',
    },
    {
      label: '当前状态',
      value: directPrometheus.value ? (system.value.infra?.prometheus_scope?.targets?.length ? '监控已接入' : '待配置连接') : system.value?.infra?.prometheus_only ? '由 Prometheus 监控' : health.value ? (health.value.healthy ? '全部正常' : '存在异常') : '待探活',
      detail: (directPrometheus.value || system.value?.infra?.prometheus_only) ? '在监控页查看各项指标' : health.value ? '来自最新健康探测结果' : '点击后会自动刷新',
    },
    {
      label: '巡检周期',
      value: system.value.monitoring?.enabled ? `${system.value.monitoring.interval_seconds}s` : '已暂停',
      detail: system.value.monitoring?.enabled ? '按系统独立周期执行' : '开启后开始定时巡检',
    },
    {
      label: '通知渠道',
      value: notifyChannelsSummary.value,
      detail: system.value.notify?.type === 'none' ? '仅站内消息' : '外部渠道已启用',
    },
  ]
})

const quickActions = computed(() => [
  { label: '数据连接', type: 'primary', action: () => focusConfigSection('connections') },
  ...((directPrometheus.value || system.value?.infra?.prometheus_only) ? [] : [{ label: '重新探活', type: 'default', action: runHealth }]),
  { label: '刷新消息', type: 'default', action: loadSystemMessages },
  { label: '知识库', type: 'primary', action: () => router.push(`/systems/${props.id}/knowledge`) },
])
const systemAccessTag = computed(() => {
  if (!system.value) return ''
  if (directPrometheus.value) return 'API 直连'
  if (system.value.local) return '平台托管'
  return system.value.restart_capability?.enabled ? '远程可控' : '远程接入'
})
const { metrics, metricsLoading } = useMetricsPolling(props.id, 30000, { enabled: () => Boolean(system.value?.local && !directPrometheus.value && activeTab.value === 'metrics') })

async function loadDailyReportConfig() {
  try {
    const { data } = await api.get(`/systems/${props.id}/daily-report`)
    dailyReportEnabled.value = Boolean(data.enabled)
  } catch {
    dailyReportEnabled.value = false
  }
}

async function updateDailyReport(enabled) {
  dailyReportLoading.value = true
  try {
    const { data } = await api.put(`/systems/${props.id}/daily-report`, { enabled })
    dailyReportEnabled.value = Boolean(data.enabled)
    message.success(enabled ? '已启用每日健康日报（每天 08:00）' : '已关闭每日健康日报')
  } catch (error) {
    message.error(error?.response?.data?.detail || '日报设置更新失败')
  } finally {
    dailyReportLoading.value = false
  }
}
const {
  notifyCfg,
  notifyEditingSecret,
  notifyLoading,
  notifySecretAlreadySet,
  notifyTestLoading,
  notifyTestResult,
  toggleNotifyChannel,
  saveNotify,
  startEditingNotifySecret,
  syncNotifyFromSystem,
  testNotify,
} = useNotifyConfig(props.id, loadSystem)

async function loadSystem() {
  try {
    const { data } = await api.get(`/systems/${props.id}`)
    system.value = data
    syncNotifyFromSystem(data)
    loadDailyReportConfig()
  } catch { message.error('加载系统失败') }
}

async function loadSystemMessages() {
  try {
    const { data } = await api.get(`/systems/${props.id}/messages`, { params: { limit: 20 } })
    systemMessages.value = data.filter((item) => item.status !== 'resolved')
  } catch {
    systemMessages.value = []
  }
}

async function loadSystemAudit() {
  auditLoading.value = true
  try {
    const { data } = await api.get('/audit', { params: { system_id: props.id, limit: 8 } })
    auditLogs.value = data.items || data
  } catch {
    auditLogs.value = []
  } finally {
    auditLoading.value = false
  }
}

async function updateSystemMessage(item, action) {
  messageActionId.value = item.id
  try {
    const { data } = await api.post(`/messages/${item.id}/${action}`)
    systemMessages.value = systemMessages.value
      .map((current) => current.id === item.id ? data : current)
      .filter((current) => current.status !== 'resolved')
    window.dispatchEvent(new Event('aiops:messages-changed'))
    loadSystemAudit()
    message.success(action === 'ack' ? '已确认消息' : '已标记解决')
  } catch (error) {
    message.error(error?.response?.data?.detail || '操作失败')
  } finally {
    messageActionId.value = null
  }
}

async function runHealth() {
  healthLoading.value = true
  try {
    const { data } = await api.get(`/systems/${props.id}/health`)
    health.value = data
  } catch { message.error('探活失败') }
  finally { healthLoading.value = false }
}

async function focusConfigSection(stepKey = 'connections') {
  activeTab.value = 'config'
  if (['services', 'collector', 'monitoring', 'remote-actions'].includes(stepKey)) advancedSettingsOpen.value = true
  await nextTick()
  const refMap = {
    connections: connectionsSectionRef,
    database: databaseSectionRef,
    integration: integrationSectionRef,
    prometheus: prometheusSectionRef,
    services: servicesSectionRef,
    collector: collectorSectionRef,
    monitoring: monitoringSectionRef,
    'remote-actions': remoteActionsSectionRef,
  }
  const target = refMap[stepKey]?.value
  target?.scrollIntoView({ behavior: 'smooth', block: 'start' })
}

onMounted(async () => {
  const tab = route.query.tab
  if (typeof tab === 'string' && ['overview', 'config', 'metrics', 'diagnose', 'audit'].includes(tab)) {
    activeTab.value = tab
  }
  await loadSystem()
  loadSystemMessages()
  loadSystemAudit()
  if (hasAnyServices.value && !system.value?.infra?.prometheus_only && !directPrometheus.value) runHealth()
  if (tab === 'config' && typeof route.query.step === 'string') {
    await focusConfigSection(route.query.step)
  }
})
</script>

<template>
  <div v-if="system">
    <!-- 页头 -->
    <div class="page-header">
      <button class="back-btn" @click="router.push('/systems')">
        <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"
             width="16" height="16"><polyline points="15 18 9 12 15 6" /></svg>
        返回
      </button>
      <div class="header-info">
        <h2 class="sys-name">{{ system.name }}</h2>
        <a-tag :color="system.local ? 'success' : 'processing'" style="border:none">
          {{ systemAccessTag }}
        </a-tag>
        <!-- 全局健康灯 -->
        <span v-if="health && !system.infra?.prometheus_only && !directPrometheus" :class="['health-badge', health.healthy ? 'health-badge--ok' : 'health-badge--err']">
          {{ health.healthy ? '● 全部正常' : '● 存在异常' }}
        </span>
      </div>
      <a-button class="header-connections" @click="focusConfigSection('connections')">配置数据连接</a-button>
    </div>

    <!-- ── Tab 导航 ── -->
    <a-tabs v-model:activeKey="activeTab" class="main-tabs" :animated="false">

      <!-- ① 概览 -->
      <a-tab-pane key="overview" tab="概览">
        <div class="overview-layout">
          <div class="overview-hero panel-card">
            <div>
              <div class="overview-kicker">系统总览</div>
              <div class="overview-title">{{ system.name }}</div>
              <div class="overview-desc">
                监控数据和业务数据分别配置，连接状态与查询结果分开查看。
              </div>
            </div>
            <div class="overview-badges">
              <a-tag :color="system.local ? 'success' : 'processing'" style="border:none;margin:0">
                {{ systemAccessTag }}
              </a-tag>
              <span v-if="health && !system.infra?.prometheus_only && !directPrometheus" :class="['health-badge', health.healthy ? 'health-badge--ok' : 'health-badge--err']">
                {{ health.healthy ? '● 全部正常' : '● 存在异常' }}
              </span>
            </div>
            <div class="overview-actions">
              <a-button v-for="action in quickActions" :key="action.label" size="small" :type="action.type" @click="action.action">{{ action.label }}</a-button>
            </div>
          </div>

          <div class="overview-summary-grid">
            <div v-for="card in overviewSummaryCards" :key="card.label" class="overview-summary-card">
              <div class="overview-summary-label">{{ card.label }}</div>
              <div class="overview-summary-value">{{ card.value }}</div>
              <div class="overview-summary-detail">{{ card.detail }}</div>
            </div>
          </div>

          <a-card class="panel-card" title="数据连接">
            <p class="connection-overview-copy">监控指标从 Prometheus 读取，业务记录从数据库读取。按需要配置即可。</p>
            <a-space wrap>
              <a-button @click="focusConfigSection('prometheus')">监控连接 · {{ hasPrometheusService ? '已登记来源' : '未配置' }}</a-button>
              <a-button @click="focusConfigSection('database')">数据库连接 · {{ databaseReady ? '可查询' : '待配置或测试' }}</a-button>
            </a-space>
          </a-card>

          <a-card v-if="systemMessages.length" class="panel-card message-card" title="近期消息">
            <div class="system-message-list">
              <div v-for="item in systemMessages" :key="item.id" class="system-message-row">
                <div class="system-message-main">
                  <div class="system-message-title">
                    <a-tag :color="item.status === 'unread' ? 'error' : 'warning'" style="border:none;margin:0">
                      {{ systemMessageStatusText[item.status] || item.status }}
                    </a-tag>
                    <span>{{ item.title }}</span>
                  </div>
                  <ReportMessagePreview
                    v-if="['daily_report', 'weekly_report', 'monthly_report'].includes(item.message_type) || item.related?.external_report_id"
                    :item="item"
                  />
                  <p v-else>{{ item.summary || item.content }}</p>
                  <div v-if="item.suggestion?.length" class="system-message-suggestion">
                    <div>建议措施：</div>
                    <ul>
                      <li v-for="suggestion in item.suggestion" :key="suggestion">{{ suggestion }}</li>
                    </ul>
                  </div>
                </div>
                <div class="system-message-actions">
                  <a-button
                    v-if="item.status !== 'acknowledged'"
                    size="small"
                    :loading="messageActionId === item.id"
                    @click="updateSystemMessage(item, 'ack')"
                  >确认</a-button>
                  <a-button
                    size="small"
                    type="primary"
                    :loading="messageActionId === item.id"
                    @click="updateSystemMessage(item, 'resolve')"
                  >解决</a-button>
                </div>
              </div>
            </div>
          </a-card>

          <a-card v-if="directPrometheus || system.infra?.prometheus_only" class="panel-card" title="监控来源">
            <p>通过远程 Prometheus 查看主机和各组件的指标。</p>
            <a-button size="small" @click="activeTab = 'metrics'">查看监控指标</a-button>
          </a-card>
          <a-card v-else class="panel-card" title="服务健康状态">
          <template #extra>
            <a-button size="small" :loading="healthLoading" @click="runHealth">重新探活</a-button>
          </template>
          <a-alert
            v-if="system.restart_capability"
            style="margin-bottom:12px"
            :type="system.restart_capability.enabled ? 'info' : 'warning'"
            show-icon
            :message="system.restart_capability.enabled
              ? `支持容器重启：${system.restart_capability.execution_mode === 'local' ? '平台本机执行' : '采集器远程执行'}`
              : (system.restart_capability.reason || '当前系统暂不支持自动重启')"
          />
          <a-alert
            v-if="health && !system.infra?.prometheus_only && !directPrometheus"
            :type="health.healthy ? 'success' : 'error'"
            :message="health.healthy ? '所有服务正常' : '存在异常服务'"
            show-icon style="margin-bottom:12px"
          />
          <a-list :data-source="health?.services || []" size="small">
            <template #renderItem="{ item }">
              <a-list-item>
                <a-list-item-meta :title="item.name" :description="item.detail" />
                <template #extra>
                  <a-tag :color="item.ok ? 'success' : 'error'" style="border:none">
                    {{ item.ok ? '正常' : '异常' }}
                  </a-tag>
                </template>
              </a-list-item>
            </template>
          </a-list>
          </a-card>

          <a-card class="panel-card audit-card" title="最近操作记录">
          <template #extra>
            <a-button size="small" :loading="auditLoading" @click="loadSystemAudit">刷新</a-button>
          </template>
          <AuditLogList
            compact
            :logs="auditLogs"
            :systems="[system]"
            :loading="auditLoading"
            empty-title="暂无操作记录"
            empty-sub="接入上报、告警处理和人工确认记录会出现在这里"
          />
          </a-card>
          <details v-if="hasAnyServices && !directPrometheus" class="advanced-settings">
          <summary><strong>服务日志</strong><span>排查具体问题时展开查看</span></summary>
          <ServiceLogsCard
            :system-id="props.id"
            :services="system.services"
            :system-local="system.local"
            @open-diagnose="openDiagnoseWithQuestion"
          />
          </details>
        </div>
      </a-tab-pane>

      <!-- ② 监控 -->
      <a-tab-pane key="metrics" tab="监控">
        <div v-if="!directPrometheus" class="monitoring-toolbar">
          <span>查看已接入的监控数据</span>
          <a-button size="small" @click="focusConfigSection('prometheus')">管理监控连接</a-button>
        </div>
        <a-empty v-if="!hasPrometheusService && !(system.local && hasMetricsCapabilities)" description="还没有可查看的监控来源">
          <a-button type="primary" @click="focusConfigSection('prometheus')">配置监控连接</a-button>
        </a-empty>
        <PrometheusAccessCard v-if="!directPrometheus && !system.local && hasPrometheusService" :system-id="props.id" :services="system.services" :active="activeTab === 'metrics'" :prometheus-only="system.infra?.prometheus_only === true" />
        <DirectPrometheusMonitor v-if="directPrometheus && hasPrometheusService" :key="props.id" :system-id="props.id" :active="activeTab === 'metrics'" @configure="focusConfigSection('prometheus')" />
        <MetricsTab v-if="!directPrometheus && system.local && hasMetricsCapabilities" :system-id="props.id" :metrics="metrics" :metrics-loading="metricsLoading" :services="system.services" />
      </a-tab-pane>

      <!-- ③ 诊断 -->
      <a-tab-pane key="diagnose" tab="AI 诊断">
        <DiagnosisPanel v-if="hasAnyServices || databaseReady || (directPrometheus && hasPrometheusService)"
          :system-id="props.id" :restart-capability="system.restart_capability" :draft-question="diagnosisDraftQuestion" />
        <a-empty v-else description="先添加数据库连接或监控来源，再向机器人提问。">
          <a-button type="primary" @click="focusConfigSection('connections')">配置数据连接</a-button>
        </a-empty>
      </a-tab-pane>

      <!-- 配置：连接在前，低频管理收起 -->
      <a-tab-pane key="config" tab="配置">
        <div class="config-grid">
          <section ref="connectionsSectionRef" class="data-connections">
            <div class="connection-heading">
              <h3>数据连接</h3>
              <p>选择要接入的数据，填写连接信息并测试。无需把所有设置都配置一遍。</p>
              <a-space wrap>
                <a-button @click="focusConfigSection('prometheus')">监控连接</a-button>
                <a-button @click="focusConfigSection('database')">数据库连接</a-button>
                <a-button @click="focusConfigSection('integration')">对方系统接入</a-button>
              </a-space>
            </div>
            <div ref="prometheusSectionRef">
              <MonitoringConnectionCard :key="props.id" :system-id="props.id"
                @connected="loadSystem" @view="activeTab = 'metrics'" />
            </div>
            <div ref="databaseSectionRef">
              <BusinessMysqlCard :key="props.id" :system-id="props.id"
                @status-change="databaseStatus = $event" @diagnose="activeTab = 'diagnose'" />
            </div>
          </section>
          <div ref="integrationSectionRef"><SystemTokensCard :system-id="props.id" :system-key="system?.key" /></div>
          <details class="advanced-settings" :open="advancedSettingsOpen" @toggle="advancedSettingsOpen = $event.target.open">
            <summary><strong>高级设置</strong><span>{{ system.collector_enabled === false ? '报告接入与其他管理' : '服务、采集器、告警与其他管理' }}</span></summary>
            <div v-if="advancedSettingsOpen" class="advanced-settings-content">
          <div v-if="hasAnyServices && !directPrometheus" ref="monitoringSectionRef">
          <a-card class="panel-card config-section-card" title="巡检与告警">
            <MonitoringConfigCard :system-id="props.id" :system="system" />
            <NotifyConfigCard
              :system="system"
              :daily-report-enabled="dailyReportEnabled"
              :daily-report-loading="dailyReportLoading"
              :notify-cfg="notifyCfg"
              :notify-editing-secret="notifyEditingSecret"
              :notify-loading="notifyLoading"
              :notify-secret-already-set="notifySecretAlreadySet"
              :notify-test-loading="notifyTestLoading"
              :notify-test-result="notifyTestResult"
              @toggle-channel="toggleNotifyChannel"
              @edit-secret="startEditingNotifySecret"
              @save="saveNotify"
              @test="testNotify"
              @toggle-daily-report="updateDailyReport"
            />
          </a-card>
          </div>

          <KnowledgeBaseCard :system-id="props.id" />
          <div v-if="system.collector_enabled !== false" ref="servicesSectionRef">
          <a-card class="panel-card config-section-card" title="接入服务">
            <ServicesConfigCard
              :system-id="props.id"
              :can-manage-target="!!system.restart_policy?.can_manage"
              @target-updated="loadSystem"
              :services="system.services"
              :service-colors="SERVICE_COLORS"
              :restart-capability="system.restart_capability"
              :action-loading="serviceActionLoading"
              @add-service="openAddSvc"
              @delete-service="deleteService"
              @test-service="testService"
              @enable-service="enableService"
              @enable-unavailable-service="enableUnavailableService"
              @restart-service="restartService"
            />
            <div v-if="showCollectorCard" ref="collectorSectionRef">
              <CollectorDownloadCard
                :system-id="props.id"
                :system-name="system?.name"
                :system-local="system?.local"
                :services="system?.services || []"
                :restart-capability="system?.restart_capability"
              />
            </div>
          </a-card>
          </div>

          <div v-if="hasAnyServices && hasRemoteOpsCapabilities" ref="remoteActionsSectionRef">
          <a-card class="panel-card config-section-card" title="诊断与执行">
            <DiagnosticTemplatesCard v-if="hasAnyServices" :system-id="props.id" :services="system.services" />
        <RemoteActionsCard
          v-if="hasAnyServices"
          :system-id="props.id"
          :system-local="system.local"
          :restart-capability="system.restart_capability"
          :services="system.services"
          @restart-service="restartService"
        />
        <RestartPolicyCard
          v-if="hasAnyServices"
          :system-id="props.id"
          :restart-capability="system.restart_capability"
        />
          </a-card>
          </div>

              <ExternalReportsCard :system-id="props.id" />
            </div>
          </details>
        </div>
      </a-tab-pane>

    </a-tabs>

    <AddServiceModal
      v-model:open="addSvcOpen"
      :system-id="props.id"
      :system-local="!!system?.local"
      :initial-preset="addSvcPreset"
      @created="loadSystem"
    />
  </div>

  <div v-else class="loading-center">
    <a-spin size="large" />
  </div>
</template>
<style scoped>
.header-connections { margin-left: auto; }
.monitoring-toolbar { display: flex; align-items: center; justify-content: space-between; gap: 12px; margin: 0 0 18px; color: var(--text-secondary); }
.data-connections { display: grid; gap: 18px; scroll-margin-top: 20px; }
.data-connections > div { scroll-margin-top: 20px; }
.connection-heading { padding: 6px 0 2px; }
.connection-heading h3 { margin: 0 0 8px; font-size: 20px; font-weight: 650; }
.connection-heading p, .connection-overview-copy { color: var(--text-secondary); margin: 0 0 16px; line-height: 1.7; }
.advanced-settings { border: 1px solid var(--border-color); border-radius: 12px; padding: 18px 20px; background: var(--card-bg); }
.advanced-settings > summary { cursor: pointer; line-height: 1.8; }
.advanced-settings > summary span { color: var(--text-secondary); margin-left: 12px; font-size: 13px; }
.advanced-settings-content { display: grid; gap: 16px; margin-top: 20px; }
@media (max-width: 640px) {
  .header-connections { margin-left: 0; }
  .page-header { flex-wrap: wrap; }
  .advanced-settings > summary span { display: block; margin-left: 0; }
}
/* 页头 */
.page-header {
  display: flex;
  align-items: center;
  gap: 16px;
  margin-bottom: 20px;
}
.back-btn {
  display: flex;
  align-items: center;
  gap: 5px;
  background: var(--card-bg);
  border: 1px solid var(--border-color);
  border-radius: 7px;
  padding: 6px 12px;
  font-size: 13px;
  color: var(--text-subtle);
  cursor: pointer;
  transition: border-color 0.15s, color 0.15s;
}
.back-btn:hover { border-color: var(--primary); color: var(--primary); }
.header-info {
  display: flex;
  align-items: center;
  gap: 10px;
}
.sys-name {
  font-size: 20px;
  font-weight: 700;
  color: var(--text);
}

/* 面板卡片 */
.panel-card {
  border-radius: 12px;
  border: 1px solid var(--border-color);
}
.overview-layout {
  display: grid;
  gap: 14px;
}
.overview-hero,
.section-hero,
.config-section-card {
  padding: 18px 20px;
  border: 1px solid var(--border-color);
  border-radius: 14px;
  background: linear-gradient(180deg, color-mix(in srgb, var(--card-bg) 94%, white), var(--card-bg));
}
.overview-kicker,
.section-kicker {
  font-size: 12px;
  letter-spacing: .08em;
  text-transform: uppercase;
  color: var(--text-subtle);
}
.overview-title,
.section-title {
  font-size: 22px;
  font-weight: 800;
  color: var(--text);
}
.overview-desc,
.section-desc {
  color: var(--text-subtle);
  font-size: 13px;
  line-height: 1.7;
}
.overview-badges,
.overview-actions {
  display: flex;
  flex-wrap: wrap;
  gap: 8px;
}
.overview-summary-grid {
  display: grid;
  grid-template-columns: repeat(4, minmax(0, 1fr));
  gap: 12px;
}
.overview-summary-card {
  border: 1px solid var(--border-color);
  border-radius: 12px;
  background: color-mix(in srgb, var(--card-bg) 88%, white);
  padding: 14px 16px;
  min-height: 108px;
}
.overview-summary-card:hover {
  box-shadow: 0 8px 22px rgba(23, 34, 40, .06);
}
.config-grid {
  display: grid;
  grid-template-columns: 1fr;
  gap: 14px;
}
.overview-summary-label {
  font-size: 12px;
  color: var(--text-subtle);
  margin-bottom: 8px;
}
.overview-summary-value {
  font-size: 20px;
  line-height: 1.1;
  font-weight: 700;
  color: var(--text);
  margin-bottom: 6px;
}
.overview-summary-detail {
  font-size: 12px;
  line-height: 1.6;
  color: var(--text-subtle);
}
.message-card {
  margin-bottom: 16px;
}
.config-section-label {
  margin: 18px 0 10px;
  font-size: 12px;
  font-weight: 700;
  color: var(--text-subtle);
  letter-spacing: .06em;
  text-transform: uppercase;
}
.config-section-label:first-child {
  margin-top: 0;
}
.empty-capability-card {
  margin-top: 16px;
}
.empty-capability-copy {
  font-size: 13px;
  line-height: 1.7;
  color: var(--text-subtle);
}
.audit-card {
  margin-top: 16px;
}
.system-message-list {
  display: flex;
  flex-direction: column;
  gap: 10px;
}
.system-message-row {
  display: flex;
  align-items: flex-start;
  justify-content: space-between;
  gap: 14px;
  padding: 10px 12px;
  border: 1px solid var(--border-color);
  border-radius: 8px;
  background: var(--body-bg);
}
.system-message-main {
  flex: 1;
  min-width: 0;
}
.system-message-title {
  display: flex;
  align-items: center;
  gap: 8px;
  font-size: 13px;
  font-weight: 700;
  color: var(--text);
  margin-bottom: 5px;
}
.system-message-main p {
  font-size: 13px;
  color: var(--text-subtle);
  line-height: 1.55;
  margin: 0;
}
.system-message-suggestion {
  margin-top: 6px;
  font-size: 12.5px;
  color: var(--text);
  line-height: 1.5;
}
.system-message-suggestion ul {
  margin: 4px 0 0;
  padding-left: 18px;
}
.system-message-suggestion li { margin-bottom: 3px; }
.system-message-actions {
  display: flex;
  gap: 8px;
  flex-shrink: 0;
}

/* ── Tab 布局 ── */
.main-tabs {
  margin-top: 4px;
}
.main-tabs :deep(.ant-tabs-nav) {
  margin-bottom: 16px;
}
.main-tabs :deep(.ant-tabs-tab) {
  font-size: 14px;
  padding: 8px 4px;
}

/* 页头健康灯 */
.health-badge {
  font-size: 12px;
  font-weight: 600;
  padding: 2px 8px;
  border-radius: 20px;
}
.health-badge--ok { color: #52c41a; background: rgba(82,196,26,.1); }
.health-badge--err { color: #f5222d; background: rgba(245,34,45,.1); }

/* Loading */
.loading-center {
  display: flex; justify-content: center;
  padding-top: 120px;
}

@media (max-width: 720px) {
  .overview-summary-grid {
    grid-template-columns: 1fr;
  }
  .system-message-row {
    flex-direction: column;
  }
  .system-message-actions {
    width: 100%;
  }
}

</style>
