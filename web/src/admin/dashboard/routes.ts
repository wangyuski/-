import type { RouteRecordRaw } from 'vue-router'
import type { AdminRole } from '../types'
import DashboardView from './DashboardView.vue'
import UnqualifiedView from './UnqualifiedView.vue'

const ALL_ROLES: AdminRole[] = ['admin', 'branch_head', 'team_lead']

export const adminRoutes: RouteRecordRaw[] = [
  {
    path: '/',
    name: 'admin-dashboard',
    component: DashboardView,
    meta: { title: '数据看板', roles: ALL_ROLES },
  },
  {
    path: '/dashboard',
    redirect: '/',
  },
  {
    path: '/unqualified',
    name: 'admin-unqualified',
    component: UnqualifiedView,
    meta: { title: '未过关名单', roles: ALL_ROLES },
  },
]
