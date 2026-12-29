import { flushPromises, mount } from '@vue/test-utils'
import { describe, expect, it, vi, beforeEach } from 'vitest'
import EmployeeRunProgress from './EmployeeRunProgress.vue'
import { productReadAccountEpoch } from '@/utils/productReadAccountScope'
import { buildAgentRunTraceFromEvents } from '@/utils/agentRunTraceModel'

const fixture = vi.hoisted(() => ({ scope: 'account-a', directory: vi.fn(), getRun: vi.fn(), push: vi.fn() }))
vi.mock('vue-router', () => ({ useRouter: () => ({ push: fixture.push }) }))
vi.mock('@/api/employeeDirectory', () => ({
  fetchEmployeeDirectory: fixture.directory, employeeDirectoryScope: () => fixture.scope,
}))
vi.mock('@/api/agentRuns', () => ({ default: { getRun: fixture.getRun } }))
vi.mock('@/utils/employeeAvatar', () => ({ employeeAvatarUrl: () => '/synthetic-avatar.png' }))
vi.mock('@/constants/superEmployeeAvatars', () => ({ resolveSuperEmployeeAvatarSrc: () => null }))

const event = { event_id: 'event-child', event_type: 'task.child_run_attached', run_id: 'parent',
  data: { child_run_id: 'child-run', employee_id: 'excel-employee', status: 'running' } }
beforeEach(() => {
  fixture.scope = 'account-a'
  fixture.directory.mockReset().mockResolvedValue([{pack_id:'excel-employee', label:'Excel生成员'}])
  fixture.getRun.mockReset().mockResolvedValue({ success: true, data: {
    run_id:'child-run', status:'completed', message:'合成子任务', final_output:{message:'合成结果'}, metadata: { runtime_context: { parent_run_id:'parent', employee_id:'excel-employee' },
      task_context: {task_id:'child-task', parent_run_id:'parent', conversation_id:'child-conversation'} },
  }})
  fixture.push.mockReset().mockResolvedValue(undefined)
})
describe('real attached employee progress', () => {
  it('does not treat ordinary tool events or different-parent events as employee work', () => {
    const trace = buildAgentRunTraceFromEvents([
      { ...event, event_type:'tool.started' }, { ...event, event_id:'wrong', run_id:'other-parent' },
    ], 'parent')
    expect(trace.attachedEmployeeRuns).toBeUndefined()
  })
  it('projects one attached child, authorized visible name/avatar and exact workspace', async () => {
    const trace = buildAgentRunTraceFromEvents([event,event], 'parent')
    expect(trace.attachedEmployeeRuns).toHaveLength(1)
    const wrapper = mount(EmployeeRunProgress,{ props:{ parentRunId:'parent', children:trace.attachedEmployeeRuns! }})
    await flushPromises()
    expect(wrapper.text()).toContain('Excel生成员')
    expect(wrapper.text()).toContain('工作中')
    expect(wrapper.find('img').attributes('src')).toBe('/synthetic-avatar.png')
    expect(wrapper.text()).not.toContain('child-run')
    await wrapper.get('button').trigger('click'); await flushPromises()
    expect(fixture.getRun).toHaveBeenCalledWith('child-run')
    expect(fixture.push).not.toHaveBeenCalled()
    expect(wrapper.get('[aria-label="员工任务详情"]').text()).toContain('合成子任务')
    expect(wrapper.text()).toContain('合成结果')
  })
  it('rejects a child with mismatched parent or employee identity', async () => {
    const children = buildAgentRunTraceFromEvents([event], 'parent').attachedEmployeeRuns!
    const wrapper = mount(EmployeeRunProgress,{props:{parentRunId:'parent',children}})
    await flushPromises()
    fixture.getRun.mockResolvedValue({success:true,data:{run_id:'child-run',metadata:{runtime_context:{parent_run_id:'other',employee_id:'excel-employee'},task_context:{task_id:'child-task'}}}})
    await wrapper.get('button').trigger('click'); await flushPromises()
    expect(fixture.push).not.toHaveBeenCalled()
    expect(wrapper.text()).toContain('详情暂不可用')
    expect(wrapper.find('[aria-label="员工任务详情"]').exists()).toBe(false)
  })
  it('does not show another child detail when its original run is missing', async () => {
    const children = buildAgentRunTraceFromEvents([event], 'parent').attachedEmployeeRuns!
    const wrapper = mount(EmployeeRunProgress,{props:{parentRunId:'parent',children}})
    await flushPromises()
    fixture.getRun.mockResolvedValue({success:false})
    await wrapper.get('button').trigger('click'); await flushPromises()
    expect(wrapper.text()).toContain('详情暂不可用')
    expect(wrapper.find('[aria-label="员工任务详情"]').exists()).toBe(false)
  })
  it('removes stale employee identity even if the new account has an identically named employee', async () => {
    const children = buildAgentRunTraceFromEvents([event], 'parent').attachedEmployeeRuns!
    const wrapper = mount(EmployeeRunProgress,{props:{parentRunId:'parent',children}})
    await flushPromises()
    expect(wrapper.text()).toContain('Excel生成员')
    await wrapper.get('button').trigger('click'); await flushPromises()
    expect(wrapper.find('[aria-label="员工任务详情"]').exists()).toBe(true)
    fixture.scope = 'account-b'; fixture.directory.mockResolvedValue([{pack_id:'excel-employee',label:'Excel生成员'}])
    productReadAccountEpoch.value += 1
    await flushPromises()
    expect(wrapper.find('button').exists()).toBe(false)
    expect(wrapper.text()).not.toContain('Excel生成员')
    expect(wrapper.find('[aria-label="员工任务详情"]').exists()).toBe(false)
  })
})
