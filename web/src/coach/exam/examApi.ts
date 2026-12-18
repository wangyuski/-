import { apiGet, apiPost } from '../../shared/api'
import { ApiError, ERROR_CODES, type ApiErrorDetails } from '../../shared/errors'
import { coachRouter } from '../router'
import { clearCoachAuth, coachAuth, triggerSessionReplaced } from '../state/auth'
import type {
  ExamActiveResponse,
  ExamEventResponse,
  ExamEventType,
  ExamResultResponse,
  SaveExamItemResponse,
  SaveExamItemResult,
} from './types'

interface RawErrorEnvelope {
  error?: {
    code?: unknown
    message?: unknown
    details?: unknown
  }
}

function parseErrorPayload(status: number, payload: unknown): ApiError {
  if (payload && typeof payload === 'object' && 'error' in payload) {
    const errObj = (payload as RawErrorEnvelope).error
    if (errObj && typeof errObj === 'object') {
      const code =
        typeof errObj.code === 'string' && errObj.code
          ? errObj.code
          : status === 401
            ? ERROR_CODES.AUTH_REQUIRED
            : status === 403
              ? ERROR_CODES.FORBIDDEN
              : status === 404
                ? ERROR_CODES.NOT_FOUND
                : ERROR_CODES.INTERNAL_ERROR
      const message = typeof errObj.message === 'string' ? errObj.message : undefined
      const details =
        errObj.details && typeof errObj.details === 'object'
          ? (errObj.details as ApiErrorDetails)
          : {}
      return new ApiError(status, code, message, details)
    }
  }
  const fallbackCode =
    status === 401
      ? ERROR_CODES.AUTH_REQUIRED
      : status === 403
        ? ERROR_CODES.FORBIDDEN
        : status === 404
          ? ERROR_CODES.NOT_FOUND
          : status >= 500
            ? ERROR_CODES.INTERNAL_ERROR
            : ERROR_CODES.VALIDATION_FAILED
  return new ApiError(status, fallbackCode)
}

function handleAuthFailure(apiErr: ApiError): void {
  if (apiErr.status === 401 && apiErr.code === ERROR_CODES.SESSION_REPLACED) {
    triggerSessionReplaced(apiErr.message)
  } else if (apiErr.status === 401 && apiErr.code === ERROR_CODES.AUTH_REQUIRED) {
    if (!coachAuth.sessionReplacedVisible) {
      clearCoachAuth()
      const current = coachRouter.currentRoute.value
      if (current.path !== '/login') {
        void coachRouter.replace({
          path: '/login',
          query:
            current.fullPath && current.fullPath !== '/courses'
              ? { redirect: current.fullPath }
              : undefined,
        })
      }
    }
  } else if (apiErr.status === 403 && apiErr.code === ERROR_CODES.PIN_CHANGE_REQUIRED) {
    coachAuth.mustChangePin = true
    if (coachRouter.currentRoute.value.path !== '/pin') {
      void coachRouter.replace('/pin')
    }
  }
}

export function fetchActiveExam(examId: number): Promise<ExamActiveResponse> {
  return apiGet<ExamActiveResponse>(`/api/exams/${examId}`)
}

export async function saveExamItem(
  examId: number,
  seq: number,
  chosen: string[],
): Promise<SaveExamItemResult> {
  let response: Response
  try {
    response = await fetch(`/api/exams/${examId}/items/${seq}`, {
      method: 'PUT',
      credentials: 'include',
      headers: {
        Accept: 'application/json',
        'Content-Type': 'application/json',
        'X-Requested-With': 'wanlong',
      },
      body: JSON.stringify({ chosen }),
    })
  } catch (err) {
    if (err instanceof DOMException && err.name === 'AbortError') {
      throw err
    }
    throw new ApiError(0, ERROR_CODES.NETWORK_ERROR)
  }

  if (!response.ok) {
    let payload: unknown = null
    const contentType = response.headers.get('content-type') ?? ''
    if (contentType.includes('application/json')) {
      try {
        payload = await response.json()
      } catch {
        payload = null
      }
    }
    const apiErr = parseErrorPayload(response.status, payload)
    handleAuthFailure(apiErr)
    throw apiErr
  }

  const data = (await response.json()) as SaveExamItemResponse
  let serverTimeMs: number | null = null
  let exactServerTime = false

  if (typeof data.server_now === 'string') {
    const parsed = Date.parse(data.server_now)
    if (!Number.isNaN(parsed)) {
      serverTimeMs = parsed
      exactServerTime = true
    }
  }
  if (serverTimeMs === null) {
    const dateHeader = response.headers.get('date')
    if (dateHeader) {
      const parsed = Date.parse(dateHeader)
      if (!Number.isNaN(parsed)) {
        // HTTP Date header has 1s resolution; +500ms centers within the second bucket.
        serverTimeMs = parsed + 500
      }
    }
  }

  return { data, serverTimeMs, exactServerTime }
}

export function postExamEvent(
  examId: number,
  type: ExamEventType,
  keepalive = false,
): Promise<ExamEventResponse> {
  return apiPost<ExamEventResponse>(
    `/api/exams/${examId}/events`,
    { type },
    { keepalive },
  )
}

export function submitExam(examId: number): Promise<ExamResultResponse> {
  return apiPost<ExamResultResponse>(`/api/exams/${examId}/submit`)
}

export function fetchExamResult(examId: number): Promise<ExamResultResponse> {
  return apiGet<ExamResultResponse>(`/api/exams/${examId}/result`)
}

export function startCourseExam(courseId: number): Promise<ExamActiveResponse> {
  return apiPost<ExamActiveResponse>(`/api/courses/${courseId}/exams`)
}
