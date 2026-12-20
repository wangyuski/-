import type { RouteRecordRaw } from 'vue-router'
import type { AdminRole } from '../types'
import ExamDetailView from './ExamDetailView.vue'
import ExamsListView from './ExamsListView.vue'

const ALL_ROLES: AdminRole[] = ['admin', 'branch_head', 'team_lead']

export const adminRoutes: RouteRecordRaw[] = [
  {
    path: '/exams',
    name: 'admin-exams',
    component: ExamsListView,
    meta: { title: '成绩明细', roles: ALL_ROLES },
  },
  {
    path: '/exams/:id',
    name: 'admin-exam-detail',
    component: ExamDetailView,
    meta: { title: '成绩详情', roles: ALL_ROLES },
  },
]
