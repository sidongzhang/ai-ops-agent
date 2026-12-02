import { h } from 'vue'
import { Input, Modal } from 'ant-design-vue'
import api from '../../api'

// This form is separate from chat state. Never persist or emit its password.
export async function confirmOperation(systemId, workflowId) {
  const { data: operation } = await api.get(`/systems/${systemId}/workflow/${workflowId}/confirmation`)
  let password = ''
  const credentials = await new Promise((resolve) => {
    Modal.confirm({
      title: '输入当前账号密码确认操作', okText: '确认并执行', okType: 'danger', cancelText: '取消',
      content: h('div', [
        h('p', `系统：${operation.system_code} · 操作：${operation.action_label || operation.action_type}`),
        h('p', `服务：${operation.service} · 目标：${operation.resource}`),
        ...(operation.parameters?.command ? [h('p', `命令：${operation.parameters.command}`)] : []),
        h('p', operation.impact || '操作可能影响业务，请确认目标和影响。'),
        h(Input.Password, { autocomplete: 'current-password', placeholder: '当前 OPS 登录密码',
          onChange: (event) => { password = event.target.value } }),
      ]),
      onOk: () => { if (!password) return Promise.reject(new Error('请输入密码')); resolve(password); password = '' },
      onCancel: () => { password = ''; resolve(null) },
    })
  })
  if (credentials === null) return null
  const { data } = await api.post(`/systems/${systemId}/workflow/${workflowId}/decision`,
    { approved: true, password: credentials, binding: operation.binding }, { timeout: 130000 })
  return data
}
