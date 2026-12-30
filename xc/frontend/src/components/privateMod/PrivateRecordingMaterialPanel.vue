<template>
  <section class="private-recording-materials" aria-label="可选工作录像材料">
    <button type="button" class="recordings-toggle" @click="toggle">{{ open ? '收起录像材料' : '工作过程讲不清？补充录像（可选）' }}</button>
    <div v-if="open">
      <p>可以先和客服说明需求。仍说不清时，使用已安装的<a href="/mod/xcagi-long-recorder/workspace">长录屏</a>自行录制、暂停和停止，裁去敏感部分后分段上传。当前长录屏录制整屏和系统声音，请不要录入密码或他人私人信息。</p>
      <form @submit.prevent="upload" class="recordings-form">
        <label>选择本人有权提供的 MP4 片段（最多 30 MiB）<input ref="fileInput" type="file" accept="video/mp4,.mp4" @change="selectFile" /></label>
        <label>分段序号<input v-model.number="segment" type="number" min="0" max="9999" step="1" required /></label>
        <label>原录像起始时间（秒）<input v-model.number="startSeconds" type="number" min="0" max="86399.999" step="0.001" required /></label>
        <label><input v-model="consent" type="checkbox" /> 我本人有权提供这段录像，已去除敏感或第三方私人内容；同意仅用于本定制工单需求澄清。</label>
        <button type="submit" :disabled="!consent || !file || busy">{{ busy ? '处理中…' : '上传本工单录像' }}</button>
      </form>
      <p v-if="error" role="alert">{{ error }}</p>
      <p v-if="busy" role="status">正在请求原工单私有材料…</p>
      <button type="button" :disabled="busy" @click="load">刷新材料</button>
      <ul v-if="records.length">
        <li v-for="row in records" :key="row.asset_id">
          第 {{ row.segment_index }} 段 · {{ row.source_start_ms / 1000 }}–{{ row.source_end_ms / 1000 }} 秒 ·
          {{ row.integrity_ok === true ? '原件完整性通过' : '原件完整性未通过' }} ·
          {{ row.privacy_reviewed === true ? '隐私审核已完成' : '待隐私审查（尚未分析）' }}
          <button type="button" :disabled="busy || row.integrity_ok !== true" @click="download(row)">下载原件</button>
        </li>
      </ul>
      <p v-else-if="!busy && !error">尚未上传工作录像，可继续通过客服说明需求。</p>
      <p v-if="total > records.length">当前展示 {{ records.length }} / {{ total }} 段。</p>
    </div>
  </section>
</template>
<script setup>
import { ref, onBeforeUnmount, watch } from 'vue'
import { apiFetch } from '@/utils/apiBase'
import { useAccountProfileStore } from '@/stores/accountProfile'
const props=defineProps({ ticketId: {type:Number,required:true} })
const account=useAccountProfileStore()
const open=ref(false),file=ref(null),consent=ref(false),segment=ref(0),startSeconds=ref(0),busy=ref(false),error=ref(''),records=ref([]),total=ref(0),fileInput=ref(null)
let epoch=0,controller=null
const endpoint=()=>`/api/mod-store/private-delivery/requests/${props.ticketId}/recordings`
function reset(){epoch++;controller?.abort();open.value=false;records.value=[];total.value=0;file.value=null;consent.value=false;segment.value=0;startSeconds.value=0;busy.value=false;error.value=''}
watch(()=>[account.tenantId,account.marketUserId,account.localUserId,account.impersonatingMarketUserId,props.ticketId],reset)
onBeforeUnmount(reset)
function selectFile(event){file.value=event.target.files?.[0]||null;consent.value=false;error.value=''}
function begin(){controller?.abort();controller=new AbortController();const e=++epoch;busy.value=true;error.value='';return {e,signal:controller.signal}}
function finish(e){if(e===epoch)busy.value=false}
function report(e,cause){if(e===epoch)error.value=cause instanceof Error?cause.message:'录像材料操作未完成'}
async function json(response){const body=await response.json().catch(()=>({}));if(!response.ok)throw new Error(body.detail||'原工单私有录像请求失败');return body}
function toggle(){if(open.value){reset();return}open.value=true;void load()}
async function load(){if(!open.value||busy.value)return;const {e,signal}=begin();try{const body=await json(await apiFetch(endpoint(),{signal,timeoutMs:90000}));if(e!==epoch)return;if(body.ticket_id!==props.ticketId||!Array.isArray(body.recordings))throw new Error('工单材料身份不一致');records.value=body.recordings;total.value=Number(body.total)||records.value.length}catch(cause){report(e,cause)}finally{finish(e)}}
async function upload(){if(busy.value||!consent.value||!file.value||account.impersonatingMarketUserId)return;const selected=file.value;if(selected.type!=='video/mp4'||!selected.name.toLowerCase().endsWith('.mp4')||selected.size>30*1024*1024||selected.size<=0||!Number.isInteger(segment.value)||segment.value<0||segment.value>=10000||!Number.isFinite(startSeconds.value)||startSeconds.value<0||startSeconds.value>=86400){error.value='请选择不超过30 MiB的MP4及有效时间轴';return}const {e,signal}=begin();try{const form=new FormData();form.append('file',selected);form.append('owner_confirmed','true');form.append('segment_index',String(segment.value));form.append('source_start_ms',String(Math.round(startSeconds.value*1000)));const result=await json(await apiFetch(endpoint(),{method:'POST',body:form,signal,timeoutMs:90000}));if(e!==epoch)return;if(result.ticket_id!==props.ticketId||!result.asset_id)throw new Error('原工单未确认录像材料');file.value=null;consent.value=false;if(fileInput.value)fileInput.value.value='';finish(e);await load()}catch(cause){report(e,cause)}finally{finish(e)}}
async function download(row){if(busy.value||row.integrity_ok!==true)return;const {e,signal}=begin();try{const response=await apiFetch(`${endpoint()}/${row.asset_id}/file`,{signal,timeoutMs:90000});if(!response.ok)await json(response);const blob=await response.blob();if(e!==epoch)return;const url=URL.createObjectURL(blob);const link=document.createElement('a');link.href=url;link.download=`recording-${row.asset_id}.mp4`;link.click();URL.revokeObjectURL(url)}catch(cause){report(e,cause)}finally{finish(e)}}
</script>
<style scoped>
.private-recording-materials{border-top:1px solid var(--border-color,#d8d9df);padding-top:0.6rem;margin:0.6rem 0}.recordings-form{display:flex;flex-direction:column;gap:.5rem;align-items:flex-start}.private-recording-materials li{margin:.4rem 0;overflow-wrap:anywhere}.private-recording-materials button{cursor:pointer}.private-recording-materials button:disabled{cursor:default;opacity:.65}
</style>
