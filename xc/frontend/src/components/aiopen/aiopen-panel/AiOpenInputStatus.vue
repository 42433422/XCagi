<template>
  <section aria-label="MCP 输入" class="input-status">
    <h2>MCP 输入</h2>
    <p>查看由已有运维配置接入的小C外部工具。此处只读取实际注册目录，不发起工具执行。</p>
    <button type="button" :disabled="loading" @click="refresh">{{ loading ? '读取中…' : '刷新状态' }}</button>
    <p v-if="error" role="alert">{{ error }}</p>
    <template v-if="data">
      <p v-if="!data.enabled">外部 MCP 已停用。</p>
      <p v-else-if="!data.servers.length">暂无有效的运维 MCP 服务配置。</p>
      <p v-else>当前注册状态来自现有发现缓存；不是对外部账号或员工权限的授权。</p>
      <p v-if="data.sampled_at">最近发现：{{ new Date(data.sampled_at * 1000).toLocaleString() }}</p>
      <article v-for="(server, index) in data.servers" :key="server.id + index">
        <h3>{{ server.id }}</h3>
        <p>{{ statusLabel(server.status) }} · {{ server.transport }}</p>
        <ul v-if="server.tools.length">
          <li v-for="tool in server.tools" :key="tool.name">{{ tool.name }} · {{ tool.read_only ? '只读声明已确认' : '写入或需审批' }}</li>
        </ul>
      </article>
      <article v-for="proposal in data.proposals || []" :key="proposal.id">
        <h3>X 官方文档 MCP · 连接提案</h3>
        <p>只读公开文档，不含 X 账号、私信或付费接口。</p>
        <a :href="proposal.documentation" target="_blank" rel="noopener noreferrer">官方公开文档地址</a>
        <details><summary>查看待审批配置</summary><pre>{{ JSON.stringify(proposal.config, null, 2) }}</pre></details>
        <template v-if="data.owner_grant">
          <p>{{ data.owner_grant.active ? '本人已授权，仍需真实发现和执行验证。' : '本人尚未授权。' }}</p>
          <label>员工 ID（留空仅本人小C）
            <input v-model="employeeId" maxlength="128" :disabled="loading || data.owner_grant.active">
          </label>
          <button v-if="!data.owner_grant.active" type="button" :disabled="loading" @click="decide(true)">批准固定文档服务</button>
          <template v-else>
            <button type="button" :disabled="loading" @click="testConnection">测试工具发现</button>
            <button type="button" :disabled="loading" @click="decide(false)">撤销本人授权</button>
          </template>
          <p v-if="testResult" role="status">{{ testResult }}</p>
        </template>
        <p v-else>需要符合原管理端本人授权条件后才可批准。</p>
      </article>
    </template>
    <p>这里只支持固定公开文档服务。其它服务须单独核对运维配置、身份和权限；不接受任意 URL、命令或凭据。</p>
  </section>
</template>

<script setup lang="ts">
import { onBeforeUnmount, onMounted, ref, watch } from 'vue'
import { safeJsonRequest } from '@/utils/safeJsonRequest'
import { captureAuthSession, getAuthSessionEpoch } from '@/utils/authSessionCache'
import { productReadAccountEpoch } from '@/utils/productReadAccountScope'

type InputStatus = {
  success: boolean
  enabled: boolean
  sampled_at: number | null
  owner_grant?: { revision: number; active: boolean; employee_id: string } | null
  proposals?: { id: string; documentation: string; config: unknown }[]
  servers: { id: string; transport: string; status: string; tools: { name: string; read_only: boolean }[] }[]
}
const data = ref<InputStatus | null>(null)
const error = ref('')
const employeeId = ref('')
const testResult = ref('')
const loading = ref(false)
let generation = 0
const statusLabels: Record<string, string> = {
  discovered: '已发现真实目录',
  unavailable: '发现不可用或没有允许的工具',
  identity_conflict: '配置标识冲突',
  not_observed: '尚未发现或采样已过期',
}
const statusLabel = (status: string) => statusLabels[status] || '状态未知'
async function refresh() {
  const id = ++generation
  const currentSession = captureAuthSession()
  data.value = null
  error.value = ''
  loading.value = true
  try {
    const result = await safeJsonRequest<InputStatus>('/api/aiopen/input/status')
    if (id !== generation || !currentSession()) return
    if (result.ok && result.data?.success && Array.isArray(result.data.servers)) {
      data.value = result.data
      employeeId.value = result.data.owner_grant?.employee_id || ''
    } else {
      error.value = result.status === 401 || result.status === 403
        ? '需要当前管理端本人授权登录。' : '输入目录暂不可读取。'
    }
  } catch {
    if (id === generation && currentSession()) error.value = '输入目录暂不可读取。'
  } finally {
    if (id === generation && currentSession()) loading.value = false
  }
}
async function decide(active: boolean) {
  const grant = data.value?.owner_grant
  if (!grant || loading.value) return
  const id = ++generation
  const currentSession = captureAuthSession()
  loading.value = true
  testResult.value = ''
  error.value = ''
  try {
    const result = await safeJsonRequest<{ success: boolean }>('/api/aiopen/input/x-docs/decision', {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ expected_revision: grant.revision, active, employee_id: active ? employeeId.value.trim() : '' }),
    })
    if (id !== generation || !currentSession()) return
    if (!result.ok || !result.data?.success) {
      data.value = null
      error.value = '授权未修改，请刷新核对。'
      return
    }
    await refresh()
  } catch {
    if (id === generation && currentSession()) {
      data.value = null
      error.value = '授权结果未确认，请刷新核对。'
    }
  } finally {
    if (id === generation && currentSession()) loading.value = false
  }
}
async function testConnection() {
  if (!data.value?.owner_grant?.active || loading.value) return
  const id = ++generation
  const currentSession = captureAuthSession()
  loading.value = true
  testResult.value = ''
  try {
    const result = await safeJsonRequest<{ success: boolean; tools: string[] }>('/api/aiopen/input/x-docs/test', { method: 'POST' })
    if (id !== generation || !currentSession()) return
    testResult.value = result.ok && result.data?.success && Array.isArray(result.data.tools)
      ? '实际发现：' + result.data.tools.join('、') + '。尚未执行工具。'
      : '未确认可用工具或授权已失效。'
    if (result.status === 403) data.value = null
  } catch {
    if (id === generation && currentSession()) testResult.value = '服务发现未成功。'
  } finally {
    if (id === generation && currentSession()) loading.value = false
  }
}
watch([getAuthSessionEpoch, productReadAccountEpoch], () => {
  ++generation
  data.value = null
  error.value = '账号已变化，请重新刷新。'
  testResult.value = ''
  employeeId.value = ''
  loading.value = false
}, { flush: 'sync' })
onMounted(refresh)
onBeforeUnmount(() => { ++generation })
</script>

<style scoped>
.input-status { padding: 24px; border-radius: 16px; border: 1px solid var(--xc-color-border, #aaa); }
.input-status article { padding: 12px 0; border-top: 1px solid var(--xc-color-border, #aaa); }
.input-status button { margin: 8px 0; }
</style>
