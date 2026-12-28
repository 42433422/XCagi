<template>
  <div v-if="visible.length" class="employee-progress" aria-label="已委派的AI员工">
    <button v-for="row in visible" :key="row.runId" type="button" class="employee-progress__row"
      :disabled="opening === row.runId" @click="open(row)">
      <img v-if="avatar(row.employeeId)" :src="avatar(row.employeeId)" alt="" class="employee-progress__avatar" />
      <span v-else class="employee-progress__avatar employee-progress__fallback" aria-hidden="true">{{ row.name.slice(0, 1) }}</span>
      <strong>{{ row.name }}</strong><span>{{ statusLabel(row.status) }}</span><span aria-hidden="true">›</span>
    </button>
    <span v-if="unavailable" role="status">该员工任务详情暂不可用。</span>
  </div>
</template>
<script setup lang="ts">
import { computed, ref, watch } from 'vue'
import { useRouter } from 'vue-router'
import agentRunsApi from '@/api/agentRuns'
import { fetchEmployeeDirectory, employeeDirectoryScope, type DirectoryEmployee } from '@/api/employeeDirectory'
import { employeeAvatarUrl } from '@/utils/employeeAvatar'
import { resolveSuperEmployeeAvatarSrc } from '@/constants/superEmployeeAvatars'
import { productReadAccountEpoch } from '@/utils/productReadAccountScope'
import { getAuthSessionEpoch } from '@/utils/authSessionCache'
import type { AttachedEmployeeRun } from '@/utils/agentRunTraceModel'
const props = defineProps<{ parentRunId: string; children: AttachedEmployeeRun[] }>()
const router = useRouter()
const directory = ref<DirectoryEmployee[]>([])
const unavailable = ref(false)
const opening = ref('')
// The parent trace is supplied by the conversation mounted under this account.
// Reauthorization must remount the row; a stale trace cannot adopt another account.
const mountedScope = employeeDirectoryScope()
const mountedAuthEpoch = getAuthSessionEpoch()
const visible = computed(() => props.children.flatMap(row => {
  const found = directory.value.find(employee => employee.pack_id === row.employeeId)
  return found ? [{ ...row, name: found.label }] : []
}))
watch([() => props.children.map(child => child.employeeId).join('\u0000'), productReadAccountEpoch, getAuthSessionEpoch], async (_, __, onCleanup) => {
  directory.value = []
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
    const conversation = typeof context.conversation_id === 'string' ? context.conversation_id : context.task_id
    await router.push({ name: 'task-workspace', params: { taskId: context.task_id }, query: { conversation } })
  } catch { if (scope === employeeDirectoryScope()) unavailable.value = true }
  finally { opening.value = '' }
}
</script>
<style scoped>
.employee-progress { display: flex; flex-wrap: wrap; gap: 4px 8px; margin: 4px 0; }
.employee-progress__row { display: inline-flex; align-items: center; gap: 6px; color: inherit; background: transparent; border: 0; padding: 2px 4px; font: inherit; font-size: 12px; cursor: pointer; }
.employee-progress__avatar { width: 22px; height: 22px; border-radius: 50%; object-fit: cover; flex: none; }
.employee-progress__fallback { display: inline-grid; place-items: center; background: var(--trace-background, transparent); }
</style>
