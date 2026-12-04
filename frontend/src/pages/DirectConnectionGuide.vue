<script setup>
import { useRouter } from 'vue-router'
const router = useRouter()
const steps = [
  { title: '选择业务系统', text: '在监控系统中登记名称，进入该系统的配置页。' },
  { title: '连接 Prometheus', text: '填写平台可访问的地址，按需填写认证和 CA 证书。测试后，选择本系统的监控目标。' },
  { title: '连接业务数据库', text: '填写 MySQL 地址、业务库和只读账号，按要求启用 TLS。保存并测试后即可读取表目录和业务记录。' },
  { title: '补充知识库与工具', text: '在系统知识库中上传业务说明、字段含义和排查文档。已有授权工具按系统范围提供给 Agent。' },
  { title: '直接提问', text: '在 AI 诊断中描述问题，Agent 根据问题选择知识库、指标、业务库和已配置工具，并说明实际查询到的依据。' },
]
</script>
<template>
  <div class="direct-guide">
    <header><div><h1>数据源接入指南</h1><p>连接已有数据源，让 Agent 按问题查询和回答。</p></div><a-button type="primary" @click="router.push('/systems')">选择系统</a-button></header>
    <section class="guide-steps"><article v-for="(step, index) in steps" :key="step.title"><span>{{ index + 1 }}</span><div><h2>{{ step.title }}</h2><p>{{ step.text }}</p></div></article></section>
    <section class="guide-boundaries"><h2>不同数据回答不同问题</h2><p><strong>Prometheus：</strong>已采集的主机、容器和组件指标，以及历史趋势。容器资源不等于数据库连接数或队列消息数。</p><p><strong>MySQL：</strong>已授权业务库的表结构和只读记录。连接检查可以确认可访问性，业务数据查询不代替完整运维监控。</p><p><strong>知识库与工具：</strong>提供业务口径、排查依据和已授权能力；文档内容不能扩大工具权限。</p><p>当前版本关闭采集器接入、远程日志和远程执行入口，接入过程无需部署采集器。</p></section>
  </div>
</template>
<style scoped>
.direct-guide{max-width:1050px;margin:0 auto;color:var(--text-primary,#172033)}header{display:flex;gap:20px;align-items:center;justify-content:space-between;margin-bottom:24px}h1{font-size:26px;margin:0 0 8px}header p{color:var(--text-secondary,#64748b);margin:0}.guide-steps,.guide-boundaries{border:1px solid var(--border-color,#e2e8f0);background:var(--card-bg,#fff);border-radius:12px;padding:24px;margin-bottom:20px}.guide-steps article{display:flex;gap:18px;padding:18px 0;border-bottom:1px solid var(--border-color,#e2e8f0)}.guide-steps article:last-child{border-bottom:0}.guide-steps article>span{width:32px;height:32px;flex-shrink:0;display:grid;place-items:center;border-radius:50%;background:#edf2f6;color:#55788a;font-weight:600}h2{font-size:16px;margin:3px 0 8px}p{font-size:14px;line-height:1.9;color:var(--text-secondary,#64748b);margin:0}.guide-boundaries p{margin-top:12px}@media(max-width:600px){header{align-items:flex-start}h1{font-size:21px}.guide-steps,.guide-boundaries{padding:18px}.guide-steps article{gap:12px}}
</style>
