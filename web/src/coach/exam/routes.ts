import type { RouteRecordRaw } from 'vue-router'
import ExamResultView from './ExamResultView.vue'
import ExamTakeView from './ExamTakeView.vue'

export const examRoutes: RouteRecordRaw[] = [
  {
    path: '/exam/:id',
    alias: ['/exams/:id'],
    name: 'coach-exam',
    component: ExamTakeView,
  },
  {
    path: '/exam/:id/result',
    alias: ['/exams/:id/result'],
    name: 'coach-exam-result',
    component: ExamResultView,
  },
  {
    path: '/courses/:id/exam',
    name: 'coach-course-exam',
    redirect: (to) => `/courses/${to.params.id}`,
  },
]
