<template>
  <el-container v-if="authStore.isLoggedIn">
    <el-header height="56px" class="topbar">
      <div class="logo">龙</div>
      <div class="brand">
        龙芯智能编译平台
        <small>LoongArch Smart Compile Platform</small>
      </div>
      <div class="role-switch" v-if="authStore.isAdmin">
        <button 
          :class="{ active: role === 'user' }" 
          @click="setRole('user')"
        >用户前台</button>
        <button 
          :class="{ active: role === 'admin' }" 
          @click="setRole('admin')"
        >管理员后台</button>
      </div>
      <div class="spacer"></div>
      <el-input placeholder="搜索软件 / 工单 / 经验…" />
      <el-dropdown trigger="click" @visible-change="onBellOpen" popper-class="notify-pop">
        <el-badge :value="unreadCount" :hidden="!unreadCount" class="bell-badge">
          <el-button circle><img src="/emoji/1f514.svg" class="bell-ico" alt="消息" /></el-button>
        </el-badge>
        <template #dropdown>
          <div class="notify-panel">
            <div class="notify-head">
              <span>消息提醒</span>
              <el-button v-if="unreadCount" link type="primary" size="small" @click="markAllRead">全部已读</el-button>
            </div>
            <el-scrollbar max-height="320px">
              <div v-if="!notifList.length" class="notify-empty">暂无消息</div>
              <div v-for="nt in notifList" :key="nt.id" :class="['notify-item', { unread: nt.unread }]"
                   @click="openNotif(nt)">
                <div class="notify-title">{{ nt.title }}</div>
                <div v-if="nt.body" class="notify-body">{{ nt.body }}</div>
                <div class="notify-time">{{ fmtNotifTime(nt.created_at) }}</div>
              </div>
            </el-scrollbar>
          </div>
        </template>
      </el-dropdown>
      <el-dropdown @command="handleCommand">
        <el-avatar>{{ authStore.user?.username?.charAt(0) || 'U' }}</el-avatar>
        <template #dropdown>
          <el-dropdown-menu>
            <el-dropdown-item command="profile">个人中心</el-dropdown-item>
            <el-dropdown-item command="logout" divided>退出登录</el-dropdown-item>
          </el-dropdown-menu>
        </template>
      </el-dropdown>
    </el-header>

    <el-container>
      <el-aside width="210px" class="sidebar">
        <div class="sidebar-group">
          {{ role === 'user' ? '用户前台' : '管理员后台' }}
        </div>
        <div 
          v-for="item in menuItems" 
          :key="item.id"
          :class="['nav-item', { active: currentRoute === item.id }]"
          @click="navigateTo(item.id)"
        >
          <span class="ico"><img v-if="emojiSrc(item.ico)" :src="emojiSrc(item.ico)!" :alt="item.ico" class="ico-img" /><template v-else>{{ item.ico }}</template></span>
          {{ item.label }}
        </div>
      </el-aside>

      <el-main class="main">
        <router-view />
      </el-main>
    </el-container>
    <el-dialog v-model="pcDlg" title="个人中心" width="380px">
      <div style="margin-bottom:14px;color:var(--el-text-color-secondary);font-size:13px">
        当前账号：<b>{{ authStore.user?.username }}</b>（{{ authStore.user?.role === 'admin' ? '管理员' : '普通用户' }}）
      </div>
      <el-form :model="pcForm" label-width="80px" @submit.prevent="doChangePwd">
        <el-form-item label="原密码">
          <el-input v-model="pcForm.old" type="password" show-password autocomplete="current-password" />
        </el-form-item>
        <el-form-item label="新密码">
          <el-input v-model="pcForm.new" type="password" show-password autocomplete="new-password" placeholder="至少 6 位" />
        </el-form-item>
        <el-form-item label="确认新密码">
          <el-input v-model="pcForm.confirm" type="password" show-password autocomplete="new-password" />
        </el-form-item>
      </el-form>
      <template #footer>
        <el-button @click="pcDlg = false">取消</el-button>
        <el-button type="primary" :loading="pcBusy" @click="doChangePwd">修改密码</el-button>
      </template>
    </el-dialog>
  </el-container>
  
  <!-- 未登录时显示登录页 -->
  <router-view v-else />
</template>

<script setup lang="ts">
import { ref, reactive, computed, onMounted , watch } from 'vue'
import { emojiSrc } from '@/utils/emoji'
import { useRouter } from 'vue-router'
import api from '@/utils/request'
import { fmtDateTime } from '@/utils/datetime'

import { useAuthStore } from '@/stores/auth'
import { ElMessage } from 'element-plus'

const router = useRouter()
const pcDlg = ref(false)
const pcBusy = ref(false)
const pcForm = reactive({ old: '', new: '', confirm: '' })
async function doChangePwd() {
  if (!pcForm.old || !pcForm.new) { ElMessage.warning('请填写原密码与新密码'); return }
  if (pcForm.new.length < 6) { ElMessage.warning('新密码至少 6 位'); return }
  if (pcForm.new !== pcForm.confirm) { ElMessage.warning('两次新密码不一致'); return }
  pcBusy.value = true
  try {
    await api.post('/auth/change-password', { old_password: pcForm.old, new_password: pcForm.new })
    ElMessage.success('密码已修改，下次登录用新密码')
    pcDlg.value = false
  } catch (e: any) {
    ElMessage.error(e?.message || '修改失败')
  } finally { pcBusy.value = false }
}

// ── T12 消息提醒（一期纯拉取：route change 刷新 unread；无 WS）──
const unreadCount = ref(0)
const notifList = ref<any[]>([])
async function loadUnread() {
  // 未登录不抢跑（否则登录页即刷 401）；authStore 声明在后无碍——函数体在调用时求值
  if (!authStore.isLoggedIn) return
  try {
    const r: any = await api.get('/notifications/unread-count')
    unreadCount.value = r?.data?.count ?? 0
  } catch { /* 静默：提醒不阻塞主界面 */ }
}
async function onBellOpen(visible: boolean) {
  if (!visible) return
  try {
    const r: any = await api.get('/notifications', { params: { limit: 20 } })
    notifList.value = r?.data || []
  } catch { notifList.value = [] }
}
async function openNotif(nt: any) {
  if (nt.unread) { try { await api.post('/notifications/read', { id: nt.id }) } catch {} ; loadUnread() }
  if (nt.link) router.push(nt.link)
}
async function markAllRead() {
  try { await api.post('/notifications/read', { all: true }); loadUnread() } catch {}
}
function fmtNotifTime(s0: string) { return s0 ? fmtDateTime(s0, { month: '2-digit', day: '2-digit', hour: '2-digit', minute: '2-digit' }) : '' }
const authStore = useAuthStore()
// T15 修复（TDZ 事故：watch 的 getter 立即执行，引用后置声明的 authStore 必炸
// “Cannot access before initialization”，tsc 不抓箭头体内这种引用）：watch 必须在
// 被引用声明之后
watch(() => router.currentRoute.value.fullPath, loadUnread)   // 切页即拉平
watch(() => authStore.isLoggedIn, (v) => { if (v) loadUnread(); else { unreadCount.value = 0; notifList.value = [] } })
const role = ref<'user' | 'admin'>(authStore.isAdmin ? 'admin' : 'user')
// 10-23 修复：fetchMe 是异步的（onMounted 才拉），上面求值时 user 常为 null →
// admin 登录后侧栏停用户视图、须手点一次"管理员后台"才同步。身份到位后自动对齐。
watch(() => authStore.isAdmin, (v) => { if (v) role.value = 'admin' })

const menuItems = computed(() => {
  if (role.value === 'user') {
    return [
      { id: 'workbench', ico: '🚀', label: '在线编译工作台' },
      { id: 'tasks', ico: '📋', label: '编译任务管理' },
      { id: 'tickets', ico: '🐛', label: '问题上报中心' },
      { id: 'contributions', ico: '💡', label: '经验贡献中心' },
      // 12-02 暂屏蔽（客户端未上线，12-02 拍板）：恢复=解注释本行
      // { id: 'download', ico: '⬇️', label: '客户端下载入口' },
      { id: 'shelf', ico: '📦', label: '编译产物库' },
    ]
  } else {
    return [
      { id: 'dashboard', ico: '📊', label: '统计看板' },
      { id: 'tickets-admin', ico: '🎫', label: '报错工单管理' },
      { id: 'review', ico: '✅', label: 'Skill 经验审核' },
      { id: 'skilllib', ico: '📚', label: '经验库管理' },
      { id: 'artifactlib', ico: '📦', label: '货架管理' },   // v3：与前台"编译产物库"分名分面
      { id: 'systems-admin', ico: '🖥️', label: '目标系统管理' },
      { id: 'executors-admin', ico: '🐳', label: '编译执行机管理' },
      { id: 'users', ico: '👥', label: '用户权限管理' },
      { id: 'audit-logs', ico: '📋', label: '操作日志审计' },
      { id: 'qa-console', ico: '💬', label: '问答台' },
      // 问答台试用期（2026-10-30）：仅预置 admin 可见；放开=删此行 filter
    ].filter((i) => i.id !== 'qa-console' || authStore.user?.username === 'admin')
  }
})

const currentRoute = computed(() => router.currentRoute.value.name as string)

function setRole(r: 'user' | 'admin') {
  role.value = r
  // T9-U 10-23：切后台落统计看板、切前台落在线编译工作台（原先只换侧栏不跳转）
  router.push({ name: r === 'admin' ? 'dashboard' : 'workbench' })
}

function navigateTo(page: string) {
  router.push({ name: page })
}

function handleCommand(command: string) {
  if (command === 'logout') {
    authStore.logout()
    ElMessage.success('已退出登录')
    router.push('/login')
  } else if (command === 'profile') {
    pcForm.old = ''; pcForm.new = ''; pcForm.confirm = ''
    pcDlg.value = true
  }
}

onMounted(async () => {
  // 只有已登录用户才验证Token有效性
  if (authStore.token) {
    await authStore.fetchMe()
  }
})
</script>

<style>
:root {
  --primary: #3370ff;
  --primary-light: #e8f0ff;
  --success: #18b26b;
  --success-light: #e3f9f0;
  --warning: #f59e0b;
  --warning-light: #fef4e3;
  --danger: #ef4444;
  --danger-light: #fde8e8;
  --info: #6b7280;
  --bg: #f5f7fa;
  --card: #fff;
  --border: #e4e7ed;
  --text: #303133;
  --text2: #606266;
  --text3: #909399;
  --sidebar: #1f2d3d;
  --sidebar-active: #3370ff;
  --header-h: 56px;
}

* {
  margin: 0;
  padding: 0;
  box-sizing: border-box;
}

body {
  font-family: "PingFang SC", "Microsoft YaHei", sans-serif;
  background: var(--bg);
  color: var(--text);
}

.topbar {
  position: fixed;
  top: 0;
  left: 0;
  right: 0;
  height: var(--header-h);
  background: #fff;
  border-bottom: 1px solid var(--border);
  display: flex;
  align-items: center;
  padding: 0 20px;
  z-index: 100;
  gap: 14px;
}

.logo {
  width: 34px;
  height: 34px;
  border-radius: 8px;
  background: linear-gradient(135deg, #3370ff, #5b8cff);
  display: flex;
  align-items: center;
  justify-content: center;
  color: #fff;
  font-weight: 700;
  font-size: 15px;
}

.brand {
  font-weight: 600;
  font-size: 16px;
  white-space: nowrap;
}

.brand small {
  display: block;
  font-size: 11px;
  color: var(--text3);
  font-weight: 400;
}

.role-switch {
  margin-left: 8px;
  display: flex;
  background: var(--bg);
  border-radius: 8px;
  padding: 3px;
  gap: 2px;
}

.role-switch button {
  border: none;
  background: transparent;
  padding: 6px 14px;
  border-radius: 6px;
  cursor: pointer;
  font-size: 13px;
  color: var(--text2);
}

.role-switch button.active {
  background: var(--primary);
  color: #fff;
}

.spacer { flex: 1; }

.sidebar {
  position: fixed;
  top: var(--header-h);
  left: 0;
  bottom: 0;
  width: 210px;
  background: var(--sidebar);
  padding: 14px 0;
  overflow-y: auto;
  z-index: 90;
}

.sidebar-group {
  padding: 0 16px;
  font-size: 11px;
  color: #8ea0b5;
  text-transform: uppercase;
  letter-spacing: 0.5px;
  margin: 12px 0 6px;
}

.nav-item {
  display: flex;
  align-items: center;
  gap: 10px;
  padding: 10px 16px;
  color: #c3ccd8;
  cursor: pointer;
  border-left: 3px solid transparent;
  font-size: 13.5px;
}

.nav-item:hover {
  background: rgba(255, 255, 255, 0.06);
  color: #fff;
}

.nav-item.active {
  background: rgba(51, 112, 255, 0.18);
  color: #fff;
  border-left-color: var(--primary);
}

.nav-item .ico { width: 18px; text-align: center; }
.bell-badge { margin-right: 6px; }
.bell-ico { width: 18px; height: 18px; vertical-align: -4px; }
.notify-panel { width: 320px; padding: 4px 2px; }
.notify-head { display: flex; justify-content: space-between; align-items: center; padding: 6px 12px; font-weight: 600; border-bottom: 1px solid var(--border); }
.notify-empty { color: var(--text3); text-align: center; padding: 24px 0; font-size: 13px; }
.notify-item { padding: 10px 12px; cursor: pointer; border-bottom: 1px solid var(--border); }
.notify-item:hover { background: var(--bg2, rgba(128,128,128,.08)); }
.notify-item.unread .notify-title::before { content: '●'; color: var(--el-color-primary, #409eff); margin-right: 6px; font-size: 10px; }
.notify-title { font-size: 13px; }
.notify-body { font-size: 12px; color: var(--text3); margin-top: 3px; overflow: hidden; text-overflow: ellipsis; display: -webkit-box; -webkit-line-clamp: 2; -webkit-box-orient: vertical; }
.notify-time { font-size: 11px; color: var(--text3); margin-top: 4px; }
.nav-item .ico-img { width: 16px; height: 16px; vertical-align: -3px; }

.main {
  margin-left: 210px;
  margin-top: var(--header-h);
  padding: 20px 24px;
  min-height: calc(100vh - var(--header-h));
}
</style>
