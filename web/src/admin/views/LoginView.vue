<script setup lang="ts">
import { ref } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import { apiPost } from '../../shared/api'
import { ERROR_CODES, getErrorMessage, isApiError } from '../../shared/errors'
import { setAdminLoginState } from '../state/auth'
import type { AdminLoginResponse } from '../types'

const route = useRoute()
const router = useRouter()

const username = ref('')
const password = ref('')
const submitting = ref(false)
const errorMessage = ref('')

function resolveRedirectTarget(): string {
  const raw = route.query.redirect
  if (typeof raw === 'string' && raw.startsWith('/') && !raw.startsWith('//') && raw !== '/login') {
    return raw
  }
  return '/'
}

async function handleSubmit(): Promise<void> {
  errorMessage.value = ''
  const cleanUser = username.value.trim()
  if (!cleanUser) {
    errorMessage.value = '请输入用户名'
    return
  }
  if (!password.value) {
    errorMessage.value = '请输入密码'
    return
  }

  submitting.value = true
  try {
    const res = await apiPost<AdminLoginResponse>(
      '/api/auth/admin/login',
      {
        username: cleanUser,
        password: password.value,
      },
      { suppressAuthHooks: true },
    )
    setAdminLoginState(res)
    if (res.must_change_password) {
      await router.replace('/password')
    } else {
      await router.replace(resolveRedirectTarget())
    }
  } catch (err) {
    if (isApiError(err, ERROR_CODES.AUTH_FAILED)) {
      errorMessage.value = '用户名或密码不正确'
    } else {
      errorMessage.value = getErrorMessage(err, '登录失败，请稍后重试')
    }
  } finally {
    submitting.value = false
  }
}
</script>

<template>
  <div class="auth-page">
    <div class="auth-card">
      <h1 class="auth-title">万龙滑雪学校 · 管理后台</h1>
      <p class="auth-subtitle">请使用管理员、分校长或队长账号登录</p>

      <div v-if="errorMessage" class="alert alert-error" role="alert" data-testid="login-error">
        {{ errorMessage }}
      </div>

      <form @submit.prevent="handleSubmit">
        <div class="form-field">
          <label class="form-label" for="admin-username">用户名</label>
          <input
            id="admin-username"
            v-model="username"
            type="text"
            class="input"
            autocomplete="username"
            placeholder="请输入用户名"
            :disabled="submitting"
          />
        </div>

        <div class="form-field">
          <label class="form-label" for="admin-password">密码</label>
          <input
            id="admin-password"
            v-model="password"
            type="password"
            class="input"
            autocomplete="current-password"
            placeholder="请输入密码"
            :disabled="submitting"
          />
        </div>

        <button
          type="submit"
          class="btn btn-primary btn-block"
          :disabled="submitting"
          data-testid="admin-login-submit"
        >
          {{ submitting ? '登录中…' : '登录' }}
        </button>
      </form>
    </div>
  </div>
</template>
