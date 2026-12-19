import { reactive } from 'vue'
import { apiGet, apiPost } from '../../shared/api'
import type { AdminLoginResponse, AdminMeResponse, AdminRole, AdminUserSummary } from '../types'

export const ROLE_LABELS: Record<AdminRole, string> = {
  admin: '管理员',
  branch_head: '分校长',
  team_lead: '队长',
}

export interface AdminAuthState {
  initialized: boolean
  loading: boolean
  user: AdminUserSummary | null
  mustChangePassword: boolean
  forbiddenMessage: string | null
}

export const adminAuth = reactive<AdminAuthState>({
  initialized: false,
  loading: false,
  user: null,
  mustChangePassword: false,
  forbiddenMessage: null,
})

let inflightMe: Promise<boolean> | null = null

export async function fetchAdminMe(force = false): Promise<boolean> {
  if (adminAuth.initialized && !force) {
    return adminAuth.user !== null
  }
  if (inflightMe) {
    return inflightMe
  }

  adminAuth.loading = true
  inflightMe = (async () => {
    try {
      const data = await apiGet<AdminMeResponse>('/api/admin/me', {
        suppressAuthHooks: true,
      })
      adminAuth.user = data.user
      adminAuth.mustChangePassword = data.must_change_password
      adminAuth.forbiddenMessage = null
      adminAuth.initialized = true
      return true
    } catch {
      adminAuth.user = null
      adminAuth.mustChangePassword = false
      adminAuth.initialized = true
      return false
    } finally {
      adminAuth.loading = false
      inflightMe = null
    }
  })()

  return inflightMe
}

export function setAdminLoginState(res: AdminLoginResponse): void {
  adminAuth.user = res.user
  adminAuth.mustChangePassword = res.must_change_password
  adminAuth.forbiddenMessage = null
  adminAuth.initialized = true
}

export function clearAdminAuth(): void {
  adminAuth.user = null
  adminAuth.mustChangePassword = false
  adminAuth.forbiddenMessage = null
  adminAuth.initialized = true
}

export async function logoutAdmin(): Promise<void> {
  try {
    await apiPost('/api/auth/admin/logout', undefined, {
      suppressAuthHooks: true,
    })
  } catch {
    // Clear local state even if session already expired
  } finally {
    clearAdminAuth()
  }
}

export function getRoleLabel(role: AdminRole | string | null | undefined): string {
  if (!role) return '—'
  return ROLE_LABELS[role as AdminRole] ?? role
}

export function formatAdminScope(user: AdminUserSummary | null | undefined): string {
  if (!user) return '—'
  if (user.role === 'admin') {
    return '全站'
  }
  if (user.role === 'branch_head') {
    return user.scope_branch ? `${user.scope_branch}` : '未指定分校'
  }
  const parts = [user.scope_branch, user.scope_team].filter(Boolean)
  return parts.length > 0 ? parts.join(' · ') : '未指定队伍'
}

export function hasAdminRole(allowed?: AdminRole[]): boolean {
  if (!allowed || allowed.length === 0) {
    return true
  }
  const role = adminAuth.user?.role
  return role ? allowed.includes(role) : false
}

export function isSuperAdmin(): boolean {
  return adminAuth.user?.role === 'admin'
}
