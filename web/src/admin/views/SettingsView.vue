<script setup lang="ts">
import { onMounted, ref } from 'vue'
import { apiGet, apiPut } from '../../shared/api'
import { getErrorMessage } from '../../shared/errors'
import type { AdminSettingsResponse } from '../types'

const defaultPassPct = ref<string | number>('')
const loading = ref(false)
const saving = ref(false)
const errorMessage = ref('')
const successMessage = ref('')

async function loadSettings(): Promise<void> {
  loading.value = true
  errorMessage.value = ''
  try {
    const res = await apiGet<AdminSettingsResponse>('/api/admin/settings')
    defaultPassPct.value = res.default_pass_pct !== null ? String(res.default_pass_pct) : ''
  } catch (err) {
    errorMessage.value = getErrorMessage(err, '加载系统设置失败')
  } finally {
    loading.value = false
  }
}

async function handleSave(): Promise<void> {
  errorMessage.value = ''
  successMessage.value = ''

  const trimmed = String(defaultPassPct.value ?? '').trim()
  let parsed: number | null = null
  if (trimmed !== '') {
    const num = Number(trimmed)
    if (!Number.isInteger(num) || num < 1 || num > 100) {
      errorMessage.value = '全局及格线必须为 1 到 100 之间的整数（单位：%）'
      return
    }
    parsed = num
  }

  saving.value = true
  try {
    const res = await apiPut<AdminSettingsResponse>('/api/admin/settings', {
      default_pass_pct: parsed,
    })
    defaultPassPct.value = res.default_pass_pct !== null ? String(res.default_pass_pct) : ''
    successMessage.value =
      res.default_pass_pct !== null
        ? `全局及格线已更新为 ${res.default_pass_pct}%`
        : '全局及格线已清空'
  } catch (err) {
    errorMessage.value = getErrorMessage(err, '保存系统设置失败')
  } finally {
    saving.value = false
  }
}

onMounted(() => {
  void loadSettings()
})
</script>

<template>
  <div class="card" style="max-width: 680px">
    <h3 class="card-title">全局考试设置</h3>
    <p class="section-desc">
      当课程本身未单独设置及格线时，将自动采用此全局及格线（按答对题数百分比计算，不做四舍五入）。
    </p>

    <div v-if="loading" class="loading-state">正在加载设置…</div>

    <template v-else>
      <div v-if="errorMessage" class="alert alert-error" role="alert" style="margin-top: 16px">
        {{ errorMessage }}
      </div>
      <div v-if="successMessage" class="alert alert-success" role="status" style="margin-top: 16px">
        {{ successMessage }}
      </div>

      <form style="margin-top: 20px" @submit.prevent="handleSave">
        <div class="form-field">
          <label class="form-label" for="global-default-pass-pct">
            全局默认及格线（单位：%）
          </label>
          <input
            id="global-default-pass-pct"
            v-model="defaultPassPct"
            type="number"
            min="1"
            max="100"
            step="1"
            class="input"
            style="max-width: 260px"
            placeholder="留空表示不设全局默认值"
            :disabled="saving"
            data-testid="default-pass-pct-input"
          />
        </div>

        <div
          v-if="!String(defaultPassPct ?? '').trim()"
          class="alert alert-warning"
          data-testid="empty-pass-pct-hint"
        >
          当前留空：未设及格线的课程不能发布。
        </div>

        <div class="toolbar-actions" style="margin-top: 16px">
          <button
            type="submit"
            class="btn btn-primary"
            :disabled="saving"
            data-testid="save-settings-btn"
          >
            {{ saving ? '保存中…' : '保存设置' }}
          </button>
        </div>
      </form>
    </template>
  </div>
</template>
