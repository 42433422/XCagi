<template>
  <dialog ref="dialog" class="advisor-catalog-dialog" aria-labelledby="advisor-catalog-heading" @close="$emit('close')">
    <header>
      <h2 id="advisor-catalog-heading">{{ item?.name || '市场员工' }}</h2>
      <button type="button" aria-label="关闭员工体验" @click="close">关闭</button>
    </header>
    <section class="catalog-body">
      <p v-if="loading" role="status">正在读取员工…</p>
      <div v-else-if="error" role="alert">
        <p>{{ error }}</p><button type="button" @click="load">重新读取</button>
      </div>
      <template v-else-if="item">
        <template v-if="employee">
          <div class="trial-log" role="log" aria-live="polite">
            <p v-for="(m, i) in messages" :key="i" :class="'trial-message-' + m.role">{{ m.content }}</p>
            <p v-if="sending" role="status">回复中…</p>
          </div>
          <p v-if="trialError" role="alert">{{ trialError }}</p>
        </template>
        <template v-else>
          <p>市场条目 #{{ item.id }} · {{ getArtifactLabel(item.artifact) }}<span v-if="item.version"> · v{{ item.version }}</span></p>
          <p>{{ item.license_scope_label || licenseScopeLabel(item.license_scope) }} · {{ complianceStatusLabel(item.compliance_status) }} · {{ price }}</p>
          <p class="catalog-description">{{ item.description || '暂无公开描述' }}</p>
        </template>
      </template>
    </section>
    <form v-if="employee" @submit.prevent="send">
      <label class="sr-only" for="advisor-catalog-question">输入员工试用问题</label>
      <textarea id="advisor-catalog-question" v-model="question" maxlength="4000" rows="3" placeholder="输入消息" :disabled="sending" />
      <div class="trial-actions">
        <label class="trial-attach">附件<input type="file" accept=".txt,.md,.json,.csv,.pdf,.docx,.xlsx" :disabled="sending" @change="selectFile" /></label>
        <span v-if="file">{{ file.name }} <button type="button" @click="file = null">移除</button></span>
        <button type="submit" :disabled="sending || (!question.trim() && !file)">发送</button>
      </div>
    </form>
  </dialog>
</template>

<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import { api } from '../api'
import { req } from '../api/shared'
import { getAccessToken } from '../infrastructure/storage/tokenStore'
import { getArtifactLabel, licenseScopeLabel, complianceStatusLabel, type CatalogItemDetail } from '../views/catalog-detail/catalogDetailTypes'

interface TrialMessage { role: 'user' | 'assistant'; content: string }
const props = defineProps<{ id: number }>()
const emit = defineEmits<{ close: [] }>()
const item = ref<CatalogItemDetail | null>(null)
const loading = ref(false)
const error = ref('')
const messages = ref<TrialMessage[]>([])
const question = ref('')
const sending = ref(false)
const trialError = ref('')
const file = ref<File | null>(null)
const dialog = ref<HTMLDialogElement | null>(null)
let revision = 0
const openingToken = getAccessToken()
const employee = computed(() => item.value?.artifact === 'employee_pack' && !!item.value.pkg_id)
const price = computed(() => {
  const amount = item.value?.price
  return typeof amount !== 'number' || !Number.isFinite(amount) || amount < 0 ? '价格待查询'
    : amount === 0 ? '免费' : '¥' + amount.toLocaleString('zh-CN')
})
async function load() {
  const current = ++revision
  item.value = null
  error.value = ''
  loading.value = true
  try {
    const result = await api.catalogDetail(props.id) as CatalogItemDetail
    if (current !== revision) return
    if (String(result.id) !== String(props.id) || !result.name
        || !['approved', 'active'].includes(String(result.compliance_status || ''))) {
      throw new Error('该市场条目不可核实或已下架')
    }
    item.value = result
  } catch {
    if (current === revision) error.value = '暂未读取到可核实的市场条目，请重试。'
  } finally {
    if (current === revision) loading.value = false
  }
}
function selectFile(event: Event) {
  const input = event.target as HTMLInputElement
  const selected = input.files?.[0]
  input.value = ''
  if (!selected) return
  if (!/\.(txt|md|json|csv|pdf|docx|xlsx)$/i.test(selected.name) || selected.size > 2 * 1024 * 1024) {
    trialError.value = '请选择 2 MB 以内的受支持文件。'
    return
  }
  trialError.value = ''
  file.value = selected
}
function dataUrl(selected: File): Promise<string> {
  return new Promise((resolve, reject) => {
    const reader = new FileReader()
    reader.onload = () => resolve(String(reader.result || ''))
    reader.onerror = reject
    reader.readAsDataURL(selected)
  })
}
async function send() {
  const selected = item.value
  if (getAccessToken() !== openingToken) { close(); return }
  const text = question.value.trim()
  const attachment = file.value
  if (!selected?.pkg_id || !employee.value || sending.value || (!text && !attachment)) return
  const current = revision
  const token = getAccessToken()
  sending.value = true
  trialError.value = ''
  const message: TrialMessage = { role:'user', content: text || '请处理文件：' + attachment?.name }
  const history = [...messages.value, message].slice(-12)
  try {
    const payload = attachment ? { name: attachment.name, content_base64: await dataUrl(attachment) } : null
    if (current !== revision || token !== getAccessToken()) return
    const response = await req<{content: string}>(`/api/market/employees/${encodeURIComponent(selected.pkg_id)}/trial-chat`, {
      method:'POST', body: JSON.stringify({messages:history, file:payload}), timeoutMs:95000,
    })
    if (current !== revision || token !== getAccessToken()) return
    if (!String(response.content || '').trim()) throw new Error('未收到员工回复，请稍后重试。')
    messages.value.push(message, {role:'assistant', content: response.content})
    question.value = ''
    file.value = null
  } catch (cause) {
    if (current !== revision || token !== getAccessToken()) return
    trialError.value = cause instanceof Error ? cause.message : '试用暂不可用，请稍后重试。'
  } finally {
    if (current === revision) sending.value = false
  }
}
function close() {
  revision++
  if (dialog.value?.open && typeof dialog.value.close === 'function') dialog.value.close()
  else emit('close')
}
watch(() => props.id, () => {
  question.value = ''; messages.value = []; trialError.value = ''; sending.value = false; file.value = null
  void load()
})
onMounted(() => {
  const node = dialog.value
  if (node) {
    if (typeof node.showModal === 'function') {
      try { node.showModal() } catch { node.setAttribute('open','') }
    } else node.setAttribute('open','')
  }
  void load()
})
onBeforeUnmount(() => { revision++ })
</script>

<style scoped>
.advisor-catalog-dialog { box-sizing:border-box; width:min(560px,calc(100% - 24px)); max-height:85dvh; margin:auto; border:1px solid #dfe3e8; border-radius:12px; padding:0; background:#fff; color:#24334a; }
.advisor-catalog-dialog[open] { display:flex; flex-direction:column; position:fixed; inset:0; z-index:20002; }
.advisor-catalog-dialog::backdrop { background:rgba(20,32,48,.45); }
header, form { padding:16px; display:flex; gap:8px; align-items:center; }
header { justify-content:space-between; border-bottom:1px solid #e3e7ec; }
header h2 { margin:0; font-size:18px; }
button { cursor:pointer; border:1px solid #d0d8e3; border-radius:6px; padding:8px 14px; background:white; color:#24334a; }
.catalog-body { padding:16px; overflow:auto; min-height:120px; }
.catalog-description { white-space:pre-wrap; overflow-wrap:anywhere; line-height:1.65; }
.trial-log { display:grid; gap:8px; min-height:90px; }
.trial-log p { margin:0; white-space:pre-wrap; overflow-wrap:anywhere; }
.trial-message-user { justify-self:end; background:#e8f1ff; padding:8px 12px; border-radius:8px; max-width:85%; }
.trial-message-assistant { justify-self:start; background:#f3f5f8; padding:8px 12px; border-radius:8px; max-width:85%; }
form { border-top:1px solid #e3e7ec; display:grid; }
textarea { box-sizing:border-box; width:100%; resize:vertical; border:1px solid #cbd5e1; border-radius:6px; padding:8px; font:inherit; }
.trial-actions { display:flex; gap:8px; align-items:center; }
.trial-actions button[type=submit] { margin-left:auto; color:white; background:#2663c8; border:0; }
form button:disabled { cursor:not-allowed; opacity:.5; }
.trial-attach input { max-width:140px; }
.sr-only { position:absolute; width:1px; height:1px; overflow:hidden; clip:rect(0,0,0,0); }
</style>
