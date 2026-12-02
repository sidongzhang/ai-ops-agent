<script setup>
import { ref, watch } from 'vue'
import { message } from 'ant-design-vue'
import api from '../../../api'
const props=defineProps({open:Boolean,systemId:[String,Number],service:Object})
const emit=defineEmits(['update:open','saved'])
const type=ref('none'),target=ref(''),busy=ref(false)
watch(()=>props.open,open=>{if(open){const config=props.service?.config||{};type.value=config.container?'container':config.systemd_unit?'systemd':'none';target.value=config.container||config.systemd_unit||''}})
async function save(){
  busy.value=true
  try{await api.put(`/systems/${props.systemId}/services/${props.service.id}/restart-target`,{target_type:type.value,target:type.value==='none'?'':target.value.trim()});message.success('重启目标已保存；实际执行仍需另行审批');emit('saved');emit('update:open',false)}
  catch(error){const d=error?.response?.data?.detail;message.error(typeof d==='string'?d:(d?.[0]?.msg||'保存失败'))}
  finally{busy.value=false}
}
</script>
<template>
  <a-modal :open="open" :title="`配置重启目标 · ${service?.name || ''}`" :confirm-loading="busy" ok-text="保存配置" @ok="save" @cancel="emit('update:open',false)">
    <p>只登记允许操作的目标，不会执行重启，也不修改健康检查和连接凭据。</p>
    <label>执行方式</label>
    <a-select v-model:value="type" style="width:100%;margin:8px 0 16px" :options="[{value:'none',label:'仅监控，不开放重启'},{value:'container',label:'Docker 容器'},{value:'systemd',label:'systemd 服务'}]" @change="target=''" />
    <template v-if="type!=='none'"><label>{{type==='container'?'容器名称或 ID':'systemd 单元名称'}}</label>
      <a-input v-model:value="target" :placeholder="type==='container'?'例如 algp-mysql':'例如 mysql.service'" style="margin:8px 0 16px" />
      <a-alert type="warning" show-icon message="目标必须属于这个服务" description="本地系统在平台主机执行；远程系统在采集器主机执行。目标变更会使原待确认提案失效，数据库重启可能中断连接和事务。" />
    </template>
  </a-modal>
</template>
