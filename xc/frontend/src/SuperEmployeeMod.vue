<script setup>
import { onMounted, ref } from 'vue'

const { sdk, tool, hint } = defineProps(['sdk', 'tool', 'hint'])
const messages = ref([])
const text = ref('')
const busy = ref(false)
const receipt = ref('')
const run = ref('')
const approval = ref('')
const submitted = ref('')
const states = { waiting_user: '等待审批', queued: '排队中', running: '执行中', completed: '已完成', failed: '失败', cancelled: '已取消' }
const error = ref('')
let pending

async function request(task, path = '/messages') {
  const response = await sdk.request(path, {
    headers: { 'Content-Type': 'application/json', 'X-XCAGI-Active-Mod-Id': sdk.modId },
    ...(task && { method: 'POST', body: JSON.stringify(task) })
  })
  const data = await response.json()
  if (!response.ok) throw new Error(data.message || data.detail?.message || (typeof data.detail === 'string' && data.detail) || '请检查模块授权和工具配置')
  return data
}

async function refresh(action) {
  const send = action === 'send'
  if (busy.value || (send && !text.value.trim())) return
  busy.value = true
  error.value = ''
  try {
    if (send) {
      const message = text.value.trim()
      if (pending?.message !== message) pending = { message, request_id: crypto.randomUUID() }
      approval.value = ''
      run.value = ''
      receipt.value = '正在提交…'
      const result = await request(pending)
      if (!result.execution_state) throw new Error('未收到任务状态')
      receipt.value = [result.agent_status || result.execution_state, result.message, result.run_id].filter(Boolean).join(' · ')
      pending = undefined
      if (result.run_id) {
        run.value = result.run_id
        submitted.value = message
        text.value = ''
      }
    }
    if (run.value) {
      const path = '/runs/' + encodeURIComponent(run.value)
      const grant = approval.value
      approval.value = ''
      if (action === 'approve' && grant) {
        receipt.value = '正在核对审批结果…'
        await request({ approval_grant: grant }, path + '/approve')
      }
      const current = await request(null, path)
      approval.value = current.approval?.grant || ''
      receipt.value = (states[current.status] || current.status) + ' · ' + run.value
    }
    messages.value = await request()
  } catch (cause) {
    if (pending) receipt.value = '尚未确认提交结果，重试相同内容会沿用请求编号。'
    error.value = cause.message
  } finally {
    busy.value = false
  }
}
onMounted(() => refresh())
</script>

<template>
  <section style="max-width: 48rem; margin: auto; padding: 1.5rem">
    <h2>超级员工 · {{ tool }}</h2>
    <p>{{ hint }}。需要管理员授权和已配置的 {{ tool }}。</p>
    <form @submit.prevent="refresh('send')">
      <textarea v-model="text" rows="4" maxlength="16000" aria-label="任务内容" placeholder="描述目标和验收条件" style="width: 100%" :disabled="busy" />
      <button :disabled="busy || !!approval || !text.trim()">提交任务</button>
      <button type="button" :disabled="busy" @click="refresh()">刷新记录</button>
    </form>
    <aside v-if="approval">
      <p style="white-space: pre-wrap">允许 {{ tool }} 执行以下任务？{{ submitted }}</p>
      <button :disabled="busy" @click="refresh('approve')">审批并执行</button>
    </aside>
    <p role="status">{{ receipt }}</p>
    <p v-if="error" role="alert">{{ error }}</p>
    <article v-for="(row, index) in messages" :key="index">
      <strong>{{ row.role === 'user' ? '我' : tool }} · {{ row.status }}</strong>
      <p style="white-space: pre-wrap; overflow-wrap: anywhere">{{ row.body }}</p>
    </article>
    <p v-if="!messages.length && !busy && !error">还没有任务记录</p>
  </section>
</template>
