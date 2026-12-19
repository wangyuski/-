import { ApiError, ERROR_CODES } from '../../shared/errors'

function parseFilenameFromDisposition(disposition: string | null, fallback: string): string {
  if (!disposition) {
    return fallback
  }
  const utf8Match = /filename\*=UTF-8''([^;\s]+)/i.exec(disposition)
  if (utf8Match && utf8Match[1]) {
    try {
      return decodeURIComponent(utf8Match[1])
    } catch {
      // fall through
    }
  }
  const quotedMatch = /filename="([^"]+)"/i.exec(disposition)
  if (quotedMatch && quotedMatch[1]) {
    return quotedMatch[1]
  }
  const plainMatch = /filename=([^;\s]+)/i.exec(disposition)
  if (plainMatch && plainMatch[1]) {
    return plainMatch[1]
  }
  return fallback
}

export async function downloadApiFile(
  path: string,
  options: {
    method?: 'GET' | 'POST'
    body?: unknown
    fallbackFilename: string
  },
): Promise<string> {
  const method = options.method ?? 'GET'
  const headers: Record<string, string> = {}
  if (method === 'POST') {
    headers['X-Requested-With'] = 'wanlong'
    headers['Content-Type'] = 'application/json'
  }

  let response: Response
  try {
    response = await fetch(path, {
      method,
      credentials: 'include',
      headers,
      body: method === 'POST' ? JSON.stringify(options.body ?? {}) : undefined,
    })
  } catch {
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
    if (payload && typeof payload === 'object' && 'error' in payload) {
      const errObj = (payload as { error?: { code?: string; message?: string; details?: Record<string, unknown> } }).error
      throw new ApiError(
        response.status,
        errObj?.code ?? ERROR_CODES.INTERNAL_ERROR,
        errObj?.message,
        errObj?.details ?? {},
      )
    }
    throw new ApiError(
      response.status,
      response.status === 403 ? ERROR_CODES.FORBIDDEN : ERROR_CODES.INTERNAL_ERROR,
    )
  }

  const blob = await response.blob()
  const filename = parseFilenameFromDisposition(
    response.headers.get('content-disposition'),
    options.fallbackFilename,
  )

  const url = URL.createObjectURL(blob)
  try {
    const anchor = document.createElement('a')
    anchor.href = url
    anchor.download = filename
    document.body.appendChild(anchor)
    anchor.click()
    anchor.remove()
  } finally {
    setTimeout(() => URL.revokeObjectURL(url), 1000)
  }

  return filename
}
