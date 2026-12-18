import { ApiError, ERROR_CODES, type ApiErrorDetails } from './errors'

const MUTATING_METHODS = new Set(['POST', 'PUT', 'PATCH', 'DELETE'])

export interface ApiHooks {
  onAuthRequired?: (error: ApiError) => void
  onSessionReplaced?: (error: ApiError) => void
  onPinChangeRequired?: (error: ApiError) => void
  onPasswordChangeRequired?: (error: ApiError) => void
  onNetworkError?: (error: ApiError) => void
}

let activeHooks: ApiHooks = {}

export function configureApiHooks(hooks: ApiHooks): void {
  activeHooks = { ...hooks }
}

export interface ApiRequestOptions {
  method?: string
  body?: unknown
  headers?: Record<string, string>
  signal?: AbortSignal
  keepalive?: boolean
  suppressAuthHooks?: boolean
  responseType?: 'json' | 'blob' | 'text'
}

interface RawErrorEnvelope {
  error?: {
    code?: unknown
    message?: unknown
    details?: unknown
  }
}

function isBodyRaw(body: unknown): body is BodyInit {
  return (
    body instanceof FormData ||
    body instanceof Blob ||
    body instanceof ArrayBuffer ||
    ArrayBuffer.isView(body) ||
    body instanceof URLSearchParams ||
    typeof body === 'string'
  )
}

function parseErrorEnvelope(status: number, payload: unknown): ApiError {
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

function dispatchAuthHooks(error: ApiError, suppress?: boolean): void {
  if (suppress) {
    return
  }
  if (error.status === 401 && error.code === ERROR_CODES.SESSION_REPLACED) {
    activeHooks.onSessionReplaced?.(error)
  } else if (error.status === 401 && error.code === ERROR_CODES.AUTH_REQUIRED) {
    activeHooks.onAuthRequired?.(error)
  } else if (error.status === 403 && error.code === ERROR_CODES.PIN_CHANGE_REQUIRED) {
    activeHooks.onPinChangeRequired?.(error)
  } else if (error.status === 403 && error.code === ERROR_CODES.PASSWORD_CHANGE_REQUIRED) {
    activeHooks.onPasswordChangeRequired?.(error)
  }
}

export async function apiRequest<T>(path: string, options: ApiRequestOptions = {}): Promise<T> {
  const method = (options.method ?? 'GET').toUpperCase()
  const headers: Record<string, string> = {
    Accept: 'application/json',
    ...(options.headers ?? {}),
  }

  if (MUTATING_METHODS.has(method)) {
    headers['X-Requested-With'] = 'wanlong'
  }

  let body: BodyInit | undefined
  if (options.body !== undefined) {
    if (isBodyRaw(options.body)) {
      body = options.body
    } else {
      headers['Content-Type'] = headers['Content-Type'] ?? 'application/json'
      body = JSON.stringify(options.body)
    }
  }

  let response: Response
  try {
    response = await fetch(path, {
      method,
      credentials: 'include',
      headers,
      body,
      signal: options.signal,
      keepalive: options.keepalive,
    })
  } catch (err) {
    if (err instanceof DOMException && err.name === 'AbortError') {
      throw err
    }
    const netErr = new ApiError(0, ERROR_CODES.NETWORK_ERROR)
    activeHooks.onNetworkError?.(netErr)
    throw netErr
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
    const apiErr = parseErrorEnvelope(response.status, payload)
    dispatchAuthHooks(apiErr, options.suppressAuthHooks)
    throw apiErr
  }

  if (options.responseType === 'blob') {
    return (await response.blob()) as T
  }
  if (options.responseType === 'text') {
    return (await response.text()) as T
  }
  if (response.status === 204) {
    return undefined as T
  }
  const contentType = response.headers.get('content-type') ?? ''
  if (contentType.includes('application/json')) {
    return (await response.json()) as T
  }
  return (await response.text()) as T
}

export function apiGet<T>(
  path: string,
  options: Omit<ApiRequestOptions, 'method' | 'body'> = {},
): Promise<T> {
  return apiRequest<T>(path, { ...options, method: 'GET' })
}

export function apiPost<T>(
  path: string,
  body?: unknown,
  options: Omit<ApiRequestOptions, 'method' | 'body'> = {},
): Promise<T> {
  return apiRequest<T>(path, { ...options, method: 'POST', body })
}

export function apiPut<T>(
  path: string,
  body?: unknown,
  options: Omit<ApiRequestOptions, 'method' | 'body'> = {},
): Promise<T> {
  return apiRequest<T>(path, { ...options, method: 'PUT', body })
}

export function apiPatch<T>(
  path: string,
  body?: unknown,
  options: Omit<ApiRequestOptions, 'method' | 'body'> = {},
): Promise<T> {
  return apiRequest<T>(path, { ...options, method: 'PATCH', body })
}

export function apiDelete<T>(
  path: string,
  options: Omit<ApiRequestOptions, 'method' | 'body'> = {},
): Promise<T> {
  return apiRequest<T>(path, { ...options, method: 'DELETE' })
}
