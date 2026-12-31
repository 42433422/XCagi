import {flushPromises,mount} from '@vue/test-utils'
import {createPinia,setActivePinia} from 'pinia'
import {afterEach,beforeEach,expect,it,vi} from 'vitest'
import {apiFetch} from '@/utils/apiBase'
import {useAccountProfileStore} from '@/stores/accountProfile'
import Panel from './PrivateRecordingMaterialPanel.vue'
vi.mock('@/utils/apiBase',()=>({apiFetch:vi.fn()}))
const record={asset_id:8,ticket_id:7,owner_id:4,segment_index:1,source_start_ms:1000,source_end_ms:4000,privacy_reviewed:false,integrity_ok:true}
const list=(items:unknown[]=[])=>new Response(JSON.stringify({ticket_id:7,recordings:items,total:items.length}))
function setup(){const pinia=createPinia();setActivePinia(pinia);const account=useAccountProfileStore();account.marketUserId=4;return {account,wrapper:mount(Panel,{props:{ticketId:7},global:{plugins:[pinia]}})}}
const createDescriptor=Object.getOwnPropertyDescriptor(URL,'createObjectURL'),revokeDescriptor=Object.getOwnPropertyDescriptor(URL,'revokeObjectURL')
beforeEach(()=>{vi.clearAllMocks();vi.mocked(apiFetch).mockImplementation(async()=>list());Object.defineProperty(URL,'createObjectURL',{configurable:true,value:vi.fn(()=> 'blob:manual-preview')});Object.defineProperty(URL,'revokeObjectURL',{configurable:true,value:vi.fn()})})
afterEach(()=>{if(createDescriptor)Object.defineProperty(URL,'createObjectURL',createDescriptor);else delete (URL as any).createObjectURL;if(revokeDescriptor)Object.defineProperty(URL,'revokeObjectURL',revokeDescriptor);else delete (URL as any).revokeObjectURL})
it('only loads when explicitly opened and requires owner consent for upload',async()=>{const {wrapper}=setup();expect(apiFetch).not.toHaveBeenCalled();await wrapper.get('.recordings-toggle').trigger('click');await flushPromises();expect(apiFetch).toHaveBeenCalledWith('/api/mod-store/private-delivery/requests/7/recordings',expect.anything());const file=new File(['synthetic'], 'segment.mp4',{type:'video/mp4'});const input=wrapper.get('input[type=file]');Object.defineProperty(input.element,'files',{value:[file],configurable:true});await input.trigger('change');expect((wrapper.get('button[type=submit]').element as HTMLButtonElement).disabled).toBe(true);await wrapper.get('video').trigger('loadedmetadata');await wrapper.get('input[type=checkbox]').setValue(true);await wrapper.findAll('input[type=number]')[0].setValue(1);await wrapper.findAll('input[type=number]')[1].setValue(1);vi.mocked(apiFetch).mockImplementationOnce(async()=>new Response(JSON.stringify(record))).mockImplementationOnce(async()=>list([record]));await wrapper.get('form').trigger('submit');await flushPromises();const posted=vi.mocked(apiFetch).mock.calls[1][1]!.body as FormData;expect(posted.get('owner_confirmed')).toBe('true');expect(posted.get('source_start_ms')).toBe('1000');expect(posted.get('segment_index')).toBe('1');expect(wrapper.text()).toContain('原件完整性通过');expect(wrapper.text()).toContain('待隐私审查（尚未分析）');wrapper.unmount()})
it('discards late records when the current account changes',async()=>{const {wrapper,account}=setup();let done:((r:Response)=>void)|undefined;vi.mocked(apiFetch).mockImplementationOnce(()=>new Promise(resolve=>{done=resolve}));await wrapper.get('.recordings-toggle').trigger('click');account.marketUserId=5;await flushPromises();done?.(list([record]));await flushPromises();expect(wrapper.text()).not.toContain('原件完整性通过');expect(wrapper.find('form').exists()).toBe(false);wrapper.unmount()})

it('rejects manual MP4 uploads until preview readiness, and clears consent upon failed preview',async()=>{
 const {wrapper}=setup()
 await wrapper.get('.recordings-toggle').trigger('click'); await flushPromises()
 const input=wrapper.get('input[type=file]')
 Object.defineProperty(input.element,'files',{value:[new File(['synthetic'],'segment.mp4',{type:'video/mp4'})],configurable:true})
 await input.trigger('change')
 const confirm=wrapper.get('form input[type=checkbox]')
 expect((confirm.element as HTMLInputElement).disabled).toBe(true)
 await confirm.setValue(true);await wrapper.get('form').trigger('submit');await flushPromises()
 expect(apiFetch).toHaveBeenCalledTimes(1)
 await wrapper.get('video').trigger('loadedmetadata');await confirm.setValue(false);await confirm.setValue(true)
 expect((wrapper.get('button[type=submit]').element as HTMLButtonElement).disabled).toBe(false)
 await wrapper.get('video').trigger('error')
 expect((confirm.element as HTMLInputElement).checked).toBe(false)
 expect((confirm.element as HTMLInputElement).disabled).toBe(true)
 expect((wrapper.get('button[type=submit]').element as HTMLButtonElement).disabled).toBe(true)
 expect(wrapper.text()).toContain('拟上传片段无法预览')
 await confirm.setValue(true);await wrapper.get('form').trigger('submit');await flushPromises()
 expect(apiFetch).toHaveBeenCalledTimes(1)
 wrapper.unmount()
})

it('requires separate analysis consent and rereads the original ticket',async()=>{
  const material={...record,sha256:'a'.repeat(64)}
  const analyzed={...material,privacy_reviewed:true,brief:{steps:['打开出库单'],acceptance:['核对余量']}}
  vi.mocked(apiFetch).mockResolvedValueOnce(list([material])).mockResolvedValueOnce(new Response(JSON.stringify(analyzed))).mockResolvedValueOnce(list([analyzed]))
  const {wrapper}=setup()
  await wrapper.get('.recordings-toggle').trigger('click')
  await flushPromises()
  const button=wrapper.findAll('button').find(el=>el.text()==='授权 AI 分析')!
  const confirm=vi.spyOn(window,'confirm').mockReturnValueOnce(false).mockReturnValueOnce(true)
  try {
    await button.trigger('click')
    expect(confirm).toHaveBeenCalledWith(expect.stringContaining('第三方模型供应商处理'))
    expect(confirm).toHaveBeenCalledWith(expect.stringContaining('不发送原始录像或声音'))
    expect(apiFetch).toHaveBeenCalledTimes(1)
    await button.trigger('click')
    await flushPromises()
    expect(apiFetch).toHaveBeenCalledTimes(3)
    expect(wrapper.text()).toContain('核对余量')
  } finally {confirm.mockRestore();wrapper.unmount()}
})
