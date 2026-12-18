const DEVICE_ID_KEY = 'wl_device_id'
const PRIVACY_AGREED_KEY = 'wl_privacy_agreed'

function generateRandomId(): string {
  if (typeof crypto !== 'undefined' && typeof crypto.randomUUID === 'function') {
    return crypto.randomUUID()
  }
  const bytes = new Uint8Array(16)
  if (typeof crypto !== 'undefined' && typeof crypto.getRandomValues === 'function') {
    crypto.getRandomValues(bytes)
  } else {
    for (let i = 0; i < bytes.length; i++) {
      bytes[i] = Math.floor(Math.random() * 256)
    }
  }
  return Array.from(bytes, (b) => b.toString(16).padStart(2, '0')).join('')
}

/**
 * Returns a persistent random device identifier stored locally.
 * Strictly stores ONLY a random opaque ID — never phone numbers, names, or PINs.
 */
export function getOrCreateDeviceId(): string {
  try {
    const existing = window.localStorage.getItem(DEVICE_ID_KEY)
    if (existing && existing.trim().length >= 8) {
      return existing.trim()
    }
    const created = generateRandomId()
    window.localStorage.setItem(DEVICE_ID_KEY, created)
    return created
  } catch {
    return generateRandomId()
  }
}

export function hasAgreedPrivacyNotice(): boolean {
  try {
    return window.localStorage.getItem(PRIVACY_AGREED_KEY) === '1'
  } catch {
    return false
  }
}

export function markPrivacyNoticeAgreed(): void {
  try {
    window.localStorage.setItem(PRIVACY_AGREED_KEY, '1')
  } catch {
    // Ignore storage errors in restricted environments
  }
}
