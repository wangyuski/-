<script setup lang="ts">
import { onMounted, reactive, ref } from 'vue'
import { useRouter } from 'vue-router'
import { apiGet, apiPost } from '../../shared/api'
import { getErrorMessage } from '../../shared/errors'
import { formatDateTime } from '../../shared/format'
import type { CourseRecord, PaginatedResponse } from '../types'

const router = useRouter()

const courses = ref<CourseRecord[]>([])
const total = ref(0)
const loading = ref(false)
const errorMessage = ref('')

// Create course modal (D-02 & D-05: never pre-fill pass_pct, draw_count, duration_min, or targets)
const createModalOpen = ref(false)
const creating = ref(false)
const createError = ref('')
const createForm = reactive({
  name: '',
  sort: '0' as string | number,
})

async function loadCourses(): Promise<void> {
  loading.value = true
  errorMessage.value = ''
  try {
    const res = await apiGet<PaginatedResponse<CourseRecord>>('/api/admin/courses?page=1&page_size=100')
    courses.value = res.items
    total.value = res.total
  } catch (err) {
    errorMessage.value = getErrorMessage(err, '加载课程列表失败')
  } finally {
    loading.value = false
  }
}

function openCreateModal(): void {
  createForm.name = ''
  createForm.sort = '0'
  createError.value = ''
  createModalOpen.value = true
}

function closeCreateModal(): void {
  createModalOpen.value = false
  createError.value = ''
}

async function handleCreateCourse(): Promise<void> {
  createError.value = ''
  const cleanName = createForm.name.trim()
  if (!cleanName) {
    createError.value = '请输入课程名称'
    return
  }
  const sortStr = String(createForm.sort ?? '').trim()
  const sortNum = Number(sortStr === '' ? '0' : sortStr)
  if (!Number.isInteger(sortNum)) {
    createError.value = '排序必须为整数'
    return
  }

  creating.value = true
  try {
    const created = await apiPost<CourseRecord>('/api/admin/courses', {
      name: cleanName,
      sort: sortNum,
    })
    createModalOpen.value = false
    await router.push(`/courses/${created.id}`)
  } catch (err) {
    createError.value = getErrorMessage(err, '新建课程失败')
  } finally {
    creating.value = false
  }
}

onMounted(() => {
  void loadCourses()
})
</script>

<template>
  <div>
    <div class="page-toolbar">
      <div>
        <span class="section-desc">
          共 {{ total }} 门课程。新建课程会自动创建「教学理论、滑行技术、安全规范」三个预设类别，不会预设及格线、抽题数、时长或必修范围。
        </span>
      </div>

      <div class="toolbar-actions">
        <button
          type="button"
          class="btn btn-primary"
          data-testid="create-course-btn"
          @click="openCreateModal"
        >
          新建课程
        </button>
      </div>
    </div>

    <div v-if="errorMessage" class="alert alert-error" role="alert">
      {{ errorMessage }}
    </div>

    <div class="table-wrap">
      <div v-if="loading" class="loading-state">正在加载课程列表…</div>

      <div v-else-if="courses.length === 0" class="empty-state">
        暂无课程，请点击右上角「新建课程」创建第一门课程。
      </div>

      <table v-else class="data-table" data-testid="courses-table">
        <thead>
          <tr>
            <th style="width: 70px">排序</th>
            <th>课程名称</th>
            <th>发布状态</th>
            <th>有效及格线</th>
            <th>抽题数 / 启用题数</th>
            <th>考试时长</th>
            <th>匹配人数</th>
            <th>发布条件</th>
            <th>更新时间</th>
            <th style="width: 120px">操作</th>
          </tr>
        </thead>
        <tbody>
          <tr v-for="course in courses" :key="course.id">
            <td class="mono">{{ course.sort }}</td>
            <td>
              <RouterLink :to="`/courses/${course.id}`" style="font-weight: 700">
                {{ course.name }}
              </RouterLink>
            </td>
            <td>
              <span
                class="badge"
                :class="course.published ? 'badge-success' : 'badge-neutral'"
              >
                {{ course.published ? '已发布' : '未发布' }}
              </span>
            </td>
            <td>
              <span v-if="course.effective_pass_pct !== null">
                {{ course.effective_pass_pct }}%
                <span v-if="course.pass_pct === null" class="form-hint">（全局）</span>
              </span>
              <span v-else class="badge badge-warning">未设置</span>
            </td>
            <td class="mono">
              {{ course.draw_count !== null ? course.draw_count : '未设置' }} /
              {{ course.active_question_count }}
            </td>
            <td>
              {{ course.duration_min !== null ? `${course.duration_min} 分钟` : '未设置' }}
            </td>
            <td class="mono">{{ course.matched_coach_count }} 人</td>
            <td>
              <span
                v-if="course.publish_blockers.length === 0"
                class="badge badge-success"
              >
                满足发布条件
              </span>
              <span v-else class="badge badge-danger">
                缺 {{ course.publish_blockers.length }} 项
              </span>
            </td>
            <td class="mono">{{ formatDateTime(course.updated_at) }}</td>
            <td>
              <RouterLink
                :to="`/courses/${course.id}`"
                class="btn btn-sm"
                :data-testid="`manage-course-${course.id}`"
              >
                管理配置
              </RouterLink>
            </td>
          </tr>
        </tbody>
      </table>
    </div>

    <!-- Create Course Modal -->
    <div
      v-if="createModalOpen"
      class="modal-backdrop"
      role="dialog"
      aria-modal="true"
      data-testid="create-course-modal"
    >
      <div class="modal-card">
        <div class="modal-header">
          <h3 class="modal-title">新建课程</h3>
          <button type="button" class="modal-close" aria-label="关闭" @click="closeCreateModal">
            ×
          </button>
        </div>

        <div v-if="createError" class="alert alert-error" role="alert">
          {{ createError }}
        </div>

        <form @submit.prevent="handleCreateCourse">
          <div class="form-field">
            <label class="form-label" for="new-course-name">
              课程名称<span class="required-mark">*</span>
            </label>
            <input
              id="new-course-name"
              v-model="createForm.name"
              type="text"
              class="input"
              placeholder="例如：单板基础理论考核"
              :disabled="creating"
              data-testid="new-course-name-input"
            />
          </div>

          <div class="form-field">
            <label class="form-label" for="new-course-sort">排序值（数字越小越靠前）</label>
            <input
              id="new-course-sort"
              v-model="createForm.sort"
              type="number"
              step="1"
              class="input"
              :disabled="creating"
            />
          </div>

          <p class="form-hint">
            创建后将自动生成「教学理论、滑行技术、安全规范」三个类别。及格线、抽题数、考试时长和必修范围请进入课程详情页单独配置。
          </p>

          <div class="modal-actions">
            <button type="button" class="btn" :disabled="creating" @click="closeCreateModal">
              取消
            </button>
            <button
              type="submit"
              class="btn btn-primary"
              :disabled="creating"
              data-testid="confirm-create-course-btn"
            >
              {{ creating ? '创建中…' : '创建并进入配置' }}
            </button>
          </div>
        </form>
      </div>
    </div>
  </div>
</template>
