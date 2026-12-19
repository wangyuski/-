<script setup lang="ts">
import { useRouter } from 'vue-router'
import { adminAuth } from '../state/auth'

defineProps<{
  message?: string
}>()

const router = useRouter()

async function goHome(): Promise<void> {
  adminAuth.forbiddenMessage = null
  await router.push('/')
}
</script>

<template>
  <div class="card" data-testid="forbidden-page" style="max-width: 600px; margin: 40px auto; text-align: center; padding: 40px 32px">
    <span class="badge badge-danger" style="font-size: 13px; padding: 4px 12px">403 Forbidden</span>
    <h1 style="margin: 16px 0 8px; font-size: 24px">无权访问</h1>
    <p style="margin: 0 0 24px; color: var(--text-secondary)">
      {{ message || '当前账号没有访问此页面或执行此操作的权限，请联系系统管理员。' }}
    </p>
    <button type="button" class="btn btn-primary" @click="goHome">
      返回看板
    </button>
  </div>
</template>
