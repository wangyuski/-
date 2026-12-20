import { apiGet, apiPost, apiPut } from '../../shared/api'
import { ApiError, ERROR_CODES, getErrorMessage, isApiError } from '../../shared/errors'
import { formatDuration } from '../../shared/format'
import type {
  SavedUploadSession,
  UploadCompleteResponse,
  UploadCreateResponse,
  UploadStatusResponse,
  UploadTaskProgress,
} from './types'

const STORAGE_KEY = 'wl_admin_video_uploads_v1'
const MAX_CONCURRENCY = 2
const MAX_CHUNK_ATTEMPTS = 3
const RETRY_DELAYS_MS = [300, 800]

function makeFileKey(filename: string, sizeBytes: number): string {
  return `${filename}::${sizeBytes}`
}

function readStore(): Record<string, SavedUploadSession> {
  try {
    const raw = window.localStorage.getItem(STORAGE_KEY)
    if (!raw) return {}
    const parsed = JSON.parse(raw) as unknown
    if (!parsed || typeof parsed !== 'object' || Array.isArray(parsed)) {
      return {}
    }
    return parsed as Record<string, SavedUploadSession>
  } catch {
    return {}
  }
}

function writeStore(store: Record<string, SavedUploadSession>): void {
  try {
    const keys = Object.keys(store)
    if (keys.length === 0) {
      window.localStorage.removeItem(STORAGE_KEY)
    } else {
      window.localStorage.setItem(STORAGE_KEY, JSON.stringify(store))
    }
  } catch {
    // Ignore storage quota errors cleanly
  }
}

export function getSavedUpload(filename: string, sizeBytes: number): SavedUploadSession | null {
  const store = readStore()
  return store[makeFileKey(filename, sizeBytes)] ?? null
}

export function listSavedUploads(): SavedUploadSession[] {
  const store = readStore()
  return Object.values(store).sort((a, b) => b.updatedAt.localeCompare(a.updatedAt))
}

export function saveUploadSession(session: SavedUploadSession): void {
  const store = readStore()
  store[makeFileKey(session.filename, session.sizeBytes)] = session
  writeStore(store)
}

export function removeSavedUpload(filename: string, sizeBytes: number): void {
  const store = readStore()
  const key = makeFileKey(filename, sizeBytes)
  if (key in store) {
    delete store[key]
    writeStore(store)
  }
}

export function clearAllSavedUploads(): void {
  try {
    window.localStorage.removeItem(STORAGE_KEY)
  } catch {
    // ignore
  }
}

function sleep(ms: number, signal?: AbortSignal): Promise<void> {
  return new Promise((resolve, reject) => {
    if (signal?.aborted) {
      reject(new DOMException('Upload aborted', 'AbortError'))
      return
    }
    const timer = window.setTimeout(() => {
      signal?.removeEventListener('abort', onAbort)
      resolve()
    }, ms)
    function onAbort(): void {
      window.clearTimeout(timer)
      reject(new DOMException('Upload aborted', 'AbortError'))
    }
    signal?.addEventListener('abort', onAbort, { once: true })
  })
}

function isRetryableChunkError(err: unknown): boolean {
  if (err instanceof DOMException && err.name === 'AbortError') {
    return false
  }
  if (err instanceof ApiError) {
    // Retry network errors (status === 0) or transient 5xx responses
    return err.status === 0 || err.status >= 500
  }
  return true
}

export function formatVideoUploadError(err: unknown): string {
  if (isApiError(err, ERROR_CODES.VIDEO_TOO_LONG)) {
    const durationSec = err.details.duration_sec
    if (typeof durationSec === 'number' && Number.isFinite(durationSec) && durationSec > 0) {
      return `视频 ${formatDuration(durationSec)}，超过 30 分钟，请切分后上传`
    }
    return '视频超过 30 分钟，请切分后上传'
  }
  return getErrorMessage(err, '视频上传失败，请重试')
}

export interface RunChunkedUploadOptions {
  file: File
  courseId: number
  categoryId: number
  title: string
  signal?: AbortSignal
  onProgress?: (progress: UploadTaskProgress) => void
}

export interface RunChunkedUploadResult {
  uploadId: string
  materialId: number
  durationSec: number | null
  resumed: boolean
  uploadedChunksThisRun: number
  totalChunks: number
}

/**
 * Resumable chunked video upload (T-22 #1, R-14, R-17).
 *
 * - Never reads the full video into memory: slices each chunk on demand via `file.slice()`.
 * - Uploads up to 2 chunks concurrently with automatic per-chunk retries on transient failure.
 * - Persists lightweight upload metadata in localStorage keyed by (filename, size_bytes)
 *   so refreshing the page and re-selecting the same file skips already-uploaded chunks.
 */
export async function runChunkedVideoUpload(
  options: RunChunkedUploadOptions,
): Promise<RunChunkedUploadResult> {
  const { file, courseId, categoryId, title, signal, onProgress } = options

  let uploadId: string | null = null
  let chunkSize = 0
  let receivedSet = new Set<number>()
  let resumed = false

  const emitProgress = (
    phase: UploadTaskProgress['phase'],
    totalChunks: number,
    uploadedThisRun: number,
    retryingChunk: number | null = null,
  ): void => {
    onProgress?.({
      uploadId,
      resumed,
      totalChunks,
      receivedChunks: receivedSet.size,
      uploadedThisRun,
      retryingChunk,
      phase,
    })
  }

  emitProgress('init', 0, 0)

  // Step 1: Check for an existing upload session for the exact same filename + size
  const saved = getSavedUpload(file.name, file.size)
  if (saved) {
    try {
      const statusRes = await apiGet<UploadStatusResponse>(
        `/api/admin/uploads/${saved.uploadId}`,
        { signal },
      )
      if (statusRes.status === 'uploading') {
        uploadId = statusRes.id
        chunkSize = statusRes.chunk_size
        receivedSet = new Set(statusRes.received)
        resumed = true
        saveUploadSession({
          ...saved,
          chunkSize,
          updatedAt: new Date().toISOString(),
        })
      } else if (statusRes.status === 'completed' && statusRes.material_id !== null) {
        removeSavedUpload(file.name, file.size)
        const totalChunks = Math.max(1, Math.ceil(file.size / statusRes.chunk_size))
        receivedSet = new Set(Array.from({ length: totalChunks }, (_, idx) => idx))
        emitProgress('done', totalChunks, 0)
        return {
          uploadId: statusRes.id,
          materialId: statusRes.material_id,
          durationSec: null,
          resumed: true,
          uploadedChunksThisRun: 0,
          totalChunks,
        }
      } else {
        // Rejected or expired: discard stale resume metadata and start fresh
        removeSavedUpload(file.name, file.size)
      }
    } catch (err) {
      if (err instanceof DOMException && err.name === 'AbortError') {
        throw err
      }
      if (isApiError(err, ERROR_CODES.NOT_FOUND)) {
        removeSavedUpload(file.name, file.size)
      } else {
        throw err
      }
    }
  }

  // Step 2: Create a new upload session if none could be resumed
  if (!uploadId) {
    const createRes = await apiPost<UploadCreateResponse>(
      '/api/admin/uploads',
      {
        course_id: courseId,
        category_id: categoryId,
        title,
        filename: file.name,
        size_bytes: file.size,
      },
      { signal },
    )
    uploadId = createRes.id
    chunkSize = createRes.chunk_size
    receivedSet = new Set(createRes.received)
    resumed = false

    saveUploadSession({
      uploadId,
      courseId,
      categoryId,
      title,
      filename: file.name,
      sizeBytes: file.size,
      chunkSize,
      updatedAt: new Date().toISOString(),
    })
  }

  const totalChunks = Math.max(1, Math.ceil(file.size / chunkSize))
  const pendingChunks: number[] = []
  for (let i = 0; i < totalChunks; i++) {
    if (!receivedSet.has(i)) {
      pendingChunks.push(i)
    }
  }

  let uploadedThisRun = 0
  emitProgress('uploading', totalChunks, uploadedThisRun)

  // Step 3: Upload missing chunks with concurrency = 2 and per-chunk retry
  let queueCursor = 0
  let firstError: unknown = null

  async function uploadSingleChunk(chunkIdx: number): Promise<void> {
    const start = chunkIdx * chunkSize
    const end = Math.min(file.size, start + chunkSize)

    for (let attempt = 1; attempt <= MAX_CHUNK_ATTEMPTS; attempt++) {
      if (signal?.aborted) {
        throw new DOMException('Upload aborted', 'AbortError')
      }
      if (firstError !== null) {
        return
      }
      try {
        // Slice on demand so full file is NEVER buffered in JS memory
        const chunkBlob = file.slice(start, end)
        await apiPut<{ received_count: number }>(
          `/api/admin/uploads/${uploadId}/chunks/${chunkIdx}`,
          chunkBlob,
          {
            headers: {
              'Content-Type': 'application/octet-stream',
            },
            signal,
          },
        )
        receivedSet.add(chunkIdx)
        uploadedThisRun += 1
        emitProgress('uploading', totalChunks, uploadedThisRun, null)
        return
      } catch (err) {
        if (attempt < MAX_CHUNK_ATTEMPTS && isRetryableChunkError(err) && firstError === null) {
          emitProgress('uploading', totalChunks, uploadedThisRun, chunkIdx)
          const delayMs = RETRY_DELAYS_MS[attempt - 1] ?? 1000
          await sleep(delayMs, signal)
          continue
        }
        throw err
      }
    }
  }

  async function worker(): Promise<void> {
    while (firstError === null) {
      if (signal?.aborted) {
        firstError = new DOMException('Upload aborted', 'AbortError')
        return
      }
      const nextIdx = queueCursor
      queueCursor += 1
      if (nextIdx >= pendingChunks.length) {
        return
      }
      const chunkIndex = pendingChunks[nextIdx]!
      try {
        await uploadSingleChunk(chunkIndex)
      } catch (err) {
        if (firstError === null) {
          firstError = err
        }
        return
      }
    }
  }

  const workerCount = Math.min(MAX_CONCURRENCY, Math.max(1, pendingChunks.length))
  if (pendingChunks.length > 0) {
    await Promise.all(Array.from({ length: workerCount }, () => worker()))
  }

  if (firstError !== null) {
    // Keep saved session in localStorage so refreshing & re-selecting resumes seamlessly
    emitProgress('error', totalChunks, uploadedThisRun)
    throw firstError
  }

  // Step 4: Finalize upload (merge + ffprobe + enqueue transcode)
  emitProgress('completing', totalChunks, uploadedThisRun)
  try {
    const completeRes = await apiPost<UploadCompleteResponse>(
      `/api/admin/uploads/${uploadId}/complete`,
      undefined,
      { signal },
    )
    removeSavedUpload(file.name, file.size)
    emitProgress('done', totalChunks, uploadedThisRun)
    return {
      uploadId,
      materialId: completeRes.material_id,
      durationSec: completeRes.duration_sec,
      resumed,
      uploadedChunksThisRun: uploadedThisRun,
      totalChunks,
    }
  } catch (err) {
    // Permanent server rejection (video too long / invalid mp4) -> clear stale session
    if (
      isApiError(err, ERROR_CODES.VIDEO_TOO_LONG) ||
      isApiError(err, ERROR_CODES.VIDEO_INVALID)
    ) {
      removeSavedUpload(file.name, file.size)
    }
    emitProgress('error', totalChunks, uploadedThisRun)
    throw err
  }
}
