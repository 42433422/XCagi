import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { flushPromises, mount } from '@vue/test-utils'
import { createPinia, setActivePinia } from 'pinia'
import { createMemoryHistory, createRouter } from 'vue-router'
import KellaiView from '../../../mods/tools/kellai/frontend/views/KellaiView.vue'
import KellaiMessageComposer from '@/components/im/kellaiInbox/KellaiMessageComposer.vue'
import { deliveryTargetKey, useKellaiStore } from '@/stores/kellai'

const api = vi.hoisted(() => ({ status: vi.fn(), start: vi.fn(), dataStatus: vi.fn(), customers: vi.fn(), channels: vi.fn(), conversations: vi.fn(), latestDraft: vi.fn(), followUpOverview: vi.fn(), sendReceipt: vi.fn(), sendMessage: vi.fn() }))
vi.mock('@/api/kellaiBinding', () => ({ default: api }))
vi.mock('@/components/LocalFileAccessCard.vue', () => ({ default: { template: '<div>本机文件授权</div>' } }))

describe('Kellai product module', () => {
  const kellaiChannel = vi.fn()
  const wechatReception = vi.fn().mockResolvedValue({ list: [], running: false, status: '未开启' })
  beforeEach(() => {
    setActivePinia(createPinia())
    vi.clearAllMocks()
    api.status.mockResolvedValue({ state: 'not_connected' })
    wechatReception.mockResolvedValue({ list: [], running: false, status: '未开启' })
    kellaiChannel.mockImplementation(async (payload: { action?: string }) => {
      if (payload.action === 'overview') return { ok: true, presets: [{ id: 'douyin', name: '抖音', method: 'qr', description: '扫码登录', fields: [] }], channels: [], reception: { running: false, listening: false, status: '抖音接待未开启' } }
      if (payload.action === 'douyin_login') return { ok: true, channel: { entry_id: 'douyin', type: 'douyin', name: '抖音接待号', account_label: '修茈小x', source: 'kellai', has_credential: true, public: { account_number: 'douyin123' } } }
      if (payload.action === 'start_reception') return { ok: true, running: true, listening: true, active: true, status: '已绑定，正在建立接待基线' }
      return { ok: true, channels: [] }
    })
    ;(window as Window & { xcagiDesktop?: unknown }).xcagiDesktop = { kellaiChannel, wechatReception }
  })
  afterEach(() => { delete (window as Window & { xcagiDesktop?: unknown }).xcagiDesktop })

  it('binds Douyin via QR in module and starts full-auto reception on it', async () => {
    const router = createRouter({ history: createMemoryHistory(), routes: [{ path: '/kellai', component: KellaiView }] })
    await router.push('/kellai')
    await router.isReady()
    const wrapper = mount(KellaiView, { global: { plugins: [router] } })
    await flushPromises()
    expect(wrapper.find('main[aria-label="客来来"]').exists()).toBe(true)
    expect(wrapper.findAll('[role="tab"]').map(item => item.text())).toEqual(['连接与账号', '消息中心', '联系人', '数据接入', '自动化'])
    expect(wrapper.text()).not.toContain('客来来桌面端')

    const bindBtn = wrapper.find('[data-testid="douyin-bind-btn"]')
    expect(bindBtn.text()).toBe('扫码绑定抖音接待号')
    await bindBtn.trigger('click')
    await flushPromises()

    expect(kellaiChannel).toHaveBeenCalledWith({ action: 'douyin_login' })
    expect(kellaiChannel).toHaveBeenCalledWith(expect.objectContaining({ action: 'start_reception' }))
    expect(wrapper.get('[data-testid="douyin-reception-state"]').text()).toBe('全自动接待中')
    expect(wrapper.get('[data-testid="douyin-status"]').text()).toContain('全自动接待已启动')
    wrapper.unmount()
  })

  it('shows saved channel credentials and their source', async () => {
    kellaiChannel.mockImplementation(async (payload: { action?: string }) => {
      if (payload.action === 'overview') return { ok: true, presets: [], channels: [
        { entry_id: 'wechat', type: 'wechat', name: '微信', source: 'xiaox', used_by_xiaox: true, account_label: '本机微信 · 接待名单 4 个', public: {}, has_credential: false, running: true },
      ] }
      return { ok: true, channels: [] }
    })
    const router = createRouter({ history: createMemoryHistory(), routes: [{ path: '/kellai', component: KellaiView }] })
    await router.push('/kellai')
    await router.isReady()
    const wrapper = mount(KellaiView, { global: { plugins: [router] } })
    await flushPromises()
    expect(wrapper.get('[data-entry-id="wechat"]').text()).toContain('小X')
    expect(wrapper.get('[data-entry-id="wechat"]').text()).toContain('凭据已保存')
    wrapper.unmount()
  })

  it('maps old WeChat source links to the authorized inbox while honoring an explicit workspace', async () => {
    const router = createRouter({ history: createMemoryHistory(), routes: [{ path: '/kellai', component: KellaiView }] })
    await router.push('/kellai?source=wechat_local_db')
    const wrapper = mount(KellaiView, { global: { plugins: [router] } })
    await flushPromises()
    expect(wrapper.get('[role="tab"][aria-selected="true"]').text()).toBe('消息中心')
    expect(wrapper.get('.kellai-inbox[aria-label="客户消息"]').attributes('aria-labelledby')).toBeUndefined()
    expect(api.customers).not.toHaveBeenCalled()
    expect(api.sendMessage).not.toHaveBeenCalled()
    await router.push('/kellai?source=wechat_local_db&workspace=data')
    await flushPromises()
    expect(wrapper.get('[role="tab"][aria-selected="true"]').text()).toBe('数据接入')
    wrapper.unmount()
  })

  it('keeps receipt recovery available when the original channel is offline', async () => {
    const store = useKellaiStore()
    store.binding = { state: 'connected', connection: { connection_id: 'paired', authorized_scopes: ['messages.send'] } }
    store.activeCustomerId = 7
    const key = deliveryTargetKey({ customer_id: 7, channel_type: 'chatwoot', contact_id: 'conversation-9' })
    store.deliveries['existing-request-id'] = { request_id: 'existing-request-id', target_key: key, receipt: { request_id: 'existing-request-id', status: 'unknown' }, checking: false, error: '' }
    api.sendReceipt.mockResolvedValue({ request_id: 'existing-request-id', status: 'accepted', persisted: false })
    const wrapper = mount(KellaiMessageComposer)
    expect(wrapper.text()).toContain('当前会话没有已连接且支持发送的联系人')
    expect(wrapper.text()).toContain('发送结果未知')
    await wrapper.get('button').trigger('click')
    await flushPromises()
    expect(api.sendReceipt).toHaveBeenCalledExactlyOnceWith('existing-request-id')
    expect(api.sendMessage).not.toHaveBeenCalled()
    expect(wrapper.text()).toContain('尚无送达确认')
    expect(wrapper.text()).toContain('发送记录尚未同步到会话')
    wrapper.unmount()
  })
})
