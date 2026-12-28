import { createApp } from 'vue'
import CustomerModelResourcesView from '../views/CustomerModelResourcesView.vue'
import '../views/model-resources.css'
export function mount(element, sdk) {
  const style = document.createElement('link')
  style.rel = 'stylesheet'
  style.href = new URL('./index.css', import.meta.url).href
  document.head.append(style)
  const app = createApp(CustomerModelResourcesView, { sdk })
  app.mount(element)
  return () => { app.unmount(); style.remove() }
}
