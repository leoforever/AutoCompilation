/**
 * token 存储收敛层（12-02 "记住我"做实）：
 *   remember=true  → localStorage（关浏览器仍在，JWT 24h 自然过期）
 *   remember=false → sessionStorage（关浏览器即失效）
 * 全项目禁止裸读写 localStorage 拿 token——一律走本文件。
 */
const KEY = "token"
const UKEY = "user"

export function getAuthToken(): string {
  return localStorage.getItem(KEY) || sessionStorage.getItem(KEY) || ""
}

export function setAuthToken(token: string, remember: boolean) {
  clearAuthToken()
  ;(remember ? localStorage : sessionStorage).setItem(KEY, token)
}

export function clearAuthToken() {
  localStorage.removeItem(KEY)
  sessionStorage.removeItem(KEY)
  localStorage.removeItem(UKEY)
  sessionStorage.removeItem(UKEY)
}

/** user 快照与 token 同存储（否则关浏览器后 user 残留/token 已没了） */
export function setAuthUser(obj: unknown) {
  const store = localStorage.getItem(KEY) ? localStorage : sessionStorage
  store.setItem(UKEY, JSON.stringify(obj))
}

export function getAuthUser(): string {
  return localStorage.getItem(UKEY) || sessionStorage.getItem(UKEY) || ""
}
