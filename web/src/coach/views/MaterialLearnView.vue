<script setup lang="ts">
import type Hls from 'hls.js'
import { computed, nextTick, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import { apiGet, apiPost } from '../../shared/api'
import { ERROR_CODES, getErrorMessage, isApiError } from '../../shared/errors'
import { formatDuration } from '../../shared/format'
import type {
  CoachCourseDetail,
  CoachMaterialDetail,
  DocCompleteResponse,
  MaterialOpenResponse,
  VideoHeartbeatResponse,
} from '../../shared/types'
import { fetchCoachMe } from '../state/auth'

const route = useRoute()
const router = useRouter()

const materialId = computed(() => Number(route.params.id))

const loading = ref(true)
const errorMessage = ref('')
const material = ref<CoachMaterialDetail | null>(null)
const openData = ref<MaterialOpenResponse | null>(null)
const courseDetail = ref<CoachCourseDetail | null>(null)

const completed = ref(false)
const superseded = ref(false)
const toastMessage = ref('')
const toastKind = ref<'warn' | 'ok' | 'err'>('warn')

// Video player state
const videoRef = ref<HTMLVideoElement | null>(null)
const currentTimeSec = ref(0)
const durationSec = ref(0)
const maxPosSec = ref(0)
const isPlaying = ref(false)
const videoError = ref('')

// Doc reading state
const docSentinelRef = ref<HTMLElement | null>(null)
const reachedBottom = ref(false)
const remainingStaySec = ref(0)
const docChecking = ref(false)

let hlsInstance: Hls | null = null
let heartbeatTimer: number | null = null
let docTimer: number | null = null
let toastTimer: number | null = null
let docObserver: IntersectionObserver | null = null
let lastKnownTime = 0
let heartbeatInflight = false
let docCompleteInflight = false
let disposed = false

const courseId = computed<number | null>(() => {
  if (material.value?.course_id) return material.value.course_id
  const fromQuery = Number(route.query.courseId)
  return Number.isInteger(fromQuery) && fromQuery > 0 ? fromQuery : null
})

const nextMaterial = computed(() => {
  const detail = courseDetail.value
  if (!detail || !material.value) return null
  const list = detail.materials
  const idx = list.findIndex((m) => m.id === material.value?.id)
  if (idx < 0) return null
  // Prefer next incomplete required material after current; fallback to immediate next
  for (let i = idx + 1; i < list.length; i++) {
    const item = list[i]
    if (item && item.required && !item.completed) {
      return item
    }
  }
  return list[idx + 1] ?? null
})

const videoProgressPct = computed(() => {
  const dur = durationSec.value || material.value?.duration_sec || 0
  if (dur <= 0) return 0
  return Math.min(100, Math.round((maxPosSec.value / dur) * 100))
})

const qualityLabel = computed(() => {
  const q = openData.value?.quality
  if (q === '720p') return '720p 高清'
  if (q === '540p') return '540p 流畅'
  return ''
})

function showToast(msg: string, kind: 'warn' | 'ok' | 'err' = 'warn'): void {
  toastMessage.value = msg
  toastKind.value = kind
  if (toastTimer !== null) {
    window.clearTimeout(toastTimer)
  }
  toastTimer = window.setTimeout(() => {
    toastMessage.value = ''
    toastTimer = null
  }, 3500)
}

function clearTimers(): void {
  if (heartbeatTimer !== null) {
    window.clearInterval(heartbeatTimer)
    heartbeatTimer = null
  }
  if (docTimer !== null) {
    window.clearInterval(docTimer)
    docTimer = null
  }
  if (toastTimer !== null) {
    window.clearTimeout(toastTimer)
    toastTimer = null
  }
}

function destroyDocObserver(): void {
  if (docObserver) {
    docObserver.disconnect()
    docObserver = null
  }
  window.removeEventListener('scroll', onWindowScroll)
  window.removeEventListener('resize', onWindowScroll)
}

function destroyVideoEngine(): void {
  if (hlsInstance) {
    try {
      hlsInstance.destroy()
    } catch {
      // ignore destroy errors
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

function handleSuperseded(): void {
  superseded.value = true
  clearTimers()
  const video = videoRef.value
  if (video && !video.paused) {
    video.pause()
  }
}

// --- Video heartbeat & seek/rate controls (R-20, R-21, R-22, R-23, pages.md §2.1) ---

function clampSeekIfNeeded(): boolean {
  const video = videoRef.value
  if (!video) return false
  const target = video.currentTime || 0
  if (target > maxPosSec.value + 1.0) {
    const clampedTo = Math.max(0, maxPosSec.value)
    showToast('请先看完前面的内容', 'warn')
    try {
      video.currentTime = clampedTo
    } catch {
      // ignore if media not yet seekable
    }
    currentTimeSec.value = clampedTo
    lastKnownTime = clampedTo
    return true
  }
  return false
}

async function sendHeartbeat(playing: boolean, options?: { keepalive?: boolean; positionOverride?: number }): Promise<void> {
  if (!openData.value || !material.value || material.value.type !== 'video' || superseded.value) {
    return
  }
  if (heartbeatInflight && !options?.keepalive) {
    return
  }

  const video = videoRef.value
  const rawPos = options?.positionOverride ?? video?.currentTime ?? currentTimeSec.value
  const safePos = Number.isFinite(rawPos) && rawPos >= 0 ? Number(rawPos.toFixed(3)) : 0

  heartbeatInflight = true
  try {
    const res = await apiPost<VideoHeartbeatResponse>(
      `/api/materials/${material.value.id}/heartbeat`,
      {
        play_nonce: openData.value.play_nonce,
        position_sec: safePos,
        playing,
      },
      { keepalive: options?.keepalive },
    )
    if (disposed) return

    if (video && video.currentTime - res.accepted_pos_sec > 5) {
      maxPosSec.value = res.max_pos_sec
      lastKnownTime = res.accepted_pos_sec
      try {
        video.currentTime = res.accepted_pos_sec
      } catch {
        // ignore seek error
      }
      currentTimeSec.value = res.accepted_pos_sec
      showToast('播放进度已校准', 'warn')
    } else {
      maxPosSec.value = Math.max(maxPosSec.value, res.max_pos_sec)
    }

    if (res.completed && !completed.value) {
      completed.value = true
      showToast('本节已完成', 'ok')
    }
  } catch (err) {
    if (isApiError(err, ERROR_CODES.PLAY_SUPERSEDED)) {
      handleSuperseded()
    }
    // Per pages.md §2.1: keep playing and retry on next heartbeat if transient failure
  } finally {
    heartbeatInflight = false
  }
}

function startHeartbeatLoop(): void {
  if (heartbeatTimer !== null) {
    window.clearInterval(heartbeatTimer)
  }
  const intervalMs = Math.max(2, openData.value?.beat_interval_sec ?? 10) * 1000
  heartbeatTimer = window.setInterval(() => {
    const video = videoRef.value
    if (!video || video.paused || document.hidden || superseded.value) {
      return
    }
    void sendHeartbeat(true)
  }, intervalMs)
}

function stopHeartbeatLoop(): void {
  if (heartbeatTimer !== null) {
    window.clearInterval(heartbeatTimer)
    heartbeatTimer = null
  }
}

function onVideoLoadedMetadata(): void {
  const video = videoRef.value
  if (!video) return
  if (Number.isFinite(video.duration) && video.duration > 0) {
    durationSec.value = video.duration
  }
  const resumePos = openData.value?.resume_pos_sec ?? 0
  if (resumePos > 0 && (!Number.isFinite(video.duration) || resumePos < video.duration - 1)) {
    try {
      video.currentTime = resumePos
      currentTimeSec.value = resumePos
      lastKnownTime = resumePos
    } catch {
      // ignore
    }
  }
}

function onVideoPlay(): void {
  isPlaying.value = true
  const video = videoRef.value
  if (video && video.playbackRate !== 1) {
    video.playbackRate = 1
  }
  startHeartbeatLoop()
  void sendHeartbeat(true)
}

function onVideoPause(): void {
  isPlaying.value = false
  stopHeartbeatLoop()
  if (!superseded.value) {
    void sendHeartbeat(false)
  }
}

function onVideoEnded(): void {
  isPlaying.value = false
  stopHeartbeatLoop()
  const video = videoRef.value
  const endPos =
    video && Number.isFinite(video.duration) && video.duration > 0
      ? video.duration
      : durationSec.value || currentTimeSec.value
  if (endPos > maxPosSec.value) {
    maxPosSec.value = endPos
  }
  void sendHeartbeat(false, { positionOverride: endPos })
}

function onVideoTimeUpdate(): void {
  const video = videoRef.value
  if (!video) return
  const cur = video.currentTime || 0
  if (
    !video.seeking &&
    !video.paused &&
    cur > maxPosSec.value &&
    cur - lastKnownTime <= 2.5 &&
    cur - maxPosSec.value <= 2.5
  ) {
    maxPosSec.value = cur
  }
  if (!clampSeekIfNeeded()) {
    currentTimeSec.value = video.currentTime || 0
    lastKnownTime = currentTimeSec.value
  }
}

function onVideoSeeking(): void {
  clampSeekIfNeeded()
}

function onVideoSeeked(): void {
  const video = videoRef.value
  if (!video) return
  if (!clampSeekIfNeeded()) {
    currentTimeSec.value = video.currentTime || 0
    lastKnownTime = currentTimeSec.value
  }
}

function onVideoRateChange(): void {
  const video = videoRef.value
  if (!video) return
  if (video.playbackRate !== 1) {
    video.playbackRate = 1
    showToast('不允许倍速播放，已恢复 1x', 'warn')
  }
}

async function setupVideoPlayer(): Promise<void> {
  const video = videoRef.value
  const hlsUrl = openData.value?.hls_url
  if (!video || !hlsUrl) {
    videoError.value = '视频播放地址不可用'
    return
  }
  videoError.value = ''
  destroyVideoEngine()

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
      onVideoLoadedMetadata()
    })
    hls.on(HlsLib.Events.ERROR, (_evt, data) => {
      const httpCode = data.response?.code
      if (httpCode === 401) {
        videoError.value = '登录状态已失效，正在核验账号…'
        void fetchCoachMe(true)
        return
      }
      if (data.fatal) {
        if (data.type === HlsLib.ErrorTypes.NETWORK_ERROR) {
          hls.startLoad()
        } else if (data.type === HlsLib.ErrorTypes.MEDIA_ERROR) {
          hls.recoverMediaError()
        } else {
          videoError.value = '视频加载失败，请刷新重试'
        }
      }
    })
  } else if (video.canPlayType('application/vnd.apple.mpegurl')) {
    video.src = hlsUrl
  } else {
    videoError.value = '当前浏览器不支持加密视频播放'
  }
}

// --- Doc completion flow (R-20, R-23, pages.md §2.1) ---

function isAtPageBottom(): boolean {
  const docEl = document.documentElement
  const viewportBottom = window.scrollY + window.innerHeight
  return viewportBottom >= docEl.scrollHeight - 24
}

function onWindowScroll(): void {
  if (reachedBottom.value || completed.value || superseded.value) return
  if (isAtPageBottom()) {
    markReachedBottom()
  }
}

function markReachedBottom(): void {
  if (reachedBottom.value) return
  reachedBottom.value = true
  void tryDocComplete()
}

function startDocCountdown(): void {
  if (docTimer !== null) {
    window.clearInterval(docTimer)
  }
  docTimer = window.setInterval(() => {
    if (document.hidden || completed.value || superseded.value) {
      return
    }
    if (remainingStaySec.value > 0) {
      remainingStaySec.value -= 1
    }
    if (remainingStaySec.value <= 0 && reachedBottom.value) {
      if (docTimer !== null) {
        window.clearInterval(docTimer)
        docTimer = null
      }
      void tryDocComplete()
    }
  }, 1000)
}

async function tryDocComplete(): Promise<void> {
  if (
    !material.value ||
    material.value.type !== 'doc' ||
    !openData.value ||
    !reachedBottom.value ||
    completed.value ||
    superseded.value ||
    docCompleteInflight
  ) {
    return
  }

  docCompleteInflight = true
  docChecking.value = true
  try {
    const res = await apiPost<DocCompleteResponse>(
      `/api/materials/${material.value.id}/doc-complete`,
      {
        play_nonce: openData.value.play_nonce,
        reached_bottom: true,
      },
    )
    if (disposed) return

    if (res.completed) {
      completed.value = true
      remainingStaySec.value = 0
      if (docTimer !== null) {
        window.clearInterval(docTimer)
        docTimer = null
      }
      showToast('本节已完成', 'ok')
    } else {
      remainingStaySec.value = Math.max(1, res.remaining_sec)
      startDocCountdown()
    }
  } catch (err) {
    if (isApiError(err, ERROR_CODES.PLAY_SUPERSEDED)) {
      handleSuperseded()
    } else {
      showToast(getErrorMessage(err), 'err')
    }
  } finally {
    docCompleteInflight = false
    docChecking.value = false
  }
}

function setupDocTracking(): void {
  destroyDocObserver()
  reachedBottom.value = false
  remainingStaySec.value = completed.value ? 0 : (material.value?.min_stay_sec ?? 30)

  if (!completed.value && remainingStaySec.value > 0) {
    startDocCountdown()
  }

  window.addEventListener('scroll', onWindowScroll, { passive: true })
  window.addEventListener('resize', onWindowScroll, { passive: true })

  if (typeof IntersectionObserver !== 'undefined' && docSentinelRef.value) {
    docObserver = new IntersectionObserver(
      (entries) => {
        if (entries.some((e) => e.isIntersecting)) {
          markReachedBottom()
        }
      },
      { threshold: 0.01 },
    )
    docObserver.observe(docSentinelRef.value)
  }

  // Handle short documents whose full height fits inside the viewport immediately
  window.requestAnimationFrame(() => {
    if (isAtPageBottom()) {
      markReachedBottom()
    }
  })
}

// --- Page lifecycle (R-21, pages.md §2.1) ---

function onVisibilityChange(): void {
  if (document.hidden) {
    const video = videoRef.value
    if (material.value?.type === 'video' && video) {
      if (!video.paused) {
        video.pause()
      } else if (!superseded.value) {
        void sendHeartbeat(false)
      }
    }
  }
}

function onPageHide(): void {
  if (material.value?.type === 'video' && !superseded.value) {
    const video = videoRef.value
    if (video && !video.paused) {
      video.pause()
    }
    void sendHeartbeat(false, { keepalive: true })
  }
}

async function loadMaterial(): Promise<void> {
  if (!Number.isInteger(materialId.value) || materialId.value <= 0) {
    errorMessage.value = '资料地址无效'
    loading.value = false
    return
  }

  clearTimers()
  destroyDocObserver()
  destroyVideoEngine()

  loading.value = true
  errorMessage.value = ''
  superseded.value = false
  videoError.value = ''
  toastMessage.value = ''

  try {
    const [matRes, openRes] = await Promise.all([
      apiGet<CoachMaterialDetail>(`/api/materials/${materialId.value}`),
      apiPost<MaterialOpenResponse>(`/api/materials/${materialId.value}/open`),
    ])
    if (disposed) return

    material.value = matRes
    openData.value = openRes
    completed.value = openRes.completed
    maxPosSec.value = openRes.max_pos_sec
    currentTimeSec.value = openRes.resume_pos_sec
    lastKnownTime = openRes.resume_pos_sec
    durationSec.value = matRes.duration_sec ?? 0

    // Load course detail in background for "下一节" navigation
    apiGet<CoachCourseDetail>(`/api/courses/${matRes.course_id}`)
      .then((c) => {
        if (!disposed) {
          courseDetail.value = c
        }
      })
      .catch(() => {
        // non-blocking
      })

    loading.value = false
    await nextTick()

    if (matRes.type === 'video') {
      await setupVideoPlayer()
    } else {
      setupDocTracking()
    }
  } catch (err) {
    errorMessage.value = getErrorMessage(err)
    loading.value = false
  }
}

function goBackToCourse(): void {
  if (courseId.value) {
    router.push(`/courses/${courseId.value}`)
  } else {
    router.push('/courses')
  }
}

function goNextMaterial(): void {
  if (!nextMaterial.value) return
  router.push({
    path: `/materials/${nextMaterial.value.id}`,
    query: courseId.value ? { courseId: String(courseId.value) } : undefined,
  })
}

watch(materialId, () => {
  void loadMaterial()
})

onMounted(() => {
  document.addEventListener('visibilitychange', onVisibilityChange)
  window.addEventListener('pagehide', onPageHide)
  void loadMaterial()
})

onBeforeUnmount(() => {
  disposed = true
  document.removeEventListener('visibilitychange', onVisibilityChange)
  window.removeEventListener('pagehide', onPageHide)
  if (material.value?.type === 'video' && !superseded.value && openData.value) {
    void sendHeartbeat(false, { keepalive: true })
  }
  clearTimers()
  destroyDocObserver()
  destroyVideoEngine()
})
</script>

<template>
  <div class="page-shell learn-page">
    <header class="topbar">
      <button type="button" class="topbar-back" @click="goBackToCourse">
        ← 返回课程
      </button>
      <h1 class="topbar-title">{{ material?.title ?? '资料学习' }}</h1>
      <span v-if="completed" class="badge badge-success">已完成</span>
    </header>

    <main class="page-body">
      <div v-if="superseded" class="alert alert-warn superseded-box" role="alert">
        <div class="superseded-title">已在其他页面打开资料，本页已停止计时</div>
        <div class="superseded-actions">
          <button type="button" class="btn btn-primary" @click="loadMaterial">
            重新开始本页计时
          </button>
          <button type="button" class="btn btn-secondary" @click="goBackToCourse">
            返回课程
          </button>
        </div>
      </div>

      <div v-if="toastMessage" class="alert" :class="`alert-${toastKind === 'ok' ? 'success' : toastKind === 'err' ? 'error' : 'warn'}`" role="status" data-testid="player-toast">
        {{ toastMessage }}
      </div>

      <div v-if="errorMessage" class="alert alert-error" role="alert">
        <div>{{ errorMessage }}</div>
        <button type="button" class="btn btn-secondary retry-btn" @click="loadMaterial">
          重新加载
        </button>
      </div>

      <template v-if="loading">
        <div class="card">
          <div class="skeleton" style="height: 200px; width: 100%" />
          <div class="skeleton" style="height: 16px; width: 65%; margin-top: 14px" />
          <div class="skeleton" style="height: 14px; width: 45%; margin-top: 8px" />
        </div>
      </template>

      <template v-else-if="material">
        <!-- Video Material -->
        <section v-if="material.type === 'video'" class="card video-card">
          <div class="video-frame">
            <video
              ref="videoRef"
              class="video-el"
              controls
              playsinline
              webkit-playsinline="true"
              x5-playsinline="true"
              x5-video-player-type="h5-page"
              controlsList="nodownload noplaybackrate"
              disablePictureInPicture
              @loadedmetadata="onVideoLoadedMetadata"
              @play="onVideoPlay"
              @pause="onVideoPause"
              @ended="onVideoEnded"
              @timeupdate="onVideoTimeUpdate"
              @seeking="onVideoSeeking"
              @seeked="onVideoSeeked"
              @ratechange="onVideoRateChange"
            />
          </div>

          <div v-if="videoError" class="alert alert-error" role="alert">
            {{ videoError }}
          </div>

          <div class="video-meta">
            <div class="video-meta-row">
              <span class="meta-chip" v-if="qualityLabel">{{ qualityLabel }}</span>
              <span class="meta-text">
                当前 {{ formatDuration(currentTimeSec) }} / {{ formatDuration(durationSec) }}
              </span>
              <span class="meta-text">
                已看进度 <strong>{{ videoProgressPct }}%</strong>
              </span>
            </div>
            <p class="video-rule-hint">
              系统将自动记录播放进度；暂不支持倍速播放与快进跳过未观看内容。
            </p>
          </div>
        </section>

        <!-- Doc Material -->
        <section v-else class="card doc-card">
          <h2 class="doc-title">{{ material.title }}</h2>
          <!-- body_html is strictly whitelist-sanitized on the backend (T-11) -->
          <article class="doc-body" v-html="material.body_html ?? ''" />
          <div ref="docSentinelRef" class="doc-sentinel" aria-hidden="true" />

          <div v-if="!completed && !superseded" class="doc-status-bar" data-testid="doc-status">
            <span v-if="!reachedBottom">请向下滑动阅读至文末</span>
            <span v-else-if="remainingStaySec > 0">还需阅读 {{ remainingStaySec }} 秒</span>
            <span v-else-if="docChecking">正在记录完成状态…</span>
            <span v-else>阅读即将完成…</span>
          </div>
        </section>

        <!-- Completion footer (pages.md §2.1) -->
        <section v-if="completed" class="card done-card" data-testid="material-completed">
          <div class="done-head">
            <span class="badge badge-success">本节已完成</span>
            <span class="done-desc">您可以继续学习下一节或返回课程页。</span>
          </div>
          <div class="done-actions">
            <button
              v-if="nextMaterial"
              type="button"
              class="btn btn-primary"
              @click="goNextMaterial"
            >
              下一节：{{ nextMaterial.title }}
            </button>
            <button type="button" class="btn btn-secondary" @click="goBackToCourse">
              返回课程
            </button>
          </div>
        </section>
      </template>
    </main>
  </div>
</template>

<style scoped>
.retry-btn {
  margin-top: 10px;
}

.superseded-box {
  display: flex;
  flex-direction: column;
  gap: 10px;
}

.superseded-title {
  font-weight: 700;
}

.superseded-actions {
  display: flex;
  gap: 8px;
  flex-wrap: wrap;
}

.video-card {
  display: flex;
  flex-direction: column;
  gap: 12px;
  padding: 12px;
}

.video-frame {
  width: 100%;
  background: #000000;
  border-radius: 10px;
  overflow: hidden;
}

.video-el {
  width: 100%;
  max-height: 56vh;
  display: block;
  background: #000000;
}

.video-meta {
  display: flex;
  flex-direction: column;
  gap: 6px;
}

.video-meta-row {
  display: flex;
  align-items: center;
  justify-content: space-between;
  flex-wrap: wrap;
  gap: 8px;
  font-size: 13px;
}

.meta-chip {
  padding: 2px 8px;
  border-radius: 6px;
  background: var(--primary-soft);
  color: var(--primary);
  font-weight: 600;
  font-size: 12px;
}

.meta-text {
  color: var(--text-secondary);
}

.video-rule-hint {
  margin: 0;
  font-size: 12px;
  color: var(--text-muted);
}

.doc-card {
  display: flex;
  flex-direction: column;
  gap: 14px;
}

.doc-title {
  margin: 0;
  font-size: 20px;
  font-weight: 700;
  line-height: 1.4;
}

.doc-body {
  font-size: 15px;
  line-height: 1.8;
  color: var(--text);
  word-break: break-word;
}

.doc-body :deep(img) {
  max-width: 100%;
  height: auto;
  border-radius: 8px;
  display: block;
  margin: 12px auto;
}

.doc-body :deep(table) {
  display: block;
  width: 100%;
  overflow-x: auto;
  border-collapse: collapse;
  margin: 12px 0;
}

.doc-body :deep(th),
.doc-body :deep(td) {
  border: 1px solid var(--border);
  padding: 8px 10px;
  font-size: 14px;
}

.doc-body :deep(h1),
.doc-body :deep(h2),
.doc-body :deep(h3) {
  margin: 16px 0 8px;
  line-height: 1.4;
}

.doc-body :deep(p) {
  margin: 0 0 12px;
}

.doc-sentinel {
  height: 1px;
  width: 100%;
}

.doc-status-bar {
  padding: 10px 12px;
  border-radius: 8px;
  background: var(--surface-muted);
  border: 1px solid var(--border);
  font-size: 13px;
  font-weight: 600;
  color: var(--text-secondary);
  text-align: center;
}

.done-card {
  border-color: #bbf7d0;
  background: #f0fdf4;
  display: flex;
  flex-direction: column;
  gap: 12px;
}

.done-head {
  display: flex;
  align-items: center;
  gap: 8px;
  flex-wrap: wrap;
}

.done-desc {
  font-size: 13px;
  color: #166534;
}

.done-actions {
  display: flex;
  flex-direction: column;
  gap: 8px;
}
</style>
