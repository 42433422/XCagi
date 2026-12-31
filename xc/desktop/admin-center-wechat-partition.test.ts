import { describe, expect, it, vi } from 'vitest'
const spies=vi.hoisted(()=>({wechat:vi.fn(), douyin:vi.fn(), childSession:{id:'admin-fixture',webRequest:{onBeforeSendHeaders:vi.fn()},setPermissionCheckHandler:vi.fn(),setPermissionRequestHandler:vi.fn(),clearData:vi.fn(async()=>{})}}))
vi.mock('electron',()=>({
  app: {getPath:()=>'/tmp'}, clipboard:{},dialog:{},
  session:{fromPartition:vi.fn(()=>spies.childSession)},
  WebContentsView:class {
    webContents: any
    constructor(options:any) {
      this.webContents={session:options.webPreferences.session, isDestroyed:()=>false,
        on:vi.fn(),once:vi.fn(),ipc:{handle:vi.fn()},setWindowOpenHandler:vi.fn(),
        loadURL:vi.fn(async()=>{}),focus:vi.fn(),getURL:()=> 'http://127.0.0.1:17508/admin/'}
    }
    setBounds(){}
  }
}))
vi.mock('./wechat-reception',()=>({wechatReception:spies.wechat}))
vi.mock('./douyin-reception',()=>({reception:spies.douyin}))
vi.mock('./backend-env',()=>({desktopWorkspaceToken:'fixture-only'}))
vi.mock('./desktop-config',()=>({DEFAULT_PORT:17508}))
vi.mock('./runtime-state',()=>({desktopRuntime:{backendProcess:{}},hasVerifiedDesktopBackend:()=>true,isLiveDesktopBackend:()=>true}))
vi.mock('./backend-process',()=>({waitForBackendPing:vi.fn()}))
vi.mock('./live-studio',()=>({liveStudio:vi.fn()}))
import { createAdminCenter } from './admin-center'
describe('real admin-center registration and session partition',()=>{
 it('passes actual local child page session to admin WeChat, not outer workspace session',async()=>{
   const outer={id:'enterprise-fixture'}
   const win:any={webContents:{session:outer,getZoomFactor:()=>1,on:vi.fn(),isDestroyed:()=>false,getTitle:()=>''},
    isDestroyed:()=>false,getContentSize:()=>[600,400],setTitle:vi.fn(),on:vi.fn(),once:vi.fn(),off:vi.fn(),
    contentView:{children:[],addChildView:vi.fn(),removeChildView:vi.fn()}}
   const open=createAdminCenter(win,async()=> '')
   expect(await open('local')).toEqual({ok:true})
   expect(spies.wechat).toHaveBeenCalledTimes(1)
   const [page,,,,authSession,owner]=spies.wechat.mock.calls[0]
   expect(page.session).toBe(spies.childSession)
   expect(authSession).toBe(page.session)
   expect(authSession).not.toBe(outer)
   expect(spies.wechat.mock.calls[0][3]).toBe('admin')
   expect(owner).toBe(win.webContents)
 })
})
