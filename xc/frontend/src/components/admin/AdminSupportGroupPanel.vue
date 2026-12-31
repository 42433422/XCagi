<template>
  <section class="admin-mod-panel" aria-label="客服群归属">
    <h4>客服群归属</h4>
    <p class="muted">仅关联该企业的客服归属，不产生微信群读取、发送或成员管理权限。</p>
    <button type="button" class="btn btn-secondary btn-sm" :disabled="busy" @click="refresh">读取正规群目录</button>
    <p v-if="status" role="status">{{ status }}</p>
    <p v-if="snapshot">{{ snapshot.company_name || '企业名称待核对' }} · 企业 ID {{ snapshot.customer_tenant_id }}</p>
    <ul v-if="snapshot?.groups.length">
      <li v-for="group in snapshot.groups" :key="group.group_binding_id">
        群归属 {{ group.stable_group_id }}
        <button type="button" class="btn btn-secondary btn-sm" :disabled="busy" @click="remove(group)">撤销归属</button>
      </li>
    </ul>
    <template v-if="snapshot">
      <h5>人工确认完整群名（仅客服归属）</h5>
      <p class="muted">群名不是身份凭证，不会开启监听、读取或发送权限；实际服务前必须独立核对普通微信群唯一精确名称，重名、改名或找不到时停止。</p>
      <ul v-if="snapshot.name_groups.length">
        <li v-for="group in snapshot.name_groups" :key="group.group_binding_id">
          {{ group.group_name }} · 管理员确认群名
          <button type="button" class="btn btn-secondary btn-sm" :disabled="busy" @click="removeName(group)">撤销群名归属</button>
        </li>
      </ul>
      <label>普通微信群完整群名 <input v-model="nameInput" :disabled="busy" maxlength="255" autocomplete="off" /></label>
      <label><input v-model="nameConfirmed" type="checkbox" :disabled="busy" /> 我确认此完整群名仅用于当前企业客服归属</label>
      <button type="button" class="btn btn-primary btn-sm" :disabled="busy || !nameConfirmed || !nameInput || nameInput.trim() !== nameInput" @click="confirmName">确认群名归属</button>
    </template>
    <template v-if="snapshot?.directory_available">
      <label>选择正规目录中的普通微信群
        <select v-model="selected" :disabled="busy">
          <option value="">请选择</option>
          <option v-for="item in snapshot.candidates" :key="item.stable_group_id" :value="item.stable_group_id">{{ item.display_name }} · {{ item.stable_group_id }}</option>
        </select>
      </label>
      <button type="button" class="btn btn-primary btn-sm" :disabled="busy || !selected" @click="confirm">确认关联到当前企业</button>
    </template>
  </section>
</template>

<script setup lang="ts">
import { onBeforeUnmount, ref, watch } from 'vue'
import { safeJsonRequest } from '@/utils/safeJsonRequest'
import { captureAuthSession, getAuthSessionEpoch } from '@/utils/authSessionCache'
import { productReadAccountEpoch } from '@/utils/productReadAccountScope'

type Group = { group_binding_id: number; stable_group_id: string; revision: number; active: boolean }
type NameGroup = { group_binding_id: number; group_name: string; revision: number; active: boolean; reference_method: "user_confirmed_name" }
type Candidate = { stable_group_id: string; display_name: string }
type Snapshot = {
  success: boolean; owner_id: number; market_user_id: number; customer_tenant_id: number; company_name: string
  groups: Group[]; name_groups: NameGroup[]; candidates: Candidate[]; directory_available: boolean; directory_message?: string
}
const props = defineProps<{ marketUserId: number }>()
const busy = ref(false)
const status = ref('')
const selected = ref('')
const nameInput = ref('')
const nameConfirmed = ref(false)
const snapshot = ref<Snapshot | null>(null)
let generation = 0
const reset = () => {
  generation += 1
  snapshot.value = null
  selected.value = ''
  nameInput.value = ''
  nameConfirmed.value = false
  status.value = ''
  busy.value = false
}
watch(() => props.marketUserId, reset, { flush: 'sync' })
watch([getAuthSessionEpoch, productReadAccountEpoch], reset, { flush: 'sync' })
onBeforeUnmount(reset)

const refresh = async () => {
  if (busy.value) return
  const thisGeneration = ++generation
  const isCurrent = captureAuthSession()
  const id = props.marketUserId
  busy.value = true
  snapshot.value = null
  selected.value = ''
  nameInput.value = ''
  nameConfirmed.value = false
  try {
    const response = await safeJsonRequest<Snapshot>(`/api/xcmax/admin/support-groups/market-users/${id}/selection`)
    if (thisGeneration !== generation || !isCurrent()) return
    const data = response.data
    if (response.ok && data?.success === true && data.market_user_id === id
      && Number.isSafeInteger(data.owner_id) && data.owner_id > 0
      && Number.isSafeInteger(data.customer_tenant_id) && data.customer_tenant_id > 0
      && typeof data.directory_available === 'boolean'
      && Array.isArray(data.groups) && data.groups.every(group =>
        !!group && Number.isSafeInteger(group.group_binding_id) && group.group_binding_id > 0
        && typeof group.stable_group_id === 'string' && !!group.stable_group_id
        && Number.isSafeInteger(group.revision) && group.revision > 0 && group.active === true)
      && Array.isArray(data.name_groups) && data.name_groups.every(group =>
        !!group && Number.isSafeInteger(group.group_binding_id) && group.group_binding_id > 0
        && typeof group.group_name === 'string' && !!group.group_name
        && group.reference_method === 'user_confirmed_name' && Number.isSafeInteger(group.revision)
        && group.revision > 0 && group.active === true)
      && Array.isArray(data.candidates) && data.candidates.every(item =>
        !!item && typeof item.stable_group_id === 'string' && !!item.stable_group_id
        && typeof item.display_name === 'string' && !!item.display_name)) {
      snapshot.value = data
      status.value = data.directory_available ? '请选择正规目录中的群并确认' : (data.directory_message || '正规群目录未接通')
      return data
    } else {
      status.value = '无法读取该企业的正规群标识，请先核对企业身份和目录授权'
    }
  } catch {
    if (thisGeneration === generation && isCurrent()) status.value = '群目录读取失败'
  } finally {
    if (thisGeneration === generation) busy.value = false
  }
}

const mutate = async (method: 'POST' | 'DELETE', body: { stable_group_id?: string; group_name?: string; confirmed?: true; expected_revision?: number }, byName = false) => {
  const current = snapshot.value
  if (!current || busy.value) return
  const thisGeneration = generation
  const isCurrent = captureAuthSession()
  busy.value = true
  try {
    const result = await safeJsonRequest<{ success?: boolean }>(`/api/xcmax/admin/support-groups/${current.owner_id}${byName ? '/confirmed-name' : ''}`, {
      method, headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body),
    })
    if (thisGeneration !== generation || !isCurrent()) return
    if (result.ok && result.data?.success === true) {
      busy.value = false
      const readback = await refresh()
      if (generation !== thisGeneration + 1 || !isCurrent()) return
      const identityMatches = !!readback && readback.owner_id === current.owner_id
        && readback.market_user_id === current.market_user_id
        && readback.customer_tenant_id === current.customer_tenant_id
      const sameGroup = (byName
        ? readback?.name_groups.filter(group => group.group_name === body.group_name)
        : readback?.groups.filter(group => group.stable_group_id === body.stable_group_id)) || []
      const confirmed = identityMatches && (method === 'POST'
        ? sameGroup.length === 1 && sameGroup[0].active === true
        : sameGroup.length === 0)
      status.value = confirmed
        ? (byName ? (method === 'POST' ? '已核实人工确认群名归属' : '已核实人工确认群名撤销')
          : (method === 'POST' ? '已核实群归属关联' : '已核实群归属撤销'))
        : '变更未确认，请查看企业群归属，勿重复提交'
      return
    }
    status.value = '变更未确认，请重新读取企业群归属，勿重复提交'
  } catch {
    if (thisGeneration === generation && isCurrent()) status.value = '变更未确认，请先读取企业群归属'
  } finally {
    if (thisGeneration === generation) busy.value = false
  }
}

const confirm = async () => {
  if (snapshot.value?.directory_available !== true
    || !snapshot.value.candidates.some(item => item.stable_group_id === selected.value)) return
  await mutate('POST', { stable_group_id: selected.value })
}
const remove = async (group: Group) => {
  if (!snapshot.value?.groups.some(row => row.group_binding_id === group.group_binding_id && row.revision === group.revision)) return
  await mutate('DELETE', { stable_group_id: group.stable_group_id, expected_revision: group.revision })
}
const confirmName = async () => {
  if (!snapshot.value || !nameConfirmed.value || !nameInput.value || nameInput.value.trim() !== nameInput.value) return
  await mutate('POST', { group_name: nameInput.value, confirmed: true }, true)
}
const removeName = async (group: NameGroup) => {
  if (!snapshot.value?.name_groups.some(row => row.group_binding_id === group.group_binding_id && row.revision === group.revision)) return
  await mutate('DELETE', { group_name: group.group_name, expected_revision: group.revision }, true)
}
</script>
