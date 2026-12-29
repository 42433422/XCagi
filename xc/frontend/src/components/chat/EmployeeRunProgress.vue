<template>
  <div v-if="visible.length" class="employee-progress" aria-label="已委派的AI员工">
    <button v-for="row in visible" :key="row.runId" type="button" class="employee-progress__row"
      :disabled="opening === row.runId" :aria-expanded="detail?.run_id === row.runId" @click="open(row)">
      <img v-if="avatar(row.employeeId)" :src="avatar(row.employeeId)" alt="" class="employee-progress__avatar" />
      <span v-else class="employee-progress__avatar employee-progress__fallback" aria-hidden="true">{{ row.name.slice(0, 1) }}</span>
      <strong>{{ row.name }}</strong><span>{{ statusLabel(row.status) }}</span><span aria-hidden="true">›</span>
    </button>
    <section v-if="detail && visible.some(row => row.runId === detail?.run_id)" class="employee-progress__detail" aria-label="员工任务详情">
      <header><strong>{{ visible.find(row => row.runId === detail?.run_id)?.name }} · {{ statusLabel(detail.status) }}</strong>
        <button type="button" @click="detail = undefined" aria-label="关闭员工任务详情">关闭</button></header>
      <p v-if="detail.message">任务目标：{{ detail.message }}</p>
      <AgentRunTrace v-if="detailTrace?.phases.length" :trace="detailTrace" :read-only="true" />
      <p v-if="detailSummary">{{ detailSummary }}</p>
      <AgentArtifactDownloadList v-if="detailFiles.length" :files="detailFiles" :scope="detail.run_id" />
    </section>
    <span v-if="unavailable" role="status">该员工任务详情暂不可用。</span>
  </div>
</template>
<script setup lang="ts">
import { computed, ref, watch } from 'vue'
import agentRunsApi, { type AgentRun } from '@/api/agentRuns'
import AgentRunTrace from './AgentRunTrace.vue'
import AgentArtifactDownloadList from './AgentArtifactDownloadList.vue'
import { readAgentArtifactDownloads } from '@/utils/agentArtifactDownloads'
import { asRecord, asArray, asString } from '@/utils/typeGuards'
import { normalizeTaskDisplayText } from '@/utils/chatTaskLabels'
import { fetchEmployeeDirectory, employeeDirectoryScope, type DirectoryEmployee } from '@/api/employeeDirectory'
import { employeeAvatarUrl } from '@/utils/employeeAvatar'
import { resolveSuperEmployeeAvatarSrc } from '@/constants/superEmployeeAvatars'
import { productReadAccountEpoch } from '@/utils/productReadAccountScope'
import { getAuthSessionEpoch } from '@/utils/authSessionCache'
import { buildAgentRunTraceFromEvents, withAgentRunReceipt, type AttachedEmployeeRun } from '@/utils/agentRunTraceModel'
const props = defineProps<{ parentRunId: string; children: AttachedEmployeeRun[] }>()
const directory = ref<DirectoryEmployee[]>([])
const unavailable = ref(false)
const opening = ref('')
const detail = ref<AgentRun>()
const detailTrace = computed(() => {
  const run = detail.value
  if (!run) return undefined
  const trace = buildAgentRunTraceFromEvents(asArray(run.events).filter(event => asRecord(event).run_id === run.run_id) as NonNullable<AgentRun['events']>, run.run_id)
  return ['completed', 'failed', 'cancelled', 'rejected', 'interrupted', 'timed_out'].includes(run.status)
    ? withAgentRunReceipt(trace, run.status) : trace
})
const detailFiles = computed(() => detail.value ? readAgentArtifactDownloads(detail.value.artifacts || [], detail.value.run_id) : [])
const detailSummary = computed(() => {
  const run = detail.value
  if (!run || !['completed', 'failed', 'cancelled', 'rejected', 'interrupted', 'timed_out'].includes(run.status)) return ''
  const output = asRecord(run.final_output)
  const body = asRecord(output.chat_payload)
  const business = asRecord(output.business_result)
  const summary = [business.summary, body.response, body.message, output.response, output.message, run.error]
    .map(value => asString(value)).find(value => value.trim()) || ''
  return normalizeTaskDisplayText(summary).slice(0, 800)
})
// The parent trace is supplied by the conversation mounted under this account.
// Reauthorization must remount the row; a stale trace cannot adopt another account.
const mountedScope = employeeDirectoryScope()
const mountedAuthEpoch = getAuthSessionEpoch()
const visible = computed(() => props.children.flatMap(row => {
  const found = directory.value.find(employee => employee.pack_id === row.employeeId)
  return found ? [{ ...row, name: found.label }] : []
}))
watch([() => props.parentRunId, () => props.children.map(child => `${child.runId}:${child.employeeId}`).join('\u0000'), productReadAccountEpoch, getAuthSessionEpoch], async (_, __, onCleanup) => {
  directory.value = []
  detail.value = undefined
  unavailable.value = false
  let active = true
  onCleanup(() => { active = false })
  const scope = employeeDirectoryScope()
  if (scope !== mountedScope || getAuthSessionEpoch() !== mountedAuthEpoch) return
  try {
    const rows = await fetchEmployeeDirectory()
    if (active && scope === employeeDirectoryScope() && getAuthSessionEpoch() === mountedAuthEpoch) directory.value = rows
  } catch { /* no authorized directory = no employee identity displayed */ }
}, { immediate: true })
function avatar(id: string): string { return resolveSuperEmployeeAvatarSrc(id) || employeeAvatarUrl(id) }
function statusLabel(status: string): string {
  if (['completed','succeeded'].includes(status)) return '已完成'
  if (['failed','timed_out'].includes(status)) return '未完成'
  if (['cancelled','interrupted'].includes(status)) return '已停止'
  if (['running','planning','retrying'].includes(status)) return '工作中'
  if (['queued','pending','created'].includes(status)) return '等待执行'
  return '等待状态更新'
}
async function open(row: AttachedEmployeeRun) {
  if (opening.value || employeeDirectoryScope() !== mountedScope || getAuthSessionEpoch() !== mountedAuthEpoch) return
  if (detail.value?.run_id === row.runId) { detail.value = undefined; return }
  detail.value = undefined
  const scope = employeeDirectoryScope()
  const parent = props.parentRunId
  opening.value = row.runId
  unavailable.value = false
  try {
    const result = await agentRunsApi.getRun(row.runId)
    const run = result.data
    const context = run?.metadata?.task_context as Record<string, unknown> | undefined
    const runtime = run?.metadata?.runtime_context as Record<string, unknown> | undefined
    if (scope !== employeeDirectoryScope() || getAuthSessionEpoch() !== mountedAuthEpoch || parent !== props.parentRunId ||
      !visible.value.some(item => item.runId === row.runId && item.employeeId === row.employeeId) ||
      !result.success || run?.run_id !== row.runId ||
      runtime?.parent_run_id !== parent || runtime?.employee_id !== row.employeeId ||
      typeof context?.task_id !== 'string' || !context.task_id.trim() ||
      (context.parent_run_id && context.parent_run_id !== parent)) throw new Error('unavailable')
    // A handoff can share the parent task ID. Render the exact authorized run
    // rather than navigating to whichever run is currently active for that task.
    detail.value = run
  } catch { if (scope === employeeDirectoryScope()) unavailable.value = true }
  finally { opening.value = '' }
}
</script>
<style scoped>
.employee-progress { display: flex; flex-wrap: wrap; gap: 4px 8px; margin: 4px 0; }
.employee-progress__row { display: inline-flex; align-items: center; gap: 6px; color: inherit; background: transparent; border: 0; padding: 2px 4px; font: inherit; font-size: 12px; cursor: pointer; }
.employee-progress__avatar { width: 22px; height: 22px; border-radius: 50%; object-fit: cover; flex: none; }
.employee-progress__detail { flex-basis: 100%; margin: 2px 4px; padding: 8px 10px; border: 1px solid var(--chat-border, currentColor); border-radius: 8px; font-size: 12px; }
.employee-progress__detail header { display: flex; justify-content: space-between; gap: 8px; }
.employee-progress__detail header button { color: inherit; background: transparent; border: 0; cursor: pointer; }
.employee-progress__detail p { margin: 6px 0; overflow-wrap: anywhere; }
.employee-progress__fallback { display: inline-grid; place-items: center; background: var(--trace-background, transparent); }
</style>
