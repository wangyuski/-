<script setup lang="ts">
import { computed } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import {
  adminAuth,
  formatAdminScope,
  getRoleLabel,
  logoutAdmin,
} from '../state/auth'
import type { AdminRole } from '../types'
import ForbiddenView from '../views/ForbiddenView.vue'

interface NavItem {
  key: string
  label: string
  to: string
  roles: AdminRole[]
  matchPrefix?: string
  exact?: boolean
}

const ALL_ROLES: AdminRole[] = ['admin', 'branch_head', 'team_lead']
const ADMIN_ONLY: AdminRole[] = ['admin']

const NAV_ITEMS: NavItem[] = [
  { key: 'dashboard', label: '看板', to: '/', roles: ALL_ROLES, exact: true },
  { key: 'coaches', label: '教练名单', to: '/coaches', roles: ALL_ROLES, exact: true },
  { key: 'coaches-import', label: '花名册导入', to: '/coaches/import', roles: ADMIN_ONLY },
  { key: 'courses', label: '课程管理', to: '/courses', roles: ADMIN_ONLY, matchPrefix: '/courses' },
  { key: 'materials', label: '资料管理', to: '/materials', roles: ADMIN_ONLY, matchPrefix: '/materials' },
  { key: 'questions', label: '题库管理', to: '/questions', roles: ADMIN_ONLY, matchPrefix: '/questions' },
  { key: 'exams', label: '成绩明细', to: '/exams', roles: ALL_ROLES, matchPrefix: '/exams' },
  { key: 'unqualified', label: '未过关名单', to: '/unqualified', roles: ALL_ROLES, matchPrefix: '/unqualified' },
  { key: 'users', label: '账号管理', to: '/users', roles: ADMIN_ONLY, matchPrefix: '/users' },
  { key: 'settings', label: '系统设置', to: '/settings', roles: ADMIN_ONLY, matchPrefix: '/settings' },
  { key: 'audit', label: '审计日志', to: '/audit', roles: ADMIN_ONLY, matchPrefix: '/audit' },
]

const route = useRoute()
const router = useRouter()

const visibleNavItems = computed(() => {
  const role = adminAuth.user?.role
  if (!role) return []
  return NAV_ITEMS.filter((item) => item.roles.includes(role))
})

const isRouteForbidden = computed(() => {
  if (adminAuth.forbiddenMessage) {
    return true
  }
  const requiredRoles = route.meta.roles as AdminRole[] | undefined
  if (!requiredRoles || requiredRoles.length === 0) {
    return false
  }
  const role = adminAuth.user?.role
  if (!role) {
    return false
  }
  return !requiredRoles.includes(role)
})

const pageTitle = computed(() => {
  if (isRouteForbidden.value) {
    return '无权访问'
  }
  const title = route.meta.title
  return typeof title === 'string' && title ? title : '管理后台'
})

const roleLabel = computed(() => getRoleLabel(adminAuth.user?.role))
const scopeLabel = computed(() => formatAdminScope(adminAuth.user))

function isItemActive(item: NavItem): boolean {
  if (item.exact) {
    return route.path === item.to
  }
  if (item.matchPrefix) {
    return route.path === item.matchPrefix || route.path.startsWith(`${item.matchPrefix}/`)
  }
  return route.path === item.to
}

async function handleLogout(): Promise<void> {
  await logoutAdmin()
  await router.replace('/login')
}
</script>

<template>
  <div class="admin-shell">
    <aside class="admin-sidebar" aria-label="后台导航">
      <div class="sidebar-brand">
        <h1 class="sidebar-brand-title">万龙滑雪学校</h1>
        <p class="sidebar-brand-sub">教练知识库与考试后台</p>
      </div>

      <nav class="sidebar-nav" data-testid="admin-sidebar-nav">
        <RouterLink
          v-for="item in visibleNavItems"
          :key="item.key"
          :to="item.to"
          class="sidebar-link"
          :class="{ 'is-active': isItemActive(item) }"
          :data-testid="`nav-${item.key}`"
        >
          {{ item.label }}
        </RouterLink>
      </nav>
    </aside>

    <div class="admin-main">
      <header class="admin-topbar">
        <h2 class="topbar-title">{{ pageTitle }}</h2>

        <div v-if="adminAuth.user" class="topbar-user" data-testid="topbar-user">
          <span class="user-name">{{ adminAuth.user.display_name }}</span>
          <span class="badge badge-primary" data-testid="topbar-role">{{ roleLabel }}</span>
          <span class="badge badge-neutral" data-testid="topbar-scope">{{ scopeLabel }}</span>
          <RouterLink to="/password" class="btn btn-sm" data-testid="topbar-password-link">
            修改密码
          </RouterLink>
          <button
            type="button"
            class="btn btn-sm"
            data-testid="topbar-logout-btn"
            @click="handleLogout"
          >
            退出
          </button>
        </div>
      </header>

      <main class="admin-content">
        <ForbiddenView v-if="isRouteForbidden" :message="adminAuth.forbiddenMessage ?? undefined" />
        <slot v-else />
      </main>
    </div>
  </div>
</template>
