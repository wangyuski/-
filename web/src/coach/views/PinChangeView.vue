<script setup lang="ts">
import { computed, ref } from 'vue'
import { useRouter } from 'vue-router'
import { apiPost } from '../../shared/api'
import { ERROR_CODES, getErrorMessage, isApiError } from '../../shared/errors'
import PinSixInput from '../components/PinSixInput.vue'
import { coachAuth, fetchCoachMe, logoutCoach } from '../state/auth'

const router = useRouter()

const oldPin = ref('')
const newPin = ref('')
const confirmPin = ref('')
const submitting = ref(false)
const errorMessage = ref('')
const successMessage = ref('')

const isForced = computed(() => coachAuth.mustChangePin)

function validateClientPin(): string | null {
  if (!/^\d{6}$/.test(oldPin.value)) {
    return '请输入 6 位数字旧 PIN'
  }
  if (!/^\d{6}$/.test(newPin.value)) {
    return '新 PIN 必须为 6 位数字'
  }
  if (newPin.value !== confirmPin.value) {
    return '两次输入的新 PIN 不一致'
  }
  if (newPin.value === oldPin.value) {
    return '新 PIN 不能与旧 PIN 相同'
  }
  if (/^(\d)\1{5}$/.test(newPin.value)) {
    return '新 PIN 不能为 6 个相同数字'
  }
  if (newPin.value === '123456' || newPin.value === '654321') {
    return '新 PIN 不能为 123456 或 654321'
  }
  return null
}

async function onSubmit(): Promise<void> {
  errorMessage.value = ''
  successMessage.value = ''

  const validationError = validateClientPin()
  if (validationError) {
    errorMessage.value = validationError
    return
  }

  submitting.value = true
  try {
    await apiPost('/api/auth/coach/pin', {
      old_pin: oldPin.value,
      new_pin: newPin.value,
    })

    oldPin.value = ''
    newPin.value = ''
    confirmPin.value = ''
    coachAuth.mustChangePin = false
    successMessage.value = 'PIN 修改成功，正在进入课程列表…'
    await fetchCoachMe(true)
    await router.replace('/courses')
  } catch (err) {
    if (isApiError(err, ERROR_CODES.AUTH_FAILED)) {
      errorMessage.value = '旧 PIN 不正确，请重新输入'
    } else {
      errorMessage.value = getErrorMessage(err)
    }
  } finally {
    submitting.value = false
  }
}

async function onLogout(): Promise<void> {
  await logoutCoach()
  await router.replace('/login')
}
</script>

<template>
  <div class="page-shell">
    <header class="topbar">
      <button
        v-if="!isForced"
        type="button"
        class="topbar-back"
        @click="router.push('/courses')"
      >
        ← 返回
      </button>
      <h1 class="topbar-title">{{ isForced ? '首次登录 · 修改初始 PIN' : '修改 PIN' }}</h1>
      <button type="button" class="btn btn-ghost" @click="onLogout">退出</button>
    </header>

    <main class="page-body">
      <div v-if="isForced" class="alert alert-info" role="status">
        欢迎，{{ coachAuth.coach?.name ?? '教练' }}。首次登录必须修改初始 PIN，修改完成后即可进入课程学习。
      </div>

      <form class="card pin-form" novalidate @submit.prevent="onSubmit">
        <div v-if="errorMessage" class="alert alert-error" role="alert">
          {{ errorMessage }}
        </div>
        <div v-if="successMessage" class="alert alert-success" role="status">
          {{ successMessage }}
        </div>

        <div class="field">
          <label class="field-label" for="old-pin">旧 PIN</label>
          <PinSixInput
            id="old-pin"
            v-model="oldPin"
            label="旧 PIN"
            :disabled="submitting"
          />
        </div>

        <div class="field">
          <label class="field-label" for="new-pin">新 PIN</label>
          <PinSixInput
            id="new-pin"
            v-model="newPin"
            label="新 PIN"
            :disabled="submitting"
          />
        </div>

        <div class="field">
          <label class="field-label" for="confirm-pin">再次输入新 PIN</label>
          <PinSixInput
            id="confirm-pin"
            v-model="confirmPin"
            label="再次输入新 PIN"
            :disabled="submitting"
          />
        </div>

        <ul class="pin-rules">
          <li>必须为 6 位纯数字</li>
          <li>不得与旧 PIN 相同</li>
          <li>不得为 6 个相同数字（如 111111）</li>
          <li>不得为 123456 或 654321</li>
        </ul>

        <button
          type="submit"
          class="btn btn-primary btn-block"
          :disabled="submitting"
        >
          {{ submitting ? '提交中…' : '确认修改 PIN' }}
        </button>
      </form>
    </main>
  </div>
</template>

<style scoped>
.pin-form {
  display: flex;
  flex-direction: column;
  gap: 16px;
}

.pin-rules {
  margin: 0;
  padding-left: 18px;
  font-size: 13px;
  color: var(--text-muted);
  line-height: 1.7;
}
</style>
