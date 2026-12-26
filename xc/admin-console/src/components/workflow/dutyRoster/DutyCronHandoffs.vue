<script lang="ts">
import { onScopeDispose, ref, shallowReactive, watch } from 'vue'
import api from '@host/api/core'
import { useAgentTaskCenterStore } from '@host/stores/agentTaskCenter'
import { getAuthSessionEpoch } from '@host/utils/authSessionCache'
import { productReadAccountEpoch } from '@host/utils/productReadAccountScope'

type Order = {
  task_id: string
  params: {
    employee_id: string
    task: string
    input: {
      management_skill_id?: string
      management_source_ref: { job_run_id: number; scheduled_for: string; contract_sha256: string; job_id: string }
    }
  }
}
const path = '/api/xcmax/market-proxy/admin/duty-graph/handoffs'
const read = { retry: false, quiet: true, authRetried: true }
const detailFor = (id: number) => api.get<{ original_order?: Order; can_accept?: boolean }>(path + '/cron/' + id, {}, read)
async function missing(task: string) {
  try { await api.get('/api/agent/tasks/' + encodeURIComponent(task), {}, read) }
  catch (error) {
    if ((error as { status?: number }).status === 404) return true
    throw error
  }
  return false
}
async function dispatch(item: Order) {
  const result = await api.post<{ success: boolean; data?: { run_id?: string } }>('/api/agent/tasks', item, read)
  if (!result.success || !result.data?.run_id) throw new Error()
}

// A reviewed contract lives only for this tab and this authenticated account.
const subscriptions = shallowReactive(new Map<string, AbortController>())
const alerts = shallowReactive(new Map<string, string>())
function stop(job: string) {
  subscriptions.get(job)?.abort()
  subscriptions.delete(job)
}
watch([productReadAccountEpoch, getAuthSessionEpoch], () => {
  subscriptions.forEach((_, job) => stop(job))
  alerts.clear()
}, { flush: 'sync' })

function subscribe(item: Order, latest: number) {
  const { employee_id, input } = item.params
  const { job_id: job, contract_sha256: digest, job_run_id } = input.management_source_ref
  if (!job || !digest || subscriptions.has(job)) return
  const controller = new AbortController()
  subscriptions.set(job, controller)
  alerts.delete(job)
  let timer: ReturnType<typeof setTimeout>
  controller.signal.addEventListener('abort', () => clearTimeout(timer), { once: true })
  const since = Date.now()
  let cursor = Math.max(job_run_id, latest)
  const options = { ...read, signal: controller.signal }
  async function poll() {
    if (controller.signal.aborted) return
    try {
      const page = await api.get<{ kind: string; records: number[] }>(path, { kind: 'cron', employee_id, limit: 30 }, options)
      if (page.kind !== 'cron' || !page.records.every(id => Number.isSafeInteger(id) && id > 0)) throw new Error()
      const fresh = page.records.filter(id => id > cursor)
      if (fresh.length === 30) throw new Error()
      for (const id of fresh.sort((a, b) => a - b)) {
        if (controller.signal.aborted) return
        const detail = await detailFor(id)
        const next = detail.original_order
        const source = next?.params.input.management_source_ref
        cursor = id
        if (!source || source.job_run_id !== id || next?.params.employee_id !== employee_id) throw new Error()
        if (source.job_id !== job) continue
        if (detail.can_accept !== true || source.contract_sha256 !== digest || !next.task_id) throw new Error()
        const due = Date.parse(source.scheduled_for)
        if (!Number.isFinite(due) || (due > since && Date.now() - due > 300_000)) throw new Error()
        if (due <= since || controller.signal.aborted || !await missing(next.task_id)) continue
        if (controller.signal.aborted) return
        await dispatch(next)
      }
      if (!controller.signal.aborted) timer = setTimeout(poll, 60_000)
    } catch {
      if (controller.signal.aborted) return
      stop(job)
      alerts.set(job, '自动接单已暂停，请核对授权和原回执。')
    }
  }
  void poll()
}
</script>

<script setup lang="ts">
const props = defineProps<{ employeeId?: string; maintenance?: boolean }>()
const center = useAgentTaskCenterStore()
const records = ref<number[]>([])
const selected = ref<number>()
const order = ref<Order>()
const message = ref('')
const busy = ref(false)
const ready = ref(false)
const refused = ref(false)
const expanded = ref(false)
const more = ref(false)
let epoch = 0

function reset() {
  epoch++
  busy.value = ready.value = refused.value = expanded.value = more.value = false
  order.value = selected.value = undefined
  records.value = []
  message.value = ''
}
watch([() => props.employeeId, productReadAccountEpoch, getAuthSessionEpoch], reset, { flush: 'sync' })
onScopeDispose(reset)

async function list(append = false) {
  if (busy.value) return
  if (!append) reset()
  const start = epoch
  expanded.value = busy.value = true
  message.value = ''
  try {
    const page = await api.get<{ kind: string; records: number[] }>(path, {
      kind: 'cron', ...(props.employeeId ? { employee_id: props.employeeId } : {}), limit: 30, before_id: records.value.at(-1),
    }, read)
    if (start !== epoch) return
    if (page.kind !== 'cron' || !Array.isArray(page.records)
      || !page.records.every(id => Number.isSafeInteger(id) && id > 0)) throw new Error()
    records.value.push(...page.records)
    more.value = page.records.length === 30
    if (!records.value.length) message.value = '当前没有待交接的定时回执。'
  } catch {
    if (start === epoch) message.value = '暂时无法读取定时回执，请检查管理端连接。'
  } finally {
    if (start === epoch) busy.value = false
  }
}

async function preview() {
  const id = selected.value
  if (busy.value || (!id && !props.maintenance)) return
  expanded.value = true
  const start = epoch
  busy.value = true
  order.value = undefined
  ready.value = refused.value = false
  message.value = ''
  try {
    const detail = props.maintenance
      ? await api.get<{ original_order?: Order; requires_reconciliation?: boolean; run_id?: string }>(path + '/maintenance', {}, read)
      : await detailFor(id!)
    if (start !== epoch) return
    if (props.maintenance && !detail.original_order) {
      message.value = 'requires_reconciliation' in detail && detail.requires_reconciliation
        ? `原自维护回执 ${detail.run_id} 缺少可核验的任务原文，请核对来源。` : '暂无可交接的自维护任务。'
      return
    }
    const item = detail.original_order
    if (!item?.task_id || (props.employeeId && item.params.employee_id !== props.employeeId)
      || item.params.input.management_source_ref.job_run_id !== id) {
      message.value = '原回执需要核对或审批，暂不能直接派工。'
      return
    }
    order.value = item
    if (!props.maintenance && (!('can_accept' in detail) || detail.can_accept !== true)) {
      refused.value = true
      message.value = '当前账号只能预览，请使用获准派工的平台管理员账号。'
      return
    }
    // Market receipts remain deferred. Check for prior host admission on reopen.
    try {
      const absent = await missing(item.task_id)
      if (start !== epoch) return
      ready.value = absent
      if (!absent) message.value = '已有原任务，请核对执行结果。'
    } catch {
      if (start === epoch) message.value = '无法确认原任务状态，请稍后重新读取。'
    }
  } catch {
    if (start === epoch) message.value = '读取原回执失败，请刷新。'
  } finally {
    if (start === epoch) busy.value = false
  }
}

async function submit() {
  if (!ready.value || busy.value || !order.value) return
  const start = epoch
  busy.value = true
  ready.value = false
  try {
    await dispatch(order.value)
    if (start !== epoch) return
    message.value = '小 X 已受理，请在原任务查看审批和结果。'
  } catch (error) {
    if (start !== epoch) return
    const status = (error as { status?: number }).status
    if (status === 401 || status === 403 || status === 422) {
      refused.value = true
      message.value = status === 403 ? '接单被拒绝，请核对当前账号的管理主机派工权限。'
        : status === 401 ? '登录已失效，请重新登录后读取回执。'
          : '原始回执格式无效，请核对来源。'
      return
    }
    message.value = status === 409 ? '回执已变化或有人接单，请核对原任务。'
      : '未确认受理，请核对原任务，勿重复派工。'
  } finally {
    if (start === epoch) busy.value = false
  }
}
</script>

<template>
  <section class="handoffs" :aria-label="maintenance ? '自维护交接' : '定时任务交接'">
    <button v-if="maintenance" class="dg-btn dg-btn--outline" :disabled="busy" @click="preview">核对最近一次自维护交接</button>
    <button v-else class="dg-btn dg-btn--outline" :disabled="busy" @click="list()">
      {{ expanded ? '刷新定时回执' : '查看定时交接' }}
    </button>
    <template v-if="!maintenance">
      <button v-for="job in subscriptions.keys()" :key="job" class="dg-btn dg-btn--outline" @click="stop(job)">停止自动接单 · {{ job }}</button>
      <span v-for="[job, alert] in alerts" :key="job" role="alert">{{ job }} · {{ alert }}</span>
    </template>
    <template v-if="expanded">
      <select v-if="records.length" v-model="selected" aria-label="定时回执" :disabled="busy" @change="preview">
        <option disabled :value="undefined">选择原始回执</option>
        <option v-for="id in records" :key="id" :value="id">#{{ id }}</option>
      </select>
      <button v-if="more" class="dg-btn dg-btn--ghost" :disabled="busy" @click="list(true)">更早</button>
      <button class="dg-btn dg-btn--ghost" :disabled="busy" @click="reset">收起</button>
      <p v-if="order">
        {{ maintenance ? '自维护 · 请核对原文及授权后派工' : order.params.input.management_source_ref.scheduled_for }} · {{ order.params.employee_id }}
        {{ order.params.input.management_skill_id }} · {{ order.task_id }}<br>{{ order.params.task }}
      </p>
      <button v-if="!maintenance && order && !busy && !refused && order.params.input.management_source_ref.contract_sha256
        && !subscriptions.has(order.params.input.management_source_ref.job_id)" class="dg-btn dg-btn--outline"
        @click="subscribe(order, records[0])">本页签登录期间自动接取此任务后续轮次</button>
      <button v-if="ready" class="dg-btn dg-btn--outline" :disabled="busy" @click="submit">交给小 X</button>
      <button v-if="order && !ready && !refused" class="dg-btn dg-btn--outline" :disabled="busy"
        @click="center.openTask(order.task_id)">核对原任务</button>
      <span role="status">{{ busy ? '处理中…' : message }}</span>
    </template>
  </section>
</template>

<style scoped>
.handoffs { display: flex; flex-wrap: wrap; align-items: center; gap: 8px; padding: 4px 16px;
  font-size: 13px; flex: none; max-height: 35vh; overflow: auto; }
.handoffs p { flex-basis: 100%; margin: 0; white-space: pre-line; overflow-wrap: anywhere; line-height: 1.6; }
</style>
