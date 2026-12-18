import { onBeforeUnmount, onMounted, ref } from 'vue'

export function useNetworkStatus() {
  const isOnline = ref<boolean>(typeof navigator !== 'undefined' ? navigator.onLine : true)

  const handleOnline = () => {
    isOnline.value = true
  }
  const handleOffline = () => {
    isOnline.value = false
  }

  onMounted(() => {
    window.addEventListener('online', handleOnline)
    window.addEventListener('offline', handleOffline)
  })

  onBeforeUnmount(() => {
    window.removeEventListener('online', handleOnline)
    window.removeEventListener('offline', handleOffline)
  })

  return { isOnline }
}
