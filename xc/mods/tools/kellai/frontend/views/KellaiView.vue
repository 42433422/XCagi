<template>
  <main class="kellai-module" aria-label="客来来">
    <div class="kellai-panel">
      <ElTabs v-model="workspace" class="kellai-tabs" @tab-change="persistWorkspace">
        <ElTabPane label="连接与账号" name="connections">
          <div class="kellai-sections">
            <section class="kellai-card kellai-douyin" aria-labelledby="kellai-douyin-title">
              <div class="kellai-card-head">
                <h2 id="kellai-douyin-title">抖音全自动接待</h2>
                <div class="kellai-controls">
                  <ElTag v-if="douyinChannel" type="success" size="small">已绑定接待号</ElTag>
                  <ElTag :type="reception.listening ? 'success' : reception.running ? 'warning' : 'info'" size="small" data-testid="douyin-reception-state">
                    {{ reception.listening ? '全自动接待中' : reception.running ? '正在启动' : '接待未开启' }}
                  </ElTag>
                </div>
              </div>
              <p v-if="douyinChannel" class="kellai-account">
                {{ douyinChannel.account_label }}<span v-if="douyinChannel.public?.account_number">（抖音号 {{ douyinChannel.public.account_number }}）</span>
                <ElTag size="small" type="info" effect="plain">{{ sourceLabel(douyinChannel) }}</ElTag>
                <ElTag v-if="douyinChannel.has_credential" size="small" type="success" effect="plain">凭据已保存</ElTag>
              </p>
              <p v-else class="kellai-muted">尚未绑定抖音接待号，扫码后会自动保存凭据，下次直接复用。</p>
              <p class="kellai-status-line" role="status" data-testid="douyin-status">{{ douyinStatusText }}</p>
              <div class="kellai-controls">
                <ElButton type="primary" :loading="douyinBusy" data-testid="douyin-bind-btn" @click="bindDouyin">
                  {{ douyinChannel ? '重新扫码绑定' : '扫码绑定抖音接待号' }}
                </ElButton>
                <ElButton v-if="douyinChannel && !reception.listening" type="success" :loading="receptionBusy" data-testid="douyin-start-btn" @click="startReception">启动全自动接待</ElButton>
                <ElButton v-if="reception.running || reception.listening" :disabled="receptionBusy" @click="stopReception">停止接待</ElButton>
              </div>
            </section>

            <section aria-labelledby="kellai-presets-title">
              <h2 id="kellai-presets-title">渠道接入</h2>
              <div class="kellai-presets">
                <div v-for="preset in presets" :key="preset.id" class="kellai-card kellai-preset">
                  <div class="kellai-card-head">
                    <strong>{{ preset.name }}</strong>
                    <ElButton size="small" :type="preset.id === 'douyin' ? 'primary' : 'default'" plain @click="presetAction(preset)">
                      {{ preset.method === 'qr' ? '扫码接入' : preset.method === 'local' ? '接入本机' : (activeForm === preset.id ? '收起' : '接入') }}
                    </ElButton>
                  </div>
                  <p class="kellai-muted">{{ preset.description }}</p>
                  <div v-if="activeForm === preset.id && preset.method === 'form'" class="kellai-form">
                    <ElInput
                      v-for="field in preset.fields"
                      :key="field.key"
                      :model-value="formValues[preset.id]?.[field.key] || ''"
                      :type="field.secret ? 'password' : 'text'"
                      :show-password="field.secret"
                      :placeholder="field.label"
                      :aria-label="preset.name + field.label"
                      clearable
                      @update:model-value="setFormValue(preset.id, field.key, $event)"
                    />
                    <ElButton type="primary" size="small" :loading="formBusy" @click="submitForm(preset)">保存凭据并接入</ElButton>
                  </div>
                </div>
              </div>
            </section>

            <section aria-labelledby="kellai-saved-title">
              <div class="kellai-card-head">
                <h2 id="kellai-saved-title">已接入渠道与凭据</h2>
                <ElButton text size="small" :loading="hubBusy" @click="refreshHub">刷新</ElButton>
              </div>
              <p v-if="!channels.length" class="kellai-muted">暂无已保存凭据的渠道。</p>
              <div v-for="channel in channels" :key="channel.entry_id" class="kellai-saved-row" :data-entry-id="channel.entry_id">
                <div class="kellai-saved-main">
                  <strong>{{ channel.name }}</strong>
                  <span class="kellai-muted">{{ channel.account_label }}</span>
                  <div class="kellai-controls">
                    <ElTag size="small" type="info" effect="plain">{{ sourceLabel(channel) }}</ElTag>
                    <ElTag v-if="channel.has_credential || channel.type === 'wechat'" size="small" type="success" effect="plain">凭据已保存</ElTag>
                    <ElTag v-if="channel.running" size="small" type="success">运行中</ElTag>
                  </div>
                </div>
                <ElButton size="small" text type="danger" :disabled="channelBusy === channel.entry_id" @click="removeChannel(channel)">移除</ElButton>
              </div>
            </section>
          </div>
        </ElTabPane>
        <ElTabPane label="消息中心" name="messages" lazy>
          <KellaiCustomerInbox embedded />
        </ElTabPane>
        <ElTabPane label="联系人" name="contacts" lazy>
          <ElInput v-model="contactSearch" class="kellai-contact-search" placeholder="搜索客户名称或渠道" clearable aria-label="搜索联系人" />
          <ElButton text size="small" :loading="store.busy" @click="store.refreshAll">同步已连接客户</ElButton>
          <ElTable :data="filteredCustomers" :empty-text="contactSearch.trim() ? '没有匹配的联系人' : '暂无已授权联系人'">
            <ElTableColumn prop="display_name" label="客户" min-width="150" />
            <ElTableColumn label="阶段" min-width="100"><template #default="{ row }">{{ row.stage_label || row.stage || '未分阶段' }}</template></ElTableColumn>
            <ElTableColumn label="来源渠道" min-width="160"><template #default="{ row }">{{ row.channel_sources?.join('、') || '未标记' }}</template></ElTableColumn>
            <ElTableColumn prop="last_message_preview" label="最近消息" min-width="220" show-overflow-tooltip />
            <ElTableColumn label="操作" width="100"><template #default="{ row }"><ElButton link type="primary" @click="openConversation(row.customer_id)">查看会话</ElButton></template></ElTableColumn>
          </ElTable>
        </ElTabPane>
        <ElTabPane label="数据接入" name="data" lazy>
          <LocalFileAccessCard />
          <section class="kellai-data">
            <h2>企业数据接入</h2>
            <ElButton type="primary" @click="router.push({ name: 'business-docking' })">打开数据对接中心</ElButton>
          </section>
        </ElTabPane>
        <ElTabPane label="自动化" name="automation" lazy>
          <div class="kellai-columns">
            <section>
              <h2>抖音全自动接待</h2>
              <p class="kellai-muted">{{ douyinStatusText }}</p>
              <div class="kellai-controls">
                <ElButton v-if="!reception.listening" type="primary" :loading="receptionBusy" @click="startReception">启动全自动接待</ElButton>
                <ElButton v-else @click="stopReception">停止抖音接待</ElButton>
              </div>
            </section>
            <section>
              <h2>微信自动回复</h2>
              <p class="kellai-muted">{{ wechatStatus }}</p>
              <div class="kellai-controls kellai-wx-input">
                <ElInput v-model="wechatGroupInput" size="small" placeholder="好友昵称或群名" clearable aria-label="微信接待名单" @keyup.enter="addWechatGroup" />
                <ElButton size="small" :disabled="!wechatGroupInput.trim()" @click="addWechatGroup">添加</ElButton>
              </div>
              <div class="kellai-controls">
                <ElTag v-for="name in wechatGroups" :key="name" closable size="small" @close="removeWechatGroup(name)">{{ name }}</ElTag>
              </div>
              <div class="kellai-controls kellai-wx-actions">
                <ElButton v-if="!wechatActive" type="primary" size="small" :loading="wechatPending" @click="startWechat">开启微信自动回复</ElButton>
                <ElButton v-else size="small" @click="stopWechat">停止微信自动回复</ElButton>
              </div>
            </section>
          </div>
        </ElTabPane>
      </ElTabs>
      <div class="kellai-status">
        <span class="kellai-status__label" :class="{ 'is-connected': reception.listening || channels.length > 0 }" role="status">{{ moduleStatusLabel }}</span>
      </div>
      <ElAlert v-if="hubError && workspace === 'connections'" class="kellai-error" :title="hubError" type="warning" :closable="false" show-icon />
      <ElAlert v-if="store.error && workspace === 'contacts'" class="kellai-error" :title="store.error" type="warning" :closable="false" show-icon />
    </div>
  </main>
</template>

<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import { storeToRefs } from 'pinia'
import { useRoute, useRouter } from 'vue-router'
import { ElAlert, ElButton, ElInput, ElTable, ElTableColumn, ElTabPane, ElTabs, ElTag } from 'element-plus'
import { showAppToast } from '@/composables/useAppToast'
import { useApprovalMode } from '@/composables/useApprovalMode'
import KellaiCustomerInbox from '@/components/im/KellaiCustomerInbox.vue'
import LocalFileAccessCard from '@/components/LocalFileAccessCard.vue'
import { useKellaiStore } from '@/stores/kellai'

type HubField = { key: string; label: string; secret: boolean }
type HubPreset = { id: string; name: string; method: string; description: string; fields: HubField[] }
type HubChannel = {
  entry_id: string; type: string; name: string; source: string; used_by_xiaox: boolean
  account_label: string; public: Record<string, string>; has_credential: boolean; running: boolean
}
type ReceptionSnap = { active?: boolean; running: boolean; listening: boolean; status: string; count?: number }
type HostBridge = {
  kellaiChannel?: (data: Record<string, unknown>) => Promise<Record<string, any>>
  receptionEvent?: (cb: (payload: Record<string, unknown>) => void) => () => void
  wechatReception?: (data: Record<string, unknown>) => Promise<Record<string, any>>
}

const store = useKellaiStore()
const { customers } = storeToRefs(store)
const { approvalContext } = useApprovalMode()
const router = useRouter()
const route = useRoute()
const areas = ['connections', 'messages', 'contacts', 'data', 'automation']
function routeWorkspace(): string {
  const { workspace, source } = route.query
  if (typeof workspace === 'string' && areas.includes(workspace)) return workspace
  return source === 'wechat_local_db' ? 'messages' : 'connections'
}
const workspace = ref(routeWorkspace())
watch(routeWorkspace, value => { workspace.value = value })
function persistWorkspace(): void { void router.replace({ query: { ...route.query, workspace: workspace.value }, hash: route.hash }) }
function setWorkspace(value: string): void { workspace.value = value; persistWorkspace() }

const presets = ref<HubPreset[]>([])
const channels = ref<HubChannel[]>([])
const hubBusy = ref(false)
const hubError = ref('')
const douyinBusy = ref(false)
const receptionBusy = ref(false)
const channelBusy = ref('')
const activeForm = ref('')
const formBusy = ref(false)
const formValues = ref<Record<string, Record<string, string>>>({})
const statusHint = ref('')
const reception = ref<ReceptionSnap>({ running: false, listening: false, status: '抖音接待未开启' })

const douyinChannel = computed(() => channels.value.find(item => item.type === 'douyin'))
const douyinStatusText = computed(() => statusHint.value || reception.value.status || '抖音接待未开启')
const moduleStatusLabel = computed(() => reception.value.listening ? '抖音全自动接待中' : channels.value.length ? `已接入 ${channels.value.length} 个渠道` : '客来来模块就绪')
const contactSearch = ref('')
const filteredCustomers = computed(() => customers.value.filter(customer => `${customer.display_name} ${customer.channel_sources?.join(' ') || ''}`.toLowerCase().includes(contactSearch.value.trim().toLowerCase())))

function channelHost(): HostBridge {
  return ((window as Window & { xcagiAdminControl?: HostBridge }).xcagiAdminControl ?? (window as Window & { xcagiDesktop?: HostBridge }).xcagiDesktop) || {}
}
async function hubCall(data: Record<string, unknown>): Promise<Record<string, any>> {
  const bridge = channelHost().kellaiChannel
  if (!bridge) return { ok: false, error: '请在 XCAGI 桌面端打开客来来模块进行渠道接入' }
  try {
    return await bridge(data)
  } catch (cause) {
    return { ok: false, error: cause instanceof Error ? cause.message : '渠道操作失败' }
  }
}
function applyReception(snap: Record<string, any> | undefined): void {
  if (!snap || typeof snap !== 'object') return
  if (typeof snap.running === 'boolean' && typeof snap.listening === 'boolean') {
    reception.value = { ...reception.value, ...snap }
  } else if (snap.reception && typeof snap.reception === 'object') {
    applyReception(snap.reception as Record<string, any>)
  }
}
function sourceLabel(channel: HubChannel): string {
  if (channel.source === 'kellai') return channel.used_by_xiaox ? '客来来模块 · 小X共用' : '客来来模块'
  return '小X'
}
async function refreshHub(): Promise<void> {
  hubBusy.value = true
  try {
    const res = await hubCall({ action: 'overview' })
    if (Array.isArray(res.presets)) presets.value = res.presets as HubPreset[]
    if (Array.isArray(res.channels)) channels.value = res.channels as HubChannel[]
    applyReception(res)
    hubError.value = res.error && !presets.value.length ? String(res.error) : ''
  } finally {
    hubBusy.value = false
  }
}
async function bindDouyin(): Promise<void> {
  if (douyinBusy.value) return
  douyinBusy.value = true
  hubError.value = ''
  statusHint.value = '请在弹出的抖音窗口用抖音 App 扫码登录接待号…'
  try {
    const res = await hubCall({ action: 'douyin_login' })
    if (res.error || res.ok === false) {
      statusHint.value = String(res.error || '抖音扫码绑定未完成')
      showAppToast(statusHint.value, 'warning')
      return
    }
    statusHint.value = '抖音接待号绑定成功，凭据已保存，正在启动全自动接待…'
    await refreshHub()
    showAppToast('抖音接待号绑定成功', 'success')
    await startReception()
  } finally {
    douyinBusy.value = false
  }
}
async function startReception(): Promise<void> {
  if (receptionBusy.value) return
  receptionBusy.value = true
  try {
    const res = await hubCall({ action: 'start_reception', ...approvalContext() })
    applyReception(res)
    if (res.error || res.ok === false) {
      statusHint.value = String(res.error || res.status || '全自动接待启动失败')
      showAppToast(statusHint.value, 'warning')
    } else {
      statusHint.value = `全自动接待已启动 · ${douyinChannel.value?.account_label || '已绑定接待号'}`
      showAppToast('抖音全自动接待已启动', 'success')
    }
  } finally {
    receptionBusy.value = false
  }
}
async function stopReception(): Promise<void> {
  const res = await hubCall({ action: 'stop_reception' })
  applyReception(res)
  statusHint.value = ''
}
function presetAction(preset: HubPreset): void {
  if (preset.method === 'qr') { void bindDouyin(); return }
  if (preset.method === 'local') { void connectWechat(); return }
  activeForm.value = activeForm.value === preset.id ? '' : preset.id
}
function setFormValue(presetId: string, key: string, value: string): void {
  formValues.value = { ...formValues.value, [presetId]: { ...(formValues.value[presetId] || {}), [key]: value } }
}
async function submitForm(preset: HubPreset): Promise<void> {
  formBusy.value = true
  hubError.value = ''
  try {
    const res = await hubCall({ action: 'connect', channel_type: preset.id, fields: formValues.value[preset.id] || {} })
    if (res.error || res.ok === false) { showAppToast(String(res.error || '保存凭据失败'), 'warning'); return }
    if (Array.isArray(res.channels)) channels.value = res.channels as HubChannel[]
    activeForm.value = ''
    formValues.value = { ...formValues.value, [preset.id]: {} }
    showAppToast(`${preset.name}凭据已保存`, 'success')
  } finally {
    formBusy.value = false
  }
}
async function removeChannel(channel: HubChannel): Promise<void> {
  if (!window.confirm(`确定移除「${channel.name}」的已保存凭据吗？`)) return
  channelBusy.value = channel.entry_id
  try {
    const res = await hubCall({ action: 'remove', entry_id: channel.entry_id })
    if (res.error || res.ok === false) { showAppToast(String(res.error || '移除失败'), 'warning'); return }
    if (Array.isArray(res.channels)) channels.value = res.channels as HubChannel[]
    statusHint.value = ''
  } finally {
    channelBusy.value = ''
  }
}

const wechatActive = ref(false)
const wechatPending = ref(false)
const wechatStatus = ref('微信自动回复未开启')
const wechatGroups = ref<string[]>([])
const wechatGroupInput = ref('')
async function wxCall(data: Record<string, unknown>): Promise<Record<string, any>> {
  const host = channelHost().wechatReception
  return host ? host(data) : { error: '当前窗口不支持微信自动回复' }
}
function applyWechat(res: Record<string, any>): void {
  if (Array.isArray(res.list)) wechatGroups.value = res.list.map(String)
  if (typeof res.running === 'boolean') { wechatActive.value = res.running; if (!res.running) wechatPending.value = false }
  if (typeof res.status === 'string' && res.status) wechatStatus.value = res.status
  if (res.error) wechatStatus.value = String(res.error)
}
async function loadWechat(syncToHub = true): Promise<void> {
  const res = await wxCall({ action: 'get_allowlist' })
  applyWechat(res)
  if (syncToHub && !res.error && wechatGroups.value.length) {
    const hub = await hubCall({ action: 'wechat_sync', source: 'xiaox', allowlist_count: wechatGroups.value.length, running: wechatActive.value })
    if (Array.isArray(hub.channels)) channels.value = hub.channels as HubChannel[]
  }
}
async function connectWechat(): Promise<void> {
  const res = await wxCall({ action: 'get_allowlist' })
  applyWechat(res)
  if (res.error) { showAppToast(String(res.error), 'warning'); return }
  if (!wechatGroups.value.length) { showAppToast('请先在「自动化」添加微信接待名单后再接入', 'warning'); return }
  const hub = await hubCall({ action: 'wechat_sync', source: 'kellai', allowlist_count: wechatGroups.value.length, running: wechatActive.value })
  if (hub.error || hub.ok === false) { showAppToast(String(hub.error || '接入微信失败'), 'warning'); return }
  if (Array.isArray(hub.channels)) channels.value = hub.channels as HubChannel[]
  showAppToast('本机微信已接入并保存凭据记录', 'success')
}
async function persistWechatGroups(): Promise<void> {
  applyWechat(await wxCall({ action: 'set_allowlist', list: wechatGroups.value }))
  await loadWechat(false)
  await loadWechat(true)
}
function addWechatGroup(): void {
  const name = wechatGroupInput.value.trim()
  if (!name || wechatGroups.value.includes(name)) return
  wechatGroups.value = [...wechatGroups.value, name]
  wechatGroupInput.value = ''
  void persistWechatGroups()
}
function removeWechatGroup(name: string): void {
  wechatGroups.value = wechatGroups.value.filter(item => item !== name)
  void persistWechatGroups()
}
async function startWechat(): Promise<void> {
  wechatPending.value = true
  const res = await wxCall({ action: 'start' })
  wechatPending.value = false
  applyWechat(res)
  if (!res.error) await loadWechat(true)
}
async function stopWechat(): Promise<void> {
  wechatActive.value = false
  applyWechat(await wxCall({ action: 'stop' }))
  wechatStatus.value = '微信自动回复已停止'
}

async function openConversation(customerId: number): Promise<void> {
  const customer = customers.value.find(item => item.customer_id === customerId)
  if (customer) { setWorkspace('messages'); await store.selectCustomer(customer) }
}
let offReception: (() => void) | undefined
onMounted(() => {
  void refreshHub()
  void loadWechat(true)
  offReception = channelHost().receptionEvent?.(payload => applyReception(payload))
})
onBeforeUnmount(() => { offReception?.() })
</script>

<style scoped>
.kellai-module { min-width: 0; height: 100%; overflow: auto; padding: clamp(12px, 2.5vw, 28px); box-sizing: border-box; background: var(--xc-color-page-bg); container-type: inline-size; }
.kellai-panel { display: grid; grid-template-columns: minmax(0, 1fr) auto; inline-size: min(100%, 1200px); margin-inline: auto; border-radius: var(--xc-radius-lg); background: var(--xc-color-surface); box-shadow: var(--xc-shadow-md); }
.kellai-tabs { display: contents; --el-tabs-header-height: 48px; }
.kellai-tabs > :deep(.el-tabs__header) { grid-area: 1 / 1; min-width: 0; margin: 0; padding-inline: 18px; }
.kellai-tabs :deep(.el-tabs__nav-wrap::after) { display: none; }
.kellai-tabs :deep(.el-tabs__item) { padding-inline: 12px; }
.kellai-tabs > :deep(.el-tabs__content) { grid-area: 3 / 1 / 4 / -1; min-width: 0; padding: 22px; border-block-start: 1px solid var(--xc-color-border); }
.kellai-sections { display: grid; gap: 24px; }
.kellai-card { border: 1px solid var(--xc-color-border); border-radius: 12px; padding: 16px; }
.kellai-douyin { border-color: color-mix(in srgb, var(--el-color-primary) 35%, transparent); }
.kellai-card-head, .kellai-controls, .kellai-saved-row { display: flex; align-items: center; gap: 8px; }
.kellai-card-head { justify-content: space-between; margin-block-end: 8px; }
.kellai-controls { flex-wrap: wrap; }
.kellai-controls :deep(.el-button + .el-button) { margin-inline-start: 0; }
.kellai-presets { display: grid; grid-template-columns: repeat(auto-fill, minmax(240px, 1fr)); gap: 12px; }
.kellai-form { display: grid; gap: 8px; margin-block-start: 10px; }
.kellai-saved-row { justify-content: space-between; padding-block: 12px; border-block-start: 1px solid var(--xc-color-border); }
.kellai-saved-main { display: grid; gap: 4px; }
.kellai-status { grid-area: 1 / 2; justify-self: end; padding-inline: 12px; font-size: 12px; color: var(--xc-color-text-secondary); white-space: nowrap; }
.kellai-status__label { display: inline-flex; align-items: center; gap: 6px; }
.kellai-status__label::before { content: ''; width: 6px; height: 6px; border-radius: 50%; background: var(--xc-color-muted); }
.kellai-status__label.is-connected::before { background: #15803d; }
.kellai-error { grid-area: 2 / 1 / 3 / -1; border-radius: 0; }
.kellai-columns { display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 24px; }
.kellai-wx-input { max-width: 320px; margin-block: 8px; }
.kellai-wx-actions { margin-block-start: 12px; }
.kellai-module h2 { margin: 0 0 12px; font-size: 15px; font-weight: 650; }
.kellai-card-head h2 { margin: 0; }
.kellai-module p { margin: 0 0 12px; line-height: 1.55; }
.kellai-muted { color: var(--xc-color-text-secondary); font-size: 13px; overflow-wrap: anywhere; }
.kellai-account, .kellai-status-line { display: flex; align-items: center; flex-wrap: wrap; gap: 8px; }
.kellai-contact-search { max-width: 320px; margin-block-end: 8px; }
.kellai-data { display: flex; justify-content: space-between; align-items: center; margin-block-start: 16px; padding-block-start: 16px; border-block-start: 1px solid var(--xc-color-border); }
.kellai-data h2 { margin: 0; }
@container (max-width: 640px) {
  .kellai-status { grid-area: 1 / 1 / 2 / -1; padding-block-start: 4px; }
  .kellai-tabs > :deep(.el-tabs__header) { grid-area: 2 / 1 / 3 / -1; padding-inline: 10px; }
  .kellai-error { grid-row: 3; }
  .kellai-tabs > :deep(.el-tabs__content) { grid-row: 4; padding: 14px; }
  .kellai-columns { grid-template-columns: 1fr; gap: 16px; }
}
</style>
