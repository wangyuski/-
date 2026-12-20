import type { RouteRecordRaw } from 'vue-router'
import type { AdminRole } from '../types'
import QuestionsView from './QuestionsView.vue'

const ADMIN_ONLY: AdminRole[] = ['admin']

export const adminRoutes: RouteRecordRaw[] = [
  {
    path: '/questions',
    name: 'admin-questions',
    component: QuestionsView,
    meta: { title: '题库管理', roles: ADMIN_ONLY },
  },
]
