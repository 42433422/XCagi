<template>
  <section v-if="userId" class="admin-private-delivery" aria-label="客户定制交付状态">
    <header class="admin-private-delivery__head">
      <div>
        <h4>客户定制清单与交付状态</h4>
        <p class="muted">查看业务模块与 AI 员工每个节点的阶段、确认和返工记录；行业通用包不在此列。</p>
      </div>
      <button type="button" class="btn btn-secondary btn-sm" :disabled="loading || sending || moreInstallLoading" @click="load">
        {{ loading ? '读取中…' : '刷新交付状态' }}
      </button>
    </header>
    <div class="admin-private-delivery__send" aria-label="直接发送定制员工">
      <div>
        <strong>直接发送定制员工</strong>
        <p class="muted">仅显示该账号待发送、待核实或版本有变化的定制员工。账号授权与客户首次使用分开核对。</p>
      </div>
      <div v-if="listError" role="alert">{{ listError }}</div>
      <div v-else class="admin-private-delivery__send-row">
        <select v-model="selectedModId" aria-label="待发送的定制员工" :disabled="loading || sending || !pending.length">
          <option value="">{{ loading ? '读取中…' : pending.length ? '选择定制员工包…' : '暂无待发送的定制员工' }}</option>
          <option v-for="emp in pending" :key="emp.id" :value="emp.id" :disabled="needsReview(emp)">
            {{ emp.name }}（{{ emp.id }} · {{ versionLabel(emp.version) }}）{{ pendingLabel(emp) }}
          </option>
        </select>
        <input v-model="sendNote" type="text" maxlength="120" placeholder="备注（可选）" :disabled="sending" />
        <button type="button" class="btn btn-primary btn-sm" :disabled="!canSend || loading || sending" @click="sendEmployee">
          {{ sending ? '发送中…' : '发送给该账号' }}
        </button>
      </div>
      <p v-if="pending.some(needsReview)" class="muted">
        待核实项暂不可直接重发，请核对原回执后通过正式交付工单处理；已确认的升级包可正常选择。
      </p>
      <div v-if="sendError" class="admin-entitlements-alert admin-entitlements-alert--soft" role="alert">
        {{ sendError }}
      </div>
      <div v-if="sendMessage" class="admin-private-delivery__send-ok" role="status">{{ sendMessage }}</div>
      <details v-if="!listError" :key="userId" class="admin-private-delivery__history">
        <summary>账号授权已交付（{{ delivered.length }}）</summary>
        <p v-if="!delivered.length" class="muted">{{ loading ? '读取中…' : '该账号暂无已确认的交付回执。' }}</p>
        <article v-for="row in delivered" :key="row.mod_id">
          <strong>{{ row.name || row.mod_id }}</strong> · {{ versionLabel(row.version) }}
          <code>{{ row.mod_id }}</code>
          <p>账号授权时间：{{ formatTime(row.sent_at) }} · 发送人：{{ row.sent_by || '—' }}</p>
          <p v-if="row.note">备注：{{ row.note }}</p>
          <small v-if="!installed.has(row.mod_id)">本机未安装，仍保留交付记录。</small>
          <small v-else-if="installed.get(row.mod_id)?.version !== row.version">本机版本不同，请在待发送列表核对版本后手动发送。</small>
        </article>
      </details>
      <details :key="'client-' + userId" class="admin-private-delivery__history">
        <summary>客户电脑安装回传（{{ installReceipts.length }}）与首次使用</summary>
        <p class="muted">先登记此账号获准的精确签名员工包版本。登记不会安装、发送或公开包文件。</p>
        <div class="admin-private-delivery__send-row">
          <input
            :key="'receipt-file-' + userId + ':' + authorizeFileEpoch"
            type="file"
            accept=".xcemp"
            aria-label="选择签名员工包"
            :disabled="authorizing"
            @change="chooseReceiptPackage"
          />
          <button type="button" class="btn btn-secondary btn-sm" :disabled="!authorizeFile || authorizing" @click="authorizeReceiptPackage">
            {{ authorizing ? '登记中…' : '登记此账号的回传授权' }}
          </button>
        </div>
        <p v-if="authorizeMessage" role="status">{{ authorizeMessage }}</p>
        <p v-if="installReceiptError" role="alert">{{ installReceiptError }}</p>
        <p v-else-if="!installReceipts.length" class="muted">{{ loading ? '读取中…' : '暂无客户电脑回传，不代表已安装或未安装。' }}</p>
        <p v-else class="muted">按本账号和签名包汇总。客户端收件报告不能证明发送渠道，跨电脑历史不能证明当前安装或首次使用已验收。</p>
        <p v-if="loading || installReceiptAfter || installReceiptError">回传记录不完整，验收进度未知。</p>
        <p v-else-if="!progress.size">文件发送、安装回传、同账号目录可见、可打开、首次使用均未知。</p>
        <section v-for="[key, steps] in progress" :key="key" aria-label="客户使用进度">
          <strong>{{ key }}</strong>
          <p v-for="(label, i) in milestones" :key="label">{{ label }}：{{ steps[i] ? installStageLabel(steps[i].stage) + '（待核验）' : '未知' }}</p>
        </section>
        <article v-for="receipt in installReceipts" :key="receipt.receipt_id">
          <strong>{{ receipt.artifact_id }} · {{ versionLabel(receipt.installed_version) }}</strong>
          <p>{{ installStageLabel(receipt.stage) }} · 待核验（尚无独立安装证明）</p>
          <p>客户端观测：{{ formatTime(receipt.observed_at) }} · 服务端接收：{{ formatTime(receipt.received_at) }}</p>
          <code>SHA-256 {{ receipt.package_sha256 }}</code>
        </article>
        <button
          v-if="installReceiptAfter"
          type="button"
          class="btn btn-secondary btn-sm"
          :disabled="moreInstallLoading || loading"
          @click="loadMoreInstallReceipts"
        >
          加载更多回传
        </button>
      </details>
    </div>
    <div v-if="error" class="admin-entitlements-alert admin-entitlements-alert--soft" role="status">
      {{ error }}
    </div>
    <div v-else-if="loading" class="admin-private-delivery__empty muted">正在读取客户交付状态…</div>
    <div v-else-if="!projects.length" class="admin-private-delivery__empty muted">该用户还没有客户私有 Mod 交付状态。</div>
    <div v-else class="admin-private-delivery__projects">
      <article v-for="project in projects" :key="project.mod_id" class="admin-private-delivery__project">
        <header class="admin-private-delivery__project-head">
          <div>
            <strong>{{ project.name }}</strong><code>{{ project.mod_id }}</code>
          </div>
          <span class="admin-private-delivery__overall" :data-status="project.overall_status">
            {{ project.overall_label }}
          </span>
        </header>
        <div class="admin-private-delivery__tracks">
          <section v-for="track in tracks" :key="track.key" class="admin-private-delivery__track">
            <div class="admin-private-delivery__track-head">
              <strong>{{ track.label }}</strong><span>{{ stageLabel(project, track.key) }}</span>
            </div>
            <small v-if="deliveryTrack(project, track.key)?.updated_at" class="muted">
              最近更新：{{ formatTime(deliveryTrack(project, track.key)?.updated_at) }}
            </small>
            <ul v-if="nodes(project, track.key).length" class="admin-private-delivery__nodes">
              <li v-for="node in nodes(project, track.key)" :key="node.id" :data-status="node.status || 'production'">
                <div class="admin-private-delivery__node-head">
                  <strong>{{ node.label || node.id }}</strong>
                  <span class="admin-private-delivery__node-status" :data-status="node.status || 'production'">
                    {{ nodeStatusLabel(node) }}
                  </span>
                </div>
                <small v-if="nodeNote(node)">{{ nodeNote(node) }}</small>
              </li>
            </ul>
            <small v-else class="muted">该轨道未声明定制清单节点</small>
            <ul v-if="timeline(project, track.key).length" class="admin-private-delivery__timeline">
              <li v-for="event in timeline(project, track.key)" :key="`${event.at}:${event.status}`">
                <span>{{ event.status_label }}</span>
                <small
                  >{{ formatTime(event.at) }}<template v-if="event.note"> · {{ event.note }}</template></small
                >
              </li>
            </ul>
            <small v-else class="muted">暂无确认或返工记录</small>
          </section>
        </div>
      </article>
    </div>
  </section>
</template>

<script setup lang="ts">
import { computed, onBeforeUnmount, ref, watch } from 'vue'
import { xcmaxAdminApi } from '@/api/xcmaxAdmin'

type TrackKey = 'modules' | 'business' | 'employees'
type DeliveryEvent = { status?: string; status_label?: string; at?: string; note?: string }
type Track = { status?: string; updated_at?: string; timeline?: DeliveryEvent[] }
type Node = Track & { id: string; label?: string; status_label?: string }
type Project = {
  mod_id: string
  name: string
  overall_status?: string
  overall_label?: string
  tracks?: Partial<Record<TrackKey, Track>>
  track_nodes?: Partial<Record<'modules' | 'employees', Node[]>>
  stage_labels?: Partial<Record<TrackKey, Record<string, string>>>
}

type Receipt = {
  payload_sha256?: string
  attempt_id?: string
  market_user_id: number
  mod_id: string
  name?: string
  version?: string
  delivery_status?: string
  sent_at?: string
  sent_by?: string
  note?: string
}

type InstallReceipt = {
  market_user_id: number
  receipt_id: string
  artifact_id: string
  installed_version: string
  package_sha256: string
  stage: string
  observed_at?: string
  received_at?: string
  verification_status?: string
}
const installReceipts = ref<InstallReceipt[]>([])
const installReceiptError = ref('')
const installReceiptAfter = ref('')
const authorizeFile = ref<File | null>(null)
const authorizeFileEpoch = ref(0)
const authorizing = ref(false)
const authorizeMessage = ref('')
function chooseReceiptPackage(event: Event) {
  authorizeMessage.value = ''
  authorizeFile.value = null
  const file = (event.target as HTMLInputElement).files?.[0]
  if (!file) return
  if (!file.name.toLowerCase().endsWith('.xcemp') || file.size <= 0 || file.size > 16 * 1024 * 1024) {
    authorizeMessage.value = '请选择不超过 16 MiB 的已签名 .xcemp 员工包。'
    authorizeFileEpoch.value++
    return
  }
  authorizeFile.value = file
}
async function authorizeReceiptPackage() {
  const uid = props.userId
  const file = authorizeFile.value
  const token = generation
  if (!uid || !file || authorizing.value) return
  authorizing.value = true
  authorizeMessage.value = ''
  try {
    const buffer = new Uint8Array(await file.arrayBuffer())
    if (token !== generation) return
    // Chunk the conversion rather than spreading a whole 16 MiB buffer.
    let binary = ''
    for (let offset = 0; offset < buffer.length; offset += 0x4000) {
      binary += String.fromCharCode(...buffer.subarray(offset, offset + 0x4000))
    }
    const response = (await xcmaxAdminApi.authorizeUserEmployeeInstallReceipt(uid, btoa(binary))) as {
      success?: boolean
      data?: { market_user_id?: number }
    }
    if (token !== generation) return
    if (response.success !== true || response.data?.market_user_id !== uid) throw new Error('授权回执未确认')
    authorizeMessage.value = '该账号的签名包回传授权已登记。仍需等待客户电脑回传。'
    authorizeFile.value = null
    authorizeFileEpoch.value++
  } catch {
    if (token === generation) authorizeMessage.value = '回传授权未确认，请核对签名包和账号后再处理。'
  } finally {
    if (token === generation) authorizing.value = false
  }
}
const moreInstallLoading = ref(false)
const milestones = ['文件发送', '安装回传', '同账号目录可见', '可打开', '首次使用']
const stages = ['file_received', 'installed', 'directory_visible', 'opened', 'first_used']
function installStageLabel(stage: string) {
  return ['客户端报告收到文件', '客户端报告安装成功', '客户端报告目录可见', '客户端报告打开成功', '客户端报告首次使用成功'][stages.indexOf(stage)]
    || (stage === 'uninstalled' ? '客户端报告卸载' : stage === 'install_failed' ? '客户端报告安装失败' : '未知客户端状态')
}
const progress = computed(() => {
  const packages = new Map<string, InstallReceipt[]>()
  if (installReceiptAfter.value || installReceiptError.value || loading.value) return packages
  for (const row of installReceipts.value) {
    if (row.market_user_id !== props.userId || !row.artifact_id || !row.installed_version || !/^[a-f0-9]{64}$/.test(row.package_sha256)) continue
    const key = [row.artifact_id, row.installed_version, row.package_sha256].join(' · ')
    const steps: InstallReceipt[] = packages.get(key) || []
    packages.set(key, steps)
    const i = stages.indexOf(row.stage)
    if (i <= 1) steps.splice(i === 0 ? 0 : 1)
    const time = Date.parse(row.observed_at || '')
    if (i < 0 || !Number.isFinite(time) || !Number.isFinite(Date.parse(row.received_at || ''))) continue
    if (i === 1 && time < Date.parse(steps[0]?.observed_at || '')) steps.length = 0
    if (i <= 1 || (steps[0] && time >= Date.parse(steps[i - 1]?.observed_at || ''))) steps[i] ??= row
  }
  return packages
})
type EmployeeOption = Pick<Receipt, 'version' | 'payload_sha256'> & {
  id: string; name: string; sent?: boolean; sent_record?: Receipt | null
}
const props = defineProps<{ userId: number | null; username?: string }>()
const projects = ref<Project[]>([])
const loading = ref(false)
const error = ref('')
const employees = ref<EmployeeOption[]>([])
const listError = ref('')
const assignments = ref<Receipt[]>([])
const installed = computed(() => new Map(employees.value.map((emp) => [emp.id, emp])))
const delivered = computed(() =>
  assignments.value.filter((row) => {
    if (row.market_user_id !== props.userId || row.delivery_status !== 'delivered' || !row.sent_at) return false
    const emp = installed.value.get(row.mod_id)
    if (!emp) return true
    const record = emp.sent_record
    return (
      emp.sent === true &&
      !!record &&
      record.market_user_id === props.userId &&
      record.mod_id === row.mod_id &&
      record.delivery_status === 'delivered' &&
      record.version === row.version &&
      record.payload_sha256 === row.payload_sha256 &&
      record.sent_at === row.sent_at &&
      record.attempt_id === row.attempt_id
    )
  }),
)
const receipts = computed(() => new Map(delivered.value.map((row) => [row.mod_id, row])))
const pending = computed(() => employees.value.filter((emp) => {
  const receipt = receipts.value.get(emp.id)
  return !emp.version?.trim() || receipt?.version !== emp.version ||
    (!!receipt?.payload_sha256 && receipt.payload_sha256 !== emp.payload_sha256)
}))
function versionLabel(version?: string) {
  return version ? 'v' + version : '版本未知'
}
function pendingLabel(emp: EmployeeOption) {
  const receipt = receipts.value.get(emp.id)
  if (receipt) return ' · 已交付 ' + versionLabel(receipt.version) + '，请核对版本'
  return needsReview(emp) ? ' · 交付待核实（不可直接重发）' : ''
}
const selectedModId = ref('')
const uncertain = ref(new Set<string>())
function sendKey(emp: EmployeeOption) {
  return JSON.stringify([props.userId, emp.id, emp.version, emp.payload_sha256])
}
function needsReview(emp: EmployeeOption) {
  const receipt = receipts.value.get(emp.id)
  return !emp.version?.trim() || !/^[0-9a-f]{64}$/.test(emp.payload_sha256 || '') ||
    (receipt?.version === emp.version && !!receipt?.payload_sha256 && receipt.payload_sha256 !== emp.payload_sha256) || (emp.sent === true && !receipts.value.has(emp.id)) || uncertain.value.has(sendKey(emp))
}
const canSend = computed(() => pending.value.some((emp) => emp.id === selectedModId.value && !needsReview(emp)))
const sendNote = ref('')
const sending = ref(false)
const sendError = ref('')
const sendMessage = ref('')
const tracks: { key: TrackKey; label: string }[] = [
  { key: 'modules', label: '业务模块' },
  { key: 'employees', label: 'AI 员工' },
]
const labels: Record<string, string> = {
  production: '制作中',
  testing: '测试中',
  rework: '返工中',
  acceptance: '验收中',
  delivered: '已交付',
}

function deliveryTrack(project: Project, key: TrackKey) {
  return key === 'modules' ? project.tracks?.modules || project.tracks?.business || null : project.tracks?.[key] || null
}
function stageLabel(project: Project, key: TrackKey) {
  const status = String(deliveryTrack(project, key)?.status || 'production')
  return (
    project.stage_labels?.[key]?.[status] ||
    (key === 'modules' ? project.stage_labels?.business?.[status] : undefined) ||
    labels[status] ||
    status
  )
}
function nodes(project: Project, key: TrackKey): Node[] {
  const canonical = key === 'business' ? 'modules' : key
  const value = project.track_nodes?.[canonical as 'modules' | 'employees']
  return Array.isArray(value) ? value : []
}
function nodeStatusLabel(node: Node) {
  const status = String(node.status || 'production')
  return node.status_label || labels[status] || status
}
function nodeNote(node: Node) {
  const rows = Array.isArray(node.timeline) ? node.timeline : []
  for (let i = rows.length - 1; i >= 0; i -= 1) {
    const note = String(rows[i]?.note || '').trim()
    if (note) return note
  }
  return ''
}
function timeline(project: Project, key: TrackKey) {
  return (deliveryTrack(project, key)?.timeline || [])
    .slice(-5)
    .reverse()
    .map((event) => ({
      ...event,
      status_label: event.status_label || labels[String(event.status || '')] || event.status || '状态变更',
    }))
}
function formatTime(value?: string) {
  const raw = String(value || '').trim()
  if (!raw) return '—'
  const date = new Date(raw)
  return Number.isNaN(date.getTime()) ? raw : date.toLocaleString()
}
// One generation per customer selection, including A → B → A.
let generation = 0
onBeforeUnmount(() => {
  generation++
})
async function loadEmployees(uid: number, token: number) {
  listError.value = ''
  try {
    const body = (await xcmaxAdminApi.listUserCustomEmployees(uid, props.username || '')) as {
      success?: boolean
      data?: { market_user_id: number; employees: EmployeeOption[]; assignments: Receipt[] }
    }
    if (token !== generation) return
    const data = body.data
    if (!body.success || data?.market_user_id !== uid || !Array.isArray(data.employees) || !Array.isArray(data.assignments)) {
      throw new Error('账号或回执数据不匹配')
    }
    employees.value = data.employees
    assignments.value = data.assignments
  } catch {
    if (token !== generation) return
    employees.value = []
    assignments.value = []
    listError.value = '定制员工回执读取失败，请刷新核对后再发送。'
  }
}
async function loadProjects(uid: number, token: number) {
  error.value = ''
  try {
    const body = (await xcmaxAdminApi.getUserPrivateDelivery(uid)) as {
      data?: { market_user_id?: number; projects?: Project[] }
    }
    if (token !== generation) return
    if (body.data?.market_user_id != null && body.data.market_user_id !== uid) throw new Error('账号不匹配')
    projects.value = Array.isArray(body.data?.projects) ? body.data.projects : []
  } catch (cause) {
    if (token !== generation) return
    projects.value = []
    error.value = `客户交付状态读取失败：${cause instanceof Error ? cause.message : String(cause)}`
  }
}
async function loadClientReceipts(uid: number, token: number, after = '') {
  installReceiptError.value = ''
  try {
    const body = (await xcmaxAdminApi.getUserEmployeeInstallReceipts(uid, after)) as {
      success?: boolean
      data?: { market_user_id?: number; receipts?: InstallReceipt[]; next_after?: number | null }
    }
    if (token !== generation) return
    const data = body.data
    if (
      body.success !== true ||
      data?.market_user_id !== uid ||
      !Array.isArray(data.receipts) ||
      data.receipts.some((row) => row?.market_user_id !== uid || !row.receipt_id || row.verification_status !== 'pending_verification')
    )
      throw new Error('账号回传不匹配')
    const next = data.next_after
    if (next != null && (!Number.isSafeInteger(next) || next <= 0 || next <= Number(after || 0))) {
      throw new Error('回传分页断点无效')
    }
    installReceipts.value = after
      ? [
          ...installReceipts.value,
          ...data.receipts.filter((row) => !installReceipts.value.some((prior) => prior.receipt_id === row.receipt_id)),
        ]
      : data.receipts
    installReceiptAfter.value = next == null ? '' : String(next)
  } catch {
    if (token !== generation) return
    if (!after) {
      installReceipts.value = []
      installReceiptAfter.value = ''
    }
    installReceiptError.value = '客户电脑安装回传读取失败，请刷新核对。'
  }
}
async function loadMoreInstallReceipts() {
  const uid = props.userId
  const token = generation
  if (!uid || !installReceiptAfter.value || moreInstallLoading.value || loading.value) return
  moreInstallLoading.value = true
  await loadClientReceipts(uid, token, installReceiptAfter.value)
  if (token === generation) moreInstallLoading.value = false
}
async function load() {
  const uid = props.userId
  if (!uid || loading.value) return
  const token = generation
  loading.value = true
  selectedModId.value = ''
  sendMessage.value = ''
  sendError.value = ''
  await Promise.all([loadEmployees(uid, token), loadProjects(uid, token), loadClientReceipts(uid, token)])
  if (token === generation) loading.value = false
}
async function sendEmployee() {
  const uid = props.userId
  const emp = pending.value.find((item) => item.id === selectedModId.value)
  if (!uid || !emp || needsReview(emp) || sending.value || loading.value || listError.value) return
  const token = generation
  const key = sendKey(emp)
  uncertain.value.add(key)
  sending.value = true
  sendError.value = ''
  sendMessage.value = ''
  try {
    const body = (await xcmaxAdminApi.sendCustomEmployee(uid, {
      mod_id: emp.id,
      expected_version: emp.version!,
      expected_payload_sha256: emp.payload_sha256!,
      username: props.username || '',
      note: sendNote.value.trim(),
    })) as {
      success?: boolean
      detail?: string
      data?: {
        delivered?: boolean
        market_user_id?: number
        mod_id?: string
        assignment?: { attempt_id?: string }
        track?: { status?: string }
      }
    }
    if (token !== generation) return
    const result = body.data
    if (
      !body.success ||
      result?.market_user_id !== uid ||
      result.mod_id !== emp.id ||
      !result.delivered ||
      result.track?.status !== 'delivered'
    ) {
      throw new Error(body.detail || '交付未确认，请刷新核对')
    }
    sendNote.value = ''
    await load()
    if (token !== generation) return
    const receipt = receipts.value.get(emp.id)
    if (
      emp.version &&
      result.assignment?.attempt_id &&
      receipt?.attempt_id === result.assignment.attempt_id &&
      receipt.version === emp.version && receipt.payload_sha256 === emp.payload_sha256
    ) {
      uncertain.value.delete(key)
      sendMessage.value = `已发送账号授权「${emp.name}」给 ${props.username || `用户 ${uid}`}`
    } else {
      sendError.value = '发送已受理，尚未核实该版本的交付回执，请刷新核对，勿重复发送。'
    }
  } catch (cause) {
    if (token === generation) sendError.value = `发送未确认：${cause instanceof Error ? cause.message : String(cause)}`
  } finally {
    if (token === generation) sending.value = false
  }
}
watch(
  [() => props.userId, () => props.username],
  () => {
    generation++
    sending.value = false
    loading.value = false
    assignments.value = []
    installReceipts.value = []
    installReceiptAfter.value = ''
    moreInstallLoading.value = false
    authorizeFile.value = null
    authorizeFileEpoch.value++
    authorizing.value = false
    authorizeMessage.value = ''
    installReceiptError.value = ''
    listError.value = ''
    projects.value = []
    error.value = ''
    employees.value = []
    selectedModId.value = ''
    sendNote.value = ''
    sendError.value = ''
    sendMessage.value = ''
    void load()
  },
  { immediate: true },
)
</script>

<style scoped>
.admin-private-delivery {
  margin-bottom: 18px;
  padding: 14px;
  border: 1px solid #f1d6a8;
  border-radius: 12px;
  background: #fffaf0;
}
.admin-private-delivery__head,
.admin-private-delivery__project-head,
.admin-private-delivery__track-head {
  display: flex;
  align-items: flex-start;
  justify-content: space-between;
  gap: 12px;
}
.admin-private-delivery__head {
  margin-bottom: 12px;
}
.admin-private-delivery__head h4 {
  margin: 0 0 4px;
  color: #92400e;
}
.admin-private-delivery__head p {
  margin: 0;
  font-size: 12px;
}
.admin-private-delivery__send { margin-bottom: 12px; padding: 10px; }
.admin-private-delivery__project { padding: 12px; }
.admin-private-delivery__project,
.admin-private-delivery__send {
  border: 1px solid #ead9b8;
  border-radius: 10px;
  background: #fff;
}
.admin-private-delivery__send p {
  margin: 4px 0 8px;
  font-size: 12px;
}
.admin-private-delivery__send-row {
  display: flex;
  flex-wrap: wrap;
  gap: 8px;
  align-items: center;
}
.admin-private-delivery__send-row select {
  min-width: 220px;
  flex: 1 1 240px;
}
.admin-private-delivery__send-row input {
  flex: 1 1 160px;
}
.admin-private-delivery__history {
  margin-top: 10px;
  overflow-wrap: anywhere;
}
.admin-private-delivery__history summary {
  cursor: pointer;
}
.admin-private-delivery__history article {
  border-top: 1px solid #ead9b8;
  margin-top: 8px;
  padding: 8px 0;
}
.admin-private-delivery__send-ok {
  margin-top: 8px;
  color: #166534;
  font-size: 12px;
  font-weight: 600;
}
.admin-private-delivery__empty {
  padding: 18px 10px;
  text-align: center;
  border: 1px dashed #e8c98f;
  border-radius: 8px;
}
.admin-private-delivery__projects {
  display: grid;
  gap: 12px;
}
.admin-private-delivery__project-head code {
  display: block;
  margin-top: 4px;
  color: #64748b;
  font-size: 11px;
}
.admin-private-delivery__overall { padding: 4px 9px; font-size: 12px; }
.admin-private-delivery__node-status { padding: 2px 8px; font-size: 11px; }
.admin-private-delivery__overall,
.admin-private-delivery__node-status {
  border-radius: 999px;
  color: #166534;
  background: #dcfce7;
  font-weight: 700;
  white-space: nowrap;
}
.admin-private-delivery__tracks {
  display: grid;
  grid-template-columns: repeat(2, minmax(0, 1fr));
  gap: 10px;
  margin-top: 12px;
}
.admin-private-delivery__track {
  padding: 10px;
  border: 1px solid #e8edf3;
  border-radius: 8px;
  background: #f8fafc;
}
.admin-private-delivery__track-head span {
  color: #1d4ed8;
  font-size: 12px;
  font-weight: 700;
}
.admin-private-delivery__track > small {
  display: block;
  margin-top: 5px;
  font-size: 11px;
}
.admin-private-delivery__nodes,
.admin-private-delivery__timeline {
  display: grid;
  gap: 6px;
  margin: 9px 0 0;
  padding: 0;
  list-style: none;
}
.admin-private-delivery__nodes li {
  padding: 7px 9px;
  border: 1px solid #e2e8f0;
  border-radius: 8px;
  background: #fff;
}
.admin-private-delivery__nodes li[data-status='rework'] {
  border-color: #fecaca;
  background: #fef2f2;
}
.admin-private-delivery__timeline li,
.admin-private-delivery__node-head {
  display: flex;
  align-items: baseline;
  justify-content: space-between;
  gap: 8px;
  font-size: 12px;
}
.admin-private-delivery__overall[data-status='partial'],
.admin-private-delivery__node-status[data-status='testing'],
.admin-private-delivery__node-status[data-status='acceptance'] {
  color: #92400e;
  background: #fef3c7;
}
.admin-private-delivery__node-status[data-status='production'] {
  color: #475569;
  background: #e2e8f0;
}
.admin-private-delivery__overall[data-status='rework'],
.admin-private-delivery__node-status[data-status='rework'] {
  color: #b91c1c;
  background: #fee2e2;
}
.admin-private-delivery__nodes li > small {
  display: block;
  margin-top: 4px;
  color: #9a3412;
  font-size: 11px;
  line-height: 1.4;
}
.admin-private-delivery__timeline li { color: #334155; }
.admin-private-delivery__timeline small {
  color: #94a3b8;
  font-size: 10px;
  text-align: right;
}
@media (max-width: 900px) {
  .admin-private-delivery__tracks {
    grid-template-columns: 1fr;
  }
}
</style>
