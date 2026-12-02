import { onMounted, onUnmounted, ref, watch } from 'vue'

import api from '../../api'

export function useMetricsPolling(systemId, intervalMs = 30000, { enabled = () => true } = {}) {
  const metrics = ref(null)
  const metricsLoading = ref(false)
  let metricsTimer = null

  async function loadMetrics() {
    if (!enabled() || metricsLoading.value) return
    metricsLoading.value = true
    try {
      const { data } = await api.get(`/systems/${systemId}/metrics`)
      metrics.value = data
    } catch {
      // Keep the last successful snapshot instead of interrupting the page.
    } finally {
      metricsLoading.value = false
    }
  }

  function start() {
    if (!enabled() || metricsTimer) return
    loadMetrics()
    metricsTimer = setInterval(loadMetrics, intervalMs)
  }
  function stop() { clearInterval(metricsTimer); metricsTimer = null }
  onMounted(start)
  watch(enabled, value => { if (value) start(); else stop() })

  onUnmounted(() => {
    stop()
  })

  return { loadMetrics, metrics, metricsLoading }
}
