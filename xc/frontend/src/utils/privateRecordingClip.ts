import { sha256 } from '@noble/hashes/sha2.js'
import { BlobSource, BufferTarget, CanvasSink, Conversion, Input, MP4, Mp4OutputFormat, Output, WEBM } from 'mediabunny'

export const PRIVATE_RECORDING_MAX_BYTES = 30 * 1024 * 1024
export const PRIVATE_RECORDING_MAX_CLIP_MS = 120_000
const DAY_MS = 24 * 60 * 60 * 1000

export interface RecordingRange {
  sourceBaseMs: number
  trimStartMs: number
  trimEndMs: number
  includeAudio: boolean
}

export interface RecordingClipManifest {
  source_sha256: string
  source_size_bytes: number
  source_base_ms: number
  trim_start_ms: number
  trim_end_ms: number
  source_start_ms: number
  requested_source_end_ms: number
  decoded_duration_ms: number
  clip_sha256: string
  clip_size_bytes: number
  audio_preserved: boolean
  local_only: true
}

export interface PreparedRecordingClip { file: File; manifest: RecordingClipManifest }

async function hashBlob(blob: Blob, signal?: AbortSignal) {
  const hash = sha256.create()
  for (let offset = 0; offset < blob.size; offset += 4 * 1024 * 1024) {
    signal?.throwIfAborted()
    hash.update(new Uint8Array(await blob.slice(offset, offset + 4 * 1024 * 1024).arrayBuffer()))
  }
  signal?.throwIfAborted()
  return Array.from(hash.digest(), byte => byte.toString(16).padStart(2, '0')).join('')
}

async function info(input: Input) {
  const track = await input.getPrimaryVideoTrack()
  if (!track || !(await track.canDecode())) throw new Error('无法在本机解码此视频')
  const width = await track.getDisplayWidth(), height = await track.getDisplayHeight()
  if (!(width > 0 && height > 0 && width * height <= 16_777_216)) throw new Error('视频尺寸不受支持')
  const firstTimestamp = await track.getFirstTimestamp()
  const durationMs = Math.round((await track.computeDuration() - firstTimestamp) * 1000)
  if (!Number.isSafeInteger(durationMs) || durationMs <= 0 || durationMs > DAY_MS) throw new Error('视频时长无效')
  return { track, firstTimestamp, durationMs, width, height, audio: await input.getPrimaryAudioTrack() }
}

export async function inspectPrivateRecording(file: File, signal?: AbortSignal) {
  signal?.throwIfAborted()
  if (!file.size) throw new Error('请选择非空的本机 WebM 或 MP4 视频')
  const input = new Input({ source: new BlobSource(file), formats: [MP4, WEBM] })
  try {
    const media = await info(input)
    signal?.throwIfAborted()
    return { durationMs: media.durationMs, hasAudio: !!media.audio }
  } finally { input.dispose() }
}

export async function preparePrivateRecordingClip(file: File, range: RecordingRange, signal?: AbortSignal): Promise<PreparedRecordingClip> {
  signal?.throwIfAborted()
  const { sourceBaseMs, trimStartMs, trimEndMs, includeAudio } = range
  if (![sourceBaseMs, trimStartMs, trimEndMs].every(Number.isSafeInteger) || sourceBaseMs < 0 || trimStartMs < 0 || trimEndMs <= trimStartMs || sourceBaseMs + trimEndMs > DAY_MS || trimEndMs - trimStartMs > PRIVATE_RECORDING_MAX_CLIP_MS || typeof includeAudio !== 'boolean') throw new Error('请选择有效原时间轴；每次裁剪最多120秒，可分多次选择')
  if (!file.size) throw new Error('请选择非空的本机 WebM 或 MP4 视频')
  const sourceHash = await hashBlob(file, signal)
  const input = new Input({ source: new BlobSource(file), formats: [MP4, WEBM] })
  const target = new BufferTarget()
  const output = new Output({ format: new Mp4OutputFormat(), target })
  let conversion: Conversion | undefined
  const abort = () => { void conversion?.cancel().catch(() => undefined) }
  signal?.addEventListener('abort', abort, { once: true })
  try {
    const media = await info(input)
    if (trimEndMs > media.durationMs) throw new Error('裁剪终点超过本机源视频时长')
    if (includeAudio && (!media.audio || !(await media.audio.canDecode()))) throw new Error('源视频无可解码音轨，不能保留声音')
    signal?.throwIfAborted()
    // Force a real encode, not a suffix change or packet copying outside the selected range.
    // Source descriptive metadata is deliberately omitted. Audio is off by default.
    conversion = await Conversion.init({ input, output, tracks: 'primary', copy: false, tags: {}, showWarnings: false,
      trim: { start: media.firstTimestamp + trimStartMs / 1000, end: media.firstTimestamp + trimEndMs / 1000 },
      video: { codec: 'avc', height: 2 * Math.floor(Math.min(1080, media.height) / 2), bitrate: 1_400_000, forceTranscode: true },
      audio: includeAudio ? { codec: 'aac', bitrate: 96_000, forceTranscode: true } : { discard: true },
    })
    signal?.throwIfAborted()
    if (!conversion.isValid || conversion.discardedTracks.some(track => track.reason !== 'discarded_by_user')) throw new Error('本机没有可用的MP4/H.264或所选AAC编码能力')
    await conversion.execute()
    signal?.throwIfAborted()
    const buffer = target.buffer
    if (!buffer || !buffer.byteLength || buffer.byteLength > PRIVATE_RECORDING_MAX_BYTES) throw new Error('实际导出片段为空或超过30 MiB，请缩短裁剪范围')
    const start = sourceBaseMs + trimStartMs
    const clip = new File([buffer], `recording-${start}-${sourceBaseMs + trimEndMs}.mp4`, { type: 'video/mp4' })
    const readback = new Input({ source: new BlobSource(clip), formats: [MP4] })
    let duration: number
    try {
      const result = await info(readback)
      duration = result.durationMs
      const frames = new CanvasSink(result.track, { width: 64, height: 64, fit: 'contain', poolSize: 1 })
      if ((await result.track.getCodec()) !== 'avc' || !await frames.getCanvas(result.firstTimestamp) || !!result.audio !== includeAudio || (includeAudio && await result.audio?.getCodec() !== 'aac') || duration > trimEndMs - trimStartMs + 1 || duration < trimEndMs - trimStartMs - 200) throw new Error('实际MP4编码或时长与裁剪范围不一致，请重新选择')
    } finally { readback.dispose() }
    signal?.throwIfAborted()
    return { file: clip, manifest: { source_sha256: sourceHash, source_size_bytes: file.size, source_base_ms: sourceBaseMs, trim_start_ms: trimStartMs, trim_end_ms: trimEndMs, source_start_ms: start, requested_source_end_ms: sourceBaseMs + trimEndMs, decoded_duration_ms: duration, clip_sha256: await hashBlob(clip, signal), clip_size_bytes: clip.size, audio_preserved: includeAudio, local_only: true } }
  } finally {
    signal?.removeEventListener('abort', abort)
    if (output.state === 'started') await conversion?.cancel().catch(() => undefined)
    input.dispose()
  }
}
