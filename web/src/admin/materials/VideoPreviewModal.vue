<script setup lang="ts">
import type Hls from 'hls.js'
import { nextTick, onBeforeUnmount, ref, watch } from 'vue'
import { apiGet } from '../../shared/api'
import { getErrorMessage } from '../../shared/errors'
import { formatDuration } from '../../shared/format'
import type { MaterialRecord, VideoPreviewResponse, VideoQuality } from './types'

const props = defineProps<{
  material: MaterialRecord | null
}>()

const emit = defineEmits<{
  (e: 'close'): void
}>()

const videoRef = ref<HTMLVideoElement | null>(null)
const currentQuality = ref<VideoQuality>('720p')
const availableQualities = ref<VideoQuality[]>(['720p', '540p'])
const currentHlsUrl = ref('')
const loading = ref(false)
const errorMessage = ref('')

let hlsInstance: Hls | null = null
let requestSeq = 0
let disposed = false

function destroyPlayer(): void {
  if (hlsInstance) {
    try {
      hlsInstance.destroy()
    } catch {
      // ignore cleanup error
    }
    hlsInstance = null
  }
  const video = videoRef.value
  if (video) {
    video.pause()
    video.removeAttribute('src')
    video.load()
  }
}

async function attachHlsSource(hlsUrl: string, resumeTimeSec: number): Promise<void> {
  await nextTick()
  const video = videoRef.value
  if (!video || disposed) return

  destroyPlayer()

  const { default: HlsLib } = await import('hls.js')
  if (disposed || !videoRef.value) return

  if (HlsLib.isSupported()) {
    const hls = new HlsLib({
      enableWorker: true,
      xhrSetup(xhr) {
        xhr.withCredentials = true
      },
    })
    hlsInstance = hls
    hls.loadSource(hlsUrl)
    hls.attachMedia(video)

    hls.on(HlsLib.Events.MANIFEST_PARSED, () => {
      if (resumeTimeSec > 0 && videoRef.value) {
        try {
          videoRef.value.currentTime = resumeTimeSec
        } catch {
          // ignore seek error
        }
      }
    })
    hls.on(HlsLib.Events.ERROR, (_evt, data) => {
      if (data.fatal) {
        if (data.type === HlsLib.ErrorTypes.NETWORK_ERROR) {
          hls.startLoad()
        } else if (data.type === HlsLib.ErrorTypes.MEDIA_ERROR) {
          hls.recoverMediaError()
        } else {
          errorMessage.value = '视频流加载失败，请切换清晰度或重试'
        }
      }
    })
  } else if (video.canPlayType('application/vnd.apple.mpegurl')) {
    video.src = hlsUrl
    if (resumeTimeSec > 0) {
      video.addEventListener(
        'loadedmetadata',
        () => {
          try {
            video.currentTime = resumeTimeSec
          } catch {
            // ignore
          }
        },
        { once: true },
      )
    }
  } else {
    errorMessage.value = '当前浏览器不支持 HLS 加密视频播放'
  }
}

async function loadPreview(quality: VideoQuality): Promise<void> {
  if (!props.material) return

  const mySeq = ++requestSeq
  const previousTime = videoRef.value?.currentTime ?? 0

  loading.value = true
  errorMessage.value = ''
  try {
    const res = await apiGet<VideoPreviewResponse>(
      `/api/admin/materials/${props.material.id}/preview?quality=${encodeURIComponent(quality)}`,
    )
    if (mySeq !== requestSeq || disposed) return

    currentQuality.value = res.quality
    availableQualities.value =
      res.available_qualities && res.available_qualities.length > 0
        ? res.available_qualities
        : ['720p', '540p']
    currentHlsUrl.value = res.hls_url
    await attachHlsSource(res.hls_url, previousTime)
  } catch (err) {
    if (mySeq !== requestSeq || disposed) return
    destroyPlayer()
    currentHlsUrl.value = ''
    errorMessage.value = getErrorMessage(err, '获取视频预览地址失败')
  } finally {
    if (mySeq === requestSeq) {
      loading.value = false
    }
  }
}

function switchQuality(quality: VideoQuality): void {
  if (!props.material) return
  void loadPreview(quality)
}

function handleClose(): void {
  requestSeq += 1
  destroyPlayer()
  emit('close')
}

watch(
  () => props.material?.id ?? null,
  (newId) => {
    requestSeq += 1
    destroyPlayer()
    currentHlsUrl.value = ''
    errorMessage.value = ''
    if (newId !== null) {
      currentQuality.value = '720p'
      void loadPreview('720p')
    }
  },
  { immediate: true },
)

onBeforeUnmount(() => {
  disposed = true
  requestSeq += 1
  destroyPlayer()
})
</script>

<template>
  <div
    v-if="material"
    class="modal-backdrop"
    role="dialog"
    aria-modal="true"
    aria-labelledby="preview-modal-title"
    data-testid="video-preview-modal"
  >
    <div class="modal-card preview-modal-card">
      <div class="modal-header">
        <div>
          <h3 id="preview-modal-title" class="modal-title">
            视频预览：{{ material.title }}
          </h3>
          <p class="section-desc">
            时长：{{ formatDuration(material.duration_sec) }} · 可手动切换清晰度抽查内网 720p 与外网 540p 画质
          </p>
        </div>
        <button
          type="button"
          class="modal-close"
          aria-label="关闭预览"
          data-testid="video-preview-close"
          @click="handleClose"
        >
          ×
        </button>
      </div>

      <div class="preview-toolbar">
        <div class="quality-switcher" role="group" aria-label="清晰度切换">
          <span class="quality-label">当前清晰度：</span>
          <button
            v-for="q in availableQualities"
            :key="q"
            type="button"
            class="btn btn-sm"
            :class="currentQuality === q ? 'btn-primary' : ''"
            :disabled="loading"
            :aria-pressed="currentQuality === q"
            :data-testid="`preview-quality-${q}`"
            @click="switchQuality(q)"
          >
            {{ q === '720p' ? '720p 高清' : '540p 流畅' }}
          </button>
        </div>

        <span class="badge badge-primary" data-testid="preview-active-quality">
          {{ currentQuality }}
        </span>
      </div>

      <div v-if="errorMessage" class="alert alert-error" role="alert">
        {{ errorMessage }}
      </div>

      <div class="video-stage">
        <video
          ref="videoRef"
          class="preview-video"
          controls
          playsinline
          preload="metadata"
          data-testid="preview-video-element"
        />
      </div>

      <div class="preview-url-bar">
        <span class="preview-url-label">HLS 播放地址：</span>
        <code class="mono preview-url-value" data-testid="preview-hls-url">
          {{ currentHlsUrl || (loading ? '加载中…' : '—') }}
        </code>
      </div>

      <div class="modal-actions">
        <button type="button" class="btn" @click="handleClose">关闭预览</button>
      </div>
    </div>
  </div>
</template>

<style scoped>
.preview-modal-card {
  max-width: 780px;
}

.preview-toolbar {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
  margin-bottom: 12px;
  padding: 10px 14px;
  background: var(--bg-subtle);
  border: 1px solid var(--border-color);
  border-radius: var(--radius-md);
}

.quality-switcher {
  display: flex;
  align-items: center;
  gap: 8px;
}

.quality-label {
  font-size: 13px;
  font-weight: 600;
  color: var(--text-secondary);
}

.video-stage {
  background: #0f172a;
  border-radius: var(--radius-md);
  overflow: hidden;
  display: flex;
  align-items: center;
  justify-content: center;
  min-height: 360px;
}

.preview-video {
  width: 100%;
  max-height: 440px;
  display: block;
  background: #000000;
}

.preview-url-bar {
  margin-top: 12px;
  padding: 8px 12px;
  background: var(--bg-subtle);
  border: 1px solid var(--border-color);
  border-radius: var(--radius-sm);
  font-size: 12px;
  display: flex;
  align-items: center;
  gap: 8px;
  overflow-x: auto;
}

.preview-url-label {
  color: var(--text-secondary);
  white-space: nowrap;
  font-weight: 600;
}

.preview-url-value {
  color: var(--text-primary);
  word-break: break-all;
}
</style>
