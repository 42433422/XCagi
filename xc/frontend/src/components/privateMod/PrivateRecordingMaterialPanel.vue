<template>
  <section class="private-recording-materials" aria-label="可选工作录像材料">
    <button type="button" class="recordings-toggle" @click="toggle">{{ open ? '收起录像材料' : '工作过程讲不清？补充录像（可选）' }}</button>
    <div v-if="open">
      <p>可以先和客服说明需求。仍说不清时，使用已安装的<a href="/mod/xcagi-long-recorder/workspace">长录屏</a>自行录制、暂停和停止，裁去敏感部分后分段上传。当前长录屏录制整屏和系统声音，请不要录入密码或他人私人信息。</p>
      <button type="button" class="recordings-editor-toggle" :disabled="busy" @click="toggleEditor">{{ editorOpen ? '收起本地裁剪' : '本地裁剪 WebM / MP4（不上传）' }}</button>
      <section v-if="editorOpen" class="recordings-form" aria-label="本地录像裁剪">
        <label>选择本人有权提供的本机 WebM 或 MP4<input type="file" accept="video/webm,video/mp4,.webm,.mp4" :disabled="editing || busy" @change="selectSource" /></label>
        <p v-if="sourceInfo">源片段时长 {{ sourceInfo.durationMs / 1000 }} 秒{{ sourceInfo.hasAudio ? '，有系统音轨' : '，无音轨' }}</p>
        <label>此源片段在原录像中的起点（秒）<input v-model.number="sourceBaseSeconds" type="number" min="0" max="86399.999" step="0.001" :disabled="editing" /></label>
        <label>裁剪开始（源片段内秒数）<input v-model.number="trimStartSeconds" type="number" min="0" step="0.001" :disabled="editing" /></label>
        <label>裁剪结束（源片段内秒数）<input v-model.number="trimEndSeconds" type="number" min="0" step="0.001" :disabled="editing" /></label>
        <label v-if="sourceInfo?.hasAudio"><input v-model="includeAudio" type="checkbox" :disabled="editing" /> 确认本片段声音也有权提供且不含敏感或第三方私人内容（默认去音）</label>
        <p>每次最多裁剪120秒，导出实际文件须≤30 MiB；保留原时间间隔，不把不同录像片段自动拼接。工单累计1 GiB/500段，由原服务最终校验。裁剪仅在本机执行。</p>
        <button type="button" class="recordings-local-export" :disabled="editing || busy || !sourceInfo || !sourceFile" @click="exportClip">{{ editing ? '本机处理中…' : '导出 MP4 待预览' }}</button>
        <p v-if="editorError" role="alert">{{ editorError }}</p>
      </section>
      <form @submit.prevent="upload" class="recordings-form">
        <label>选择已裁剪且本人有权提供的 MP4 片段（最多 30 MiB）<input ref="fileInput" type="file" accept="video/mp4,.mp4" :disabled="busy || editing" @change="selectFile" /></label>
        <div v-if="file" class="recordings-preview">
          <p>拟上传片段：{{ file.name }}（{{ file.size }} 字节）</p>
          <video v-if="previewUrl" :key="previewUrl" :src="previewUrl" controls preload="metadata" aria-label="上传前本地预览" @loadedmetadata="previewAvailable" @error="previewUnavailable" />
          <p v-if="clipManifest">本地裁剪：原时间 {{ clipManifest.source_start_ms / 1000 }}–{{ clipManifest.requested_source_end_ms / 1000 }} 秒；实际片段 {{ clipManifest.decoded_duration_ms / 1000 }} 秒，{{ clipManifest.audio_preserved ? '已保留音轨' : '已去音' }}。</p>
          <button v-if="clipManifest" type="button" @click="downloadManifest">下载本地裁剪记录（源/导出SHA、原时间轴）</button>
          <p v-if="clipManifest">裁剪记录只保留在本机；工单只核对实际上传的导出片段原件。</p>
        </div>
        <label>分段序号<input v-model.number="segment" type="number" min="0" max="9999" step="1" required /></label>
        <label>原录像起始时间（秒）<input v-model.number="startSeconds" type="number" min="0" max="86399.999" step="0.001" :readonly="!!clipManifest" required /></label>
        <label><input v-model="consent" type="checkbox" :disabled="!file || editing || !previewReady" /> 我已预览拟上传片段，本人有权提供这段录像，已去除敏感或第三方私人内容；同意仅用于本定制工单需求澄清。</label>
        <button type="submit" :disabled="!consent || !file || busy || editing || !previewReady">{{ busy ? '处理中…' : '上传本工单录像' }}</button>
      </form>
      <button v-if="localUploadedManifests.length" type="button" @click="downloadUploadedManifests">下载本次已上传片段的本地裁剪记录（{{ localUploadedManifests.length }} 段）</button>
      <p v-if="error" role="alert">{{ error }}</p>
      <p v-if="busy" role="status">正在请求原工单私有材料…</p>
      <button type="button" :disabled="busy" @click="load">刷新材料</button>
      <ul v-if="records.length">
        <li v-for="row in records" :key="row.asset_id">
          第 {{ row.segment_index }} 段 · {{ row.source_start_ms / 1000 }}–{{ row.source_end_ms / 1000 }} 秒 ·
          {{ row.integrity_ok === true ? '原件完整性通过' : '原件完整性未通过' }} ·
          {{ row.privacy_reviewed === true ? '隐私审核已完成' : '待隐私审查（尚未分析）' }}
          <button type="button" :disabled="busy || row.integrity_ok !== true" @click="download(row)">下载原件</button>
          <button v-if="!row.brief" type="button" :disabled="busy || !row.integrity_ok || !row.sha256" @click="analyze(row)">授权 AI 分析</button>
          <section v-else-if="row.integrity_ok">
            <strong>原工单需求草稿 · 待客户确认</strong>
            <div v-for="(title,key) in sections" :key="key">
              <b>{{title}}</b>
              <ol><li v-for="(item,i) in row.brief[key]" :key="i">{{item}}</li></ol>
            </div>
          </section>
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
import { inspectPrivateRecording, preparePrivateRecordingClip, PRIVATE_RECORDING_MAX_BYTES } from '@/utils/privateRecordingClip'
const props = defineProps({ ticketId: {type:Number,required:true} })
const account = useAccountProfileStore()
const open = ref(false), file = ref(null), consent = ref(false), segment = ref(0), startSeconds = ref(0), busy = ref(false), error = ref(''), records = ref([]), total = ref(0), fileInput = ref(null)
const editorOpen = ref(false), sourceFile = ref(null), sourceInfo = ref(null), sourceBaseSeconds = ref(0), trimStartSeconds = ref(0), trimEndSeconds = ref(0), includeAudio = ref(false), editing = ref(false), editorError = ref(''), clipManifest = ref(null), previewUrl = ref(''), previewReady = ref(false), localUploadedManifests = ref([])
let epoch = 0, controller = null, editorEpoch = 0, editorController = null
const endpoint = () => `/api/mod-store/private-delivery/requests/${props.ticketId}/recordings`
function clearFile(){ if(previewUrl.value) URL.revokeObjectURL(previewUrl.value); previewUrl.value=''; previewReady.value=false; file.value=null; clipManifest.value=null; consent.value=false; if(fileInput.value) fileInput.value.value='' }
function setFile(selected,manifest=null){ clearFile(); file.value=selected; clipManifest.value=manifest; if(selected && typeof URL.createObjectURL==='function') previewUrl.value=URL.createObjectURL(selected); if(manifest) startSeconds.value=manifest.source_start_ms/1000 }
function previewAvailable(){if(!previewReady.value)consent.value=false;previewReady.value=true}
function previewUnavailable(){previewReady.value=false;consent.value=false;error.value='拟上传片段无法预览，不能上传，请重新选择'}
function resetEditor(){ editorEpoch++;editorController?.abort();editorController=null;editorOpen.value=false;sourceFile.value=null;sourceInfo.value=null;sourceBaseSeconds.value=0;trimStartSeconds.value=0;trimEndSeconds.value=0;includeAudio.value=false;editing.value=false;editorError.value='' }
function reset(){epoch++;controller?.abort();open.value=false;records.value=[];total.value=0;localUploadedManifests.value=[];clearFile();resetEditor();segment.value=0;startSeconds.value=0;busy.value=false;error.value=''}
watch(()=>[account.tenantId,account.marketUserId,account.localUserId,account.impersonatingMarketUserId,props.ticketId],reset)
onBeforeUnmount(reset)
function selectFile(event){if(busy.value||editing.value)return;const selected=event.target.files?.[0]||null;setFile(selected);error.value=''}
function toggleEditor(){if(busy.value)return;if(editorOpen.value){resetEditor();return}editorOpen.value=true}
function beginEditor(){editorController?.abort();editorController=new AbortController();return { e:++editorEpoch, signal:editorController.signal }}
async function selectSource(event){
  if(busy.value)return
  const selected=event.target.files?.[0]||null;const {e,signal}=beginEditor();clearFile();sourceFile.value=selected;sourceInfo.value=null;trimStartSeconds.value=0;trimEndSeconds.value=0;includeAudio.value=false;editorError.value='';editing.value=!!selected
  if(!selected)return
  try {const result=await inspectPrivateRecording(selected,signal);if(e!==editorEpoch)return;sourceInfo.value=result;trimEndSeconds.value=Math.min(result.durationMs,120000)/1000}
  catch(cause){if(e===editorEpoch)editorError.value=cause instanceof Error?cause.message:'本机视频无法读取'}finally{if(e===editorEpoch)editing.value=false}
}
async function exportClip(){
  if(busy.value||editing.value||!sourceInfo.value||!sourceFile.value||account.impersonatingMarketUserId||account.marketUserId==null)return
  const {e,signal}=beginEditor();clearFile();editing.value=true;editorError.value=''
  try{const prepared=await preparePrivateRecordingClip(sourceFile.value,{sourceBaseMs:Math.round(sourceBaseSeconds.value*1000),trimStartMs:Math.round(trimStartSeconds.value*1000),trimEndMs:Math.round(trimEndSeconds.value*1000),includeAudio:includeAudio.value},signal);if(e!==editorEpoch)return;setFile(prepared.file,prepared.manifest);error.value=''}
  catch(cause){if(e===editorEpoch)editorError.value=cause instanceof Error?cause.message:'本机导出未完成'}finally{if(e===editorEpoch)editing.value=false}
}
function downloadLocalRecord(data){const url=URL.createObjectURL(new Blob([JSON.stringify(data,null,2)],{type:'application/json'}));const link=document.createElement('a');link.href=url;link.download='recording-local-manifest.json';link.click();URL.revokeObjectURL(url)}
function downloadManifest(){if(clipManifest.value)downloadLocalRecord(clipManifest.value)}
function downloadUploadedManifests(){if(localUploadedManifests.value.length)downloadLocalRecord(localUploadedManifests.value)}
function begin(){controller?.abort();controller=new AbortController();const e=++epoch;busy.value=true;error.value='';return {e,signal:controller.signal}}
function finish(e){if(e===epoch)busy.value=false}
function report(e,cause){if(e===epoch)error.value=cause instanceof Error?cause.message:'录像材料操作未完成'}
async function json(response){const body=await response.json().catch(()=>({}));if(!response.ok)throw new Error(body.detail||'原工单私有录像请求失败');return body}
function toggle(){if(open.value){reset();return}open.value=true;void load()}
async function load(){if(!open.value||busy.value)return;const {e,signal}=begin();try{const body=await json(await apiFetch(endpoint(),{signal,timeoutMs:90000}));if(e!==epoch)return;if(body.ticket_id!==props.ticketId||!Array.isArray(body.recordings))throw new Error('工单材料身份不一致');records.value=body.recordings;total.value=Number(body.total)||records.value.length}catch(cause){report(e,cause)}finally{finish(e)}}
const sections = {steps:'操作流程', requirements:'待实现需求', issues:'可见问题', acceptance:'验收步骤', questions:'待澄清'}
async function analyze(row){
  if(busy.value || editing.value || row.owner_id!==Number(account.marketUserId) || account.impersonatingMarketUserId) return
  if(!window.confirm(`我已审查第 ${row.segment_index} 段，确认无敏感内容。同意将本段抽帧交给当前账号已授权的视觉模型服务处理（可能由第三方模型供应商处理），按账号套餐计费，结果写入本工单。不发送原始录像或声音，抽帧可能遗漏瞬时操作。`)) return
  const {e,signal}=begin()
  try {
    const form=new FormData()
    form.append('owner_reviewed','true')
    form.append('sha256',row.sha256)
    const result=await json(await apiFetch(`${endpoint()}/${row.asset_id}/analyze`,{method:'POST',body:form,signal,timeoutMs:95000}))
    if(e!==epoch)return
    if(result.asset_id!==row.asset_id || result.ticket_id!==props.ticketId || result.owner_id!==row.owner_id || result.sha256!==row.sha256 || !result.brief)throw new Error('分析回执不匹配')
    finish(e)
    await load()
  } catch(cause){report(e,cause)} finally {finish(e)}
}
async function upload(){
  if(busy.value||editing.value||!consent.value||!file.value||account.impersonatingMarketUserId||account.marketUserId==null||!previewReady.value)return
  const selected=file.value, manifest=clipManifest.value
  if(selected.type!=='video/mp4'||!selected.name.toLowerCase().endsWith('.mp4')||selected.size>PRIVATE_RECORDING_MAX_BYTES||selected.size<=0||!Number.isInteger(segment.value)||segment.value<0||segment.value>=10000||!Number.isFinite(startSeconds.value)||startSeconds.value<0||startSeconds.value>=86400||(manifest&&Math.round(startSeconds.value*1000)!==manifest.source_start_ms)){error.value='请选择不超过30 MiB的MP4及有效时间轴';return}
  const {e,signal}=begin();try{const form=new FormData();form.append('file',selected);form.append('owner_confirmed','true');form.append('segment_index',String(segment.value));form.append('source_start_ms',String(Math.round(startSeconds.value*1000)));const result=await json(await apiFetch(endpoint(),{method:'POST',body:form,signal,timeoutMs:90000}));if(e!==epoch)return;if(result.ticket_id!==props.ticketId||!result.asset_id)throw new Error('原工单未确认录像材料');if(manifest&&(result.sha256!==manifest.clip_sha256||result.source_start_ms!==manifest.source_start_ms||Number(result.owner_id)!==Number(account.marketUserId)||!Number.isSafeInteger(result.duration_ms)||Math.abs(result.duration_ms-manifest.decoded_duration_ms)>1||result.source_end_ms!==result.source_start_ms+result.duration_ms))throw new Error('原工单片段回执待核对，请刷新材料，不要重复上传');if(manifest)localUploadedManifests.value.push({...manifest, uploaded_asset_id:result.asset_id, ticket_id:result.ticket_id});clearFile();finish(e);await load()}catch(cause){if(e===epoch)consent.value=false;report(e,cause)}finally{finish(e)}
}
async function download(row){if(busy.value||row.integrity_ok!==true)return;const {e,signal}=begin();try{const response=await apiFetch(`${endpoint()}/${row.asset_id}/file`,{signal,timeoutMs:90000});if(!response.ok)await json(response);const blob=await response.blob();if(e!==epoch)return;const url=URL.createObjectURL(blob);const link=document.createElement('a');link.href=url;link.download=`recording-${row.asset_id}.mp4`;link.click();URL.revokeObjectURL(url)}catch(cause){report(e,cause)}finally{finish(e)}}
</script>
<style scoped>
.private-recording-materials{border-top:1px solid var(--border-color,#d8d9df);padding-top:0.6rem;margin:0.6rem 0}.recordings-form{display:flex;flex-direction:column;gap:.5rem;align-items:flex-start}.private-recording-materials li{margin:.4rem 0;overflow-wrap:anywhere}.private-recording-materials button{cursor:pointer}.private-recording-materials button:disabled{cursor:default;opacity:.65}.recordings-preview video{display:block;max-width:min(100%,480px);max-height:280px}.recordings-preview{max-width:100%;overflow-wrap:anywhere}
</style>
