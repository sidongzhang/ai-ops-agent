<script setup>
import {reactive,ref,watch} from 'vue'
import {message} from 'ant-design-vue'
import api from '../../../api'
const props=defineProps({open:{type:Boolean,required:true}})
const emit=defineEmits(['update:open','created'])
const form=reactive({name:'',key:'',local:false}),loading=ref(false)
watch(() => props.open,open => {if(open)Object.assign(form,{name:'',key:'',local:false})})
async function submit(){
  if(loading.value)return
  if(!form.name.trim())return message.warning('请填写系统名称')
  loading.value=true
  try{
    const key=form.key.trim() || `system-${crypto.randomUUID().slice(0,12)}`
    const {data}=await api.post('/systems',{name:form.name.trim(),key,local:form.local,services:[],infra:form.local ? {} : {prometheus_mode:'platform',monitoring:{enabled:false}}})
    message.success('系统已创建，请继续填写监控或数据库连接')
    emit('update:open',false);emit('created',data)
  }catch(e){message.error(typeof e.response?.data?.detail==='string' ? e.response.data.detail : '创建失败，请重试')}
  finally{loading.value=false}
}
</script>
<template>
  <a-modal :open="open" title="添加监控系统" :confirm-loading="loading" ok-text="创建并配置连接" cancel-text="取消" @ok="submit" @update:open="emit('update:open',$event)">
    <p class="intro">先填写系统名称，再配置对方的 Prometheus 或数据库地址。无需提前登记每个组件，也无需部署采集器。</p>
    <a-form layout="vertical" @finish="submit"><a-form-item label="系统名称" required><a-input v-model:value="form.name" placeholder="例如：多星联合分析系统" size="large" @press-enter="submit" /></a-form-item><details><summary>其他设置（可选）</summary><a-form-item label="系统标识" extra="留空自动生成，用于区分系统。"><a-input v-model:value="form.key" placeholder="例如 multi-satellite-prod" /></a-form-item><a-checkbox v-model:checked="form.local">该系统运行在运维平台本机，需要由平台管理本机服务</a-checkbox></details></a-form>
  </a-modal>
</template>
<style scoped>
.intro{color:var(--text-secondary,#64748b);line-height:1.8;margin-bottom:24px}summary{cursor:pointer;color:var(--primary,#55788a);margin-bottom:16px}details{margin:8px 0 16px}
</style>
