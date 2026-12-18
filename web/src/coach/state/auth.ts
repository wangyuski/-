import { reactive } from 'vue'
import { apiGet, apiPost } from '../../shared/api'
import { ERROR_CODES, isApiError } from '../../shared/errors'
import type { CoachLoginResponse, CoachMeResponse, CoachSummary } from '../../shared/types'

export interface CoachAuthState {
  initialized: boolean
  loading: boolean
  coach: CoachSummary | null
  mustChangePin: boolean
  openExamId: number | null
  sessionReplacedVisible: boolean
  sessionReplacedMessage: string
}

export const coachAuth = reactive<CoachAuthState>({
  initialized: false,
  loading: false,
  coach: null,
  mustChangePin: false,
  openExamId: null,
  sessionReplacedVisible: false,
  sessionReplacedMessage: '你的账号已在其他设备登录',
})

let inflightMe: Promise<boolean> | null = null

export async function fetchCoachMe(force = false): Promise<boolean> {
  if (coachAuth.initialized && !force) {
    return coachAuth.coach !== null
  }
  if (inflightMe) {
    return inflightMe
  }

  coachAuth.loading = true
  inflightMe = (async () => {
    try {
      const data = await apiGet<CoachMeResponse>('/api/me', {
        suppressAuthHooks: true,
      })
      coachAuth.coach = data.coach
      coachAuth.mustChangePin = data.must_change_pin
      coachAuth.openExamId = data.open_exam_id
      coachAuth.initialized = true
      return true
    } catch (err) {
      if (isApiError(err, ERROR_CODES.SESSION_REPLACED)) {
        triggerSessionReplaced(err.message)
      }
      coachAuth.coach = null
      coachAuth.mustChangePin = false
      coachAuth.openExamId = null
      coachAuth.initialized = true
      return false
    } finally {
      coachAuth.loading = false
      inflightMe = null
    }
  })()

  return inflightMe
}

export function setCoachLoginState(res: CoachLoginResponse): void {
  coachAuth.coach = res.coach
  coachAuth.mustChangePin = res.must_change_pin
  coachAuth.openExamId = null
  coachAuth.initialized = true
  coachAuth.sessionReplacedVisible = false
}

export function clearCoachAuth(): void {
  coachAuth.coach = null
  coachAuth.mustChangePin = false
  coachAuth.openExamId = null
  coachAuth.initialized = true
}

export function triggerSessionReplaced(message?: string): void {
  coachAuth.sessionReplacedMessage =
    message && message.trim() ? message.trim() : '你的账号已在其他设备登录'
  coachAuth.sessionReplacedVisible = true
}

export async function logoutCoach(): Promise<void> {
  try {
    await apiPost('/api/auth/coach/logout', undefined, {
      suppressAuthHooks: true,
    })
  } catch {
    // Even if session already expired, clear local memory state
  } finally {
    clearCoachAuth()
  }
}
