import { describe, expect, it } from 'vitest'
import { mount } from '@vue/test-utils'
import { createMemoryHistory, createRouter } from 'vue-router'

import LoginAccountActions from './LoginAccountActions.vue'

describe('LoginAccountActions', () => {
  it('links to the in-app registration route', () => {
    const router = createRouter({
      history: createMemoryHistory(),
      routes: [{ path: '/login/register', name: 'login-register', component: { template: '<div />' } }],
    })
    const wrapper = mount(LoginAccountActions, {
      global: {
        plugins: [router],
        mocks: { $t: (key: string) => (key === 'login.register' ? '注册账号' : key) },
      },
    })
    const link = wrapper.get('a')
    expect(link.attributes('href')).toBe('/login/register')
    expect(link.attributes('target')).toBeUndefined()
  })
})
