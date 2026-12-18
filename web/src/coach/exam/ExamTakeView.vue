<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import { onBeforeRouteLeave, useRoute, useRouter } from 'vue-router'
import { ERROR_CODES, getErrorMessage, isApiError } from '../../shared/errors'
import { formatDuration } from '../../shared/format'
import { coachAuth } from '../state/auth'
import { fetchActiveExam, postExamEvent, saveExamItem, submitExam } from './examApi'
import {
  optionDisplayLetter,
  questionTypeLabel,
  type ExamActiveItem,
  type ExamActiveResponse,
  type ItemSaveStatus,
} from './types'

const RETRY_INTERVAL_MS = 1500
const TICK_INTERVAL_MS = 250

const route = useRoute()
const router = useRouter()

const examId = computed(() => Number(route.params.id))

const loading = ref(true)
const errorMessage = ref('')
const exam = ref<ExamActiveResponse | null>(null)
const currentIndex = ref(0)

// Server-calibrated countdown state
const remainingSec = ref(0)
let deadlineMs = 0
let remainingMsAtSync = 0
let monoAtSync = 0

// Leave tracking state (R-36, R-37)
const leaveCount = ref(0)
const leaveAlertMessage = ref('')
let hasSentLeave = false
let pendingLeavePromise: Promise<void> | null = null

// Per-item save status & deduplicated in-memory save queue (R-34, T-20 #2)
const itemSaveStatus = ref<Record<number, ItemSaveStatus>>({})
const pendingSeqList = ref<number[]>([])
const latestDesiredBySeq = new Map<number, string[]>()
let flushingPromise: Promise<void> | null = null
let hadNetworkFailure = false

// Submission & lifecycle flags
const examClosed = ref(false)
const showSubmitModal = ref(false)
const submitting = ref(false)
const submitError = ref('')
const autoSubmitting = ref(false)

// Non-trapping leave confirmation modal (T-20: prompt before leaving, never trap)
const showLeaveModal = ref(false)
let leaveConfirmResolver: ((allow: boolean) => void) | null = null

let tickTimer: number | null = null
let retryTimer: number | null = null
let disposed = false

const items = computed<ExamActiveItem[]>(() => exam.value?.items ?? [])

const currentItem = computed<ExamActiveItem | null>(() => {
  if (items.value.length === 0) return null
  const idx = Math.min(Math.max(0, currentIndex.value), items.value.length - 1)
  return items.value[idx] ?? null
})

const answeredCount = computed(() =>
  items.value.reduce((acc, item) => acc + (item.chosen.length > 0 ? 1 : 0), 0),
)

const unansweredCount = computed(() => Math.max(0, items.value.length - answeredCount.value))

const pendingCount = computed(() => pendingSeqList.value.length)

const isSavingAny = computed(() =>
  Object.values(itemSaveStatus.value).some((status) => status === 'saving'),
)

const isCountdownUrgent = computed(() => remainingSec.value > 0 && remainingSec.value <= 120)

const currentItemSaveStatus = computed<ItemSaveStatus>(() => {
  const item = currentItem.value
  if (!item) return 'idle'
  return itemSaveStatus.value[item.seq] ?? 'idle'
})

const globalSyncText = computed(() => {
  if (pendingCount.value > 0) {
    return `等待网络恢复后自动保存（${pendingCount.value} 题未同步）`
  }
  if (isSavingAny.value) {
    return '保存中…'
  }
  if (answeredCount.value > 0) {
    return '已保存'
  }
  return '作答实时保存'
})

const globalSyncClass = computed(() => {
  if (pendingCount.value > 0) return 'sync-pending'
  if (isSavingAny.value) return 'sync-saving'
  return 'sync-saved'
})

function arraysEqual(a: readonly string[], b: readonly string[]): boolean {
  if (a.length !== b.length) return false
  for (let i = 0; i < a.length; i++) {
    if (a[i] !== b[i]) return false
  }
  return true
}

function calibrateClockFromExact(serverNowMs: number, examDeadlineMs: number): void {
  deadlineMs = examDeadlineMs
  remainingMsAtSync = Math.max(0, examDeadlineMs - serverNowMs)
  monoAtSync = performance.now()
  updateRemainingDisplay()
}

function recalibrateAfterSave(serverTimeMs: number | null, exact: boolean): void {
  if (serverTimeMs === null || deadlineMs <= 0) return
  const candidateRemainingMs = Math.max(0, deadlineMs - serverTimeMs)
  const currentRemainingMs = Math.max(0, remainingMsAtSync - (performance.now() - monoAtSync))
  if (exact || Math.abs(candidateRemainingMs - currentRemainingMs) > 1000) {
    remainingMsAtSync = candidateRemainingMs
    monoAtSync = performance.now()
    updateRemainingDisplay()
  }
}

function updateRemainingDisplay(): void {
  if (!exam.value || examClosed.value) return
  const elapsedMs = Math.max(0, performance.now() - monoAtSync)
  const leftMs = Math.max(0, remainingMsAtSync - elapsedMs)
  remainingSec.value = Math.max(0, Math.ceil(leftMs / 1000))
  if (leftMs <= 0) {
    triggerAutoSubmitOnTimeout()
  }
}

function clearTimers(): void {
  if (tickTimer !== null) {
    window.clearInterval(tickTimer)
    tickTimer = null
  }
  if (retryTimer !== null) {
    window.clearInterval(retryTimer)
    retryTimer = null
  }
}

function startCountdownTimer(): void {
  if (tickTimer !== null) {
    window.clearInterval(tickTimer)
  }
  tickTimer = window.setInterval(() => {
    updateRemainingDisplay()
  }, TICK_INTERVAL_MS)
}

function ensureRetryTimer(): void {
  if (retryTimer !== null || examClosed.value || disposed) return
  retryTimer = window.setInterval(() => {
    if (disposed || examClosed.value) {
      stopRetryTimer()
      return
    }
    if (pendingSeqList.value.length > 0) {
      void flushQueue()
    } else if (remainingSec.value <= 0 && !autoSubmitting.value) {
      triggerAutoSubmitOnTimeout()
    } else {
      stopRetryTimer()
    }
  }, RETRY_INTERVAL_MS)
}

function stopRetryTimer(): void {
  if (retryTimer !== null) {
    window.clearInterval(retryTimer)
    retryTimer = null
  }
}

function clearPendingQueue(): void {
  pendingSeqList.value = []
  latestDesiredBySeq.clear()
  stopRetryTimer()
}

async function goToResult(): Promise<void> {
  if (examClosed.value) return
  examClosed.value = true
  clearTimers()
  clearPendingQueue()
  if (leaveConfirmResolver) {
    leaveConfirmResolver(true)
    leaveConfirmResolver = null
    showLeaveModal.value = false
  }
  if (coachAuth.openExamId === examId.value) {
    coachAuth.openExamId = null
  }
  await router.replace(`/exam/${examId.value}/result`)
}

function applyExamPayload(data: ExamActiveResponse, preservePending: boolean): void {
  const nextStatus: Record<number, ItemSaveStatus> = {}
  const mergedItems: ExamActiveItem[] = data.items.map((srvItem) => {
    if (preservePending && latestDesiredBySeq.has(srvItem.seq)) {
      const pendingChosen = [...(latestDesiredBySeq.get(srvItem.seq) ?? [])]
      nextStatus[srvItem.seq] = itemSaveStatus.value[srvItem.seq] ?? 'pending'
      return {
        ...srvItem,
        chosen: pendingChosen,
      }
    }
    const existingStatus = itemSaveStatus.value[srvItem.seq]
    if (srvItem.chosen.length > 0) {
      nextStatus[srvItem.seq] = 'saved'
    } else if (existingStatus === 'saved') {
      nextStatus[srvItem.seq] = 'saved'
    } else {
      nextStatus[srvItem.seq] = 'idle'
    }
    return {
      ...srvItem,
      chosen: [...srvItem.chosen],
    }
  })

  exam.value = {
    ...data,
    items: mergedItems,
  }
  itemSaveStatus.value = nextStatus
  leaveCount.value = data.leave_count
  if (data.leave_count > 0 && !leaveAlertMessage.value) {
    leaveAlertMessage.value = `已离开 ${data.leave_count} 次，满 3 次将自动交卷`
  }

  const parsedServerNow = Date.parse(data.server_now)
  const parsedDeadline = Date.parse(data.deadline_at)
  if (!Number.isNaN(parsedServerNow) && !Number.isNaN(parsedDeadline)) {
    calibrateClockFromExact(parsedServerNow, parsedDeadline)
  }

  coachAuth.openExamId = data.id
}

async function loadExam(): Promise<void> {
  if (!Number.isInteger(examId.value) || examId.value <= 0) {
    errorMessage.value = '考试地址无效'
    loading.value = false
    return
  }

  loading.value = true
  errorMessage.value = ''
  try {
    const data = await fetchActiveExam(examId.value)
    if (disposed) return
    applyExamPayload(data, false)
    currentIndex.value = 0
    startCountdownTimer()
  } catch (err) {
    if (disposed) return
    if (isApiError(err, ERROR_CODES.EXAM_CLOSED)) {
      await goToResult()
      return
    }
    errorMessage.value = getErrorMessage(err)
  } finally {
    loading.value = false
  }
}

function enqueueSave(seq: number, chosen: string[]): void {
  const snapshot = [...chosen]
  latestDesiredBySeq.set(seq, snapshot)
  if (!pendingSeqList.value.includes(seq)) {
    pendingSeqList.value = [...pendingSeqList.value, seq]
  }
  const offline = typeof navigator !== 'undefined' && navigator.onLine === false
  itemSaveStatus.value = {
    ...itemSaveStatus.value,
    [seq]: offline ? 'pending' : 'saving',
  }
  void flushQueue()
}

function removeFromQueue(seq: number): void {
  pendingSeqList.value = pendingSeqList.value.filter((s) => s !== seq)
  latestDesiredBySeq.delete(seq)
}

async function runFlushLoop(): Promise<void> {
  while (pendingSeqList.value.length > 0 && !examClosed.value && !disposed) {
    const seq = pendingSeqList.value[0]
    if (seq === undefined) break

    const desired = latestDesiredBySeq.get(seq)
    if (desired === undefined) {
      removeFromQueue(seq)
      continue
    }

    const payloadChosen = [...desired]
    itemSaveStatus.value = {
      ...itemSaveStatus.value,
      [seq]: 'saving',
    }

    try {
      const saveRes = await saveExamItem(examId.value, seq, payloadChosen)
      if (disposed || examClosed.value) return

      recalibrateAfterSave(saveRes.serverTimeMs, saveRes.exactServerTime)

      const latestAfter = latestDesiredBySeq.get(seq)
      if (!latestAfter || arraysEqual(latestAfter, payloadChosen)) {
        removeFromQueue(seq)
        itemSaveStatus.value = {
          ...itemSaveStatus.value,
          [seq]: 'saved',
        }
      }
      // If user clicked again while in flight, latestAfter differs -> loop immediately sends newest.
    } catch (err) {
      if (disposed || examClosed.value) return

      if (isApiError(err, ERROR_CODES.EXAM_CLOSED)) {
        await goToResult()
        return
      }

      if (
        isApiError(err, ERROR_CODES.AUTH_REQUIRED) ||
        isApiError(err, ERROR_CODES.SESSION_REPLACED) ||
        isApiError(err, ERROR_CODES.PIN_CHANGE_REQUIRED)
      ) {
        return
      }

      const isTransient =
        isApiError(err, ERROR_CODES.NETWORK_ERROR) ||
        (isApiError(err) && (err.status === 0 || err.status >= 500))

      if (isTransient) {
        hadNetworkFailure = true
        const updated: Record<number, ItemSaveStatus> = { ...itemSaveStatus.value }
        for (const pendingSeq of pendingSeqList.value) {
          updated[pendingSeq] = 'pending'
        }
        itemSaveStatus.value = updated
        ensureRetryTimer()
        return
      }

      // Non-retryable 4xx (e.g. validation error): unblock remaining items and surface message.
      removeFromQueue(seq)
      itemSaveStatus.value = {
        ...itemSaveStatus.value,
        [seq]: 'pending',
      }
      errorMessage.value = getErrorMessage(err)
    }
  }

  if (pendingSeqList.value.length === 0) {
    stopRetryTimer()
    if (hadNetworkFailure && !examClosed.value && !disposed) {
      hadNetworkFailure = false
      void syncAfterReconnect()
    }
  }
}

async function flushQueue(): Promise<void> {
  if (examClosed.value || disposed) return
  if (flushingPromise) {
    await flushingPromise
    if (pendingSeqList.value.length === 0 || examClosed.value || disposed) {
      return
    }
  }
  const p = runFlushLoop().finally(() => {
    if (flushingPromise === p) {
      flushingPromise = null
    }
  })
  flushingPromise = p
  await p
}

async function syncAfterReconnect(): Promise<void> {
  if (!exam.value || examClosed.value || disposed) return
  try {
    const eventRes = await postExamEvent(exam.value.id, 'reconnect')
    if (disposed || examClosed.value) return
    leaveCount.value = eventRes.leave_count
    if (eventRes.closed) {
      await goToResult()
      return
    }
    const refreshed = await fetchActiveExam(exam.value.id)
    if (disposed || examClosed.value) return
    applyExamPayload(refreshed, true)
  } catch (err) {
    if (isApiError(err, ERROR_CODES.EXAM_CLOSED)) {
      await goToResult()
    }
  }
}

async function handleOnline(): Promise<void> {
  if (disposed || examClosed.value || !exam.value) return
  const hadPending = pendingSeqList.value.length > 0
  if (hadPending) {
    await flushQueue()
    // If the first attempt raced with the browser coming online, retry once more if still queued.
    if (pendingSeqList.value.length > 0 && !examClosed.value && !disposed) {
      await flushQueue()
    }
  }
  if (!examClosed.value && !disposed && pendingSeqList.value.length === 0) {
    await syncAfterReconnect()
  }
  if (remainingSec.value <= 0 && !examClosed.value && !disposed) {
    triggerAutoSubmitOnTimeout()
  }
}

function handleOffline(): void {
  if (disposed || examClosed.value) return
  hadNetworkFailure = true
  if (pendingSeqList.value.length > 0) {
    const updated: Record<number, ItemSaveStatus> = { ...itemSaveStatus.value }
    for (const seq of pendingSeqList.value) {
      updated[seq] = 'pending'
    }
    itemSaveStatus.value = updated
    ensureRetryTimer()
  }
}

function selectOption(item: ExamActiveItem, optionKey: string): void {
  if (examClosed.value || autoSubmitting.value) return

  let nextChosen: string[]
  if (item.type === 'multiple') {
    const exists = item.chosen.includes(optionKey)
    nextChosen = exists
      ? item.chosen.filter((k) => k !== optionKey)
      : [...item.chosen, optionKey].sort()
  } else {
    nextChosen = [optionKey]
  }

  item.chosen = nextChosen
  enqueueSave(item.seq, nextChosen)
}

function goPrev(): void {
  if (currentIndex.value > 0) {
    currentIndex.value -= 1
  }
}

function goNext(): void {
  if (currentIndex.value < items.value.length - 1) {
    currentIndex.value += 1
  }
}

function jumpToQuestion(index: number): void {
  if (index >= 0 && index < items.value.length) {
    currentIndex.value = index
  }
}

async function onVisibilityChange(): Promise<void> {
  if (disposed || examClosed.value || !exam.value || loading.value) return
  const isHidden = document.hidden || document.visibilityState === 'hidden'

  if (isHidden) {
    if (hasSentLeave) return
    hasSentLeave = true
    const currentExamId = exam.value.id
    const p = postExamEvent(currentExamId, 'leave', true)
      .then((res) => {
        if (disposed || examClosed.value) return
        leaveCount.value = res.leave_count
        if (res.closed) {
          void goToResult()
        }
      })
      .catch((err) => {
        if (isApiError(err, ERROR_CODES.EXAM_CLOSED)) {
          void goToResult()
        }
      })
      .finally(() => {
        if (pendingLeavePromise === p) {
          pendingLeavePromise = null
        }
      })
    pendingLeavePromise = p
  } else {
    if (!hasSentLeave) return
    hasSentLeave = false
    if (pendingLeavePromise) {
      await pendingLeavePromise
    }
    if (disposed || examClosed.value || !exam.value) return
    const prevLeaveCount = leaveCount.value
    try {
      const res = await postExamEvent(exam.value.id, 'return')
      if (disposed || examClosed.value) return
      leaveCount.value = res.leave_count
      if (res.closed) {
        await goToResult()
        return
      }
      if (res.leave_count > prevLeaveCount) {
        leaveAlertMessage.value = `已离开 ${res.leave_count} 次，满 3 次将自动交卷`
      }
    } catch (err) {
      if (isApiError(err, ERROR_CODES.EXAM_CLOSED)) {
        await goToResult()
      }
    }
  }
}

function openSubmitModal(): void {
  if (examClosed.value || submitting.value) return
  submitError.value = ''
  showSubmitModal.value = true
}

async function confirmSubmitExam(): Promise<void> {
  if (!exam.value || examClosed.value || submitting.value) return
  submitting.value = true
  submitError.value = ''
  try {
    if (pendingSeqList.value.length > 0) {
      await flushQueue()
    }
    if (examClosed.value) return
    if (pendingSeqList.value.length > 0) {
      submitError.value = `当前网络未恢复，仍有 ${pendingSeqList.value.length} 题未同步，请联网后再交卷`
      return
    }
    await submitExam(exam.value.id)
    showSubmitModal.value = false
    await goToResult()
  } catch (err) {
    if (isApiError(err, ERROR_CODES.EXAM_CLOSED)) {
      showSubmitModal.value = false
      await goToResult()
      return
    }
    submitError.value = getErrorMessage(err)
  } finally {
    submitting.value = false
  }
}

function triggerAutoSubmitOnTimeout(): void {
  if (examClosed.value || autoSubmitting.value || !exam.value) return
  autoSubmitting.value = true
  void (async () => {
    if (!exam.value || examClosed.value) return
    try {
      await submitExam(exam.value.id)
      await goToResult()
    } catch (err) {
      if (isApiError(err, ERROR_CODES.EXAM_CLOSED)) {
        await goToResult()
        return
      }
      autoSubmitting.value = false
      ensureRetryTimer()
    }
  })()
}

function requestLeaveExam(): void {
  if (exam.value) {
    void router.push(`/courses/${exam.value.course_id}`)
  } else {
    void router.push('/courses')
  }
}

function resolveLeaveDecision(allow: boolean): void {
  showLeaveModal.value = false
  const resolver = leaveConfirmResolver
  leaveConfirmResolver = null
  resolver?.(allow)
}

onBeforeRouteLeave((to) => {
  if (examClosed.value || !exam.value || loading.value) {
    return true
  }
  if (
    to.path === `/exam/${examId.value}/result` ||
    to.path === `/exams/${examId.value}/result` ||
    to.path === '/login' ||
    to.path === '/pin'
  ) {
    return true
  }
  showLeaveModal.value = true
  return new Promise<boolean>((resolve) => {
    leaveConfirmResolver = resolve
  })
})

watch(examId, (nextId, prevId) => {
  if (nextId !== prevId) {
    examClosed.value = false
    autoSubmitting.value = false
    hasSentLeave = false
    leaveAlertMessage.value = ''
    clearTimers()
    clearPendingQueue()
    void loadExam()
  }
})

onMounted(() => {
  document.addEventListener('visibilitychange', onVisibilityChange)
  window.addEventListener('online', handleOnline)
  window.addEventListener('offline', handleOffline)
  void loadExam()
})

onBeforeUnmount(() => {
  disposed = true
  clearTimers()
  document.removeEventListener('visibilitychange', onVisibilityChange)
  window.removeEventListener('online', handleOnline)
  window.removeEventListener('offline', handleOffline)
  if (leaveConfirmResolver) {
    leaveConfirmResolver(false)
    leaveConfirmResolver = null
  }
})
</script>

<template>
  <div class="page-shell exam-take-page">
    <header class="topbar exam-topbar">
      <button
        type="button"
        class="topbar-back"
        data-testid="exam-leave-btn"
        @click="requestLeaveExam"
      >
        ← 离开
      </button>

      <div
        v-if="exam"
        class="countdown-pill"
        :class="{ 'countdown-urgent': isCountdownUrgent }"
        data-testid="exam-countdown"
      >
        剩余 {{ formatDuration(remainingSec) }}
      </div>
      <h1 v-else class="topbar-title">在线考试</h1>

      <button
        v-if="exam"
        type="button"
        class="btn btn-primary topbar-submit-btn"
        data-testid="exam-submit-btn"
        :disabled="submitting || autoSubmitting"
        @click="openSubmitModal"
      >
        交卷
      </button>
    </header>

    <main class="page-body">
      <div v-if="errorMessage" class="alert alert-error" role="alert">
        <div>{{ errorMessage }}</div>
        <button
          v-if="!exam"
          type="button"
          class="btn btn-secondary retry-btn"
          @click="loadExam"
        >
          重新加载
        </button>
      </div>

      <template v-if="loading">
        <div class="card">
          <div class="skeleton" style="height: 20px; width: 60%" />
          <div class="skeleton" style="height: 16px; width: 92%; margin-top: 14px" />
          <div class="skeleton" style="height: 48px; width: 100%; margin-top: 16px" />
          <div class="skeleton" style="height: 48px; width: 100%; margin-top: 10px" />
        </div>
      </template>

      <template v-else-if="exam && currentItem">
        <section class="card status-strip">
          <div class="status-top-row">
            <div class="course-title-text">
              {{ exam.course_name }} · 第 {{ exam.attempt_no }} 次
            </div>
            <div class="status-badges">
              <span class="badge badge-primary" data-testid="exam-progress">
                已答 {{ answeredCount }} / {{ items.length }}
              </span>
              <span
                class="badge"
                :class="leaveCount > 0 ? 'badge-danger' : 'badge-muted'"
                data-testid="exam-leave-count"
              >
                切屏 {{ leaveCount }} / 3
              </span>
            </div>
          </div>

          <div
            class="sync-row"
            :class="globalSyncClass"
            role="status"
            data-testid="exam-sync-status"
          >
            <span class="sync-dot" />
            <span>{{ globalSyncText }}</span>
          </div>
        </section>

        <div
          v-if="leaveAlertMessage"
          class="alert alert-warn"
          role="alert"
          data-testid="exam-leave-warning"
        >
          {{ leaveAlertMessage }}
        </div>

        <div v-if="autoSubmitting" class="alert alert-info" role="status">
          考试时间已到，正在自动交卷…
        </div>

        <section class="card question-card" data-testid="exam-question-card">
          <div class="question-header">
            <div class="question-meta">
              <span class="question-seq" data-testid="exam-question-seq">
                第 {{ currentItem.seq }} / {{ items.length }} 题
              </span>
              <span
                class="badge"
                :class="currentItem.type === 'multiple' ? 'badge-warn' : 'badge-primary'"
                data-testid="exam-question-type"
              >
                {{ questionTypeLabel(currentItem.type) }}
              </span>
            </div>

            <span
              v-if="currentItemSaveStatus !== 'idle'"
              class="item-save-pill"
              :class="`save-${currentItemSaveStatus}`"
              data-testid="item-save-status"
            >
              <template v-if="currentItemSaveStatus === 'saved'">已保存</template>
              <template v-else-if="currentItemSaveStatus === 'saving'">保存中…</template>
              <template v-else>保存失败，重试中</template>
            </span>
          </div>

          <h2 class="question-stem" data-testid="exam-question-stem">
            {{ currentItem.stem }}
          </h2>

          <p v-if="currentItem.type === 'multiple'" class="multi-hint">
            多选题：可选择多个选项，全部选对才得分
          </p>

          <div
            class="options-list"
            :role="currentItem.type === 'multiple' ? 'group' : 'radiogroup'"
          >
            <button
              v-for="(opt, idx) in currentItem.options"
              :key="opt.key"
              type="button"
              class="option-card"
              :class="{ 'option-selected': currentItem.chosen.includes(opt.key) }"
              :data-testid="`exam-option-${idx}`"
              :data-option-key="opt.key"
              :aria-pressed="currentItem.chosen.includes(opt.key)"
              @click="selectOption(currentItem, opt.key)"
            >
              <span
                class="option-indicator"
                :class="[
                  currentItem.type === 'multiple' ? 'indicator-checkbox' : 'indicator-radio',
                  { 'indicator-checked': currentItem.chosen.includes(opt.key) },
                ]"
              >
                {{ optionDisplayLetter(idx) }}
              </span>
              <span class="option-text">{{ opt.text }}</span>
            </button>
          </div>
        </section>

        <div class="nav-buttons-row">
          <button
            type="button"
            class="btn btn-secondary nav-btn"
            data-testid="exam-prev-btn"
            :disabled="currentIndex === 0"
            @click="goPrev"
          >
            上一题
          </button>
          <button
            v-if="currentIndex < items.length - 1"
            type="button"
            class="btn btn-primary nav-btn"
            data-testid="exam-next-btn"
            @click="goNext"
          >
            下一题
          </button>
          <button
            v-else
            type="button"
            class="btn btn-primary nav-btn"
            data-testid="exam-finish-btn"
            :disabled="submitting || autoSubmitting"
            @click="openSubmitModal"
          >
            交卷
          </button>
        </div>

        <section class="card sheet-card" data-testid="exam-answer-sheet">
          <div class="sheet-header">
            <h3 class="sheet-title">答题卡</h3>
            <div class="sheet-legend">
              <span class="legend-item"><i class="legend-dot dot-answered" />已答</span>
              <span class="legend-item"><i class="legend-dot dot-pending" />待同步</span>
              <span class="legend-item"><i class="legend-dot dot-empty" />未答</span>
            </div>
          </div>

          <div class="sheet-grid">
            <button
              v-for="(q, idx) in items"
              :key="q.seq"
              type="button"
              class="sheet-cell"
              :class="{
                'cell-current': idx === currentIndex,
                'cell-pending': itemSaveStatus[q.seq] === 'pending',
                'cell-answered': q.chosen.length > 0 && itemSaveStatus[q.seq] !== 'pending',
              }"
              :data-testid="`sheet-item-${q.seq}`"
              @click="jumpToQuestion(idx)"
            >
              {{ q.seq }}
            </button>
          </div>
        </section>
      </template>
    </main>

    <!-- Submit confirmation modal -->
    <div
      v-if="showSubmitModal && exam"
      class="modal-backdrop"
      role="dialog"
      aria-modal="true"
      data-testid="submit-confirm-modal"
    >
      <div class="modal-card">
        <h3 class="modal-title">确认交卷</h3>
        <div class="modal-body">
          <p v-if="unansweredCount > 0" class="modal-emphasis">
            还有 {{ unansweredCount }} 题未作答，确定交卷吗？
          </p>
          <p v-else>
            全部 {{ items.length }} 题已作答，确定交卷吗？
          </p>
          <p v-if="pendingCount > 0" class="modal-sub-warn">
            当前有 {{ pendingCount }} 题尚未同步，交卷前将先自动补交。
          </p>
        </div>
        <div v-if="submitError" class="alert alert-error" role="alert">
          {{ submitError }}
        </div>
        <div class="modal-actions">
          <button
            type="button"
            class="btn btn-secondary"
            :disabled="submitting"
            @click="showSubmitModal = false"
          >
            继续作答
          </button>
          <button
            type="button"
            class="btn btn-primary"
            data-testid="confirm-submit-btn"
            :disabled="submitting"
            @click="confirmSubmitExam"
          >
            {{ submitting ? '正在交卷…' : '确认交卷' }}
          </button>
        </div>
      </div>
    </div>

    <!-- Non-trapping leave warning modal -->
    <div
      v-if="showLeaveModal"
      class="modal-backdrop"
      role="dialog"
      aria-modal="true"
      data-testid="leave-confirm-modal"
    >
      <div class="modal-card">
        <h3 class="modal-title">确定离开考试页吗？</h3>
        <p class="modal-body">
          考试进行中，离开页面不会暂停计时。离开后可从课程页再次进入继续作答，确定离开吗？
        </p>
        <div class="modal-actions">
          <button
            type="button"
            class="btn btn-secondary"
            data-testid="leave-cancel-btn"
            @click="resolveLeaveDecision(false)"
          >
            继续作答
          </button>
          <button
            type="button"
            class="btn btn-danger-outline"
            data-testid="leave-confirm-btn"
            @click="resolveLeaveDecision(true)"
          >
            确认离开
          </button>
        </div>
      </div>
    </div>
  </div>
</template>

<style scoped>
.exam-take-page {
  padding-bottom: 36px;
}

.exam-topbar {
  gap: 8px;
}

.countdown-pill {
  padding: 6px 12px;
  border-radius: 999px;
  background: var(--primary-soft);
  color: var(--primary);
  font-size: 14px;
  font-weight: 700;
  font-variant-numeric: tabular-nums;
  white-space: nowrap;
}

.countdown-urgent {
  background: var(--danger-soft);
  color: var(--danger);
}

.topbar-submit-btn {
  min-height: 36px;
  padding: 6px 14px;
  font-size: 14px;
  flex-shrink: 0;
}

.retry-btn {
  margin-top: 10px;
}

.status-strip {
  padding: 12px 14px;
  display: flex;
  flex-direction: column;
  gap: 8px;
}

.status-top-row {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
  flex-wrap: wrap;
}

.course-title-text {
  font-size: 13px;
  font-weight: 600;
  color: var(--text-secondary);
}

.status-badges {
  display: flex;
  align-items: center;
  gap: 6px;
}

.sync-row {
  display: flex;
  align-items: center;
  gap: 6px;
  font-size: 12px;
  font-weight: 600;
}

.sync-dot {
  width: 8px;
  height: 8px;
  border-radius: 999px;
  flex-shrink: 0;
}

.sync-saved {
  color: var(--success);
}

.sync-saved .sync-dot {
  background: var(--success);
}

.sync-saving {
  color: var(--primary);
}

.sync-saving .sync-dot {
  background: var(--primary);
}

.sync-pending {
  color: var(--warn);
}

.sync-pending .sync-dot {
  background: #d97706;
}

.question-card {
  display: flex;
  flex-direction: column;
  gap: 14px;
}

.question-header {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
  flex-wrap: wrap;
}

.question-meta {
  display: flex;
  align-items: center;
  gap: 8px;
}

.question-seq {
  font-size: 14px;
  font-weight: 700;
  color: var(--text);
}

.item-save-pill {
  font-size: 12px;
  font-weight: 600;
  padding: 2px 8px;
  border-radius: 6px;
}

.save-saved {
  background: var(--success-soft);
  color: var(--success);
}

.save-saving {
  background: var(--primary-soft);
  color: var(--primary);
}

.save-pending {
  background: var(--warn-soft);
  color: var(--warn);
}

.question-stem {
  margin: 0;
  font-size: 16px;
  font-weight: 600;
  line-height: 1.6;
  color: var(--text);
  word-break: break-word;
}

.multi-hint {
  margin: -6px 0 0;
  font-size: 12px;
  color: var(--warn);
}

.options-list {
  display: flex;
  flex-direction: column;
  gap: 10px;
}

.option-card {
  width: 100%;
  min-height: 52px;
  padding: 12px 14px;
  border-radius: 12px;
  border: 1.5px solid var(--border);
  background: var(--surface);
  color: var(--text);
  text-align: left;
  cursor: pointer;
  display: flex;
  align-items: flex-start;
  gap: 12px;
  transition: border-color 0.15s ease, background-color 0.15s ease;
}

.option-card:active {
  background: var(--surface-muted);
}

.option-selected {
  border-color: var(--primary);
  background: #eff6ff;
}

.option-indicator {
  width: 28px;
  height: 28px;
  flex-shrink: 0;
  display: flex;
  align-items: center;
  justify-content: center;
  font-size: 13px;
  font-weight: 700;
  border: 1.5px solid #cbd5e1;
  background: var(--surface-muted);
  color: var(--text-secondary);
}

.indicator-radio {
  border-radius: 999px;
}

.indicator-checkbox {
  border-radius: 7px;
}

.indicator-checked {
  border-color: var(--primary);
  background: var(--primary);
  color: #ffffff;
}

.option-text {
  font-size: 15px;
  line-height: 1.5;
  padding-top: 2px;
  word-break: break-word;
}

.nav-buttons-row {
  display: grid;
  grid-template-columns: 1fr 1fr;
  gap: 10px;
}

.nav-btn {
  width: 100%;
}

.sheet-card {
  display: flex;
  flex-direction: column;
  gap: 12px;
}

.sheet-header {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
}

.sheet-title {
  margin: 0;
  font-size: 14px;
  font-weight: 700;
  color: var(--text-secondary);
}

.sheet-legend {
  display: flex;
  align-items: center;
  gap: 10px;
  font-size: 12px;
  color: var(--text-muted);
}

.legend-item {
  display: inline-flex;
  align-items: center;
  gap: 4px;
}

.legend-dot {
  display: inline-block;
  width: 10px;
  height: 10px;
  border-radius: 3px;
}

.dot-answered {
  background: var(--primary);
}

.dot-pending {
  background: #f59e0b;
}

.dot-empty {
  background: #e2e8f0;
}

.sheet-grid {
  display: grid;
  grid-template-columns: repeat(6, 1fr);
  gap: 8px;
}

.sheet-cell {
  height: 38px;
  border-radius: 8px;
  border: 1.5px solid var(--border);
  background: var(--surface-muted);
  color: var(--text-secondary);
  font-size: 13px;
  font-weight: 700;
  cursor: pointer;
}

.cell-answered {
  background: var(--primary-soft);
  border-color: #93c5fd;
  color: var(--primary);
}

.cell-pending {
  background: var(--warn-soft);
  border-color: #fbbf24;
  color: var(--warn);
}

.cell-current {
  border-color: var(--primary);
  box-shadow: 0 0 0 2px rgba(29, 78, 216, 0.2);
}

.modal-emphasis {
  margin: 0 0 8px;
  font-weight: 600;
  color: var(--text);
}

.modal-sub-warn {
  margin: 8px 0 0;
  font-size: 13px;
  color: var(--warn);
}
</style>
