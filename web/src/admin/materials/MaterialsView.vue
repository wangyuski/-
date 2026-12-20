<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, reactive, ref, watch } from 'vue'
import { useRoute } from 'vue-router'
import { apiGet, apiPatch, apiPost } from '../../shared/api'
import { ERROR_CODES, getErrorMessage, isApiError } from '../../shared/errors'
import { formatDateTime, formatDuration } from '../../shared/format'
import type { CourseCategoryRecord, CourseRecord, PaginatedResponse } from '../types'
import { translatePublishBlocker } from '../utils/courseBlockers'
import DocEditorModal from './DocEditorModal.vue'
import type {
  MaterialRecord,
  SavedUploadSession,
  UploadTaskProgress,
} from './types'
import {
  clearAllSavedUploads,
  formatVideoUploadError,
  listSavedUploads,
  removeSavedUpload,
  runChunkedVideoUpload,
} from './uploadManager'
import VideoPreviewModal from './VideoPreviewModal.vue'

interface LocalUploadItem {
  key: string
  file: File
  courseId: number
  categoryId: number
  title: string
  status: 'pending' | 'uploading' | 'completing' | 'done' | 'error'
  resumed: boolean
  uploadId: string | null
  totalChunks: number
  receivedChunks: number
  uploadedThisRun: number
  retryingChunk: number | null
  materialId: number | null
  durationSec: number | null
  error: string
  abortController: AbortController | null
}

const POLL_INTERVAL_MS = 15_000

const route = useRoute()

const courses = ref<CourseRecord[]>([])
const filterCategories = ref<CourseCategoryRecord[]>([])
const materials = ref<MaterialRecord[]>([])
const total = ref(0)
const page = ref(1)
const pageSize = ref(20)
const loading = ref(false)
const actionBusyId = ref<number | null>(null)
const errorMessage = ref('')
const noticeMessage = ref('')

const filters = reactive({
  course_id: '',
  category_id: '',
  status: '',
})

// Video upload panel state
const uploadPanelOpen = ref(false)
const uploadCourseId = ref('')
const uploadCategoryId = ref('')
const uploadCustomTitle = ref('')
const uploadCategories = ref<CourseCategoryRecord[]>([])
const uploadCategoriesLoading = ref(false)
const uploadError = ref('')
const uploadQueue = ref<LocalUploadItem[]>([])
const savedSessions = ref<SavedUploadSession[]>([])
let uploadItemSeq = 1

// Preview modal
const previewMaterial = ref<MaterialRecord | null>(null)

// Doc editor modal
const docModalOpen = ref(false)
const editingDoc = ref<MaterialRecord | null>(null)

// Video metadata edit modal
const editingVideo = ref<MaterialRecord | null>(null)
const editVideoCategories = ref<CourseCategoryRecord[]>([])
const editVideoSaving = ref(false)
const editVideoError = ref('')
const editVideoForm = reactive({
  title: '',
  category_id: '',
  sort: '0',
  required_pct: '95',
})

// Publish confirmation modal (for video R-16 warning)
const publishConfirmTarget = ref<MaterialRecord | null>(null)

// 15s polling timer handle
let pollTimer: number | null = null
let disposed = false

const courseNameById = computed(() => {
  const map = new Map<number, string>()
  for (const c of courses.value) {
    map.set(c.id, c.name)
  }
  return map
})

const totalPages = computed(() => Math.max(1, Math.ceil(total.value / pageSize.value)))

const activeUploadCategories = computed(() =>
  uploadCategories.value.filter((c) => c.active),
)

const hasInProgressTranscode = computed(() =>
  materials.value.some((m) => m.status === 'queued' || m.status === 'transcoding'),
)

const defaultCourseIdNum = computed<number | null>(() => {
  const n = Number(filters.course_id)
  return Number.isInteger(n) && n > 0 ? n : courses.value[0]?.id ?? null
})

function refreshSavedSessions(): void {
  savedSessions.value = listSavedUploads()
}

function formatBytes(bytes: number): string {
  if (bytes < 1024) return `${bytes} B`
  if (bytes < 1024 * 1024) return `${(bytes / 1024).toFixed(1)} KB`
  if (bytes < 1024 * 1024 * 1024) return `${(bytes / (1024 * 1024)).toFixed(1)} MB`
  return `${(bytes / (1024 * 1024 * 1024)).toFixed(2)} GB`
}

function stripExtension(filename: string): string {
  return filename.replace(/\.[^.]+$/, '').trim() || filename
}

function statusLabel(status: string): string {
  const map: Record<string, string> = {
    queued: '排队转码',
    transcoding: '转码中',
    ready: '待发布',
    published: '已发布',
    archived: '已下架',
    failed: '转码失败',
  }
  return map[status] ?? status
}

function statusBadgeClass(status: string): string {
  switch (status) {
    case 'published':
      return 'badge-success'
    case 'ready':
      return 'badge-primary'
    case 'queued':
    case 'transcoding':
      return 'badge-warning'
    case 'failed':
      return 'badge-danger'
    default:
      return 'badge-neutral'
  }
}

function canPreviewVideo(m: MaterialRecord): boolean {
  return (
    m.type === 'video' &&
    (m.status === 'ready' || m.status === 'published' || m.status === 'archived')
  )
}

function formatRuleViolationError(err: unknown, courseId: number, fallback: string): string {
  if (isApiError(err, ERROR_CODES.COURSE_RULE_VIOLATED)) {
    const reasons = err.details.reasons
    if (Array.isArray(reasons) && reasons.length > 0) {
      const labels = reasons.map((code) => translatePublishBlocker(String(code), courseId).message)
      return `${err.message}（${labels.join('；')}）`
    }
  }
  return getErrorMessage(err, fallback)
}

async function loadCourses(): Promise<void> {
  try {
    const res = await apiGet<PaginatedResponse<CourseRecord>>(
      '/api/admin/courses?page=1&page_size=100',
    )
    courses.value = res.items
    if (!uploadCourseId.value && res.items.length > 0) {
      const initial = filters.course_id || String(res.items[0]!.id)
      uploadCourseId.value = initial
    }
  } catch (err) {
    errorMessage.value = getErrorMessage(err, '加载课程列表失败')
  }
}

async function loadFilterCategories(courseIdStr: string): Promise<void> {
  const cid = Number(courseIdStr)
  if (!Number.isInteger(cid) || cid <= 0) {
    filterCategories.value = []
    return
  }
  try {
    const res = await apiGet<PaginatedResponse<CourseCategoryRecord>>(
      `/api/admin/courses/${cid}/categories?page=1&page_size=100`,
    )
    filterCategories.value = res.items
  } catch {
    filterCategories.value = []
  }
}

async function loadUploadCategories(courseIdStr: string): Promise<void> {
  const cid = Number(courseIdStr)
  if (!Number.isInteger(cid) || cid <= 0) {
    uploadCategories.value = []
    uploadCategoryId.value = ''
    return
  }
  uploadCategoriesLoading.value = true
  try {
    const res = await apiGet<PaginatedResponse<CourseCategoryRecord>>(
      `/api/admin/courses/${cid}/categories?page=1&page_size=100`,
    )
    uploadCategories.value = res.items
    const active = res.items.filter((c) => c.active)
    if (!active.some((c) => String(c.id) === uploadCategoryId.value)) {
      uploadCategoryId.value = active[0] ? String(active[0].id) : ''
    }
  } catch (err) {
    uploadError.value = getErrorMessage(err, '加载上传课程类别失败')
    uploadCategories.value = []
  } finally {
    uploadCategoriesLoading.value = false
  }
}

async function loadMaterials(silent = false): Promise<void> {
  if (!silent) {
    loading.value = true
    errorMessage.value = ''
  }
  try {
    const params = new URLSearchParams()
    if (filters.course_id) params.set('course_id', filters.course_id)
    if (filters.category_id) params.set('category_id', filters.category_id)
    if (filters.status) params.set('status', filters.status)
    params.set('page', String(page.value))
    params.set('page_size', String(pageSize.value))

    const res = await apiGet<PaginatedResponse<MaterialRecord>>(
      `/api/admin/materials?${params.toString()}`,
    )
    if (disposed) return
    materials.value = res.items
    total.value = res.total
    page.value = res.page
  } catch (err) {
    if (!silent) {
      errorMessage.value = getErrorMessage(err, '加载资料列表失败')
    }
  } finally {
    if (!silent) {
      loading.value = false
    }
  }
}

function handleSearch(): void {
  page.value = 1
  void loadMaterials()
}

function handleResetFilters(): void {
  filters.course_id = ''
  filters.category_id = ''
  filters.status = ''
  page.value = 1
  void loadMaterials()
}

function goToPage(target: number): void {
  if (target < 1 || target > totalPages.value || target === page.value) return
  page.value = target
  void loadMaterials()
}

// --- Video Upload Handling ---

function openUploadPanel(): void {
  uploadPanelOpen.value = true
  uploadError.value = ''
  refreshSavedSessions()
  if (!uploadCourseId.value && defaultCourseIdNum.value) {
    uploadCourseId.value = String(defaultCourseIdNum.value)
  }
  if (uploadCourseId.value && uploadCategories.value.length === 0) {
    void loadUploadCategories(uploadCourseId.value)
  }
}

function updateItemFromProgress(item: LocalUploadItem, p: UploadTaskProgress): void {
  item.uploadId = p.uploadId
  item.resumed = p.resumed
  item.totalChunks = p.totalChunks
  item.receivedChunks = p.receivedChunks
  item.uploadedThisRun = p.uploadedThisRun
  item.retryingChunk = p.retryingChunk
  if (p.phase === 'uploading' || p.phase === 'init') {
    item.status = 'uploading'
  } else if (p.phase === 'completing') {
    item.status = 'completing'
  } else if (p.phase === 'done') {
    item.status = 'done'
  } else if (p.phase === 'error') {
    item.status = 'error'
  }
}

async function executeUploadTask(item: LocalUploadItem): Promise<void> {
  const controller = new AbortController()
  item.abortController = controller
  item.status = 'uploading'
  item.error = ''

  try {
    const result = await runChunkedVideoUpload({
      file: item.file,
      courseId: item.courseId,
      categoryId: item.categoryId,
      title: item.title,
      signal: controller.signal,
      onProgress: (p) => {
        updateItemFromProgress(item, p)
      },
    })
    item.status = 'done'
    item.uploadId = result.uploadId
    item.materialId = result.materialId
    item.durationSec = result.durationSec
    item.resumed = result.resumed
    item.uploadedThisRun = result.uploadedChunksThisRun
    item.totalChunks = result.totalChunks
    item.receivedChunks = result.totalChunks
    item.retryingChunk = null
    noticeMessage.value = result.resumed
      ? `视频「${item.title}」已断点续传完成并入队转码（本次补传 ${result.uploadedChunksThisRun}/${result.totalChunks} 片）`
      : `视频「${item.title}」上传完成，已进入转码队列`
    refreshSavedSessions()
    await loadMaterials(true)
  } catch (err) {
    if (err instanceof DOMException && err.name === 'AbortError') {
      item.status = 'error'
      item.error = '上传已暂停，可点击续传或刷新后选择同一文件继续上传'
    } else {
      item.status = 'error'
      item.error = formatVideoUploadError(err)
    }
    refreshSavedSessions()
  } finally {
    item.abortController = null
  }
}

async function handleVideoFilesSelected(event: Event): Promise<void> {
  const input = event.target as HTMLInputElement
  const files = input.files ? Array.from(input.files) : []
  input.value = ''
  if (files.length === 0) return

  uploadError.value = ''
  const courseId = Number(uploadCourseId.value)
  const categoryId = Number(uploadCategoryId.value)

  if (!Number.isInteger(courseId) || courseId <= 0) {
    uploadError.value = '上传视频前请先选择所属课程'
    return
  }
  if (!Number.isInteger(categoryId) || categoryId <= 0) {
    uploadError.value = '上传视频前请先选择启用中的类别'
    return
  }

  const createdItems: LocalUploadItem[] = []
  for (const file of files) {
    if (!file.name.toLowerCase().endsWith('.mp4')) {
      uploadError.value = `文件「${file.name}」不是 .mp4 格式，仅支持 mp4 视频`
      continue
    }
    const customTitle = files.length === 1 ? uploadCustomTitle.value.trim() : ''
    const title = customTitle || stripExtension(file.name)
    const item: LocalUploadItem = reactive({
      key: `up-${uploadItemSeq++}`,
      file,
      courseId,
      categoryId,
      title,
      status: 'pending',
      resumed: false,
      uploadId: null,
      totalChunks: 0,
      receivedChunks: 0,
      uploadedThisRun: 0,
      retryingChunk: null,
      materialId: null,
      durationSec: null,
      error: '',
      abortController: null,
    })
    uploadQueue.value.unshift(item)
    createdItems.push(item)
  }

  if (files.length === 1 && createdItems.length === 1) {
    uploadCustomTitle.value = ''
  }

  // Process selected files sequentially while each file uploads 2 chunks in parallel
  for (const item of createdItems) {
    if (disposed) break
    await executeUploadTask(item)
  }
}

function retryUploadItem(item: LocalUploadItem): void {
  if (item.status === 'uploading' || item.status === 'completing') return
  void executeUploadTask(item)
}

function abortUploadItem(item: LocalUploadItem): void {
  item.abortController?.abort()
}

function handleRemoveSavedSession(session: SavedUploadSession): void {
  removeSavedUpload(session.filename, session.sizeBytes)
  refreshSavedSessions()
}

function handleClearAllSaved(): void {
  clearAllSavedUploads()
  refreshSavedSessions()
}

function itemProgressPct(item: LocalUploadItem): number {
  if (item.status === 'done') return 100
  if (item.totalChunks <= 0) return 0
  return Math.min(100, Math.round((item.receivedChunks / item.totalChunks) * 100))
}

// --- Material Actions ---

function requestPublish(material: MaterialRecord): void {
  errorMessage.value = ''
  noticeMessage.value = ''
  if (material.type === 'video') {
    publishConfirmTarget.value = material
    return
  }
  void confirmPublish(material)
}

async function confirmPublish(material: MaterialRecord): Promise<void> {
  publishConfirmTarget.value = null
  actionBusyId.value = material.id
  errorMessage.value = ''
  noticeMessage.value = ''
  try {
    await apiPost<MaterialRecord>(`/api/admin/materials/${material.id}/publish`)
    noticeMessage.value =
      material.type === 'video'
        ? `已发布视频「${material.title}」（原片已自动清理）`
        : `已发布图文「${material.title}」`
    await loadMaterials(true)
  } catch (err) {
    errorMessage.value = formatRuleViolationError(err, material.course_id, '发布资料失败')
  } finally {
    actionBusyId.value = null
  }
}

async function handleArchive(material: MaterialRecord): Promise<void> {
  actionBusyId.value = material.id
  errorMessage.value = ''
  noticeMessage.value = ''
  try {
    await apiPost<MaterialRecord>(`/api/admin/materials/${material.id}/archive`)
    noticeMessage.value = `已下架资料「${material.title}」`
    await loadMaterials(true)
  } catch (err) {
    errorMessage.value = formatRuleViolationError(err, material.course_id, '下架资料失败')
  } finally {
    actionBusyId.value = null
  }
}

async function handleRetryTranscode(material: MaterialRecord): Promise<void> {
  actionBusyId.value = material.id
  errorMessage.value = ''
  noticeMessage.value = ''
  try {
    await apiPost<MaterialRecord>(`/api/admin/materials/${material.id}/retry`)
    noticeMessage.value = `视频「${material.title}」已重新入队转码`
    await loadMaterials(true)
  } catch (err) {
    errorMessage.value = getErrorMessage(err, '重试转码失败')
  } finally {
    actionBusyId.value = null
  }
}

function openCreateDoc(): void {
  editingDoc.value = null
  docModalOpen.value = true
}

function openEditMaterial(material: MaterialRecord): void {
  if (material.type === 'doc') {
    editingDoc.value = material
    docModalOpen.value = true
    return
  }
  editingVideo.value = material
  editVideoError.value = ''
  editVideoForm.title = material.title
  editVideoForm.category_id = String(material.category_id)
  editVideoForm.sort = String(material.sort)
  editVideoForm.required_pct = String(material.required_pct ?? 95)
  void loadEditVideoCategories(material.course_id)
}

async function loadEditVideoCategories(courseId: number): Promise<void> {
  try {
    const res = await apiGet<PaginatedResponse<CourseCategoryRecord>>(
      `/api/admin/courses/${courseId}/categories?page=1&page_size=100`,
    )
    editVideoCategories.value = res.items
  } catch {
    editVideoCategories.value = []
  }
}

async function handleSaveVideoMeta(): Promise<void> {
  if (!editingVideo.value) return
  editVideoError.value = ''

  const title = editVideoForm.title.trim()
  const categoryId = Number(editVideoForm.category_id)
  const sortVal = Number(editVideoForm.sort)
  const reqPct = Number(editVideoForm.required_pct)

  if (!title) {
    editVideoError.value = '资料标题不能为空'
    return
  }
  if (!Number.isInteger(categoryId) || categoryId <= 0) {
    editVideoError.value = '请选择类别'
    return
  }
  if (!Number.isInteger(sortVal)) {
    editVideoError.value = '排序须为整数'
    return
  }
  if (!Number.isInteger(reqPct) || reqPct < 1 || reqPct > 100) {
    editVideoError.value = '看完阈值须为 1 ~ 100 的整数'
    return
  }

  const targetVideo = editingVideo.value
  editVideoSaving.value = true
  try {
    await apiPatch<MaterialRecord>(`/api/admin/materials/${targetVideo.id}`, {
      title,
      category_id: categoryId,
      sort: sortVal,
      required_pct: reqPct,
    })
    noticeMessage.value = `已更新资料「${title}」`
    editingVideo.value = null
    await loadMaterials(true)
  } catch (err) {
    editVideoError.value = formatRuleViolationError(
      err,
      targetVideo.course_id,
      '更新视频信息失败',
    )
  } finally {
    editVideoSaving.value = false
  }
}

function handleDocSaved(saved: MaterialRecord): void {
  const wasEdit = editingDoc.value !== null
  docModalOpen.value = false
  editingDoc.value = null
  noticeMessage.value = wasEdit
    ? `已保存图文「${saved.title}」`
    : `已创建图文「${saved.title}」（当前为待发布状态）`
  void loadMaterials(true)
}

// --- Polling Lifecycle (T-22 #2: poll every 15s, stop on leave) ---

function startStatusPolling(): void {
  stopStatusPolling()
  pollTimer = window.setInterval(() => {
    if (document.hidden || disposed) return
    void loadMaterials(true)
  }, POLL_INTERVAL_MS)
}

function stopStatusPolling(): void {
  if (pollTimer !== null) {
    window.clearInterval(pollTimer)
    pollTimer = null
  }
}

watch(
  () => filters.course_id,
  (newCid, oldCid) => {
    if (newCid === oldCid) return
    filters.category_id = ''
    void loadFilterCategories(newCid)
  },
)

watch(uploadCourseId, (newCid) => {
  void loadUploadCategories(newCid)
})

onMounted(async () => {
  refreshSavedSessions()
  if (savedSessions.value.length > 0) {
    uploadPanelOpen.value = true
  }

  const qCourseId = typeof route.query.course_id === 'string' ? route.query.course_id.trim() : ''
  if (qCourseId && /^\d+$/.test(qCourseId)) {
    filters.course_id = qCourseId
    uploadCourseId.value = qCourseId
  }

  await loadCourses()
  if (filters.course_id) {
    await loadFilterCategories(filters.course_id)
  }
  if (uploadCourseId.value) {
    await loadUploadCategories(uploadCourseId.value)
  }
  await loadMaterials()
  startStatusPolling()
})

onBeforeUnmount(() => {
  disposed = true
  stopStatusPolling()
  for (const item of uploadQueue.value) {
    item.abortController?.abort()
  }
})
</script>

<template>
  <div data-testid="materials-page">
    <!-- Top Toolbar -->
    <div class="page-toolbar">
      <div class="toolbar-actions">
        <button
          type="button"
          class="btn btn-primary"
          data-testid="toggle-video-upload-btn"
          @click="uploadPanelOpen ? (uploadPanelOpen = false) : openUploadPanel()"
        >
          {{ uploadPanelOpen ? '收起视频上传' : '上传视频' }}
        </button>
        <button
          type="button"
          class="btn"
          data-testid="open-doc-editor-btn"
          @click="openCreateDoc"
        >
          新建图文
        </button>
        <button
          type="button"
          class="btn"
          :disabled="loading"
          data-testid="refresh-materials-btn"
          @click="loadMaterials()"
        >
          刷新状态
        </button>
      </div>

      <div class="poll-hint" data-testid="materials-poll-indicator">
        <span
          class="badge"
          :class="hasInProgressTranscode ? 'badge-warning' : 'badge-neutral'"
        >
          {{ hasInProgressTranscode ? '转码进行中 · 每 15 秒自动刷新' : '每 15 秒自动刷新转码状态' }}
        </span>
      </div>
    </div>

    <div v-if="noticeMessage" class="alert alert-success" role="status" data-testid="materials-notice">
      {{ noticeMessage }}
    </div>
    <div v-if="errorMessage" class="alert alert-error" role="alert" data-testid="materials-error">
      {{ errorMessage }}
    </div>

    <!-- Resumable Chunked Video Upload Panel -->
    <div v-if="uploadPanelOpen" class="card upload-card" data-testid="video-upload-panel">
      <div class="card-header">
        <div>
          <h3 class="card-title">分片上传视频（mp4，≤ 30 分钟）</h3>
          <p class="section-desc">
            支持多选文件、双分片并发上传与失败自动重试；刷新页面后重新选择同名同大小文件可自动断点续传。
          </p>
        </div>
        <button type="button" class="btn btn-sm" @click="uploadPanelOpen = false">
          收起
        </button>
      </div>

      <div
        v-if="savedSessions.length > 0"
        class="alert alert-warning"
        data-testid="resumable-uploads-banner"
      >
        <div class="resumable-header">
          <strong>
            检测到 {{ savedSessions.length }} 个未完成的上传任务：重新选择相同文件名与大小的文件即可自动续传（跳过已上传分片）。
          </strong>
          <button
            type="button"
            class="btn btn-sm"
            @click="handleClearAllSaved"
          >
            清空暂存记录
          </button>
        </div>
        <ul class="resumable-list">
          <li
            v-for="s in savedSessions"
            :key="`${s.filename}::${s.sizeBytes}`"
            class="resumable-item"
          >
            <span>
              <strong>{{ s.filename }}</strong>（{{ formatBytes(s.sizeBytes) }}）
            </span>
            <button
              type="button"
              class="btn btn-link btn-sm"
              @click="handleRemoveSavedSession(s)"
            >
              移除
            </button>
          </li>
        </ul>
      </div>

      <div v-if="uploadError" class="alert alert-error" role="alert" data-testid="video-upload-error">
        {{ uploadError }}
      </div>

      <div class="upload-form-row">
        <div class="filter-field" style="min-width: 200px">
          <label for="upload-course">所属课程<span style="color: var(--danger)">*</span></label>
          <select
            id="upload-course"
            v-model="uploadCourseId"
            class="select"
            data-testid="upload-course-select"
          >
            <option value="">请选择课程</option>
            <option v-for="c in courses" :key="c.id" :value="String(c.id)">
              {{ c.name }}
            </option>
          </select>
        </div>

        <div class="filter-field" style="min-width: 180px">
          <label for="upload-category">所属类别<span style="color: var(--danger)">*</span></label>
          <select
            id="upload-category"
            v-model="uploadCategoryId"
            class="select"
            :disabled="uploadCategoriesLoading || !uploadCourseId"
            data-testid="upload-category-select"
          >
            <option value="">
              {{ uploadCategoriesLoading ? '加载中…' : '请选择类别' }}
            </option>
            <option
              v-for="cat in activeUploadCategories"
              :key="cat.id"
              :value="String(cat.id)"
            >
              {{ cat.name }}
            </option>
          </select>
        </div>

        <div class="filter-field" style="flex: 1; min-width: 220px">
          <label for="upload-title">资料标题（单文件可选，留空默认取文件名）</label>
          <input
            id="upload-title"
            v-model="uploadCustomTitle"
            type="text"
            class="input"
            placeholder="留空则自动使用文件名"
            maxlength="200"
            data-testid="upload-title-input"
          />
        </div>

        <div class="filter-field">
          <label for="video-file-input">选择 mp4 文件（可多选）</label>
          <input
            id="video-file-input"
            type="file"
            accept=".mp4,video/mp4"
            multiple
            class="input"
            style="padding-top: 4px"
            data-testid="video-upload-file-input"
            @change="handleVideoFilesSelected"
          />
        </div>
      </div>

      <!-- Upload Queue -->
      <div v-if="uploadQueue.length > 0" class="upload-queue" data-testid="upload-queue">
        <div
          v-for="item in uploadQueue"
          :key="item.key"
          class="upload-task-row"
          :data-testid="`upload-task-${item.file.name}`"
        >
          <div class="upload-task-top">
            <div>
              <strong>{{ item.title }}</strong>
              <span class="upload-meta">
                ({{ item.file.name }} · {{ formatBytes(item.file.size) }})
              </span>
              <span v-if="item.resumed" class="badge badge-primary" style="margin-left: 8px">
                断点续传
              </span>
            </div>
            <div class="toolbar-actions">
              <span
                class="badge"
                :class="
                  item.status === 'done'
                    ? 'badge-success'
                    : item.status === 'error'
                      ? 'badge-danger'
                      : 'badge-warning'
                "
                data-testid="upload-task-status"
              >
                <template v-if="item.status === 'uploading'">
                  {{
                    item.retryingChunk !== null
                      ? `分片 #${item.retryingChunk + 1} 重试中…`
                      : `上传中 (${item.receivedChunks}/${item.totalChunks || '?'} 片 · ${itemProgressPct(item)}%)`
                  }}
                </template>
                <template v-else-if="item.status === 'completing'">合并校验中…</template>
                <template v-else-if="item.status === 'done'">
                  已入队转码（本次上传 {{ item.uploadedThisRun }}/{{ item.totalChunks }} 片）
                </template>
                <template v-else-if="item.status === 'error'">上传中断</template>
                <template v-else>等待上传</template>
              </span>

              <button
                v-if="item.status === 'uploading'"
                type="button"
                class="btn btn-sm"
                @click="abortUploadItem(item)"
              >
                暂停
              </button>
              <button
                v-if="item.status === 'error'"
                type="button"
                class="btn btn-sm btn-primary"
                data-testid="upload-task-retry-btn"
                @click="retryUploadItem(item)"
              >
                继续续传
              </button>
            </div>
          </div>

          <div class="progress-track">
            <div
              class="progress-fill"
              :class="{ 'is-error': item.status === 'error', 'is-done': item.status === 'done' }"
              :style="{ width: `${itemProgressPct(item)}%` }"
            />
          </div>

          <div v-if="item.error" class="upload-task-error" data-testid="upload-task-error">
            {{ item.error }}
          </div>
        </div>
      </div>
    </div>

    <!-- Filter Bar -->
    <form class="filter-bar" @submit.prevent="handleSearch">
      <div class="filter-field" style="min-width: 200px">
        <label for="mat-filter-course">课程</label>
        <select
          id="mat-filter-course"
          v-model="filters.course_id"
          class="select"
          data-testid="materials-course-filter"
          @change="handleSearch"
        >
          <option value="">全部课程</option>
          <option v-for="c in courses" :key="c.id" :value="String(c.id)">
            {{ c.name }}
          </option>
        </select>
      </div>

      <div class="filter-field" style="min-width: 170px">
        <label for="mat-filter-category">类别</label>
        <select
          id="mat-filter-category"
          v-model="filters.category_id"
          class="select"
          :disabled="!filters.course_id"
          @change="handleSearch"
        >
          <option value="">全部类别</option>
          <option v-for="cat in filterCategories" :key="cat.id" :value="String(cat.id)">
            {{ cat.name }}
          </option>
        </select>
      </div>

      <div class="filter-field">
        <label for="mat-filter-status">状态</label>
        <select
          id="mat-filter-status"
          v-model="filters.status"
          class="select"
          data-testid="materials-status-filter"
          @change="handleSearch"
        >
          <option value="">全部状态</option>
          <option value="queued">排队转码</option>
          <option value="transcoding">转码中</option>
          <option value="ready">待发布</option>
          <option value="published">已发布</option>
          <option value="archived">已下架</option>
          <option value="failed">转码失败</option>
        </select>
      </div>

      <div class="toolbar-actions">
        <button type="submit" class="btn btn-primary" :disabled="loading">筛选</button>
        <button type="button" class="btn" :disabled="loading" @click="handleResetFilters">
          重置
        </button>
      </div>
    </form>

    <!-- Materials Table -->
    <div v-if="loading && materials.length === 0" class="card loading-state">
      正在加载资料列表…
    </div>

    <div v-else class="table-wrap">
      <div v-if="materials.length === 0" class="empty-state">
        暂无资料，可点击上方「上传视频」或「新建图文」添加课程学习资料。
      </div>

      <table v-else class="data-table" data-testid="materials-table">
        <thead>
          <tr>
            <th>标题</th>
            <th>课程 / 类别</th>
            <th>类型</th>
            <th>时长 / 停留</th>
            <th>状态与转码进度</th>
            <th>排序</th>
            <th>更新时间</th>
            <th>操作</th>
          </tr>
        </thead>
        <tbody>
          <tr
            v-for="m in materials"
            :key="m.id"
            :data-testid="`material-row-${m.id}`"
          >
            <td>
              <strong>{{ m.title }}</strong>
              <div style="font-size: 12px; color: var(--text-muted)">ID #{{ m.id }}</div>
            </td>
            <td>
              <div>{{ courseNameById.get(m.course_id) ?? `课程 #${m.course_id}` }}</div>
              <div style="font-size: 12px; color: var(--text-secondary)">
                {{ m.category_name ?? `类别 #${m.category_id}` }}
              </div>
            </td>
            <td>
              <span class="badge badge-neutral">
                {{ m.type === 'video' ? '视频' : '图文' }}
              </span>
            </td>
            <td>
              <template v-if="m.type === 'video'">
                {{ formatDuration(m.duration_sec) }}
                <div style="font-size: 12px; color: var(--text-muted)">
                  看完线 {{ m.required_pct ?? 95 }}%
                </div>
              </template>
              <template v-else>
                停留 ≥ {{ m.min_stay_sec ?? 30 }} 秒
              </template>
            </td>
            <td>
              <span class="badge" :class="statusBadgeClass(m.status)">
                {{ statusLabel(m.status) }}
              </span>
              <div v-if="m.job" class="job-meta">
                <span>任务：{{ m.job.status }}（第 {{ m.job.attempt }} 次）</span>
                <div v-if="m.job.error" class="job-error">
                  {{ m.job.error }}
                </div>
              </div>
            </td>
            <td>{{ m.sort }}</td>
            <td style="white-space: nowrap">{{ formatDateTime(m.updated_at) }}</td>
            <td>
              <div class="table-actions">
                <button
                  v-if="canPreviewVideo(m)"
                  type="button"
                  class="btn btn-sm"
                  :data-testid="`material-preview-btn-${m.id}`"
                  @click="previewMaterial = m"
                >
                  预览
                </button>
                <button
                  v-if="m.status === 'ready' || m.status === 'archived'"
                  type="button"
                  class="btn btn-sm btn-primary"
                  :disabled="actionBusyId === m.id"
                  :data-testid="`material-publish-btn-${m.id}`"
                  @click="requestPublish(m)"
                >
                  发布
                </button>
                <button
                  v-if="m.status === 'published'"
                  type="button"
                  class="btn btn-sm btn-danger-outline"
                  :disabled="actionBusyId === m.id"
                  :data-testid="`material-archive-btn-${m.id}`"
                  @click="handleArchive(m)"
                >
                  下架
                </button>
                <button
                  v-if="m.type === 'video' && m.status === 'failed'"
                  type="button"
                  class="btn btn-sm btn-primary"
                  :disabled="actionBusyId === m.id"
                  :data-testid="`material-retry-btn-${m.id}`"
                  @click="handleRetryTranscode(m)"
                >
                  重试转码
                </button>
                <button
                  type="button"
                  class="btn btn-sm"
                  :disabled="actionBusyId === m.id"
                  :data-testid="`material-edit-btn-${m.id}`"
                  @click="openEditMaterial(m)"
                >
                  编辑
                </button>
              </div>
            </td>
          </tr>
        </tbody>
      </table>

      <div v-if="total > 0" class="pagination-bar">
        <span>共 {{ total }} 份资料，第 {{ page }} / {{ totalPages }} 页</span>
        <div class="pagination-controls">
          <button
            type="button"
            class="btn btn-sm"
            :disabled="page <= 1 || loading"
            @click="goToPage(page - 1)"
          >
            上一页
          </button>
          <button
            type="button"
            class="btn btn-sm"
            :disabled="page >= totalPages || loading"
            @click="goToPage(page + 1)"
          >
            下一页
          </button>
        </div>
      </div>
    </div>

    <!-- Video Preview Modal -->
    <VideoPreviewModal
      :material="previewMaterial"
      @close="previewMaterial = null"
    />

    <!-- Doc Editor Modal -->
    <DocEditorModal
      :open="docModalOpen"
      :courses="courses"
      :default-course-id="defaultCourseIdNum"
      :editing-material="editingDoc"
      @close="docModalOpen = false; editingDoc = null"
      @saved="handleDocSaved"
    />

    <!-- Video Metadata Edit Modal -->
    <div
      v-if="editingVideo"
      class="modal-backdrop"
      role="dialog"
      aria-modal="true"
      aria-labelledby="edit-video-title"
    >
      <div class="modal-card">
        <div class="modal-header">
          <h3 id="edit-video-title" class="modal-title">编辑视频信息</h3>
          <button type="button" class="modal-close" @click="editingVideo = null">×</button>
        </div>

        <div v-if="editVideoError" class="alert alert-error" role="alert">
          {{ editVideoError }}
        </div>

        <form @submit.prevent="handleSaveVideoMeta">
          <div class="form-field">
            <label class="form-label" for="ev-title">
              资料标题<span class="required-mark">*</span>
            </label>
            <input
              id="ev-title"
              v-model="editVideoForm.title"
              type="text"
              class="input"
              maxlength="200"
              :disabled="editVideoSaving"
            />
          </div>

          <div class="form-field">
            <label class="form-label" for="ev-category">
              所属类别<span class="required-mark">*</span>
            </label>
            <select
              id="ev-category"
              v-model="editVideoForm.category_id"
              class="select"
              :disabled="editVideoSaving"
            >
              <option
                v-for="cat in editVideoCategories"
                :key="cat.id"
                :value="String(cat.id)"
              >
                {{ cat.name }}{{ cat.active ? '' : '（已停用）' }}
              </option>
            </select>
          </div>

          <div class="form-grid">
            <div class="form-field">
              <label class="form-label" for="ev-required-pct">看完阈值（%）</label>
              <input
                id="ev-required-pct"
                v-model="editVideoForm.required_pct"
                type="number"
                min="1"
                max="100"
                step="1"
                class="input"
                :disabled="editVideoSaving"
              />
            </div>

            <div class="form-field">
              <label class="form-label" for="ev-sort">排序</label>
              <input
                id="ev-sort"
                v-model="editVideoForm.sort"
                type="number"
                step="1"
                class="input"
                :disabled="editVideoSaving"
              />
            </div>
          </div>

          <div class="modal-actions">
            <button
              type="button"
              class="btn"
              :disabled="editVideoSaving"
              @click="editingVideo = null"
            >
              取消
            </button>
            <button type="submit" class="btn btn-primary" :disabled="editVideoSaving">
              {{ editVideoSaving ? '保存中…' : '保存修改' }}
            </button>
          </div>
        </form>
      </div>
    </div>

    <!-- Publish Video Confirmation Modal (R-16 / pages.md §3) -->
    <div
      v-if="publishConfirmTarget"
      class="modal-backdrop"
      role="dialog"
      aria-modal="true"
      aria-labelledby="publish-confirm-title"
      data-testid="publish-video-confirm-modal"
    >
      <div class="modal-card">
        <div class="modal-header">
          <h3 id="publish-confirm-title" class="modal-title">确认发布视频资料</h3>
          <button
            type="button"
            class="modal-close"
            @click="publishConfirmTarget = null"
          >
            ×
          </button>
        </div>

        <div class="alert alert-warning" style="margin-bottom: 12px">
          发布后将删除原片，请确认制作人已保留母版。
        </div>

        <p style="margin: 0; font-size: 14px">
          确认发布视频「<strong>{{ publishConfirmTarget.title }}</strong>」并向课程学员开放学习？
        </p>

        <div class="modal-actions">
          <button
            type="button"
            class="btn"
            @click="publishConfirmTarget = null"
          >
            取消
          </button>
          <button
            type="button"
            class="btn btn-primary"
            data-testid="confirm-publish-video-btn"
            @click="confirmPublish(publishConfirmTarget)"
          >
            确认发布
          </button>
        </div>
      </div>
    </div>
  </div>
</template>

<style scoped>
.upload-card {
  margin-bottom: 16px;
}

.upload-form-row {
  display: flex;
  align-items: flex-end;
  gap: 12px;
  flex-wrap: wrap;
}

.resumable-header {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
  flex-wrap: wrap;
}

.resumable-list {
  margin: 8px 0 0;
  padding-left: 18px;
}

.resumable-item {
  display: flex;
  align-items: center;
  gap: 10px;
  margin-top: 4px;
}

.upload-queue {
  margin-top: 16px;
  display: flex;
  flex-direction: column;
  gap: 10px;
}

.upload-task-row {
  padding: 12px 14px;
  background: var(--bg-subtle);
  border: 1px solid var(--border-color);
  border-radius: var(--radius-md);
}

.upload-task-top {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
  flex-wrap: wrap;
  margin-bottom: 8px;
}

.upload-meta {
  margin-left: 6px;
  font-size: 12px;
  color: var(--text-muted);
}

.progress-track {
  height: 8px;
  background: #e2e8f0;
  border-radius: 999px;
  overflow: hidden;
}

.progress-fill {
  height: 100%;
  background: var(--primary);
  transition: width 0.2s ease;
}

.progress-fill.is-done {
  background: var(--success);
}

.progress-fill.is-error {
  background: var(--danger);
}

.upload-task-error {
  margin-top: 6px;
  font-size: 12px;
  color: var(--danger);
}

.job-meta {
  margin-top: 4px;
  font-size: 12px;
  color: var(--text-secondary);
}

.job-error {
  margin-top: 2px;
  color: var(--danger);
  max-width: 260px;
  word-break: break-word;
}
</style>
