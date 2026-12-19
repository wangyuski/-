import { createRouter, createWebHistory, type RouteRecordRaw } from 'vue-router'
import { adminAuth, fetchAdminMe } from './state/auth'
import type { AdminRole } from './types'
import AdminUsersView from './views/AdminUsersView.vue'
import AuditLogsView from './views/AuditLogsView.vue'
import CoachesListView from './views/CoachesListView.vue'
import CourseDetailView from './views/CourseDetailView.vue'
import CoursesListView from './views/CoursesListView.vue'
import ForbiddenView from './views/ForbiddenView.vue'
import LoginView from './views/LoginView.vue'
import ModulePlaceholderView from './views/ModulePlaceholderView.vue'
import PasswordChangeView from './views/PasswordChangeView.vue'
import RosterImportView from './views/RosterImportView.vue'
import SettingsView from './views/SettingsView.vue'

const ALL_ROLES: AdminRole[] = ['admin', 'branch_head', 'team_lead']
const ADMIN_ONLY: AdminRole[] = ['admin']

interface PluginRouteModule {
  adminRoutes?: RouteRecordRaw[]
  routes?: RouteRecordRaw[]
  default?: RouteRecordRaw[]
}

// Auto-discover T-22 route modules without editing T-21 files.
const pluginModules = import.meta.glob<PluginRouteModule>(
  './{dashboard,materials,questions,exams}/routes.ts',
  { eager: true },
)

const discoveredPluginRoutes: RouteRecordRaw[] = Object.values(pluginModules).flatMap((mod) => {
  const list = mod.adminRoutes ?? mod.routes ?? mod.default ?? []
  return Array.isArray(list) ? list : []
})

const discoveredPaths = new Set(discoveredPluginRoutes.map((r) => r.path))

const fallbackPluginRoutes: RouteRecordRaw[] = [
  {
    path: '/',
    name: 'admin-dashboard',
    component: ModulePlaceholderView,
    meta: { title: '数据看板', roles: ALL_ROLES },
  },
  {
    path: '/materials',
    name: 'admin-materials',
    component: ModulePlaceholderView,
    meta: { title: '资料管理', roles: ADMIN_ONLY },
  },
  {
    path: '/questions',
    name: 'admin-questions',
    component: ModulePlaceholderView,
    meta: { title: '题库管理', roles: ADMIN_ONLY },
  },
  {
    path: '/exams',
    name: 'admin-exams',
    component: ModulePlaceholderView,
    meta: { title: '成绩明细', roles: ALL_ROLES },
  },
  {
    path: '/exams/:id',
    name: 'admin-exam-detail',
    component: ModulePlaceholderView,
    meta: { title: '成绩详情', roles: ALL_ROLES },
  },
  {
    path: '/unqualified',
    name: 'admin-unqualified',
    component: ModulePlaceholderView,
    meta: { title: '未过关名单', roles: ALL_ROLES },
  },
].filter((route) => !discoveredPaths.has(route.path))

const routes: RouteRecordRaw[] = [
  {
    path: '/login',
    name: 'admin-login',
    component: LoginView,
    meta: { public: true, standalone: true, title: '后台登录' },
  },
  {
    path: '/password',
    name: 'admin-password',
    component: PasswordChangeView,
    meta: { allowMustChangePassword: true, standalone: true, title: '修改密码' },
  },
  {
    path: '/forbidden',
    name: 'admin-forbidden',
    component: ForbiddenView,
    meta: { title: '无权访问', roles: ALL_ROLES },
  },
  {
    path: '/coaches',
    name: 'admin-coaches',
    component: CoachesListView,
    meta: { title: '教练名单', roles: ALL_ROLES },
  },
  {
    path: '/coaches/import',
    name: 'admin-coaches-import',
    component: RosterImportView,
    meta: { title: '花名册导入', roles: ADMIN_ONLY },
  },
  {
    path: '/courses',
    name: 'admin-courses',
    component: CoursesListView,
    meta: { title: '课程管理', roles: ADMIN_ONLY },
  },
  {
    path: '/courses/:id',
    name: 'admin-course-detail',
    component: CourseDetailView,
    meta: { title: '课程配置', roles: ADMIN_ONLY },
  },
  {
    path: '/users',
    name: 'admin-users',
    component: AdminUsersView,
    meta: { title: '账号管理', roles: ADMIN_ONLY },
  },
  {
    path: '/settings',
    name: 'admin-settings',
    component: SettingsView,
    meta: { title: '系统设置', roles: ADMIN_ONLY },
  },
  {
    path: '/audit',
    name: 'admin-audit',
    component: AuditLogsView,
    meta: { title: '审计日志', roles: ADMIN_ONLY },
  },
  ...discoveredPluginRoutes,
  ...fallbackPluginRoutes,
  {
    path: '/:pathMatch(.*)*',
    redirect: '/',
  },
]

export const adminRouter = createRouter({
  history: createWebHistory('/admin/'),
  routes,
  scrollBehavior(_to, _from, savedPosition) {
    if (savedPosition) {
      return savedPosition
    }
    return { top: 0 }
  },
})

adminRouter.beforeEach(async (to) => {
  adminAuth.forbiddenMessage = null

  if (!adminAuth.initialized) {
    await fetchAdminMe()
  }

  const isPublic = Boolean(to.meta.public)
  const allowMustChangePassword = Boolean(to.meta.allowMustChangePassword)

  if (!adminAuth.user) {
    if (isPublic) {
      return true
    }
    return {
      path: '/login',
      query: to.fullPath && to.fullPath !== '/' ? { redirect: to.fullPath } : undefined,
    }
  }

  if (adminAuth.mustChangePassword) {
    if (allowMustChangePassword) {
      return true
    }
    return '/password'
  }

  if (to.path === '/login') {
    return '/'
  }

  return true
})
