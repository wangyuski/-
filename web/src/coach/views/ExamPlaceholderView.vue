<script setup lang="ts">
import { useRoute, useRouter } from 'vue-router'

const route = useRoute()
const router = useRouter()
</script>

<template>
  <div class="page-shell">
    <header class="topbar">
      <button type="button" class="topbar-back" @click="router.push('/courses')">
        ← 返回课程
      </button>
      <h1 class="topbar-title">在线考试</h1>
    </header>
    <main class="page-body">
      <div class="card empty-state">
        <p class="placeholder-title">考试页面即将就绪</p>
        <p class="placeholder-sub">
          当前路由：{{ route.fullPath }}（由工单 T-20 接入考试作答与结果页）
        </p>
        <button type="button" class="btn btn-primary" @click="router.push('/courses')">
          返回我的课程
        </button>
      </div>
    </main>
  </div>
</template>

<style scoped>
.placeholder-title {
  margin: 0;
  font-size: 17px;
  font-weight: 700;
  color: var(--text);
}

.placeholder-sub {
  margin: 8px 0 18px;
  font-size: 13px;
  color: var(--text-muted);
}
</style>
