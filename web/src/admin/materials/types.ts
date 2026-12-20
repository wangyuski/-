export type MaterialType = 'video' | 'doc'

export type MaterialStatus =
  | 'queued'
  | 'transcoding'
  | 'failed'
  | 'ready'
  | 'published'
  | 'archived'

export interface MaterialJobInfo {
  status: string
  attempt: number
  error: string | null
}

export interface MaterialRecord {
  id: number
  course_id: number
  category_id: number
  category_name: string | null
  type: MaterialType
  title: string
  sort: number
  status: MaterialStatus
  required_pct: number | null
  min_stay_sec: number | null
  duration_sec: number | null
  body_html: string | null
  published_at: string | null
  created_at: string
  updated_at: string
  job: MaterialJobInfo | null
}

export interface UploadCreateResponse {
  id: string
  chunk_size: number
  received: number[]
}

export interface UploadStatusResponse {
  id: string
  status: 'uploading' | 'completed' | 'rejected' | 'expired' | string
  chunk_size: number
  received: number[]
  material_id: number | null
  reject_code: string | null
}

export interface UploadCompleteResponse {
  material_id: number
  duration_sec: number
}

export type VideoQuality = '720p' | '540p'

export interface VideoPreviewResponse {
  hls_url: string
  quality: VideoQuality
  available_qualities: VideoQuality[]
}

export interface SavedUploadSession {
  uploadId: string
  courseId: number
  categoryId: number
  title: string
  filename: string
  sizeBytes: number
  chunkSize: number
  updatedAt: string
}

export interface UploadTaskProgress {
  uploadId: string | null
  resumed: boolean
  totalChunks: number
  receivedChunks: number
  uploadedThisRun: number
  retryingChunk: number | null
  phase: 'init' | 'uploading' | 'completing' | 'done' | 'error'
}
