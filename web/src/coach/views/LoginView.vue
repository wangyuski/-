<script setup lang="ts">
import { ref } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import { apiPost } from '../../shared/api'
import {
  getOrCreateDeviceId,
  hasAgreedPrivacyNotice,
  markPrivacyNoticeAgreed,
} from '../../shared/device'
import { ERROR_CODES, getErrorMessage, isApiError } from '../../shared/errors'
import type { CoachLoginResponse } from '../../shared/types'
import PinSixInput from '../components/PinSixInput.vue'
import { coachAuth, fetchCoachMe, setCoachLoginState } from '../state/auth'

const router = useRouter()
const route = useRoute()

const phone = ref('')
const name = ref('')
const pin = ref('')
const agreedPrivacy = ref(hasAgreedPrivacyNotice())
const showPrivacyDetail = ref(false)
const submitting = ref(false)
const errorMessage = ref('')

function onPhoneInput(event: Event): void {
  const target = event.target as HTMLInputElement
  const cleaned = target.value.replace(/\D/g, '').slice(0, 11)
  phone.value = cleaned
  if (target.value !== cleaned) {
    target.value = cleaned
  }
}

async function onSubmit(): Promise<void> {
  errorMessage.value = ''

  const cleanPhone = phone.value.trim()
  const cleanName = name.value.trim()
  const cleanPin = pin.value.trim()

  if (!/^\d{11}$/.test(cleanPhone)) {
    errorMessage.value = '请输入 11 位手机号'
    return
  }
  if (!cleanName) {
    errorMessage.value = '请输入姓名'
    return
  }
  if (!/^\d{6}$/.test(cleanPin)) {
    errorMessage.value = '请输入 6 位数字 PIN'
    return
  }
  if (!agreedPrivacy.value) {
    errorMessage.value = '请先阅读并勾选同意个人信息使用说明'
    return
  }

  submitting.value = true
  try {
    const deviceId = getOrCreateDeviceId()
    const res = await apiPost<CoachLoginResponse>(
      '/api/auth/coach/login',
      {
        phone: cleanPhone,
        name: cleanName,
        pin: cleanPin,
        device_id: deviceId,
      },
      { suppressAuthHooks: true },
    )

    markPrivacyNoticeAgreed()
    setCoachLoginState(res)
    // Clear sensitive form values from reactive memory immediately
    pin.value = ''

    if (res.must_change_pin) {
      await router.replace('/pin')
      return
    }

    await fetchCoachMe(true)
    if (coachAuth.openExamId) {
      await router.replace(`/exam/${coachAuth.openExamId}`)
      return
    }

    const redirect = typeof route.query.redirect === 'string' ? route.query.redirect : ''
    if (redirect && redirect.startsWith('/') && !redirect.startsWith('/login')) {
      await router.replace(redirect)
    } else {
      await router.replace('/courses')
    }
  } catch (err) {
    if (isApiError(err, ERROR_CODES.AUTH_FAILED)) {
      errorMessage.value = '手机号、姓名或 PIN 不正确'
    } else {
      errorMessage.value = getErrorMessage(err)
    }
  } finally {
    submitting.value = false
  }
}
</script>

<template>
  <div class="page-shell login-page">
    <div class="login-hero">
      <div class="hero-mark" aria-hidden="true">WL</div>
      <h1 class="hero-title">万龙滑雪学校</h1>
      <p class="hero-subtitle">教练知识库与在线考试系统</p>
    </div>

    <main class="page-body">
      <form class="card login-form" novalidate @submit.prevent="onSubmit">
        <div v-if="errorMessage" class="alert alert-error" role="alert">
          {{ errorMessage }}
        </div>

        <div class="field">
          <label class="field-label" for="login-phone">手机号</label>
          <input
            id="login-phone"
            :value="phone"
            class="text-input"
            type="tel"
            inputmode="numeric"
            maxlength="11"
            autocomplete="off"
            placeholder="请输入 11 位手机号"
            :disabled="submitting"
            @input="onPhoneInput"
          />
        </div>

        <div class="field">
          <label class="field-label" for="login-name">姓名</label>
          <input
            id="login-name"
            v-model="name"
            class="text-input"
            type="text"
            maxlength="50"
            autocomplete="off"
            placeholder="请输入真实姓名"
            :disabled="submitting"
          />
        </div>

        <div class="field">
          <label class="field-label" for="login-pin">6 位数字 PIN</label>
          <PinSixInput
            id="login-pin"
            v-model="pin"
            label="PIN"
            :disabled="submitting"
          />
        </div>

        <label class="privacy-check">
          <input
            v-model="agreedPrivacy"
            type="checkbox"
            :disabled="submitting"
          />
          <span>
            我已阅读并同意
            <button
              type="button"
              class="link-inline"
              @click.stop="showPrivacyDetail = !showPrivacyDetail"
            >
              《个人信息使用说明》
            </button>
          </span>
        </label>

        <div v-if="showPrivacyDetail" class="privacy-box">
          您的手机号、姓名与学习考试记录仅用于万龙滑雪学校内部教练培训、身份核验与考核统计，不会向任何外部第三方提供。系统采用本地加密存储，手机号默认脱敏展示。
        </div>

        <button
          type="submit"
          class="btn btn-primary btn-block"
          :disabled="submitting"
        >
          {{ submitting ? '登录中…' : '登录' }}
        </button>

        <p class="login-hint">忘记 PIN 请联系管理员</p>
      </form>

      <footer class="login-footer">
        <p class="footer-title">个人信息使用说明</p>
        <p class="footer-text">
          本系统仅面向万龙滑雪学校内部教练使用。登录所填手机号与姓名仅用于核对培训名册与记录学习考试成绩；系统不在本机保存您的手机号或 PIN。
        </p>
      </footer>
    </main>
  </div>
</template>

<style scoped>
.login-page {
  justify-content: flex-start;
}

.login-hero {
  background: linear-gradient(135deg, #0f172a 0%, #1d4ed8 100%);
  color: #ffffff;
  padding: 34px 20px 28px;
  text-align: center;
  border-bottom-left-radius: 20px;
  border-bottom-right-radius: 20px;
}

.hero-mark {
  width: 52px;
  height: 52px;
  margin: 0 auto 12px;
  border-radius: 14px;
  background: rgba(255, 255, 255, 0.16);
  border: 1px solid rgba(255, 255, 255, 0.3);
  display: flex;
  align-items: center;
  justify-content: center;
  font-size: 20px;
  font-weight: 800;
  letter-spacing: 1px;
}

.hero-title {
  margin: 0;
  font-size: 22px;
  font-weight: 700;
}

.hero-subtitle {
  margin: 6px 0 0;
  font-size: 14px;
  color: rgba(255, 255, 255, 0.85);
}

.login-form {
  display: flex;
  flex-direction: column;
  gap: 16px;
}

.privacy-check {
  display: flex;
  align-items: flex-start;
  gap: 8px;
  font-size: 13px;
  color: var(--text-secondary);
  cursor: pointer;
}

.privacy-check input {
  width: 18px;
  height: 18px;
  margin-top: 2px;
  flex-shrink: 0;
  accent-color: var(--primary);
}

.link-inline {
  background: none;
  border: 0;
  padding: 0;
  color: var(--primary);
  font-size: 13px;
  font-weight: 600;
  cursor: pointer;
}

.privacy-box {
  background: var(--surface-muted);
  border: 1px solid var(--border);
  border-radius: 8px;
  padding: 10px 12px;
  font-size: 12px;
  color: var(--text-secondary);
  line-height: 1.6;
}

.login-hint {
  margin: 0;
  text-align: center;
  font-size: 13px;
  color: var(--text-muted);
}

.login-footer {
  padding: 8px 4px 16px;
  color: var(--text-muted);
  font-size: 12px;
  line-height: 1.6;
}

.footer-title {
  margin: 0 0 4px;
  font-weight: 600;
  color: var(--text-secondary);
}

.footer-text {
  margin: 0;
}
</style>
