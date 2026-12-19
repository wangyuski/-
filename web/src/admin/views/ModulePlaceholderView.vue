<script setup lang="ts">
import { computed } from 'vue'
import { useRoute } from 'vue-router'
import { adminAuth, formatAdminScope, getRoleLabel, isSuperAdmin } from '../state/auth'

const route = useRoute()

const title = computed(() => {
  const t = route.meta.title
  return typeof t === 'string' && t ? t : '功能模块'
})

const courseIdParam = computed(() => {
  const raw = route.query.course_id
  return typeof raw === 'string' && raw ? raw : null
})
</script>

<template>
  <div class="card" data-testid="module-placeholder">
    <h3 class="card-title">{{ title }}</h3>
    <p class="section-desc" style="margin-top: 8px">
      当前登录：{{ adminAuth.user?.display_name ?? '—' }}（{{ getRoleLabel(adminAuth.user?.role) }} ·
      {{ formatAdminScope(adminAuth.user) }}）
    </p>
    <p v-if="courseIdParam" class="section-desc" style="margin-top: 6px">
      已定位课程 ID：#{{ courseIdParam }}
    </p>
    <div class="alert alert-info" style="margin-top: 16px; margin-bottom: 16px">
      该内容与数据模块将在工单 T-22 中接入完整页面。
    </div>
    <div class="toolbar-actions">
      <RouterLink to="/coaches" class="btn btn-primary">前往教练名单</RouterLink>
      <RouterLink v-if="isSuperAdmin()" to="/courses" class="btn">前往课程管理</RouterLink>
      <RouterLink v-if="courseIdParam && isSuperAdmin()" :to="`/courses/${courseIdParam}`" class="btn">
        返回该课程详情
      </RouterLink>
    </div>
  </div>
</template>
