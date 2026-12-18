<script setup lang="ts">
import { computed, onMounted, ref } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import { apiGet, apiPost } from '../../shared/api'
import { ERROR_CODES, getErrorMessage, isApiError } from '../../shared/errors'
import { formatDateTime, formatDuration, formatPct } from '../../shared/format'
import type {
  CoachCourseDetail,
  CoachCourseMaterial,
  CourseExamHistoryItem,
  CourseExamListResponse,
  ExamActiveResponse,
} from '../../shared/types'

const route = useRoute()
const router = useRouter()

const courseId = computed(() => Number(route.params.id))

const loading = ref(true)
const errorMessage = ref('')
const course = ref<CoachCourseDetail | null>(null)
const examHistory = ref<CourseExamHistoryItem[]>([])
const showExamModal = ref(false)
const startingExam = ref(false)
const examStartError = ref('')

const remainingRequiredCount = computed(() => {
  if (!course.value) return 0
  return Math.max(0, course.value.required_count - course.value.done_count)
})

const isRelearning = computed(() => course.value?.stage === 'relearning')

const canStartExam = computed(() => {
  if (!course.value) return false
  return (
    course.value.stage === 'exam_ready' ||
    course.value.stage === 'in_exam' ||
    course.value.passed
  )
})

const examButtonText = computed(() => {
  if (!course.value) return '开始考试'
  if (course.value.stage === 'in_exam') return '继续考试'
  if (course.value.stage === 'exam_ready') {
    return course.value.passed ? '再次考试' : '开始考试'
  }
  if (course.value.passed) {
    return '再次考试'
  }
  return `还有 ${remainingRequiredCount.value} 份资料未看完`
})

const stageBadge = computed(() => {
  const c = course.value
  if (!c) return { label: '', cls: 'badge-muted' }
  if (c.stage === 'in_exam') return { label: '考试中', cls: 'badge-warn' }
  if (c.stage === 'relearning') return { label: '需要重学', cls: 'badge-danger' }
  if (c.passed) return { label: '已过关', cls: 'badge-success' }
  if (c.stage === 'exam_ready') return { label: '可以考试', cls: 'badge-primary' }
  return { label: '学习中', cls: 'badge-muted' }
})

function submitReasonLabel(reason: CourseExamHistoryItem['submit_reason']): string {
  if (reason === 'timeout') return '超时自动交卷'
  if (reason === 'switch') return '切屏自动交卷'
  if (reason === 'manual') return '主动交卷'
  return '进行中'
}

async function loadCourse(): Promise<void> {
  if (!Number.isInteger(courseId.value) || courseId.value <= 0) {
    errorMessage.value = '课程地址无效'
    loading.value = false
    return
  }

  loading.value = true
  errorMessage.value = ''
  try {
    const [detail, examsRes] = await Promise.all([
      apiGet<CoachCourseDetail>(`/api/courses/${courseId.value}`),
      apiGet<CourseExamListResponse>(`/api/courses/${courseId.value}/exams`).catch(() => ({
        items: [],
      })),
    ])
    course.value = detail
    examHistory.value = examsRes.items
  } catch (err) {
    errorMessage.value = getErrorMessage(err)
  } finally {
    loading.value = false
  }
}

function openMaterial(material: CoachCourseMaterial): void {
  router.push({
    path: `/materials/${material.id}`,
    query: { courseId: String(courseId.value) },
  })
}

function onClickExamAction(): void {
  if (!course.value || !canStartExam.value) return
  examStartError.value = ''
  if (course.value.stage === 'in_exam') {
    void confirmStartExam()
    return
  }
  showExamModal.value = true
}

async function confirmStartExam(): Promise<void> {
  if (!course.value) return
  startingExam.value = true
  examStartError.value = ''
  try {
    const exam = await apiPost<ExamActiveResponse>(`/api/courses/${course.value.id}/exams`)
    showExamModal.value = false
    await router.push(`/exam/${exam.id}`)
  } catch (err) {
    if (isApiError(err, ERROR_CODES.INVALID_STATE) && typeof err.details.open_exam_id === 'number') {
      showExamModal.value = false
      await router.push(`/exam/${err.details.open_exam_id}`)
      return
    }
    if (isApiError(err, ERROR_CODES.MATERIALS_INCOMPLETE)) {
      examStartError.value = '课程有新资料尚未看完，请先完成全部资料后再开考'
      showExamModal.value = false
      await loadCourse()
      return
    }
    examStartError.value = getErrorMessage(err)
  } finally {
    startingExam.value = false
  }
}

function openExamRecord(item: CourseExamHistoryItem): void {
  if (!item.submitted_at) {
    router.push(`/exam/${item.id}`)
  } else {
    router.push(`/exam/${item.id}/result`)
  }
}

onMounted(() => {
  void loadCourse()
})
</script>

<template>
  <div class="page-shell course-detail-page">
    <header class="topbar">
      <button type="button" class="topbar-back" @click="router.push('/courses')">
        ← 课程
      </button>
      <h1 class="topbar-title">{{ course?.name ?? '课程详情' }}</h1>
      <span v-if="course" class="badge" :class="stageBadge.cls">{{ stageBadge.label }}</span>
    </header>

    <main class="page-body">
      <div v-if="errorMessage" class="alert alert-error" role="alert">
        <div>{{ errorMessage }}</div>
        <button type="button" class="btn btn-secondary retry-btn" @click="loadCourse">
          重新加载
        </button>
      </div>

      <div v-if="examStartError" class="alert alert-warn" role="alert">
        {{ examStartError }}
      </div>

      <template v-if="loading">
        <div class="card">
          <div class="skeleton" style="height: 20px; width: 55%" />
          <div class="skeleton" style="height: 14px; width: 85%; margin-top: 12px" />
        </div>
        <div v-for="n in 3" :key="n" class="card">
          <div class="skeleton" style="height: 18px; width: 70%" />
          <div class="skeleton" style="height: 14px; width: 40%; margin-top: 8px" />
        </div>
      </template>

      <template v-else-if="course">
        <section class="card summary-card">
          <div class="summary-row">
            <div>
              <div class="summary-label">完成进度</div>
              <div class="summary-value">
                {{ course.done_count }} / {{ course.required_count }} 份
              </div>
            </div>
            <div>
              <div class="summary-label">最高分</div>
              <div class="summary-value">
                {{ course.best_pct !== null ? formatPct(course.best_pct) : '—' }}
              </div>
            </div>
            <div>
              <div class="summary-label">及格线</div>
              <div class="summary-value">
                {{ course.pass_pct !== null ? `${course.pass_pct}%` : '—' }}
              </div>
            </div>
          </div>
          <div class="summary-meta">
            考试配置：{{ course.draw_count ?? '—' }} 题 · {{ course.duration_min ?? '—' }} 分钟
            <span v-if="course.passed" class="passed-note"> · 已过关</span>
          </div>
        </section>

        <div v-if="isRelearning" class="alert alert-warn" role="status">
          上次未及格，请重学以下 {{ course.required_count }} 份资料
        </div>

        <section class="section-block">
          <h2 class="section-title">课程资料</h2>

          <div v-if="course.materials.length === 0" class="card empty-state">
            暂无已发布的课程资料
          </div>

          <div v-else class="material-list">
            <button
              v-for="(material, idx) in course.materials"
              :key="material.id"
              type="button"
              class="card material-item"
              :class="{
                'material-relearn-highlight': isRelearning && material.required && !material.completed,
                'material-dimmed': isRelearning && !material.required,
              }"
              @click="openMaterial(material)"
            >
              <div class="material-left">
                <div class="material-index">{{ idx + 1 }}</div>
                <div class="material-info">
                  <div class="material-title-row">
                    <span class="type-pill" :class="material.type === 'video' ? 'pill-video' : 'pill-doc'">
                      {{ material.type === 'video' ? '视频' : '图文' }}
                    </span>
                    <span class="material-title">{{ material.title }}</span>
                  </div>
                  <div class="material-sub">
                    <span>{{ material.category }}</span>
                    <span>·</span>
                    <span v-if="material.type === 'video'">
                      时长 {{ formatDuration(material.duration_sec) }}
                    </span>
                    <span v-else>图文阅读</span>
                  </div>
                </div>
              </div>

              <div class="material-status">
                <span v-if="material.completed" class="badge badge-success">已完成</span>
                <span v-else-if="isRelearning && material.required" class="badge badge-danger">需重学</span>
                <span v-else-if="isRelearning && !material.required" class="badge badge-muted">可回看</span>
                <span v-else class="badge badge-muted">未完成</span>
              </div>
            </button>
          </div>
        </section>

        <section class="section-block">
          <h2 class="section-title">考试记录</h2>
          <div v-if="examHistory.length === 0" class="card history-empty">
            暂无考试记录
          </div>
          <div v-else class="history-list">
            <button
              v-for="item in examHistory"
              :key="item.id"
              type="button"
              class="card history-item"
              :class="{ 'history-voided': item.voided }"
              @click="openExamRecord(item)"
            >
              <div class="history-main">
                <div class="history-title">
                  第 {{ item.attempt_no }} 次考试
                  <span v-if="item.voided" class="badge badge-muted">已作废</span>
                  <span v-else-if="item.passed === true" class="badge badge-success">及格</span>
                  <span v-else-if="item.passed === false" class="badge badge-danger">未及格</span>
                  <span v-else class="badge badge-warn">进行中</span>
                </div>
                <div class="history-sub">
                  {{ formatDateTime(item.submitted_at) }} · {{ submitReasonLabel(item.submit_reason) }}
                </div>
              </div>
              <div class="history-score">
                {{ item.score_pct !== null ? formatPct(item.score_pct) : '继续' }}
              </div>
            </button>
          </div>
        </section>
      </template>
    </main>

    <div v-if="course" class="sticky-bottom-bar">
      <div class="sticky-inner">
        <button
          type="button"
          class="btn btn-primary btn-block"
          data-testid="exam-action-btn"
          :disabled="!canStartExam || startingExam"
          @click="onClickExamAction"
        >
          {{ startingExam ? '正在进入考试…' : examButtonText }}
        </button>
      </div>
    </div>

    <div v-if="showExamModal && course" class="modal-backdrop" role="dialog" aria-modal="true">
      <div class="modal-card">
        <h3 class="modal-title">考前须知</h3>
        <div class="modal-body exam-notice-list">
          <p>
            本场考试共 <strong>{{ course.draw_count ?? '—' }}</strong> 题，时长
            <strong>{{ course.duration_min ?? '—' }}</strong> 分钟，及格线
            <strong>{{ course.pass_pct ?? '—' }}%</strong>。
          </p>
          <p>离开页面超过 5 秒记 1 次，满 3 次自动交卷。</p>
          <p>接电话也会计入，请提前安排。</p>
        </div>
        <div v-if="examStartError" class="alert alert-error">{{ examStartError }}</div>
        <div class="modal-actions">
          <button
            type="button"
            class="btn btn-secondary"
            :disabled="startingExam"
            @click="showExamModal = false"
          >
            暂不开考
          </button>
          <button
            type="button"
            class="btn btn-primary"
            :disabled="startingExam"
            @click="confirmStartExam"
          >
            {{ startingExam ? '开考中…' : '确认开始考试' }}
          </button>
        </div>
      </div>
    </div>
  </div>
</template>

<style scoped>
.course-detail-page {
  padding-bottom: 92px;
}

.retry-btn {
  margin-top: 10px;
}

.summary-card {
  display: flex;
  flex-direction: column;
  gap: 12px;
}

.summary-row {
  display: grid;
  grid-template-columns: repeat(3, 1fr);
  gap: 8px;
}

.summary-label {
  font-size: 12px;
  color: var(--text-muted);
}

.summary-value {
  margin-top: 2px;
  font-size: 17px;
  font-weight: 700;
  color: var(--text);
}

.summary-meta {
  padding-top: 10px;
  border-top: 1px solid #f1f5f9;
  font-size: 13px;
  color: var(--text-secondary);
}

.passed-note {
  color: var(--success);
  font-weight: 600;
}

.section-block {
  display: flex;
  flex-direction: column;
  gap: 10px;
}

.section-title {
  margin: 4px 0 0;
  font-size: 15px;
  font-weight: 700;
  color: var(--text-secondary);
}

.material-list {
  display: flex;
  flex-direction: column;
  gap: 10px;
}

.material-item {
  width: 100%;
  text-align: left;
  cursor: pointer;
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
  padding: 14px;
}

.material-item:active {
  border-color: var(--primary);
}

.material-relearn-highlight {
  border: 1.5px solid #f59e0b;
  background: #fffbeb;
}

.material-dimmed {
  opacity: 0.65;
}

.material-left {
  display: flex;
  align-items: flex-start;
  gap: 10px;
  min-width: 0;
}

.material-index {
  width: 26px;
  height: 26px;
  border-radius: 999px;
  background: var(--surface-muted);
  border: 1px solid var(--border);
  font-size: 12px;
  font-weight: 700;
  color: var(--text-secondary);
  display: flex;
  align-items: center;
  justify-content: center;
  flex-shrink: 0;
  margin-top: 1px;
}

.material-info {
  min-width: 0;
}

.material-title-row {
  display: flex;
  align-items: center;
  gap: 6px;
  flex-wrap: wrap;
}

.material-title {
  font-size: 15px;
  font-weight: 600;
  color: var(--text);
  word-break: break-word;
}

.type-pill {
  font-size: 11px;
  font-weight: 700;
  padding: 1px 6px;
  border-radius: 5px;
  flex-shrink: 0;
}

.pill-video {
  background: #dbeafe;
  color: #1d4ed8;
}

.pill-doc {
  background: #ede9fe;
  color: #6d28d9;
}

.material-sub {
  margin-top: 4px;
  font-size: 12px;
  color: var(--text-muted);
  display: flex;
  align-items: center;
  gap: 6px;
}

.material-status {
  flex-shrink: 0;
}

.history-empty {
  text-align: center;
  font-size: 13px;
  color: var(--text-muted);
}

.history-list {
  display: flex;
  flex-direction: column;
  gap: 8px;
}

.history-item {
  width: 100%;
  text-align: left;
  cursor: pointer;
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 10px;
  padding: 12px 14px;
}

.history-voided {
  opacity: 0.65;
  text-decoration: line-through;
}

.history-title {
  display: flex;
  align-items: center;
  gap: 6px;
  font-size: 14px;
  font-weight: 600;
}

.history-sub {
  margin-top: 3px;
  font-size: 12px;
  color: var(--text-muted);
}

.history-score {
  font-size: 17px;
  font-weight: 700;
  color: var(--text);
  flex-shrink: 0;
}

.sticky-bottom-bar {
  position: fixed;
  left: 0;
  right: 0;
  bottom: 0;
  z-index: 30;
  background: rgba(255, 255, 255, 0.96);
  border-top: 1px solid var(--border);
  backdrop-filter: blur(8px);
}

.sticky-inner {
  max-width: 520px;
  margin: 0 auto;
  padding: 12px 16px;
}

.exam-notice-list p {
  margin: 0 0 8px;
}

.exam-notice-list p:last-child {
  margin-bottom: 0;
}
</style>
