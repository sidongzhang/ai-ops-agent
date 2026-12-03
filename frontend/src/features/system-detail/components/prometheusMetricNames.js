const names = new Map(Object.entries({
  algp_resource_cadvisor_container_identity: '容器标识（来自容器监控）',
  algp_resource_cadvisor_container_source: '容器数据来源',
  algp_resource_collection_ok: '资源采集是否成功',
  algp_resource_healthy: '服务探活结果',
  algp_resource_managed_process_expected_count: '预期运行的进程数',
  algp_resource_managed_process_identity: '受监控进程的标识',
  algp_resource_metadata_snapshot_seconds: '监控信息记录时间',
  algp_resource_process_mapping_timestamp_seconds: '进程对应关系记录时间',
  algp_resource_running: '服务运行状态',
  algp_resource_standard_process_source: '进程数据来源',
  algp_resource_cpu_count: '处理器数量（资源采集）',
  algp_resource_cpu_percent: '处理器占用观测值',
  algp_resource_memory_used_bytes: '已用内存（资源采集）',
  algp_resource_memory_total_bytes: '内存总量（资源采集）',
  algp_resource_disk_used_percent: '磁盘占用观测值',
  container_cpu_usage_seconds_total: '容器累计处理器运行时间',
  container_memory_working_set_bytes: '容器工作集内存',
  container_memory_usage_bytes: '容器内存用量',
  container_fs_usage_bytes: '容器文件系统用量',
  container_fs_limit_bytes: '容器文件系统容量上限',
  container_network_receive_bytes_total: '容器累计接收数据量',
  container_network_transmit_bytes_total: '容器累计发送数据量',
  windows_cpu_logical_processor: '逻辑处理器数量（Windows）',
  windows_cpu_time_total: '处理器累计运行时间（Windows）',
  windows_memory_available_bytes: '可用内存（Windows）',
  windows_memory_physical_total_bytes: '物理内存总量（Windows）',
  windows_logical_disk_free_bytes: '磁盘剩余空间（Windows）',
  windows_logical_disk_size_bytes: '磁盘总容量（Windows）',
  windows_process_cpu_time_total: '进程累计处理器运行时间（Windows）',
  mysql_up: 'MySQL 是否可连接',
  mysql_global_status_threads_connected: 'MySQL 当前连接数',
  mysql_global_status_threads_running: 'MySQL 正在运行的线程数',
  mysql_global_status_queries: 'MySQL 累计查询数',
  mysql_global_status_slow_queries: 'MySQL 累计慢查询数',
  mysql_global_status_uptime: 'MySQL 已运行时长',
  rabbitmq_queue_messages: '队列消息总数（RabbitMQ）',
  rabbitmq_queue_messages_ready: '待投递消息数（RabbitMQ）',
  rabbitmq_queue_messages_unacked: '未确认消息数（RabbitMQ）',
  up: '监控目标采集状态',
  probe_success: '探测是否成功',
  probe_duration_seconds: '探测耗时',
  scrape_duration_seconds: '采集耗时',
  scrape_samples_scraped: '采集到的样本数',
}))

export function metricDisplayName(name) {
  return names.get(name) || name
}

const knownUnits = new Map(Object.entries({
  container_cpu_usage_seconds_total: 'seconds',
  container_memory_working_set_bytes: 'bytes',
  container_memory_usage_bytes: 'bytes',
  container_fs_usage_bytes: 'bytes',
  container_fs_limit_bytes: 'bytes',
  container_network_receive_bytes_total: 'bytes',
  container_network_transmit_bytes_total: 'bytes',
  windows_memory_available_bytes: 'bytes',
  windows_memory_physical_total_bytes: 'bytes',
  windows_logical_disk_free_bytes: 'bytes',
  windows_logical_disk_size_bytes: 'bytes',
  node_memory_MemAvailable_bytes: 'bytes',
  node_memory_MemTotal_bytes: 'bytes',
  node_filesystem_size_bytes: 'bytes',
  windows_cs_physical_memory_bytes: 'bytes',
  jvm_memory_used_bytes: 'bytes',
  process_resident_memory_bytes: 'bytes',
  process_uptime_seconds: 'seconds',
  node_cpu_seconds_total: 'seconds',
  windows_cpu_time_total: 'seconds',
  node_filesystem_avail_bytes: 'bytes',
  probe_duration_seconds: 'seconds',
  scrape_duration_seconds: 'seconds',
  mysql_global_status_uptime: 'seconds',
}))

export function displayMetricValue(value, metric, sourceUnit, operation = 'instant') {
  if (!Number.isFinite(value)) return '—'
  const known = knownUnits.get(metric)
  const unit = sourceUnit || (known && operation === 'rate' ? `${known}/s` : known)
  if (unit === 'bytes' || unit === 'bytes/s') {
    const exponent = Math.min(4, Math.floor(Math.log2(Math.max(1, Math.abs(value))) / 10))
    const size = new Intl.NumberFormat('zh-CN', { maximumFractionDigits: exponent ? 2 : 0 })
      .format(value / 1024 ** exponent)
    return `${size} ${['B', 'KiB', 'MiB', 'GiB', 'TiB'][exponent]}${unit.endsWith('/s') ? '/秒' : ''}`
  }
  const suffix = { seconds: '秒', 'seconds/s': '秒/秒' }
  return unit ? `${value} ${suffix[unit] || unit}` : String(value)
}

export function filterMetricOption(input, option) {
  const query = input.trim().toLowerCase()
  return [option.label, option.value].some(value => value.toLowerCase().includes(query))
}

export function catalogSearchTerm(input) {
  const query = input.trim().toLowerCase()
  for (const [name, label] of names) {
    if (label.toLowerCase() === query) return name
  }
  return input.trim()
}
