import { beforeEach, describe, expect, it, vi } from 'vitest'
import { flushPromises, mount } from '@vue/test-utils'
import { createMemoryHistory, createRouter } from 'vue-router'

const { isAdminConsoleSpa, sendRegisterCode, register, markEnterpriseSessionValid, fetchProductSku } = vi.hoisted(() => ({
  isAdminConsoleSpa: vi.fn(),
  sendRegisterCode: vi.fn(),
  register: vi.fn(),
  markEnterpriseSessionValid: vi.fn(),
  fetchProductSku: vi.fn(),
}))

vi.mock('@/utils/productSku', () => ({ fetchProductSku }))
vi.mock('@/utils/adminConsoleUrl', () => ({ isAdminConsoleSpa }))
vi.mock('@/api/auth', () => ({ authApi: { sendRegisterCode, register } }))
vi.mock('@/utils/authSessionCache', () => ({ markEnterpriseSessionValid }))
vi.mock('@/components/login/ConnectionRecovery.vue', () => ({
  default: { template: '<div class="connection-recovery-stub" />' },
}))

import RegisterView from './RegisterView.vue'

function createTestRouter(initial = '/login/register') {
  const router = createRouter({
    history: createMemoryHistory(),
    routes: [
      { path: '/login', name: 'login', component: { template: '<div>login</div>' } },
      { path: '/login/register', name: 'login-register', component: RegisterView },
      { path: '/login/legal/:document', name: 'login-legal', component: { template: '<div />' } },
      { path: '/business-docking', name: 'business-docking', component: { template: '<div />' } },
    ],
  })
  return { router, initial }
}

async function mountView(initial = '/login/register') {
  const { router } = createTestRouter(initial)
  await router.push(initial)
  await router.isReady()
  const wrapper = mount(RegisterView, { global: { plugins: [router] } })
  await flushPromises()
  return { wrapper, router }
}

describe('RegisterView', () => {
  beforeEach(() => {
    isAdminConsoleSpa.mockReset().mockReturnValue(false)
    sendRegisterCode.mockReset().mockResolvedValue({ message: '验证码已发送' })
    register.mockReset()
    markEnterpriseSessionValid.mockReset()
    fetchProductSku.mockReset().mockResolvedValue('enterprise')
  })

  it('personal direct registration uses the existing market route without sending a local code', async () => {
    fetchProductSku.mockResolvedValueOnce('personal')
    const { wrapper } = await mountView()
    expect(wrapper.find('form').exists()).toBe(false)
    expect(wrapper.get('a[href="https://xiu-ci.com/market/register?source=xcagi-desktop"]').exists()).toBe(true)
    expect(sendRegisterCode).not.toHaveBeenCalled()
    expect(register).not.toHaveBeenCalled()
  })

  it('redirects admin console to login instead of offering sign-up', async () => {
    isAdminConsoleSpa.mockReturnValue(true)
    const { wrapper, router } = await mountView('/login/register?redirect=/admin')
    await flushPromises()
    expect(router.currentRoute.value.name).toBe('login')
    expect(wrapper.find('form').exists()).toBe(false)
  })

  it('renders an in-app email registration form without redirecting to the market site', async () => {
    const { wrapper } = await mountView()
    await flushPromises()
    expect(wrapper.text()).toContain('邮箱注册')
    expect(wrapper.find('input[type="email"]').exists()).toBe(true)
    expect(wrapper.findAll('input[type="password"]')).toHaveLength(2)
    expect(wrapper.text()).toContain('《服务协议》')
    expect(wrapper.text()).toContain('《隐私政策》')
  })

  it('sends verification code to the market register-code endpoint and starts cooldown', async () => {
    const { wrapper } = await mountView()
    await wrapper.get('input[type="email"]').setValue(' NewUser@Example.com ')
    await wrapper.find('.btn-resend').trigger('click')
    await flushPromises()
    expect(sendRegisterCode).toHaveBeenCalledWith('newuser@example.com')
    expect(wrapper.text()).toContain('验证码已发送')
    expect(wrapper.find('.btn-resend').attributes()).toHaveProperty('disabled')
  })

  it('surfaces a readable message when verification code sending fails', async () => {
    sendRegisterCode.mockRejectedValueOnce(new Error('邮件服务暂不可用'))
    const { wrapper } = await mountView()
    await wrapper.get('input[type="email"]').setValue('a@b.com')
    await wrapper.find('.btn-resend').trigger('click')
    await flushPromises()
    expect(wrapper.get('[data-testid="register-error"]').text()).toContain('邮件服务暂不可用')
  })

  it('keeps submit disabled until password confirmation is provided', async () => {
    const { wrapper } = await mountView()
    await wrapper.get('input[type="email"]').setValue('new@example.com')
    await wrapper.findAll('input')[1].setValue('123456')
    await wrapper.findAll('input[type="password"]')[0].setValue('secret123')
    expect(wrapper.get('[data-testid="register-submit"]').attributes()).toHaveProperty('disabled')
    await wrapper.findAll('input[type="password"]')[1].setValue('secret123')
    expect(wrapper.get('[data-testid="register-submit"]').attributes()).not.toHaveProperty('disabled')
  })

  it('blocks mismatched passwords from submitting', async () => {
    const { wrapper } = await mountView()
    await wrapper.get('input[type="email"]').setValue('new@example.com')
    await wrapper.findAll('input')[1].setValue('123456')
    const pwds = wrapper.findAll('input[type="password"]')
    await pwds[0].setValue('secret123')
    await pwds[1].setValue('secret456')
    await wrapper.get('form').trigger('submit')
    await flushPromises()
    expect(register).not.toHaveBeenCalled()
    expect(wrapper.text()).toContain('两次输入的密码不一致')
  })

  it('registers with email username and enters the app when desktop access is granted', async () => {
    register.mockResolvedValueOnce({ success: true, desktop_access: true, user: { username: 'new@example.com' } })
    const { wrapper, router } = await mountView('/login/register?redirect=/business-docking')
    await wrapper.get('input[type="email"]').setValue('New@Example.com')
    await wrapper.findAll('input')[1].setValue('246810')
    const pwds = wrapper.findAll('input[type="password"]')
    await pwds[0].setValue('secret123')
    await pwds[1].setValue('secret123')
    await wrapper.get('form').trigger('submit')
    await flushPromises()
    expect(register).toHaveBeenCalledWith({
      username: 'new@example.com',
      password: 'secret123',
      email: 'new@example.com',
      verification_code: '246810',
    })
    expect(markEnterpriseSessionValid).toHaveBeenCalled()
    expect(router.currentRoute.value.path).toBe('/business-docking')
  })

  it('shows account and purchase handoff when plan activation is still required', async () => {
    register.mockResolvedValueOnce({
      success: true,
      desktop_access: false,
      purchase_url: 'https://xiu-ci.com/market/account-plans?plan=saas-trial-30',
    })
    const { wrapper, router } = await mountView('/login/register')
    await wrapper.get('input[type="email"]').setValue('buyer@example.com')
    await wrapper.findAll('input')[1].setValue('135790')
    const pwds = wrapper.findAll('input[type="password"]')
    await pwds[0].setValue('secret123')
    await pwds[1].setValue('secret123')
    await wrapper.get('form').trigger('submit')
    await flushPromises()
    expect(wrapper.text()).toContain('账号已注册成功')
    expect(wrapper.text()).toContain('buyer@example.com')
    const purchase = wrapper.get('a[href="https://xiu-ci.com/market/account-plans?plan=saas-trial-30"]')
    expect(purchase.exists()).toBe(true)
    expect(router.currentRoute.value.path).toBe('/login/register')
  })

  it('shows backend error message on registration failure', async () => {
    register.mockRejectedValueOnce(new Error('验证码错误或已过期'))
    const { wrapper } = await mountView()
    await wrapper.get('input[type="email"]').setValue('new@example.com')
    await wrapper.findAll('input')[1].setValue('000000')
    const pwds = wrapper.findAll('input[type="password"]')
    await pwds[0].setValue('secret123')
    await pwds[1].setValue('secret123')
    await wrapper.get('form').trigger('submit')
    await flushPromises()
    expect(wrapper.get('[data-testid="register-error"]').text()).toContain('验证码错误或已过期')
  })
})
