import { createApp } from 'vue'
import { configureApiHooks } from '../shared/api'
import App from './App.vue'
import { coachRouter } from './router'
import { clearCoachAuth, coachAuth, triggerSessionReplaced } from './state/auth'
import './styles/base.css'

configureApiHooks({
  onSessionReplaced(error) {
    triggerSessionReplaced(error.message)
  },
  onAuthRequired() {
    if (coachAuth.sessionReplacedVisible) {
      return
    }
    clearCoachAuth()
    const current = coachRouter.currentRoute.value
    if (current.path !== '/login') {
      void coachRouter.replace({
        path: '/login',
        query:
          current.fullPath && current.fullPath !== '/courses'
            ? { redirect: current.fullPath }
            : undefined,
      })
    }
  },
  onPinChangeRequired() {
    coachAuth.mustChangePin = true
    if (coachRouter.currentRoute.value.path !== '/pin') {
      void coachRouter.replace('/pin')
    }
  },
})

createApp(App).use(coachRouter).mount('#app')
