import { createRouter, createWebHistory, type RouteRecordRaw } from 'vue-router'
import { coachAuth, fetchCoachMe } from './state/auth'
import CourseDetailView from './views/CourseDetailView.vue'
import CourseListView from './views/CourseListView.vue'
import ExamPlaceholderView from './views/ExamPlaceholderView.vue'
import LoginView from './views/LoginView.vue'
import MaterialLearnView from './views/MaterialLearnView.vue'
import PinChangeView from './views/PinChangeView.vue'

// Auto-discover T-20 exam routes from web/src/coach/exam/routes.ts when implemented.
const examRouteModules = import.meta.glob<{ examRoutes?: RouteRecordRaw[] }>(
  './exam/routes.ts',
  { eager: true },
)

const discoveredExamRoutes: RouteRecordRaw[] = Object.values(examRouteModules).flatMap(
  (mod) => mod.examRoutes ?? [],
)

const fallbackExamRoutes: RouteRecordRaw[] = [
  {
    path: '/exam/:id',
    alias: ['/exams/:id'],
    name: 'coach-exam',
    component: ExamPlaceholderView,
  },
  {
    path: '/exam/:id/result',
    alias: ['/exams/:id/result'],
    name: 'coach-exam-result',
    component: ExamPlaceholderView,
  },
  {
    path: '/courses/:id/exam',
    name: 'coach-course-exam',
    component: ExamPlaceholderView,
  },
]

const routes: RouteRecordRaw[] = [
  {
    path: '/',
    redirect: '/courses',
  },
  {
    path: '/login',
    name: 'coach-login',
    component: LoginView,
    meta: { public: true },
  },
  {
    path: '/pin',
    alias: ['/change-pin'],
    name: 'coach-pin',
    component: PinChangeView,
    meta: { allowMustChangePin: true },
  },
  {
    path: '/courses',
    name: 'coach-courses',
    component: CourseListView,
  },
  {
    path: '/courses/:id',
    name: 'coach-course-detail',
    component: CourseDetailView,
  },
  {
    path: '/materials/:id',
    name: 'coach-material-learn',
    component: MaterialLearnView,
  },
  ...(discoveredExamRoutes.length > 0 ? discoveredExamRoutes : fallbackExamRoutes),
  {
    path: '/:pathMatch(.*)*',
    redirect: '/courses',
  },
]

export const coachRouter = createRouter({
  history: createWebHistory('/'),
  routes,
  scrollBehavior(_to, _from, savedPosition) {
    if (savedPosition) {
      return savedPosition
    }
    return { top: 0 }
  },
})

coachRouter.beforeEach(async (to) => {
  if (!coachAuth.initialized) {
    await fetchCoachMe()
  }

  const isPublic = Boolean(to.meta.public)
  const allowMustChangePin = Boolean(to.meta.allowMustChangePin)

  if (!coachAuth.coach) {
    if (isPublic) {
      return true
    }
    return {
      path: '/login',
      query: to.fullPath && to.fullPath !== '/courses' ? { redirect: to.fullPath } : undefined,
    }
  }

  if (coachAuth.mustChangePin) {
    if (allowMustChangePin) {
      return true
    }
    return '/pin'
  }

  if (to.path === '/login') {
    if (coachAuth.openExamId) {
      return `/exam/${coachAuth.openExamId}`
    }
    return '/courses'
  }

  return true
})
