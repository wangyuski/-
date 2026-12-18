<script setup lang="ts">
import { useRouter } from 'vue-router'
import { useNetworkStatus } from '../shared/network'
import { clearCoachAuth, coachAuth } from './state/auth'

const router = useRouter()
const { isOnline } = useNetworkStatus()

async function confirmSessionReplaced(): Promise<void> {
  coachAuth.sessionReplacedVisible = false
  clearCoachAuth()
  await router.replace('/login')
}
</script>

<template>
  <div class="app-root">
    <div v-if="!isOnline" class="offline-bar" role="status">
      网络已断开，正在重连…
    </div>

    <RouterView />

    <div
      v-if="coachAuth.sessionReplacedVisible"
      class="modal-backdrop"
      role="dialog"
      aria-modal="true"
      data-testid="session-replaced-modal"
    >
      <div class="modal-card">
        <h2 class="modal-title">账号已下线</h2>
        <p class="modal-body">
          {{ coachAuth.sessionReplacedMessage }}，请重新登录。
        </p>
        <div class="modal-actions">
          <button
            type="button"
            class="btn btn-primary btn-block"
            data-testid="session-replaced-confirm"
            @click="confirmSessionReplaced"
          >
            确定
          </button>
        </div>
      </div>
    </div>
  </div>
</template>

<style scoped>
.app-root {
  min-height: 100vh;
}

.offline-bar {
  position: sticky;
  top: 0;
  z-index: 50;
  background: #b91c1c;
  color: #ffffff;
  text-align: center;
  padding: 8px 12px;
  font-size: 13px;
  font-weight: 600;
}
</style>
