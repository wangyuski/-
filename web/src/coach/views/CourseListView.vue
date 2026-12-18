<script setup lang="ts">
import { computed, onMounted, ref } from 'vue'
import { useRouter } from 'vue-router'
import { apiGet } from '../../shared/api'
import { getErrorMessage } from '../../shared/errors'
import { formatPct } from '../../shared/format'
import type { CoachCourseListResponse, CoachCourseSummary } from '../../shared/types'
import { coachAuth, fetchCoachMe, logoutCoach } from '../state/auth'

const router = useRouter()

const loading = ref(true)
const errorMessage = ref('')
const courses = ref<CoachCourseSummary[]>([])
const loggingOut = ref(false)

const coachMeta = computed(() => {
  const c = coachAuth.coach
  if (!c) return ''
  return [c.branch, c.team].filter(Boolean).join(' · ')
})

function courseStatusInfo(course: CoachCourseSummary): { label: string; cls: string } {
  if (course.stage === 'in_exam') {
    return { label: '考试中（继续考试）', cls: 'badge-warn' }
  }
  if (course.stage === 'relearning') {
    return { label: '需要重学', cls: 'badge-danger' }
  }
  if (course.passed) {
    return { label: '已过关', cls: 'badge-success' }
  }
  if (course.stage === 'exam_ready') {
    return { label: '可以考试', cls: 'badge-primary' }
  }
  return { label: '学习中', cls: 'badge-muted' }
}

function progressPercent(course: CoachCourseSummary): number {
  if (course.required_count <= 0) return 100
  return Math.min(100, Math.round((course.done_count / course.required_count) * 100))
}

async function loadCourses(): Promise<void> {
  loading.value = true
  errorMessage.value = ''
  try {
    const [res] = await Promise.all([
      apiGet<CoachCourseListResponse>('/api/courses'),
      fetchCoachMe(true),
    ])
    courses.value = res.items
  } catch (err) {
    errorMessage.value = getErrorMessage(err)
  } finally {
    loading.value = false
  }
}

async function onLogout(): Promise<void> {
  loggingOut.value = true
  try {
    await logoutCoach()
    await router.replace('/login')
  } finally {
    loggingOut.value = false
  }
}

function openCourse(courseId: number): void {
  router.push(`/courses/${courseId}`)
}

onMounted(() => {
  void loadCourses()
})
</script>

<template>
  <div class="page-shell">
    <header class="topbar">
      <div class="user-head">
        <h1 class="topbar-title">我的必修课程</h1>
        <p v-if="coachAuth.coach" class="user-sub">
          {{ coachAuth.coach.name }}<span v-if="coachMeta"> · {{ coachMeta }}</span>
        </p>
      </div>
      <div class="topbar-actions">
        <button type="button" class="btn btn-ghost" @click="router.push('/pin')">
          改 PIN
        </button>
        <button
          type="button"
          class="btn btn-ghost"
          :disabled="loggingOut"
          @click="onLogout"
        >
          {{ loggingOut ? '退出中…' : '退出' }}
        </button>
      </div>
    </header>

    <main class="page-body">
      <div v-if="coachAuth.openExamId" class="card open-exam-banner">
        <div>
          <div class="banner-title">您有一场进行中的考试</div>
          <div class="banner-desc">请尽快返回继续作答，以免超时自动交卷。</div>
        </div>
        <button
          type="button"
          class="btn btn-primary"
          @click="router.push(`/exam/${coachAuth.openExamId}`)"
        >
          继续考试
        </button>
      </div>

      <div v-if="errorMessage" class="alert alert-error" role="alert">
        <div>{{ errorMessage }}</div>
        <button
          type="button"
          class="btn btn-secondary retry-btn"
          @click="loadCourses"
        >
          重新加载
        </button>
      </div>

      <template v-if="loading">
        <div v-for="n in 3" :key="n" class="card skeleton-card">
          <div class="skeleton" style="height: 20px; width: 60%" />
          <div class="skeleton" style="height: 12px; width: 100%; margin-top: 14px" />
          <div class="skeleton" style="height: 14px; width: 40%; margin-top: 10px" />
        </div>
      </template>

      <div v-else-if="courses.length === 0 && !errorMessage" class="card empty-state">
        <p class="empty-title">暂无需要学习的课程</p>
        <p class="empty-sub">如有疑问请联系管理员确认培训必修范围。</p>
      </div>

      <div v-else class="course-list">
        <button
          v-for="course in courses"
          :key="course.id"
          type="button"
          class="card course-card"
          @click="openCourse(course.id)"
        >
          <div class="course-card-top">
            <h2 class="course-name">{{ course.name }}</h2>
            <span class="badge" :class="courseStatusInfo(course).cls">
              {{ courseStatusInfo(course).label }}
            </span>
          </div>

          <div class="progress-row">
            <span class="progress-label">
              {{ course.round > 1 ? `第 ${course.round} 轮重学进度` : '学习进度' }}
            </span>
            <span class="progress-count">
              {{ course.done_count }}/{{ course.required_count }}
            </span>
          </div>

          <div class="progress-track" aria-hidden="true">
            <div
              class="progress-fill"
              :class="{ 'progress-fill-done': course.done_count >= course.required_count && course.required_count > 0 }"
              :style="{ width: `${progressPercent(course)}%` }"
            />
          </div>

          <div class="course-meta-row">
            <span v-if="course.best_pct !== null" class="meta-item">
              最高分 <strong>{{ formatPct(course.best_pct) }}</strong>
            </span>
            <span v-else class="meta-item">尚未参加考试</span>
            <span class="meta-action">进入学习 →</span>
          </div>
        </button>
      </div>
    </main>
  </div>
</template>

<style scoped>
.user-head {
  min-width: 0;
}

.user-sub {
  margin: 2px 0 0;
  font-size: 12px;
  color: var(--text-muted);
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.topbar-actions {
  display: flex;
  align-items: center;
  gap: 2px;
  flex-shrink: 0;
}

.open-exam-banner {
  background: #fffbeb;
  border-color: #fde68a;
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
}

.banner-title {
  font-weight: 700;
  color: #92400e;
  font-size: 15px;
}

.banner-desc {
  font-size: 13px;
  color: #b45309;
  margin-top: 2px;
}

.retry-btn {
  margin-top: 10px;
}

.skeleton-card {
  padding: 18px 16px;
}

.empty-title {
  margin: 0;
  font-size: 16px;
  font-weight: 600;
  color: var(--text-secondary);
}

.empty-sub {
  margin: 6px 0 0;
  font-size: 13px;
}

.course-list {
  display: flex;
  flex-direction: column;
  gap: 12px;
}

.course-card {
  width: 100%;
  text-align: left;
  cursor: pointer;
  display: flex;
  flex-direction: column;
  gap: 10px;
  transition: border-color 0.15s ease, transform 0.1s ease;
}

.course-card:active {
  transform: scale(0.99);
  border-color: var(--primary);
}

.course-card-top {
  display: flex;
  align-items: flex-start;
  justify-content: space-between;
  gap: 10px;
}

.course-name {
  margin: 0;
  font-size: 17px;
  font-weight: 700;
  color: var(--text);
}

.progress-row {
  display: flex;
  justify-content: space-between;
  align-items: center;
  font-size: 13px;
}

.progress-label {
  color: var(--text-secondary);
}

.progress-count {
  font-weight: 700;
  color: var(--text);
}

.progress-track {
  width: 100%;
  height: 8px;
  background: #e2e8f0;
  border-radius: 999px;
  overflow: hidden;
}

.progress-fill {
  height: 100%;
  background: var(--primary);
  border-radius: 999px;
  transition: width 0.25s ease;
}

.progress-fill-done {
  background: var(--success);
}

.course-meta-row {
  display: flex;
  justify-content: space-between;
  align-items: center;
  font-size: 13px;
  color: var(--text-muted);
  padding-top: 4px;
  border-top: 1px solid #f1f5f9;
}

.meta-item strong {
  color: var(--text);
}

.meta-action {
  color: var(--primary);
  font-weight: 600;
}
</style>
