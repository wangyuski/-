<script setup lang="ts">
import { computed, onMounted, ref, watch } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import { ERROR_CODES, getErrorMessage, isApiError } from '../../shared/errors'
import { formatDateTime, formatPct } from '../../shared/format'
import { coachAuth } from '../state/auth'
import { fetchExamResult, startCourseExam } from './examApi'
import {
  formatKeysAsDisplayLabels,
  hasRevealedAnswer,
  optionDisplayLetter,
  questionTypeLabel,
  type ExamResultItem,
  type ExamResultResponse,
  type RelearnItem,
} from './types'

const route = useRoute()
const router = useRouter()

const examId = computed(() => Number(route.params.id))

const loading = ref(true)
const errorMessage = ref('')
const result = ref<ExamResultResponse | null>(null)
const retaking = ref(false)
const retakeError = ref('')

const headlineText = computed(() => {
  const r = result.value
  if (!r) return ''
  if (r.passed) {
    return `恭喜过关，得分 ${formatPct(r.score_pct)}`
  }
  return `未及格，得分 ${formatPct(r.score_pct)}，及格线 ${r.pass_pct}%`
})

const autoSubmitNotice = computed(() => {
  const r = result.value
  if (!r) return ''
  if (r.submit_reason === 'timeout') {
    return '时间到，已自动交卷'
  }
  if (r.submit_reason === 'switch') {
    return '离开页面满 3 次，已自动交卷'
  }
  return ''
})

const submitReasonText = computed(() => {
  const reason = result.value?.submit_reason
  if (reason === 'timeout') return '超时自动交卷'
  if (reason === 'switch') return '切屏自动交卷'
  return '主动交卷'
})

function isOptionAnswer(item: ExamResultItem, key: string): boolean {
  if (!hasRevealedAnswer(item)) return false
  return item.answer.includes(key)
}

function hasNonEmptyAnalysis(item: ExamResultItem): boolean {
  if (!hasRevealedAnswer(item)) return false
  return typeof item.analysis === 'string' && item.analysis.trim().length > 0
}

async function loadResult(): Promise<void> {
  if (!Number.isInteger(examId.value) || examId.value <= 0) {
    errorMessage.value = '考试结果地址无效'
    loading.value = false
    return
  }

  loading.value = true
  errorMessage.value = ''
  try {
    const data = await fetchExamResult(examId.value)
    result.value = data
    if (coachAuth.openExamId === data.id) {
      coachAuth.openExamId = null
    }
  } catch (err) {
    if (isApiError(err, ERROR_CODES.INVALID_STATE)) {
      await router.replace(`/exam/${examId.value}`)
      return
    }
    errorMessage.value = getErrorMessage(err)
  } finally {
    loading.value = false
  }
}

function openRelearnMaterial(item: RelearnItem): void {
  if (!result.value) return
  void router.push({
    path: `/materials/${item.material_id}`,
    query: { courseId: String(result.value.course_id) },
  })
}

function backToCourse(): void {
  if (result.value) {
    void router.push(`/courses/${result.value.course_id}`)
  } else {
    void router.push('/courses')
  }
}

async function handleRetake(): Promise<void> {
  if (!result.value || retaking.value) return
  retaking.value = true
  retakeError.value = ''
  try {
    const nextExam = await startCourseExam(result.value.course_id)
    await router.push(`/exam/${nextExam.id}`)
  } catch (err) {
    if (isApiError(err, ERROR_CODES.INVALID_STATE) && typeof err.details.open_exam_id === 'number') {
      await router.push(`/exam/${err.details.open_exam_id}`)
      return
    }
    retakeError.value = getErrorMessage(err)
  } finally {
    retaking.value = false
  }
}

watch(examId, (nextId, prevId) => {
  if (nextId !== prevId) {
    void loadResult()
  }
})

onMounted(() => {
  void loadResult()
})
</script>

<template>
  <div class="page-shell exam-result-page">
    <header class="topbar">
      <button type="button" class="topbar-back" @click="backToCourse">
        ← 返回课程
      </button>
      <h1 class="topbar-title">考试结果</h1>
      <span
        v-if="result"
        class="badge"
        :class="result.voided ? 'badge-muted' : result.passed ? 'badge-success' : 'badge-danger'"
        data-testid="result-status-badge"
      >
        {{ result.voided ? '已作废' : result.passed ? '已过关' : '未及格' }}
      </span>
    </header>

    <main class="page-body">
      <div v-if="errorMessage" class="alert alert-error" role="alert">
        <div>{{ errorMessage }}</div>
        <button type="button" class="btn btn-secondary retry-btn" @click="loadResult">
          重新加载
        </button>
      </div>

      <template v-if="loading">
        <div class="card">
          <div class="skeleton" style="height: 26px; width: 65%" />
          <div class="skeleton" style="height: 16px; width: 85%; margin-top: 12px" />
          <div class="skeleton" style="height: 16px; width: 50%; margin-top: 8px" />
        </div>
        <div v-for="n in 3" :key="n" class="card">
          <div class="skeleton" style="height: 18px; width: 80%" />
          <div class="skeleton" style="height: 14px; width: 55%; margin-top: 10px" />
        </div>
      </template>

      <template v-else-if="result">
        <section
          class="card hero-card"
          :class="result.passed ? 'hero-passed' : 'hero-failed'"
          data-testid="result-hero"
        >
          <div class="hero-headline" data-testid="result-headline">
            {{ headlineText }}
          </div>

          <div class="hero-metrics">
            <div class="metric-item">
              <span class="metric-label">答对题数</span>
              <strong class="metric-value">
                {{ result.correct_count }} / {{ result.total_count }}
              </strong>
            </div>
            <div class="metric-item">
              <span class="metric-label">卷面分值</span>
              <strong class="metric-value">
                {{ result.points }} / {{ result.full_points }} 分
              </strong>
            </div>
            <div class="metric-item">
              <span class="metric-label">切屏次数</span>
              <strong class="metric-value">{{ result.leave_count }} 次</strong>
            </div>
          </div>

          <div class="hero-meta">
            第 {{ result.attempt_no }} 次考试 · {{ submitReasonText }} ·
            {{ formatDateTime(result.submitted_at) }}
          </div>
        </section>

        <div
          v-if="autoSubmitNotice"
          class="alert alert-warn"
          role="status"
          data-testid="auto-submit-notice"
        >
          <div class="notice-title">{{ autoSubmitNotice }}</div>
          <div class="notice-sub">如属误判，请联系管理员</div>
        </div>

        <div v-if="result.voided" class="alert alert-info" role="status">
          本场考试已由管理员作废，不计入成绩。
        </div>

        <div v-if="retakeError" class="alert alert-error" role="alert">
          {{ retakeError }}
        </div>

        <!-- Required relearn list (pages.md §2.3, R-41) -->
        <section
          v-if="result.relearn.length > 0"
          class="card relearn-card"
          data-testid="relearn-section"
        >
          <div class="relearn-header">
            <h2 class="relearn-title">
              需要重学的资料（{{ result.relearn.length }} 份）
            </h2>
            <p class="relearn-sub">请先完成以下资料的重学，完成后可再次参加考试。</p>
          </div>

          <div class="relearn-list">
            <button
              v-for="item in result.relearn"
              :key="item.material_id"
              type="button"
              class="relearn-item-btn"
              :data-testid="`relearn-item-${item.material_id}`"
              @click="openRelearnMaterial(item)"
            >
              <div class="relearn-item-info">
                <div class="relearn-item-title">{{ item.title }}</div>
                <div class="relearn-item-cat">{{ item.category }}</div>
              </div>
              <div class="relearn-item-right">
                <span
                  class="badge"
                  :class="item.completed ? 'badge-success' : 'badge-danger'"
                >
                  {{ item.completed ? '已完成' : '去重学' }}
                </span>
                <span class="relearn-arrow">→</span>
              </div>
            </button>
          </div>
        </section>

        <!-- Per-question results (R-44 & T-20 #3: strictly driven by presence of item.answer) -->
        <section class="section-block" data-testid="result-items">
          <h2 class="section-title">逐题明细</h2>

          <article
            v-for="item in result.items"
            :key="item.seq"
            class="card review-card"
            :data-testid="`result-item-${item.seq}`"
          >
            <div class="review-header">
              <div class="review-meta">
                <span class="review-seq">第 {{ item.seq }} 题</span>
                <span class="badge badge-muted">{{ questionTypeLabel(item.type) }}</span>
              </div>
              <span
                class="badge"
                :class="item.correct ? 'badge-success' : 'badge-danger'"
              >
                {{ item.correct ? '回答正确' : '回答错误' }}
              </span>
            </div>

            <div class="review-stem">{{ item.stem }}</div>

            <div class="review-options">
              <div
                v-for="(opt, idx) in item.options"
                :key="opt.key"
                class="review-option"
                :class="{
                  'review-opt-chosen': item.chosen.includes(opt.key),
                  'review-opt-answer': isOptionAnswer(item, opt.key),
                }"
              >
                <span class="review-opt-letter">{{ optionDisplayLetter(idx) }}.</span>
                <span class="review-opt-text">{{ opt.text }}</span>
                <span v-if="item.chosen.includes(opt.key)" class="review-opt-tag tag-chosen">
                  已选
                </span>
              </div>
            </div>

            <div class="review-footer">
              <div class="review-chosen-row">
                你的作答：<strong>{{ formatKeysAsDisplayLabels(item.options, item.chosen) }}</strong>
              </div>

              <!-- Strictly render answer & analysis ONLY when API item includes `answer` -->
              <template v-if="hasRevealedAnswer(item)">
                <div class="review-answer-row" data-testid="revealed-answer">
                  正确答案：<strong>{{ formatKeysAsDisplayLabels(item.options, item.answer) }}</strong>
                </div>
                <div
                  v-if="hasNonEmptyAnalysis(item)"
                  class="review-analysis-row"
                  data-testid="revealed-analysis"
                >
                  解析：{{ item.analysis }}
                </div>
              </template>
            </div>
          </article>
        </section>
      </template>
    </main>

    <div v-if="result" class="sticky-bottom-bar">
      <div class="sticky-inner actions-row">
        <button
          type="button"
          class="btn"
          :class="result.passed ? 'btn-secondary' : 'btn-primary btn-block'"
          data-testid="result-back-course-btn"
          @click="backToCourse"
        >
          返回课程
        </button>
        <button
          v-if="result.passed"
          type="button"
          class="btn btn-primary"
          data-testid="result-retake-btn"
          :disabled="retaking"
          @click="handleRetake"
        >
          {{ retaking ? '开考中…' : '再考一次' }}
        </button>
      </div>
    </div>
  </div>
</template>

<style scoped>
.exam-result-page {
  padding-bottom: 92px;
}

.retry-btn {
  margin-top: 10px;
}

.hero-card {
  display: flex;
  flex-direction: column;
  gap: 14px;
}

.hero-passed {
  border-color: #86efac;
  background: linear-gradient(180deg, #f0fdf4 0%, #ffffff 70%);
}

.hero-failed {
  border-color: #fecaca;
  background: linear-gradient(180deg, #fef2f2 0%, #ffffff 70%);
}

.hero-headline {
  font-size: 20px;
  font-weight: 800;
  line-height: 1.4;
}

.hero-passed .hero-headline {
  color: var(--success);
}

.hero-failed .hero-headline {
  color: var(--danger);
}

.hero-metrics {
  display: grid;
  grid-template-columns: repeat(3, 1fr);
  gap: 8px;
}

.metric-item {
  display: flex;
  flex-direction: column;
  gap: 2px;
}

.metric-label {
  font-size: 12px;
  color: var(--text-muted);
}

.metric-value {
  font-size: 15px;
  font-weight: 700;
  color: var(--text);
}

.hero-meta {
  padding-top: 10px;
  border-top: 1px solid #f1f5f9;
  font-size: 12px;
  color: var(--text-muted);
}

.notice-title {
  font-weight: 700;
}

.notice-sub {
  margin-top: 2px;
  font-size: 13px;
}

.relearn-card {
  border: 1.5px solid #f59e0b;
  background: #fffbeb;
  display: flex;
  flex-direction: column;
  gap: 12px;
}

.relearn-title {
  margin: 0;
  font-size: 16px;
  font-weight: 700;
  color: #92400e;
}

.relearn-sub {
  margin: 4px 0 0;
  font-size: 13px;
  color: var(--warn);
}

.relearn-list {
  display: flex;
  flex-direction: column;
  gap: 8px;
}

.relearn-item-btn {
  width: 100%;
  padding: 12px 14px;
  border-radius: 10px;
  border: 1px solid #fde68a;
  background: #ffffff;
  text-align: left;
  cursor: pointer;
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 10px;
}

.relearn-item-btn:active {
  background: #fef3c7;
}

.relearn-item-info {
  min-width: 0;
}

.relearn-item-title {
  font-size: 15px;
  font-weight: 600;
  color: var(--text);
  word-break: break-word;
}

.relearn-item-cat {
  margin-top: 2px;
  font-size: 12px;
  color: var(--text-muted);
}

.relearn-item-right {
  display: flex;
  align-items: center;
  gap: 6px;
  flex-shrink: 0;
}

.relearn-arrow {
  color: var(--text-muted);
  font-weight: 700;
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

.review-card {
  display: flex;
  flex-direction: column;
  gap: 10px;
}

.review-header {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
}

.review-meta {
  display: flex;
  align-items: center;
  gap: 6px;
}

.review-seq {
  font-size: 14px;
  font-weight: 700;
  color: var(--text);
}

.review-stem {
  font-size: 15px;
  font-weight: 600;
  line-height: 1.55;
  color: var(--text);
  word-break: break-word;
}

.review-options {
  display: flex;
  flex-direction: column;
  gap: 6px;
}

.review-option {
  display: flex;
  align-items: flex-start;
  gap: 6px;
  padding: 8px 10px;
  border-radius: 8px;
  background: var(--surface-muted);
  border: 1px solid transparent;
  font-size: 14px;
  color: var(--text-secondary);
}

.review-opt-chosen {
  border-color: #93c5fd;
  background: #eff6ff;
  color: var(--text);
}

.review-opt-answer {
  border-color: #86efac;
  background: #f0fdf4;
  color: var(--success);
}

.review-opt-letter {
  font-weight: 700;
  flex-shrink: 0;
}

.review-opt-text {
  flex: 1;
  word-break: break-word;
}

.review-opt-tag {
  font-size: 11px;
  font-weight: 700;
  padding: 1px 6px;
  border-radius: 999px;
  flex-shrink: 0;
}

.tag-chosen {
  background: var(--primary-soft);
  color: var(--primary);
}

.review-footer {
  padding-top: 8px;
  border-top: 1px solid #f1f5f9;
  display: flex;
  flex-direction: column;
  gap: 6px;
  font-size: 13px;
}

.review-chosen-row {
  color: var(--text-secondary);
}

.review-answer-row {
  color: var(--success);
}

.review-analysis-row {
  color: var(--text-secondary);
  background: var(--surface-muted);
  padding: 8px 10px;
  border-radius: 8px;
  line-height: 1.55;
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

.actions-row {
  display: flex;
  gap: 10px;
}

.actions-row > .btn {
  flex: 1;
}
</style>
