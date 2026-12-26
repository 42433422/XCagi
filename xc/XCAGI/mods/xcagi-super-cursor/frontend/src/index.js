import { createApp } from 'vue'
import Chat from '../../../../../frontend/src/SuperEmployeeMod.vue'

export function mount(root, sdk) {
  const app = createApp(Chat, { sdk, tool: 'Cursor', hint: '定位工程问题并修改代码' })
  app.mount(root)
  return () => app.unmount()
}
