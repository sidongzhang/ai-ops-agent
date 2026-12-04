import { computed } from 'vue'

export function useOnboarding(system) {
  const hasServices = computed(() => (system.value?.services?.length || 0) > 0)
  const hasEnabledServices = computed(() => (
    system.value?.services?.some((service) => service.enabled !== false) || false
  ))
  const monitoringEnabled = computed(() => Boolean(system.value?.monitoring?.enabled))
  const notifyConfigured = computed(() => {
    const notify = system.value?.notify
    if (!notify) return false
    return notify.type !== 'none' || (notify.channels?.length || 0) > 0
  })
  const isLocal = computed(() => Boolean(system.value?.local))
  const collectorReady = computed(() => {
    if (!system.value || system.value.local) return true
    return Boolean(system.value.restart_capability?.collector_online)
  })
  const hasKnowledgeDocs = computed(() => (system.value?.knowledge_doc_count || 0) > 0)

  const steps = computed(() => {
    if (!system.value) return []
    if (system.value.collector_enabled === false || system.value.infra?.prometheus_mode === 'platform' || (!system.value.local && !system.value.collector_configured)) {
      const config = system.value.infra?.prometheus_connection
      const tested = Boolean(config?.last_test?.ok && config.last_test.revision === config.revision)
      return [
        { key:'prometheus', title:'连接监控接口', done:tested, detail:tested ? '接口连接测试已通过' : '填写对方Prometheus地址并测试连接，无需采集器', tab:'config', action:'config' },
        { key:'prometheus', title:'接入监控对象', done:tested && Boolean(system.value.infra?.prometheus_scope?.targets?.length), detail:'确认本系统需要查看的目标，随后即可查看数据与趋势', tab:'config', action:'config' },
      ]
    }
    return [
      {
        key: 'services',
        title: '登记服务',
        done: hasServices.value,
        detail: hasServices.value
          ? `已登记 ${system.value.services.length} 个服务`
          : '先把前端、后端、数据库、Redis、Kafka 等服务登记进来',
        tab: 'config',
        action: 'config',
      },
      {
        key: 'collector',
        title: isLocal.value ? '测试并启用服务' : '部署采集器',
        done: isLocal.value ? hasEnabledServices.value : collectorReady.value,
        detail: isLocal.value
          ? (hasEnabledServices.value ? '已有服务启用监控' : '逐个测试服务，测试通过后启用监控')
          : (collectorReady.value ? '采集器已上线' : '在配置页创建采集器并部署到目标机器'),
        tab: 'config',
        action: 'config',
      },
      {
        key: 'monitoring',
        title: '开启巡检与告警',
        done: monitoringEnabled.value && notifyConfigured.value,
        detail: monitoringEnabled.value
          ? (notifyConfigured.value
            ? `巡检 ${system.value.monitoring.interval_seconds}s · 通知已配置`
            : '巡检已开，建议补充飞书/邮件通知渠道')
          : '开启自动巡检，并绑定站内、飞书或邮件通知',
        tab: 'config',
        action: 'config',
      },
      {
        key: 'knowledge',
        title: '补充知识库',
        done: hasKnowledgeDocs.value,
        detail: hasKnowledgeDocs.value
          ? '已有运维文档可供诊断引用'
          : '上传 runbook 或架构说明，提升 AI 诊断准确度',
        tab: 'knowledge',
        action: 'knowledge',
      },
    ]
  })

  const completedCount = computed(() => steps.value.filter((step) => step.done).length)
  const progressPct = computed(() => (
    steps.value.length ? Math.round((completedCount.value / steps.value.length) * 100) : 0
  ))
  const isComplete = computed(() => steps.value.length > 0 && completedCount.value === steps.value.length)
  const nextStep = computed(() => steps.value.find((step) => !step.done) || null)

  return {
    steps,
    completedCount,
    progressPct,
    isComplete,
    nextStep,
    hasServices,
    monitoringEnabled,
  }
}

export const QUICK_START_STEPS = [
  { title:'添加系统', detail:'填写业务系统名称，创建独立的连接配置' },
  { title:'填写连接', detail:'填写对方 Prometheus 地址；认证和证书按需提供' },
  { title:'测试并接入', detail:'测试连接，确认监控对象，查看指标和趋势' },
]
