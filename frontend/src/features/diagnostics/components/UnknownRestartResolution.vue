<script setup>
import { ref } from 'vue'
import { message } from 'ant-design-vue'
import api from '../../../api'
const props=defineProps({workflow:Object})
const emit=defineEmits(['updated'])
const password=ref('')
const note=ref(''), checked=ref(false),busy=ref(false)
async function save(){
  busy.value=true
  try{
    const {data}=await api.post(`/systems/${props.workflow.system_id}/workflow/${props.workflow.id}/acknowledge-unknown`,{password:password.value,note:note.value,confirmed_no_active_execution:checked.value})
    emit('updated',data);message.info('风险确认已记录；原结果仍为未知，再次重启需重新申请并输入密码确认')
  }catch(e){message.error(e?.response?.data?.detail||'确认失败')}
  finally{password.value='';busy.value=false}
}
</script>
<template>
  <details v-if="!workflow?.execution?.risk_acknowledged">
    <summary>人工核实与风险确认</summary>
    <p>原操作可能已经执行。先核实旧操作不再进行；此处不执行、不重试，也不把未知标成成功。</p>
    <a-textarea v-model:value="note" :maxlength="1000" placeholder="记录核实情况及再次重启的风险（至少8字）" />
    <a-checkbox v-model:checked="checked">已核实没有仍在执行的旧操作，并知悉再次重启可能重复执行</a-checkbox>
    <a-input-password v-model:value="password" autocomplete="current-password" placeholder="当前 OPS 登录密码" />
    <a-button :disabled="!password || !checked || note.trim().length<8" :loading="busy" @click="save">记录确认，允许重新申请</a-button>
  </details>
  <p v-else>已记录人工风险确认；再次重启仍须重新申请并输入密码确认。</p>
</template>
