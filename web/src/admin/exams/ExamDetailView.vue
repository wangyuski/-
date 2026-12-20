<script setup lang="ts">
import { computed, onMounted, ref, watch } from 'vue'
import { useRoute } from 'vue-router'
import { apiGet, apiPost } from '../../shared/api'
import { getErrorMessage } from '../../shared/errors'
import { formatDateTime, formatPct } from '../../shared/format'
import { isSuperAdmin } from '../state/auth'
import type { AdminExamDetailResponse, AdminExamListItem } from './types'

const route = useRoute()

const examId = computed(() => Number(route.params.id))
const superAdmin = computed(() => isSuperAdmin())

const loading = ref(false)
const errorMessage = ref('')
const noticeMessage = ref('')
const exam = ref<AdminExamDetailResponse | null>(null)

// Void modal state (R-38)
const voidModalOpen = ref(false)
const voidReason = ref('')
const voidValidationError = ref('')
const voiding = ref(false)

const canShowVoidButton = computed(
  () => Boolean(superAdmin.value && exam.value && exam.value.can_void && !exam.value.voided),
)

function submitReasonLabel(reason: string | null): string {
  if (reason === 'manual') return '手动交卷'
  if (reason === 'timeout') return '超时自动交卷'
  if (reason === 'switch') return '切屏满 3 次自动交卷'
  return reason || '进行中'
}

function eventTypeLabel(type: string): string {
  if (type === 'leave') return '离开页面'
  if (type === 'return') return '返回页面'
  if (type === 'reconnect') return '断网重连'
  return type
}

function questionTypeLabel(type: string): string {
  if (type === 'single') return '单选'
  if (type === 'multiple') return '多选'
  if (type === 'judge') return '判断'
  return type
}

function formatDurationMs(ms: number | null): string {
  if (ms === null || !Number.isFinite(ms)) return '—'
  return `${(ms / 1000).toFixed(1)} 秒`
}

async function loadExamDetail(): Promise<void> {
  if (!Number.isInteger(examId.value) || examId.value <= 0) {
    errorMessage.value = '无效的考试场次 ID'
    return
  }
  loading.value = true
  errorMessage.value = ''
  try {
    exam.value = await apiGet<AdminExamDetailResponse>(`/api/admin/exams/${examId.value}`)
  } catch (err) {
    exam.value = null
    errorMessage.value = getErrorMessage(err, '加载成绩详情失败')
  } finally {
    loading.value = false
  }
}

function openVoidModal(): void {
  voidReason.value = ''
  voidValidationError.value = ''
  voidModalOpen.value = true
}

function closeVoidModal(): void {
  if (voiding.value) return
  voidModalOpen.value = false
  voidValidationError.value = ''
}

async function handleConfirmVoid(): Promise<void> {
  if (!exam.value) return
  const cleanReason = voidReason.value.trim()
  if (!cleanReason) {
    voidValidationError.value = '请填写作废原因'
    return
  }
  if (cleanReason.length > 500) {
    voidValidationError.value = '作废原因不能超过 500 字'
    return
  }

  voiding.value = true
  voidValidationError.value = ''
  errorMessage.value = ''
  noticeMessage.value = ''
  try {
    await apiPost<AdminExamListItem>(`/api/admin/exams/${exam.value.id}/void`, {
      reason: cleanReason,
    })
    voidModalOpen.value = false
    noticeMessage.value = `考试 #${exam.value.id} 已成功作废`
    await loadExamDetail()
  } catch (err) {
    voidValidationError.value = getErrorMessage(err, '作废考试失败')
  } finally {
    voiding.value = false
  }
}

watch(
  () => route.params.id,
  () => {
    void loadExamDetail()
  },
)

onMounted(() => {
  void loadExamDetail()
})
</script>

<template>
  <div data-testid="exam-detail-page">
    <div style="margin-bottom: 14px">
      <RouterLink to="/exams" style="font-size: 13px">← 返回成绩明细列表</RouterLink>
    </div>

    <div v-if="noticeMessage" class="alert alert-success" role="status" data-testid="exam-detail-notice">
      {{ noticeMessage }}
    </div>
    <div v-if="errorMessage && !exam" class="card">
      <div class="alert alert-error" role="alert" data-testid="exam-detail-error">
        {{ errorMessage }}
      </div>
      <RouterLink to="/exams" class="btn">返回成绩列表</RouterLink>
    </div>

    <div v-else-if="loading && !exam" class="card loading-state">
      正在加载成绩详情…
    </div>

    <template v-else-if="exam">
      <!-- Voided Banner -->
      <div
        v-if="exam.voided"
        class="alert alert-error"
        data-testid="exam-voided-banner"
      >
        <div style="font-weight: 700; font-size: 15px">本场考试成绩已作废</div>
        <div style="margin-top: 6px">
          <span>作废原因：</span>
          <strong data-testid="exam-voided-reason">{{ exam.void_reason || '—' }}</strong>
        </div>
        <div style="margin-top: 4px; font-size: 12px">
          作废人：{{ exam.voided_by_name ?? `管理员 #${exam.voided_by}` }} · 作废时间：{{ formatDateTime(exam.voided_at) }}
        </div>
      </div>

      <!-- Summary Header Card -->
      <div class="card">
        <div class="card-header" style="margin-bottom: 14px">
          <div>
            <div style="display: flex; align-items: center; gap: 10px; flex-wrap: wrap">
              <h2 style="margin: 0; font-size: 20px">
                {{ exam.course_name }} · 考试 #{{ exam.id }}
              </h2>
              <span
                v-if="exam.voided"
                class="badge badge-danger"
                data-testid="exam-status-badge"
              >
                已作废
              </span>
              <span
                v-else-if="exam.passed"
                class="badge badge-success"
                data-testid="exam-status-badge"
              >
                已及格
              </span>
              <span
                v-else
                class="badge badge-warning"
                data-testid="exam-status-badge"
              >
                未及格
              </span>
            </div>
            <p class="section-desc" style="margin-top: 6px">
              教练：<strong>{{ exam.coach_name }}</strong>（{{ exam.phone_masked ?? '无手机号' }}）
              · {{ exam.branch }} / {{ exam.team || '未分队' }}
              · 第 {{ exam.round }} 轮 · 第 {{ exam.attempt_no }} 次考试
            </p>
          </div>

          <div class="toolbar-actions">
            <button
              v-if="canShowVoidButton"
              type="button"
              class="btn btn-danger"
              data-testid="void-exam-btn"
              @click="openVoidModal"
            >
              作废本场成绩
            </button>
          </div>
        </div>

        <div class="stats-grid" style="margin-bottom: 0">
          <div class="stat-card" :class="exam.voided ? 'is-danger' : exam.passed ? 'is-success' : 'is-warning'">
            <div class="stat-label">得分（及格线 {{ exam.pass_pct }}%）</div>
            <div class="stat-value">{{ formatPct(exam.score_pct) }}</div>
            <div class="meta-sub">
              答对 {{ exam.correct_count ?? 0 }} / {{ exam.total_count }} 题（{{ exam.points ?? 0 }}/{{ exam.full_points }} 分）
            </div>
          </div>

          <div class="stat-card">
            <div class="stat-label">交卷方式</div>
            <div class="stat-value" style="font-size: 18px">
              {{ submitReasonLabel(exam.submit_reason) }}
            </div>
            <div class="meta-sub">交卷于 {{ formatDateTime(exam.submitted_at) }}</div>
          </div>

          <div class="stat-card" :class="{ 'is-danger': exam.leave_count >= 3 }">
            <div class="stat-label">计入切屏次数</div>
            <div class="stat-value">{{ exam.leave_count }} 次</div>
            <div class="meta-sub">离开超 5 秒计 1 次，满 3 次自动交卷</div>
          </div>

          <div class="stat-card">
            <div class="stat-label">开考 / 截止时间</div>
            <div class="meta-sub" style="margin-top: 6px">开考：{{ formatDateTime(exam.started_at) }}</div>
            <div class="meta-sub">截止：{{ formatDateTime(exam.deadline_at) }}</div>
          </div>
        </div>
      </div>

      <!-- Screen Switch / Reconnect Events Table -->
      <div class="card" style="margin-top: 16px" data-testid="exam-events-card">
        <div class="card-header">
          <div>
            <h3 class="card-title">切屏与重连记录（{{ exam.events.length }} 条）</h3>
            <p class="section-desc">按服务端收到时间记录离开页面、返回页面与断网重连事件</p>
          </div>
        </div>

        <div v-if="exam.events.length === 0" class="empty-state" style="padding: 20px">
          本场考试无切屏或断网重连记录
        </div>
        <div v-else class="table-wrap">
          <table class="data-table">
            <thead>
              <tr>
                <th>时间</th>
                <th>事件类型</th>
                <th>离开时长</th>
                <th>是否计入切屏</th>
              </tr>
            </thead>
            <tbody>
              <tr v-for="evt in exam.events" :key="evt.id">
                <td style="white-space: nowrap">{{ formatDateTime(evt.at) }}</td>
                <td>{{ eventTypeLabel(evt.type) }}</td>
                <td>{{ formatDurationMs(evt.duration_ms) }}</td>
                <td>
                  <span
                    class="badge"
                    :class="evt.counted ? 'badge-danger' : 'badge-neutral'"
                  >
                    {{ evt.counted ? '计入切屏' : '未计入' }}
                  </span>
                </td>
              </tr>
            </tbody>
          </table>
        </div>
      </div>

      <!-- Relearn Materials List (if any) -->
      <div v-if="exam.relearn.length > 0" class="card" style="margin-top: 16px">
        <div class="card-header">
          <h3 class="card-title">本场触发的重学资料清单（{{ exam.relearn.length }} 份）</h3>
        </div>
        <div class="table-wrap">
          <table class="data-table">
            <thead>
              <tr>
                <th>资料标题</th>
                <th>所属类别</th>
                <th>完成状态</th>
              </tr>
            </thead>
            <tbody>
              <tr v-for="item in exam.relearn" :key="item.material_id">
                <td>{{ item.title }}</td>
                <td>{{ item.category }}</td>
                <td>
                  <span
                    class="badge"
                    :class="item.completed ? 'badge-success' : 'badge-warning'"
                  >
                    {{ item.completed ? '已完成' : '待重学' }}
                  </span>
                </td>
              </tr>
            </tbody>
          </table>
        </div>
      </div>

      <!-- Question-by-Question Items -->
      <div class="card" style="margin-top: 16px" data-testid="exam-items-card">
        <div class="card-header">
          <div>
            <h3 class="card-title">逐题作答明细（共 {{ exam.items.length }} 题）</h3>
            <p class="section-desc">后台查看始终展示快照选项、教练作答、标准答案与解析</p>
          </div>
        </div>

        <div class="exam-items-list">
          <div
            v-for="item in exam.items"
            :key="item.seq"
            class="exam-item-card"
            :class="{
              'is-correct': item.correct === true,
              'is-wrong': item.correct === false,
            }"
          >
            <div class="exam-item-header">
              <div>
                <strong>第 {{ item.seq }} 题</strong>
                <span class="badge badge-neutral" style="margin-left: 8px">
                  {{ questionTypeLabel(item.type) }}
                </span>
              </div>
              <span
                class="badge"
                :class="
                  item.correct === true
                    ? 'badge-success'
                    : item.correct === false
                      ? 'badge-danger'
                      : 'badge-neutral'
                "
              >
                {{ item.correct === true ? '回答正确' : item.correct === false ? '回答错误' : '未判分' }}
              </span>
            </div>

            <div class="exam-item-stem">{{ item.stem }}</div>

            <ul class="exam-option-list">
              <li
                v-for="opt in item.options"
                :key="opt.key"
                class="exam-option"
                :class="{
                  'is-correct-opt': item.answer.includes(opt.key),
                  'is-chosen-wrong': item.chosen.includes(opt.key) && !item.answer.includes(opt.key),
                }"
              >
                <span class="mono"><strong>{{ opt.key }}.</strong></span>
                <span style="flex: 1">{{ opt.text }}</span>
                <span v-if="item.chosen.includes(opt.key)" class="badge badge-primary">
                  教练选择
                </span>
                <span v-if="item.answer.includes(opt.key)" class="badge badge-success">
                  正确答案
                </span>
              </li>
            </ul>

            <div class="exam-item-footer">
              <span>
                教练作答：<strong class="mono">{{ item.chosen.length ? item.chosen.join('') : '未作答' }}</strong>
              </span>
              <span>
                正确答案：<strong class="mono">{{ item.answer.join('') }}</strong>
              </span>
            </div>

            <div v-if="item.analysis" class="exam-item-analysis">
              解析：{{ item.analysis }}
            </div>
          </div>
        </div>
      </div>
    </template>

    <!-- Void Exam Modal (R-38, pages.md §3) -->
    <div
      v-if="voidModalOpen && exam"
      class="modal-backdrop"
      role="dialog"
      aria-modal="true"
      aria-labelledby="void-modal-title"
      data-testid="void-exam-modal"
    >
      <div class="modal-card">
        <div class="modal-header">
          <h3 id="void-modal-title" class="modal-title">确认作废本场成绩</h3>
          <button type="button" class="modal-close" @click="closeVoidModal">×</button>
        </div>

        <div class="alert alert-warning">
          作废后（R-38）：本场成绩将不计入统计，系统会取消本场产生的重学清单，教练回到可考状态；若作废的是唯一一场及格成绩，过关状态也将随之取消。此操作不可恢复并记入审计日志。
        </div>

        <div
          v-if="voidValidationError"
          class="alert alert-error"
          role="alert"
          data-testid="void-reason-error"
        >
          {{ voidValidationError }}
        </div>

        <form @submit.prevent="handleConfirmVoid">
          <div class="form-field">
            <label class="form-label" for="void-reason-textarea">
              作废原因<span class="required-mark">*</span>
            </label>
            <textarea
              id="void-reason-textarea"
              v-model="voidReason"
              class="textarea"
              rows="4"
              maxlength="500"
              placeholder="请填写作废原因，例如：考试期间接听雪场紧急工作电话导致误判切屏"
              :disabled="voiding"
              data-testid="void-reason-input"
            />
            <span class="form-hint">必填，最多 500 字</span>
          </div>

          <div class="modal-actions">
            <button
              type="button"
              class="btn"
              :disabled="voiding"
              @click="closeVoidModal"
            >
              取消
            </button>
            <button
              type="submit"
              class="btn btn-danger"
              :disabled="voiding"
              data-testid="void-confirm-btn"
            >
              {{ voiding ? '作废中…' : '确认作废' }}
            </button>
          </div>
        </form>
      </div>
    </div>
  </div>
</template>

<style scoped>
.meta-sub {
  margin-top: 4px;
  font-size: 12px;
  color: var(--text-muted);
}

.exam-items-list {
  display: flex;
  flex-direction: column;
  gap: 14px;
}

.exam-item-card {
  padding: 14px 16px;
  border: 1px solid var(--border-color);
  border-radius: var(--radius-md);
  background: var(--bg-subtle);
}

.exam-item-card.is-wrong {
  border-color: var(--danger-border);
  background: #fffafa;
}

.exam-item-header {
  display: flex;
  align-items: center;
  justify-content: space-between;
  margin-bottom: 8px;
}

.exam-item-stem {
  font-size: 14px;
  font-weight: 600;
  margin-bottom: 10px;
  white-space: pre-wrap;
}

.exam-option-list {
  list-style: none;
  margin: 0;
  padding: 0;
  display: flex;
  flex-direction: column;
  gap: 6px;
}

.exam-option {
  display: flex;
  align-items: center;
  gap: 8px;
  padding: 7px 10px;
  background: #ffffff;
  border: 1px solid var(--border-color);
  border-radius: var(--radius-sm);
  font-size: 13px;
}

.exam-option.is-correct-opt {
  background: var(--success-soft);
  border-color: var(--success-border);
}

.exam-option.is-chosen-wrong {
  background: var(--danger-soft);
  border-color: var(--danger-border);
}

.exam-item-footer {
  display: flex;
  align-items: center;
  gap: 20px;
  margin-top: 10px;
  font-size: 13px;
  color: var(--text-secondary);
}

.exam-item-analysis {
  margin-top: 8px;
  padding: 8px 10px;
  background: #ffffff;
  border-radius: var(--radius-sm);
  font-size: 12px;
  color: var(--text-secondary);
  white-space: pre-wrap;
}
</style>
