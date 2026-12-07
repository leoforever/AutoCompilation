import { defineStore } from 'pinia'
import { ref, computed } from 'vue'
import api from '@/utils/request'
import { getAuthToken, setAuthToken, clearAuthToken, setAuthUser, getAuthUser } from '@/utils/authToken'

export interface User {
  user_id: number
  username: string
  role: string
  is_active: boolean
  last_active?: string
}

export interface LoginResult {
  access_token: string
  token_type: string
  expires_in: number
}

export const useAuthStore = defineStore('auth', () => {
  const token = ref<string>(getAuthToken())
  const user = ref<User | null>(null)

  // 恢复登录态（token/user 可能同在 localStorage 或 sessionStorage）
  const savedUser = getAuthUser()
  if (savedUser) {
    try {
      user.value = JSON.parse(savedUser)
    } catch {}
  }

  const isLoggedIn = computed(() => !!token.value)
  const isAdmin = computed(() => user.value?.role === 'admin')

  async function login(username: string, password: string, remember = false) {
    const formData = new FormData()
    formData.append('username', username)
    formData.append('password', password)
    
    const res: any = await api.post('/auth/login', formData)
    
    token.value = res.data.access_token
    // 12-02 "记住我"做实：勾=localStorage（关浏览器仍在，JWT 24h 自然
    // 过期）；不勾=sessionStorage（关浏览器即失效）
    setAuthToken(res.data.access_token, remember)
    // 10-23 修复：login 响应里没有 user 对象（旧代码 res.user → undefined 落 localStorage，
    // user 一直 null → isAdmin false / 路由守卫把 admin 路由弹回 workbench）。补拉 /auth/me。
    await fetchMe()
    return res
  }

  async function register(payload: { username: string; password: string; email: string;
    real_name: string; department: string; disclaimer_version: string }) {
    const res: any = await api.post('/auth/register', payload)
    return res
  }

  function logout() {
    token.value = ''
    user.value = null
    clearAuthToken()
    // 12-04：断点恢复键跨账号串门根治①——同标签页换号登录时
    // sessionStorage 残键会把上个用户的在途任务端进工作台
    Object.keys(sessionStorage).filter(k => k.startsWith('workbench:'))
      .forEach(k => sessionStorage.removeItem(k))
  }

  async function fetchMe() {
    try {
      const res: any = await api.get('/auth/me')
      user.value = res.data
      setAuthUser(res.data)
    } catch {
      logout()
    }
  }

  return { token, user, isLoggedIn, isAdmin, login, register, logout, fetchMe }
})
