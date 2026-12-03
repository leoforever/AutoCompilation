<template>
  <div class="page">
    <div class="page-head">
      <div>
        <div class="page-title">用户权限管理</div>
        <div class="page-sub">普通用户 / 管理员权限区分</div>
      </div>
      <el-button type="primary" @click="openCreate">＋ 新增用户</el-button>
    </div>

    <!-- 注册审批（12-01）：有 pending/rejected 才露出 -->
    <div class="card" v-if="pendings.length" id="reg-approve-card" style="margin-bottom:14px">
      <div class="user-head"><h3>📝 注册待审批（{{ pendings.length }}）</h3></div>
      <el-table :data="pendings" stripe style="width: 100%">
        <el-table-column prop="real_name" label="姓名" width="110" />
        <el-table-column prop="username" label="用户名" width="130" />
        <el-table-column prop="department" label="部门" width="140" />
        <el-table-column prop="email" label="邮箱" min-width="180" />
        <el-table-column label="状态" width="90">
          <template #default="{ row }">
            <el-tag :type="row.reg_status === 'pending' ? 'warning' : 'danger'" size="small">
              {{ row.reg_status === 'pending' ? '待审批' : '已驳回' }}</el-tag>
          </template>
        </el-table-column>
        <el-table-column prop="submitted_at" label="提交时间" width="150" />
        <el-table-column label="操作" width="170">
          <template #default="{ row }">
            <el-button size="small" type="success" @click="doApprove(row, 'approve')">通过</el-button>
            <el-button size="small" type="danger" @click="doApprove(row, 'reject')">驳回</el-button>
          </template>
        </el-table-column>
      </el-table>
    </div>

    <!-- 注册历史（12-02）：全量注册流账号留档，供统计与追溯 -->
    <div class="card" id="reg-history-card" style="margin:14px 0">
      <div class="user-head">
        <h3>🗂 注册历史（{{ regsFiltered.length }}<template v-if="regsFiltered.length !== regs.length"> / {{ regs.length }}</template>）</h3>
        <div class="user-head-right" style="display:flex;gap:10px;align-items:center">
          <el-input v-model="regKw" placeholder="搜姓名/用户名/邮箱/部门" size="small" clearable style="width:220px" />
          <el-select v-model="regStatusF" size="small" placeholder="状态" style="width:110px">
            <el-option label="全部状态" value="" />
            <el-option label="待审批" value="pending" />
            <el-option label="已通过" value="approved" />
            <el-option label="已驳回" value="rejected" />
            <el-option label="已注销" value="deleted" />
          </el-select>
          <el-checkbox v-model="regShowDeleted" size="small" @change="loadRegs">含已注销</el-checkbox>
        </div>
      </div>
      <el-table :data="regsFiltered" stripe style="width: 100%" max-height="320">
        <el-table-column prop="real_name" label="姓名" width="110" />
        <el-table-column prop="username" label="用户名" width="130" />
        <el-table-column prop="department" label="部门" width="130" show-overflow-tooltip />
        <el-table-column prop="email" label="邮箱" min-width="170" show-overflow-tooltip />
        <el-table-column label="状态" width="100">
          <template #default="{ row }">
            <el-tag v-if="row.deleted" type="info" size="small">已注销</el-tag>
            <el-tag v-else :type="row.reg_status === 'approved' ? 'success' : row.reg_status === 'pending' ? 'warning' : 'danger'" size="small">
              {{ { approved: '已通过', pending: '待审批', rejected: '已驳回' }[row.reg_status as string] || row.reg_status }}</el-tag>
          </template>
        </el-table-column>
        <el-table-column prop="submitted_at" label="提交时间" width="150" />
        <el-table-column label="操作" width="150">
          <template #default="{ row }">
            <el-button size="small" @click="openRegTimeline(row)">时间线</el-button>
            <el-button v-if="!row.deleted" size="small" type="danger" plain @click="delReg(row)">删除</el-button>
          </template>
        </el-table-column>
      </el-table>
    </div>

    <!-- 注册时间线弹层 -->
    <el-dialog v-model="regTlVisible" :title="`注册时间线：${regTlName}`" width="560px">
      <el-timeline style="padding-left:4px">
        <el-timeline-item v-for="(e, i) in regTl" :key="i" :timestamp="formatDate(e.at)" placement="top"
                          :type="e.action === 'user_rejected' ? 'danger' : e.action === 'user_approved' ? 'success' : e.action === 'user_deleted' ? 'info' : 'primary'">
          <b>{{ ({ disclaimer_accepted: '签署免责声明', user_register_submit: '提交注册申请', user_register: '注册', user_approved: '审批通过', user_rejected: '审批驳回', user_deleted: '注销' } as any)[e.action] || e.action }}</b>
          <div style="color:#909399;font-size:12px">{{ e.actor }}{{ e.ip ? ' · ' + e.ip : '' }}</div>
        </el-timeline-item>
      </el-timeline>
      <el-empty v-if="!regTl.length" description="无留痕记录" :image-size="60" />
    </el-dialog>

    <div class="grid">
      <!-- 用户列表 -->
      <!-- 卡片顶部 + tab 切换 + 新增按钮 -->
      <div class="card">
        <div class="user-head">
          <h3>👥 用户列表</h3>
        </div>
        <el-table :data="users" stripe style="width: 100%">
            <el-table-column prop="username" label="用户名" width="160">
              <template #default="{ row }">
                {{ row.deleted_at ? (row.original_username || row.username) : row.username }}
                <el-tag v-if="row.deleted_at" type="info" size="small" style="margin-left:4px">已注销</el-tag>
              </template>
            </el-table-column>
          <el-table-column label="角色" width="90">
            <template #default="{ row }">
              <el-tag :type="row.role === 'admin' ? 'success' : 'primary'" size="small">
                {{ row.role === 'admin' ? '管理员' : '普通用户' }}
              </el-tag>
            </template>
          </el-table-column>
          <el-table-column prop="last_active" label="最近活跃" width="140" />
          <el-table-column label="状态" width="80">
            <template #default="{ row }">
              <el-tag :type="row.is_active ? 'success' : 'danger'" size="small">
                {{ row.is_active ? '正常' : '已禁用' }}
              </el-tag>
            </template>
          </el-table-column>
          <el-table-column label="操作" width="280">
            <template #default="{ row }">
              <!-- 预置 admin 保护矩阵（2026-10-28 口径修正：单指 username=admin
                   账号，区别于 admin 角色）：该行只留重置密码——本人可点、他人灰置
                   （后端 403 兜底）。其他 admin 角色行按普通矩阵走；注销对 admin
                   角色仍隐藏（delete 端点存量守卫）。已注销视图隐藏，恢复走 API -->
              <template v-if="row.username === 'admin'">
                <el-button size="small" type="warning" plain :disabled="row.user_id !== meId" @click="openResetPwd(row)">重置密码</el-button>
              </template>
              <template v-else-if="row.deleted_at"></template>
              <template v-else>
                <el-button size="small" @click="openEdit(row)">编辑</el-button>
                <el-button size="small" type="warning" plain @click="openResetPwd(row)">重置密码</el-button>
                <el-button
                  v-if="row.is_active"
                  size="small"
                  type="danger"
                  plain
                  :disabled="row.user_id === meId"
                  @click="toggleUser(row, false)"
                >禁用</el-button>
                <el-button
                  v-else
                  size="small"
                  type="success"
                  plain
                  @click="toggleUser(row, true)"
                >启用</el-button>
                <!-- admin 用户与本人不可删除 -->
                <el-button
                  v-if="row.role !== 'admin' && row.user_id !== meId"
                  size="small"
                  type="danger"
                  @click="removeUser(row)"
                >注销</el-button>
              </template>
            </template>
          </el-table-column>
        </el-table>
      </div>

    </div>

    <!-- 新增用户 -->
    <el-dialog v-model="createVisible" title="＋ 新增用户" width="420px">
      <el-form label-width="70px" @submit.prevent="doCreate">
        <el-form-item label="用户名">
          <el-input v-model="createForm.username" placeholder="3-50 字符" />
        </el-form-item>
        <el-form-item label="初始密码">
          <el-input v-model="createForm.password" type="password" show-password placeholder="至少 6 位" />
        </el-form-item>
        <el-form-item label="角色">
          <el-radio-group v-model="createForm.role">
            <el-radio value="user">普通用户</el-radio>
            <el-radio value="admin">管理员</el-radio>
          </el-radio-group>
        </el-form-item>
      </el-form>
      <template #footer>
        <el-button @click="createVisible = false">取消</el-button>
        <el-button type="primary" :loading="saving"
          :disabled="!createForm.username || createForm.password.length < 6" @click="doCreate">创建</el-button>
      </template>
    </el-dialog>

    <!-- 编辑用户（角色 + 状态） -->
    <el-dialog v-model="editVisible" :title="`✏ 编辑用户 — ${editTarget?.username || ''}`" width="420px">
      <el-form label-width="70px">
        <el-form-item label="角色">
          <el-radio-group v-model="editForm.role">
            <el-radio value="user">普通用户</el-radio>
            <el-radio value="admin">管理员</el-radio>
          </el-radio-group>
        </el-form-item>
        <el-form-item label="状态">
          <el-switch v-model="editForm.is_active" active-text="启用" inactive-text="禁用" />
        </el-form-item>
      </el-form>
      <template #footer>
        <el-button @click="editVisible = false">取消</el-button>
        <el-button type="primary" :loading="saving" @click="doEdit">保存</el-button>
      </template>
    </el-dialog>

    <!-- 重置密码 -->
    <el-dialog v-model="resetPwdVisible" :title="`🔑 重置密码 — ${resetPwdTarget?.username || ''}`" width="420px">
      <el-form @submit.prevent="doResetPwd">
        <el-form-item label="新密码">
          <el-input v-model="newPassword" type="password" show-password
            placeholder="至少 6 位" minlength="6" />
        </el-form-item>
        <div class="reset-hint">该用户当前密码将立即失效，用新密码登录。</div>
      </el-form>
      <template #footer>
        <el-button @click="resetPwdVisible = false">取消</el-button>
        <el-button type="primary" :loading="resetting" :disabled="newPassword.length < 6" @click="doResetPwd">
          确认重置
        </el-button>
      </template>
    </el-dialog>
  </div>
</template>

<script setup lang="ts">
import { ref, computed, onMounted } from 'vue'
import api from '@/utils/request'
import { fmtDateTime } from '@/utils/datetime'
import { ElMessage, ElMessageBox } from 'element-plus'
import { useAuthStore } from '@/stores/auth'

const auth = useAuthStore()
const meId = computed(() => auth.user?.user_id ?? -1)

const users = ref<any[]>([])
const saving = ref(false)

const createVisible = ref(false)
const createForm = ref({ username: '', password: '', role: 'user' })

const editVisible = ref(false)
const editTarget = ref<any>(null)
const editForm = ref({ role: 'user', is_active: true })

const resetPwdVisible = ref(false)
const resetPwdTarget = ref<any>(null)
const newPassword = ref('')
const resetting = ref(false)

function formatDate(dateStr: string) {
  if (!dateStr) return '-'
  return fmtDateTime(dateStr, { month: '2-digit', day: '2-digit', hour: '2-digit', minute: '2-digit' })
}

async function loadUsers() {
  // 已注销视图隐藏（2026-10-28 拍板：界面只留正常用户；恢复走后端 API）
  const res = await api.get('/admin/users', { params: { include_deleted: false } })
  users.value = (res.data || []).map((u: any) => ({
    ...u,
    last_active: formatDate(u.last_active)
  }))
  loadPendings()
  loadRegs()
}

// ── 注册历史（12-02）──
const regs = ref<any[]>([])
const regShowDeleted = ref(true)
const regKw = ref('')
const regStatusF = ref('')
const regsFiltered = computed(() => {
  let rows = regs.value
  if (regStatusF.value === 'deleted') rows = rows.filter(r => r.deleted)
  else if (regStatusF.value) rows = rows.filter(r => !r.deleted && r.reg_status === regStatusF.value)
  const kw = regKw.value.trim().toLowerCase()
  if (kw) rows = rows.filter(r => [r.real_name, r.username, r.email, r.department].some(v => (v || '').toLowerCase().includes(kw)))
  return rows
})
async function loadRegs() {
  try {
    const res: any = await api.get('/admin/users/registrations', { params: { include_deleted: regShowDeleted.value } })
    regs.value = (res.data || []).map((u: any) => ({ ...u, submitted_at: formatDate(u.submitted_at) }))
  } catch { regs.value = [] }
}
const regTlVisible = ref(false)
const regTlName = ref('')
const regTl = ref<any[]>([])
async function openRegTimeline(row: any) {
  regTlName.value = row.real_name || row.username
  try {
    const res: any = await api.get(`/admin/users/registrations/${row.user_id}/timeline`)
    regTl.value = res.data || []
  } catch { regTl.value = [] }
  regTlVisible.value = true
}
async function delReg(row: any) {
  try {
    await ElMessageBox.confirm(
      `彻底删除注册记录 "${row.real_name || row.username}"？\n用户行物理删除（不进注销列表），历史事件保留为匿名留痕；过审且有任务/工单者不可删。`,
      '删除确认', { type: 'warning', confirmButtonText: '彻底删除', cancelButtonText: '取消' })
  } catch { return }
  try {
    const res: any = await api.delete(`/admin/users/registrations/${row.user_id}`)
    ElMessage.success(res?.message || '已彻底删除')
    await loadRegs()
    loadPendings()
    loadUsers()
  } catch (e: any) {
    ElMessage.error(e?.response?.data?.detail || '删除失败')
  }
}

// ── 注册审批（12-01）──
const pendings = ref<any[]>([])
async function loadPendings() {
  try {
    const res: any = await api.get('/admin/users/pending-registrations')
    pendings.value = (res.data || []).map((u: any) => ({ ...u, submitted_at: formatDate(u.submitted_at) }))
  } catch { pendings.value = [] }
}
async function doApprove(row: any, action: 'approve' | 'reject') {
  let reason = ''
  if (action === 'reject') {
    try {
      const r: any = await ElMessageBox.prompt('请填写驳回原因（用户登录时可见，≥5字）', `驳回注册：${row.real_name}`, {
        inputValidator: (v: string) => (v && v.trim().length >= 5) || '原因不少于 5 字',
      })
      reason = r.value.trim()
    } catch { return }
  }
  try {
    const res: any = await api.post(`/admin/users/${row.user_id}/approve-registration`, { action, reason })
    ElMessage.success(res?.message || '已处理')
    await loadPendings()
    loadUsers()
  } catch (e: any) {
    ElMessage.error(e?.response?.data?.detail || '操作失败')
  }
}


function openCreate() {
  createForm.value = { username: '', password: '', role: 'user' }
  createVisible.value = true
}

async function doCreate() {
  saving.value = true
  try {
    const res: any = await api.post('/admin/users', createForm.value)
    ElMessage.success(res?.message || '用户已创建')
    createVisible.value = false
    loadUsers()
  } catch (e: any) {
    ElMessage.error(e?.response?.data?.detail || '创建失败')
  } finally {
    saving.value = false
  }
}

function openEdit(user: any) {
  editTarget.value = user
  editForm.value = { role: user.role, is_active: user.is_active }
  editVisible.value = true
}

async function doEdit() {
  if (!editTarget.value) return
  saving.value = true
  try {
    const res: any = await api.put(`/admin/users/${editTarget.value.user_id}`, editForm.value)
    ElMessage.success(res?.message || '用户已更新')
    editVisible.value = false
    loadUsers()
  } catch (e: any) {
    ElMessage.error(e?.response?.data?.detail || '保存失败')
  } finally {
    saving.value = false
  }
}

function openResetPwd(user: any) {
  resetPwdTarget.value = user
  newPassword.value = ''
  resetPwdVisible.value = true
}

async function doResetPwd() {
  if (!resetPwdTarget.value || newPassword.value.length < 6) return
  resetting.value = true
  try {
    const res: any = await api.put(
      `/admin/users/${resetPwdTarget.value.user_id}/password`,
      { new_password: newPassword.value }
    )
    ElMessage.success(res?.message || `用户 ${resetPwdTarget.value.username} 密码已重置`)
    resetPwdVisible.value = false
  } catch (e: any) {
    ElMessage.error(e?.response?.data?.detail || '重置失败')
  } finally {
    resetting.value = false
  }
}

async function toggleUser(user: any, isActive: boolean) {
  try {
    await api.put(`/admin/users/${user.user_id}`, { is_active: isActive })
    ElMessage.success(isActive ? '用户已启用' : '用户已禁用')
    loadUsers()
  } catch (e: any) {
    ElMessage.error(e?.response?.data?.detail || '操作失败')
  }
}

async function removeUser(user: any) {
  try {
    await ElMessageBox.confirm(
      `注销用户 ${user.username} 后将停用账号，TA 的所有任务/工单/经验/审计记录都会保留（统计照常可用），如需恢复可经后端 API 操作。\n\n如需彻底匿名化（GDPR 等场景），请在平台管理中处理。`,
      '注销用户',
      { type: 'warning', confirmButtonText: '确认注销', cancelButtonText: '取消', confirmButtonClass: 'el-button--danger' }
    )
  } catch { return }  // 用户取消
  try {
    const res: any = await api.delete(`/admin/users/${user.user_id}`)
    ElMessage.success(res?.message || '用户已注销')
    loadUsers()
  } catch (e: any) {
    ElMessage.error(e?.response?.data?.detail || '注销失败')
  }
}

// restoreUser 已从界面摘除（2026-10-28 拍板：已注销视图隐藏，恢复走
// POST /admin/users/{id}/restore 后端 API——能力在，入口不占界面）

onMounted(() => {
  loadUsers()
})
</script>

<style scoped>
.page-head { display: flex; justify-content: space-between; align-items: flex-start; margin-bottom: 14px }
.page-title { font-size: 18px; font-weight: 600; margin-bottom: 4px }
.page-sub { color: var(--text3); font-size: 12.5px }
.card { background: var(--card); border: 1px solid var(--border); border-radius: 10px; padding: 18px; margin-bottom: 16px }
.card h3 { font-size: 14.5px; font-weight: 600; margin-bottom: 12px }
.grid { display: grid; gap: 16px }
.reset-hint { color: var(--text3); font-size: 12px; margin-top: 4px }
.user-head { display: flex; justify-content: space-between; align-items: center; margin-bottom: 12px }
.user-head h3 { margin: 0 }
</style>
