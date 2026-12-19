<script setup lang="ts">
import { computed, ref } from 'vue'
import { useRouter } from 'vue-router'
import { apiPost } from '../../shared/api'
import { getErrorMessage } from '../../shared/errors'
import { adminAuth, logoutAdmin } from '../state/auth'

const router = useRouter()

const oldPassword = ref('')
const newPassword = ref('')
const confirmPassword = ref('')
const submitting = ref(false)
const errorMessage = ref('')
const successMessage = ref('')

const mustChange = computed(() => adminAuth.mustChangePassword)

async function handleSubmit(): Promise<void> {
  errorMessage.value = ''
  successMessage.value = ''

  if (!oldPassword.value) {
    errorMessage.value = '请输入原密码'
    return
  }
  if (newPassword.value.length < 10) {
    errorMessage.value = '新密码至少 10 位'
    return
  }
  if (!newPassword.value.trim()) {
    errorMessage.value = '新密码不能全为空格'
    return
  }
  if (newPassword.value === oldPassword.value) {
    errorMessage.value = '新密码不能与原密码相同'
    return
  }
  if (newPassword.value !== confirmPassword.value) {
    errorMessage.value = '两次输入的新密码不一致'
    return
  }

  submitting.value = true
  try {
    await apiPost('/api/auth/admin/password', {
      old_password: oldPassword.value,
      new_password: newPassword.value,
    })
    adminAuth.mustChangePassword = false
    successMessage.value = '密码修改成功，正在进入管理后台…'
    oldPassword.value = ''
    newPassword.value = ''
    confirmPassword.value = ''
    await router.replace('/')
  } catch (err) {
    errorMessage.value = getErrorMessage(err, '修改密码失败，请稍后重试')
  } finally {
    submitting.value = false
  }
}

async function handleLogout(): Promise<void> {
  await logoutAdmin()
  await router.replace('/login')
}
</script>

<template>
  <div class="auth-page">
    <div class="auth-card">
      <h1 class="auth-title">修改后台密码</h1>
      <p class="auth-subtitle">
        当前账号：{{ adminAuth.user?.display_name ?? '—' }}（新密码至少 10 位）
      </p>

      <div v-if="mustChange" class="alert alert-warning" role="status">
        首次登录或密码已重置，须先修改初始密码后才能继续操作。
      </div>

      <div v-if="errorMessage" class="alert alert-error" role="alert">
        {{ errorMessage }}
      </div>

      <div v-if="successMessage" class="alert alert-success" role="status">
        {{ successMessage }}
      </div>

      <form @submit.prevent="handleSubmit">
        <div class="form-field">
          <label class="form-label" for="old-password">原密码</label>
          <input
            id="old-password"
            v-model="oldPassword"
            type="password"
            class="input"
            autocomplete="current-password"
            :disabled="submitting"
          />
        </div>

        <div class="form-field">
          <label class="form-label" for="new-password">新密码</label>
          <input
            id="new-password"
            v-model="newPassword"
            type="password"
            class="input"
            autocomplete="new-password"
            placeholder="至少 10 位字符"
            :disabled="submitting"
          />
          <span class="form-hint">新密码长度至少 10 位，且不得与原密码相同。修改后其他设备会话将失效。</span>
        </div>

        <div class="form-field">
          <label class="form-label" for="confirm-password">确认新密码</label>
          <input
            id="confirm-password"
            v-model="confirmPassword"
            type="password"
            class="input"
            autocomplete="new-password"
            :disabled="submitting"
          />
        </div>

        <button
          type="submit"
          class="btn btn-primary btn-block"
          :disabled="submitting"
          data-testid="password-submit-btn"
        >
          {{ submitting ? '提交中…' : '确认修改密码' }}
        </button>
      </form>

      <div style="display: flex; justify-content: space-between; margin-top: 16px">
        <RouterLink v-if="!mustChange" to="/" class="btn btn-sm">
          返回后台
        </RouterLink>
        <span v-else />
        <button type="button" class="btn btn-sm" @click="handleLogout">
          退出登录
        </button>
      </div>
    </div>
  </div>
</template>
