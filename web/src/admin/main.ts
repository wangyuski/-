import { createApp } from 'vue'
import { configureApiHooks } from '../shared/api'
import App from './App.vue'
import { adminRouter } from './router'
import { adminAuth, clearAdminAuth } from './state/auth'
import './styles/admin.css'

configureApiHooks({
  onAuthRequired() {
    clearAdminAuth()
    const current = adminRouter.currentRoute.value
    if (current.path !== '/login') {
      const redirect = current.fullPath && current.fullPath !== '/' ? current.fullPath : undefined
      void adminRouter.replace({
        path: '/login',
        query: redirect ? { redirect } : undefined,
      })
    }
  },
  onPasswordChangeRequired() {
    adminAuth.mustChangePassword = true
    if (adminRouter.currentRoute.value.path !== '/password') {
      void adminRouter.replace('/password')
    }
  },
})

const app = createApp(App)
app.use(adminRouter)
app.mount('#app')
