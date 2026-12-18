export const ERROR_CODES = {
  VALIDATION_FAILED: 'VALIDATION_FAILED',
  AUTH_REQUIRED: 'AUTH_REQUIRED',
  SESSION_REPLACED: 'SESSION_REPLACED',
  AUTH_FAILED: 'AUTH_FAILED',
  PIN_CHANGE_REQUIRED: 'PIN_CHANGE_REQUIRED',
  PASSWORD_CHANGE_REQUIRED: 'PASSWORD_CHANGE_REQUIRED',
  FORBIDDEN: 'FORBIDDEN',
  CSRF_REJECTED: 'CSRF_REJECTED',
  NOT_FOUND: 'NOT_FOUND',
  METHOD_NOT_ALLOWED: 'METHOD_NOT_ALLOWED',
  INVALID_STATE: 'INVALID_STATE',
  MATERIALS_INCOMPLETE: 'MATERIALS_INCOMPLETE',
  EXAM_CLOSED: 'EXAM_CLOSED',
  PLAY_SUPERSEDED: 'PLAY_SUPERSEDED',
  COURSE_RULE_VIOLATED: 'COURSE_RULE_VIOLATED',
  DUPLICATE: 'DUPLICATE',
  IN_USE: 'IN_USE',
  FILE_TOO_LARGE: 'FILE_TOO_LARGE',
  VIDEO_TOO_LONG: 'VIDEO_TOO_LONG',
  VIDEO_INVALID: 'VIDEO_INVALID',
  IMPORT_BLOCKED: 'IMPORT_BLOCKED',
  DRAW_COUNT_EXCEEDED: 'DRAW_COUNT_EXCEEDED',
  REVIEW_ONE_BY_ONE: 'REVIEW_ONE_BY_ONE',
  ACCOUNT_LOCKED: 'ACCOUNT_LOCKED',
  RATE_LIMITED: 'RATE_LIMITED',
  INTERNAL_ERROR: 'INTERNAL_ERROR',
  STORAGE_LOW: 'STORAGE_LOW',
  NETWORK_ERROR: 'NETWORK_ERROR',
} as const

export type ErrorCode = (typeof ERROR_CODES)[keyof typeof ERROR_CODES] | string

export const ERROR_FALLBACK_MESSAGES: Record<string, string> = {
  VALIDATION_FAILED: '输入内容格式不正确，请检查后重试',
  AUTH_REQUIRED: '请先登录',
  SESSION_REPLACED: '你的账号已在其他设备登录',
  AUTH_FAILED: '手机号、姓名或 PIN 不正确',
  PIN_CHANGE_REQUIRED: '首次登录须先修改初始 PIN',
  PASSWORD_CHANGE_REQUIRED: '首次登录须先修改初始密码',
  FORBIDDEN: '无权访问或执行此操作',
  CSRF_REJECTED: '请求校验未通过，请刷新页面后重试',
  NOT_FOUND: '请求的内容不存在',
  METHOD_NOT_ALLOWED: '不支持的请求方式',
  INVALID_STATE: '当前状态不允许此操作',
  MATERIALS_INCOMPLETE: '还有资料未看完，暂不能开始考试',
  EXAM_CLOSED: '考试已结束',
  PLAY_SUPERSEDED: '已在其他页面打开资料，本页已停止计时',
  COURSE_RULE_VIOLATED: '操作不满足课程发布规则',
  DUPLICATE: '名称或账号已存在',
  IN_USE: '该项正在被使用，无法删除',
  FILE_TOO_LARGE: '文件大小超过限制',
  VIDEO_TOO_LONG: '视频时长超过 30 分钟限制',
  VIDEO_INVALID: '不是有效的 mp4 视频文件',
  IMPORT_BLOCKED: '预检存在阻断错误，无法提交',
  DRAW_COUNT_EXCEEDED: '抽题数超过启用题数',
  REVIEW_ONE_BY_ONE: '多选题只能逐题审核通过',
  ACCOUNT_LOCKED: '已锁定，请稍后再试',
  RATE_LIMITED: '操作过于频繁，请稍后再试',
  INTERNAL_ERROR: '服务暂时不可用，请稍后重试',
  STORAGE_LOW: '服务器磁盘空间不足',
  NETWORK_ERROR: '网络连接失败，请检查网络后重试',
}

export interface ApiErrorDetails {
  retry_after_sec?: number
  material_ids?: number[]
  open_exam_id?: number
  reasons?: string[]
  fields?: Array<{ field: string; reason: string }>
  [key: string]: unknown
}

export class ApiError extends Error {
  readonly status: number
  readonly code: string
  readonly details: ApiErrorDetails

  constructor(
    status: number,
    code: string,
    message?: string,
    details: ApiErrorDetails = {},
  ) {
    const fallback = ERROR_FALLBACK_MESSAGES[code] ?? '请求失败，请稍后重试'
    const resolvedMessage = message && message.trim() ? message.trim() : fallback
    super(resolvedMessage)
    this.name = 'ApiError'
    this.status = status
    this.code = code
    this.details = details
  }
}

export function isApiError(err: unknown, code?: string): err is ApiError {
  if (!(err instanceof ApiError)) {
    return false
  }
  return code ? err.code === code : true
}

export function formatRetryMinutes(retryAfterSec: unknown): number | null {
  if (typeof retryAfterSec !== 'number' || !Number.isFinite(retryAfterSec) || retryAfterSec <= 0) {
    return null
  }
  return Math.max(1, Math.ceil(retryAfterSec / 60))
}

export function getErrorMessage(err: unknown, fallback = '请求失败，请稍后重试'): string {
  if (err instanceof ApiError) {
    if (err.code === ERROR_CODES.ACCOUNT_LOCKED) {
      const mins = formatRetryMinutes(err.details.retry_after_sec)
      if (mins !== null) {
        return `已锁定，请 ${mins} 分钟后再试`
      }
    }
    if (err.code === ERROR_CODES.RATE_LIMITED) {
      const mins = formatRetryMinutes(err.details.retry_after_sec)
      if (mins !== null) {
        return `请求过于频繁，请 ${mins} 分钟后再试`
      }
    }
    if (err.message) {
      return err.message
    }
    return ERROR_FALLBACK_MESSAGES[err.code] ?? fallback
  }
  if (err instanceof Error && err.message) {
    return err.message
  }
  return fallback
}
