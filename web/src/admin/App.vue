<script setup lang="ts">
import { computed } from 'vue'
import { useRoute } from 'vue-router'
import { useNetworkStatus } from '../shared/network'
import AdminLayout from './components/AdminLayout.vue'

const route = useRoute()
const { isOnline } = useNetworkStatus()

const isStandalone = computed(() => Boolean(route.meta.standalone))
</script>

<template>
  <div class="admin-app-root">
    <div v-if="!isOnline" class="offline-bar" role="status">
      网络已断开，正在重连…
    </div>

    <RouterView v-if="isStandalone" />
    <AdminLayout v-else>
      <RouterView />
    </AdminLayout>
  </div>
</template>

<style scoped>
.admin-app-root {
  min-height: 100vh;
}
</style>
