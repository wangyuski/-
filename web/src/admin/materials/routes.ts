import type { RouteRecordRaw } from 'vue-router'
import type { AdminRole } from '../types'
import MaterialsView from './MaterialsView.vue'

const ADMIN_ONLY: AdminRole[] = ['admin']

export const adminRoutes: RouteRecordRaw[] = [
  {
    path: '/materials',
    name: 'admin-materials',
    component: MaterialsView,
    meta: { title: '资料管理', roles: ADMIN_ONLY },
  },
]
