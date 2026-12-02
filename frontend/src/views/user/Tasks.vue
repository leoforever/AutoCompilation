<template>
  <div class="page">
    <div class="page-title">编译任务管理</div>
    <div class="page-sub">历史任务查询 · 状态筛选 · 日志回看 · 产物二次下载</div>

    <div class="card">
      <div style="display:flex;gap:10px;margin-bottom:14px;align-items:center;flex-wrap:wrap">
        <el-select v-model="filterStatus" placeholder="全部状态" style="width:140px">
          <el-option label="全部状态" value="" />
          <el-option label="已完成" value="success" />
          <el-option label="编译中" value="compiling" />
          <el-option label="失败" value="failed" />
        </el-select>
        <el-input v-model="searchText" placeholder="搜索软件名 / 任务ID…" style="width:200px" />
        <!-- 提交人筛选：仅 admin（普通用户本就只见自己，无此需求） -->
        <el-select v-if="auth.isAdmin" v-model="filterUser" placeholder="全部提交人" clearable style="width:150px">
          <el-option v-for="u in userOptions" :key="u" :label="u" :value="u" />
        </el-select>
        <el-button @click="loadTasks">🔍 查询</el-button>
        <el-button type="primary" @click="$router.push('/workbench')">+ 新建编译</el-button>
      </div>

      <el-table :data="tasks" stripe style="width: 100%">
        <el-table-column prop="task_id" label="ID" width="120" />
        <el-table-column prop="software_name" label="软件" min-width="120" />
        <el-table-column prop="system_name" label="系统" min-width="140" show-overflow-tooltip />
        <el-table-column v-if="auth.isAdmin" prop="username" label="提交人" width="100" show-overflow-tooltip />
        <el-table-column v-if="auth.isAdmin" label="执行机" width="110" show-overflow-tooltip>
          <!-- 11-26 多执行机：归属只在派出去时显示，本机/存量=—（低噪声） -->
          <template #default="{ row }">
            <span v-if="row.executor_name && !row.executor_name.includes('本机')" class="muted">{{ row.executor_name }}</span>
            <span v-else class="muted">—</span>
          </template>
        </el-table-column>
        <el-table-column label="模式" width="80">
          <template #default="{ row }">
            <el-tag :type="row.compile_mode === 'container' ? 'primary' : 'warning'" size="small">
              {{ row.compile_mode === 'container' ? '云端' : '本地' }}
            </el-tag>
          </template>
        </el-table-column>
        <el-table-column label="状态" width="150">
          <template #default="{ row }">
            <el-tag :type="statusType(row.status)" size="small">{{ statusText(row.status) }}</el-tag>
            <!-- 编译成功但验证未过/中断（2026-11-02）：产物已保留可下载，如实标注 -->
            <el-tag v-if="row.artifact_partial" type="warning" size="small" style="margin-left:4px"
              title="编译已完成，但验证未通过或被中断；产物已保留，仅供排查，可能不可用">
              编译成功·验证未过
            </el-tag>
          </template>
        </el-table-column>
        <el-table-column prop="duration_seconds" label="耗时" width="80">
          <template #default="{ row }">
            {{ row.duration_seconds ? row.duration_seconds + '秒' : '-' }}
          </template>
        </el-table-column>
        <el-table-column label="产物" min-width="140">
          <template #default="{ row }">
            <span v-if="!row.artifact_path" class="muted">—</span>
            <el-tooltip v-else placement="right" effect="light" :show-after="200">
              <template #content>
                <div class="artifact-tip">
                  <div v-for="(l, i) in artifactTipLines(row)" :key="i">{{ l }}</div>
                </div>
              </template>
              <span style="cursor:help">{{ artifactSummary(row.artifact_path, row.bundle_size) }}</span>
            </el-tooltip>
          </template>
        </el-table-column>
        <el-table-column prop="created_at" label="时间" width="160">
          <template #default="{ row }">
            {{ formatDate(row.created_at) }}
          </template>
        </el-table-column>
        <el-table-column label="操作" width="340">
          <template #default="{ row }">
            <el-button size="small" @click="viewLog(row)">日志</el-button>
            <el-button v-if="row.status === 'success'" size="small" :loading="dlPct[row.task_id] !== undefined" @click="downloadArtifact(row)">{{ dlPct[row.task_id] === undefined ? '下载' : dlPct[row.task_id] > 0 ? '下载中 ' + dlPct[row.task_id] + '%' : '准备中…' }}</el-button>
            <el-button v-if="row.artifact_partial" size="small" type="warning"
              :loading="dlPct[row.task_id] !== undefined"
              title="编译已完成但验证未通过/中断；产物已保留，仅供排查，可能不可用"
              @click="downloadArtifact(row)">{{ dlPct[row.task_id] === undefined ? '下载（未验证产物）' : '下载中 ' + dlPct[row.task_id] + '%' }}</el-button>
            <el-button
              v-if="row.status === 'failed'"
              size="small"
              :type="existingTicketByTask.get(row.id) ? 'info' : 'danger'"
              :disabled="existingTicketByTask.has(row.id)"
              @click="reportTicket(row)">{{ existingTicketByTask.get(row.id) ? `已反馈 #${existingTicketByTask.get(row.id)}` : '一键上报' }}</el-button>
            <el-button
              v-if="row.status === 'success' || row.status === 'failed'"
              size="small"
              type="success"
              :loading="generatingDraftIds.has(row.id)"
              :disabled="generatingDraftIds.has(row.id)"
              @click="onGenerateDraft(row)">✨ 沉淀经验</el-button>
            <el-button v-if="row.status === 'submitted' || row.status === 'compiling'" size="small" type="warning" @click="cancelTask(row)">取消</el-button>
            <el-button v-if="row.status === 'success' || row.status === 'failed' || row.status === 'cancelled'" size="small" type="primary" @click="retryTask(row)">重试</el-button>
            <el-button v-if="isPresetAdmin" size="small" type="danger" plain
              :disabled="row.status === 'submitted' || row.status === 'compiling'"
              :title="(row.status === 'submitted' || row.status === 'compiling') ? '在途任务不可删除' : ''"
              @click="openDeleteTask(row)">删除</el-button>
          </template>
        </el-table-column>
      </el-table>

      <el-pagination
        v-model:current-page="pagination.page"
        v-model:page-size="pagination.pageSize"
        :total="pagination.total"
        layout="total, sizes, prev, pager, next"
        style="margin-top: 16px; justify-content: flex-end;"
        @change="loadTasks"
      />
    </div>

    <!-- 日志弹窗 -->
    <el-dialog v-model="logDialogVisible" :title="`📟 编译日志 #${currentTask?.task_id}`" width="700px">
      <div v-if="llmStatsLine" class="llm-stats-line">🧮 LLM 用量 —— {{ llmStatsLine }}</div>
      <div class="term">
        <div v-for="(line, idx) in currentLog" :key="idx" :class="['log-line', line.type]">{{ line.text }}</div>
      </div>
      <template #footer>
        <el-button @click="logDialogVisible = false">关闭</el-button>
      </template>
    </el-dialog>

    <!-- 报错工单提交（选填描述，附日志可选） -->
    <el-dialog v-model="ticketDraftVisible" title="📨 反馈问题" width="720px" :close-on-click-modal="false">
      <el-form label-width="100px">
        <el-form-item label="关联任务">
          <el-tag>#{{ ticketDraftForm.task_id }} · {{ ticketDraftForm.software_name }}</el-tag>
          <span class="muted" style="margin-left:8px;font-size:12px">管理员复现时需要这些信息</span>
        </el-form-item>
        <el-form-item label="标题" required>
          <el-input v-model="ticketDraftForm.title" maxlength="60" show-word-limit />
        </el-form-item>
        <el-form-item label="问题描述">
          <el-input v-model="ticketDraftForm.description" type="textarea" :rows="8" resize="vertical"
                    placeholder="可留空 —— 留空时自动附 build.log 末 50 行" />
        </el-form-item>
        <el-form-item>
          <el-checkbox v-model="ticketDraftIncludeLog">
            描述为空时自动附 build.log 末 50 行（默认勾选）
          </el-checkbox>
        </el-form-item>
        <el-form-item>
          <div class="muted" style="font-size:12px;line-height:1.5">
            💡 提示：管理员会在容器内启动编译 agent，能实际改源码、跑命令验证、生成经验
          </div>
        </el-form-item>
      </el-form>
      <template #footer>
        <el-button @click="ticketDraftVisible = false">取消</el-button>
        <el-button type="primary" :loading="ticketDrafting" @click="submitTicketDraft">提交工单</el-button>
      </template>
    </el-dialog>

    <!-- 经验草稿预览/编辑/提交 对话框（与 Workbench 共用逻辑） -->
    <el-dialog v-model="draftVisible" title="✨ AI 生成的经验草稿" width="780px" :close-on-click-modal="false">
      <el-alert
        type="success"
        :closable="false"
        show-icon
        title="由 AI 基于本任务日志总结；请检查后修改再提交，管理员审核通过后会入库到 Skill 库"
        style="margin-bottom: 12px"
      />
      <div class="field" style="margin-bottom: 10px">
        <label>Skill 名称（slug）</label>
        <el-input v-model="draftForm.skill_name" placeholder="如 ollama-openeuler-2403" />
      </div>
      <div class="field" style="margin-bottom: 10px">
        <label>类型</label>
        <el-radio-group v-model="draftForm.skill_type">
          <el-radio value="generic">通用（工具链 / 环境 / 错误经验）</el-radio>
          <el-radio value="specific">专用（单软件编译）</el-radio>
        </el-radio-group>
      </div>
      <div class="field">
        <label>SKILL.md 内容</label>
        <el-input v-model="draftForm.skill_content" type="textarea" :rows="18" resize="vertical" />
      </div>
      <template #footer>
        <el-button @click="draftVisible = false">取消</el-button>
        <el-button type="primary" :loading="submitting" @click="onSubmitDraft">提交审核</el-button>
      </template>
    </el-dialog>
  </div>
    <el-dialog v-model="retryDlg" title="重试编译任务（可修改后重试）" width="520px">
      <div v-if="retryTarget">
        <p style="margin:0 0 10px;color:var(--el-text-color-secondary);font-size:13px">
          源任务 {{ retryTarget.task_id }} —— 新任务将按下表创建，原任务记录不动。
        </p>
        <el-form label-width="90px">
          <el-form-item label="软件名称">
            <el-input v-model="retryForm.software_name" maxlength="100" />
          </el-form-item>
          <template v-if="retryTarget.source_type === 'git'">
            <el-form-item label="Git 地址">
              <el-input v-model="retryForm.git_url" placeholder="https:// 或 git://" />
            </el-form-item>
            <el-form-item label="分支">
              <el-input v-model="retryForm.git_branch" placeholder="留空用远端默认分支（如 main / master）" />
            </el-form-item>
          </template>
          <template v-else>
            <el-form-item label="源码包">
              <el-input :model-value="(retryTarget.source_path || '').split('/').pop() || '—'" readonly />
              <div style="font-size:12px;color:var(--el-text-color-secondary)">重试复用原上传包；要换新包请走"新建编译"上传。</div>
            </el-form-item>
          </template>
          <el-form-item label="目标系统">
            <span style="color:var(--el-text-color-regular)">{{ retryTarget.system_name || retryTarget.system_id }}</span>
            <span style="font-size:12px;color:var(--el-text-color-secondary);margin-left:8px">换系统请走新建</span>
          </el-form-item>
        </el-form>
      </div>
      <template #footer>
        <el-button @click="retryDlg = false">取消</el-button>
        <el-button type="primary" :loading="retrying" @click="doRetry">确定重试</el-button>
      </template>
    </el-dialog>
    <el-dialog v-model="delDlg" title="删除编译任务" width="440px">
      <div v-if="delTarget">
        <p>任务 <b>{{ delTarget.task_id }}</b>（{{ delTarget.software_name }}，{{ delTarget.status }}）</p>
        <p style="color:var(--el-text-color-secondary);font-size:13px">软删除：列表与统计不再可见；同 stem 合成记录（-R1/-R2）连带删除；由其上报的工单保留（任务栏显示已删除）。</p>
        <el-checkbox v-model="delPurge">同时清除磁盘产物目录与编译容器（不可恢复）</el-checkbox>
      </div>
      <template #footer>
        <el-button @click="delDlg = false">取消</el-button>
        <el-button type="danger" :loading="deleting" @click="doDeleteTask">确认删除</el-button>
      </template>
    </el-dialog>
</template>

<script setup lang="ts">
import { ref, reactive, computed, onMounted, onBeforeUnmount } from 'vue'
import { useRoute } from 'vue-router'
import api from '@/utils/request'
import { getAuthToken } from '@/utils/authToken'
import { parseServerDate } from '@/utils/datetime'
import { ElMessage, ElMessageBox } from 'element-plus'
import { fetchArtifactDownload } from '@/utils/download'

import { useAuthStore } from '@/stores/auth'

const tasks = ref<any[]>([])
const filterStatus = ref('')
const searchText = ref('')
const filterUser = ref('')      // 11-23 admin 按提交人筛选
const userOptions = ref<string[]>([])
const logDialogVisible = ref(false)
const currentTask = ref<any>(null)
const llmStatsLine = ref('')   // 11-23 日志弹窗头部 LLM 用量摘要
const currentLog = ref<any[]>([])

const pagination = ref({ page: 1, pageSize: 20, total: 0 })

async function loadTasks() {
  const params: any = {
    page: pagination.value.page,
    page_size: pagination.value.pageSize,
  }
  if (filterStatus.value) params.status = filterStatus.value
  if (searchText.value) params.search = searchText.value
  if (filterUser.value) params.user = filterUser.value
  
  const res: any = await api.get('/compile/tasks', { params })
  // /compile/tasks 直接返 {total, tasks}（没包 ApiResponse）—— 与单 task 接口不同
  tasks.value = res.tasks || []
  pagination.value.total = res.total || 0
}

function statusType(status: string) {
  const map: Record<string, '' | 'success' | 'warning' | 'danger' | 'info'> = {
    success: 'success',
    failed: 'danger',
    compiling: 'warning',
    submitted: 'info',
  }
  return map[status] || 'info'
}

function statusText(status: string) {
  const map: Record<string, string> = {
    success: '成功',
    failed: '失败',
    compiling: '编译中',
    submitted: '排队中',
  }
  return map[status] || status
}

function formatDate(dateStr: string) {
  // 完整日期时间 YYYY-MM-DD HH:MM（跨天任务也看得出来）
  // 10-23 时区修复：后端 naive UTC，parseServerDate 补 Z 按 UTC 解析再转本地
  const d = parseServerDate(dateStr)
  if (!d) return dateStr
  const pad = (n: number) => String(n).padStart(2, '0')
  return `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())} ` +
         `${pad(d.getHours())}:${pad(d.getMinutes())}`
}

// artifact_path 是 JSON 字符串：文件 {name,size}；目录 {name:'x/', type:'dir', files}（不记磁盘和）
// 解析单源：列内摘要与悬停清单共用（容器内 path 不外漏——人看的地方只出现业务信息）
function artifactItems(artifactPath: string): { name: string; type?: string; size?: number; files?: number }[] {
  try {
    const arr = JSON.parse(artifactPath)
    return Array.isArray(arr) ? arr : []
  } catch {
    return []
  }
}

// 悬停人话清单：逐行 "名称 · 大小/含N文件"，尾行打包体积（bundle_size=artifacts.tar.gz 真实字节）
function artifactTipLines(row: any): string[] {
  const items = artifactItems(row.artifact_path || '')
  if (!items.length) return []
  const lines = items.map(it =>
    it.type === 'dir' || it.files
      ? `${it.name} · 含 ${it.files ?? '?'} 个文件`
      : `${it.name} · ${formatSize(it.size || 0)}`)
  const total = row.bundle_size ?? items.reduce((s: number, a: any) => s + (a.size || 0), 0)
  lines.push(`打包下载 ${formatSize(total)}${row.bundle_size ? '' : '≈'}（${row.bundle_size ? '真实包大小' : '按清单估算'}）`)
  return lines
}

// 摘要：首条目名 + 其余计数 + 真实下载体积（bundle_size=artifacts.tar.gz 字节，无包回退清单和标≈）
function artifactSummary(artifactPath: string, bundleSize?: number): string {
  const arr = artifactItems(artifactPath)
  if (!arr.length) return '—'
  const name = arr[0].name || '?'
  const totalBytes = bundleSize ?? arr.reduce((s: number, a: any) => s + (a.size || 0), 0)
  const sizeStr = formatSize(totalBytes) + (bundleSize ? '' : '≈')
  if (arr.length === 1) return `${name} (${sizeStr})`
  return `${name} +${arr.length - 1}个 (${sizeStr})`
}

function formatSize(bytes: number): string {
  if (bytes < 1024) return `${bytes} B`
  if (bytes < 1024 * 1024) return `${(bytes / 1024).toFixed(1)} KB`
  if (bytes < 1024 * 1024 * 1024) return `${(bytes / 1024 / 1024).toFixed(1)} MB`
  return `${(bytes / 1024 / 1024 / 1024).toFixed(2)} GB`
}

async function viewLog(task: any) {
  currentTask.value = task
  // 11-23 用量账：日志弹窗头部一行 LLM 消耗摘要（详情接口顺带取，失败静默）
  llmStatsLine.value = ''
  api.get(`/compile/tasks/${task.task_id}`).then((d: any) => {
    const arr = (d?.data?.llm_stats || d?.llm_stats || []) as any[]
    if (!arr.length) return
    const f = (n: number) => n >= 10000 ? (n / 1000).toFixed(1) + 'K' : String(n)
    llmStatsLine.value = arr.map(s =>
      `${s.model}: ${s.calls} 次 · 输入 ${f(s.input)}(缓存 ${f(s.cache_read)}) · 输出 ${f(s.output)}(思考 ${f(s.reasoning)}) · LLM ${Math.round(s.seconds)}s`
      + (s.usage_missing ? ' ⚠网关未回账' : '')).join('；')
  }).catch(() => {})
  const res: any = await api.get(`/compile/tasks/${task.task_id}/log`)
  // axios 拦截器已 unwrap response.data，res 直接是 {task_id, log}
  const log = res.log || res.data?.log || ''
  // 解析 [HH:MM:SS] [LEVEL] 前缀分级（与 Workbench mapLevel 对齐；旧版按 [OK] 关键词全对不上后端的 SUCCESS/DEBUG）
  currentLog.value = log.split('\n').filter((l: string) => l.trim()).map((line: string) => {
    const m = line.match(/^\[[^\]]*\d{2}:\d{2}:\d{2}[^\]]*\]\s+\[(\w+)\]\s+(.*)$/)
    if (m) return { text: line, type: mapLevel(m[1]) }
    return { text: line, type: 'info' }
  })
  logDialogVisible.value = true
}

function mapLevel(level: string): string {
  switch (level) {
    case 'ERROR': return 'err'
    case 'WARN': return 'warn'
    case 'SUCCESS': return 'ok'
    case 'DEBUG': return 'dim'
    default: return 'info'
  }
}

const dlPct = ref<Record<string, number>>({})

async function downloadArtifact(task: any) {
  const taskId = task.task_id
  if (!taskId) {
    ElMessage.warning('无 task_id')
    return
  }
  // 下载单源 fetchArtifactDownload（utils/download.ts：流式进度 + 后端展示名 + A3 人话透传）
  dlPct.value[taskId] = 0
  try {
    const { blob, name } = await fetchArtifactDownload(
      `/api/compile/tasks/${taskId}/artifacts/download`, `${taskId}-artifacts.tar.gz`,
      (p) => { dlPct.value[taskId] = p },
    )
    const url = URL.createObjectURL(blob)
    const a = document.createElement('a')
    a.href = url
    a.download = name
    document.body.appendChild(a)
    a.click()
    document.body.removeChild(a)
    URL.revokeObjectURL(url)
  } catch (err: any) {
    ElMessage.error('下载失败：' + (err?.message || err))
  } finally {
    delete dlPct.value[taskId]
  }
}

const ticketDraftVisible = ref(false)
const ticketDrafting = ref(false)
const ticketDraftIncludeLog = ref(true)
const ticketDraftForm = reactive({
  task_id: 0 as number,
  software_name: '',
  title: '',
  description: '',
})
const existingTicketByTask = ref<Map<number, number>>(new Map())  // task.id → ticket_id

// 查 task 是否已有 pending/processing 工单（决定按钮文案）
async function loadExistingTickets() {
  try {
    const r: any = await api.get('/tickets/my')
    const map = new Map<number, number>()
    for (const t of (r.data || [])) {
      if ((t.status === 'pending' || t.status === 'processing') && t.task_id) {
        map.set(t.task_id, t.ticket_id)
      }
    }
    existingTicketByTask.value = map
  } catch {}
}

async function reportTicket(task: any) {
  // 已有工单 → 跳过去看
  const existing = existingTicketByTask.value.get(task.id)
  if (existing) {
    ElMessage.info(`任务 #${task.task_id} 已有工单 #${existing}，跳转到工单中心`)
    window.location.href = `/tickets#${existing}`
    return
  }
  // 直接打开提交对话框（不去 AI 草稿端点）
  ticketDrafting.value = false
  ticketDraftForm.task_id = task.id
  ticketDraftForm.software_name = task.software_name
  ticketDraftForm.title = `[失败] ${task.software_name}`
  ticketDraftForm.description = ''  // 选填（留空会自动附 build.log 末 50 行）
  ticketDraftIncludeLog.value = true
  ticketDraftVisible.value = true
}

async function submitTicketDraft() {
  if (!ticketDraftForm.title.trim()) {
    ElMessage.warning('标题不能为空')
    return
  }
  try {
    const r: any = await api.post('/tickets/report', {
      task_id: ticketDraftForm.task_id,
      source: 'client',
      title: ticketDraftForm.title.trim(),
      description: ticketDraftForm.description.trim() || undefined,  // 选填
      include_log_tail: ticketDraftIncludeLog.value,
    })
    if (r?.code === 200) {
      ElMessage.success(`工单 #${r.data.ticket_id} 已提交，等待管理员处理`)
      ticketDraftVisible.value = false
      loadExistingTickets()
    } else {
      ElMessage.error(r?.message || '提交失败')
    }
  } catch (e: any) {
    ElMessage.error(e?.response?.data?.detail || '提交失败')
  }
}

async function cancelTask(task: any) {
  try {
    await ElMessageBox.confirm(
      `确认取消任务 #${task.task_id}？\n容器会被停止，worker 下个检查点感知后退出。`,
      '取消编译任务',
      { confirmButtonText: '确认取消', cancelButtonText: '不取消', type: 'warning' }
    )
  } catch {
    return  // 用户取消
  }
  try {
    const r: any = await api.post(`/compile/tasks/${task.task_id}/cancel`)
    if (r?.code === 200) {
      ElMessage.success('已取消')
      loadTasks()  // 刷新列表
    } else {
      ElMessage.error(r?.message || '取消失败')
    }
  } catch (e: any) {
    ElMessage.error(e?.response?.data?.detail || e?.message || '取消失败')
  }
}

async function retryTask(task: any) {
  // 11-20 设计 B：预填可编辑弹框（不改任何字段直接确定 = 旧行为逐字等价）
  retryTarget.value = task
  retryForm.software_name = task.software_name || ''
  retryForm.git_url = task.git_url || ''
  retryForm.git_branch = task.git_branch || ''
  retryDlg.value = true
}

const retryDlg = ref(false)
const retryTarget = ref<any>(null)
const retryForm = reactive({ software_name: '', git_url: '', git_branch: '' })
const retrying = ref(false)

async function doRetry() {
  const t = retryTarget.value
  if (!t) return
  // 只把"改过的"字段放进载荷——后端审计据此写"改动了 xxx"，全量提交会虚报改动
  const body: any = {}
  if (retryForm.software_name !== (t.software_name || '')) body.software_name = retryForm.software_name
  if (t.source_type === 'git') {
    if (retryForm.git_url !== (t.git_url || '')) body.git_url = retryForm.git_url
    if (retryForm.git_branch !== (t.git_branch || '')) body.git_branch = retryForm.git_branch
  }
  retrying.value = true
  try {
    const r: any = await api.post(`/compile/tasks/${t.task_id}/retry`, Object.keys(body).length ? body : undefined)
    if (r?.code === 200) {
      ElMessage.success(`已创建新任务：${r.data.new_task_id}`)
      retryDlg.value = false
      loadTasks()
    } else {
      ElMessage.error(r?.message || '重试失败')
    }
  } catch (e: any) {
    ElMessage.error(e?.response?.data?.detail || e?.message || '重试失败')
  } finally {
    retrying.value = false
  }
}

// ============== AI 经验草稿（手动触发，与 Workbench 同逻辑）==============
const draftVisible = ref(false)
const submitting = ref(false)
// 多任务行并行生成可能同时进行，按 id 区分 loading 态
const generatingDraftIds = ref<Set<number>>(new Set())
// 持久提示（duration: 0）：让用户知道正在调用 LLM 生成草稿（可能较慢）
const pendingMsg = ref<any>(null)
function showPendingMsg(task: any) {
    // DB 主键（#366）对用户不可识别——用列表同款：软件名+业务任务号（T-…-E8AFFE）
    hidePendingMsg()
    pendingMsg.value = ElMessage({
        message: `正在为 ${task.software_name || ''}（${task.task_id || ''}）生成 AI 经验草稿（约 1~4 分钟，请稍候）…`,
        type: 'info',
        duration: 0,
        showClose: false,
    })
}
function hidePendingMsg() {
    if (pendingMsg.value) {
        try { pendingMsg.value.close() } catch {}
        pendingMsg.value = null
    }
}
// 当前正在操作的任务（含 system_id，提交时用）
const draftTask = ref<any>(null)
const draftForm = reactive({
  skill_name: '',
  skill_type: 'specific' as 'generic' | 'specific',
  skill_content: '',
})

// 业务 task_id → DB 主键 id
async function fetchTaskDbId(taskId: string): Promise<number> {
  const r: any = await api.get(`/compile/tasks/${taskId}`)
  const t = r?.data ?? r
  if (t && typeof t.id === 'number') return t.id
  throw new Error('无法解析 task 主键 id')
}

async function onGenerateDraft(task: any) {
  if (generatingDraftIds.value.has(task.id)) return  // 防重复点
  draftTask.value = task
  generatingDraftIds.value.add(task.id)
  // 触发响应式（Set 不会自动追踪，需替换）
  generatingDraftIds.value = new Set(generatingDraftIds.value)
  showPendingMsg(task)
  try {
    const dbId = await fetchTaskDbId(task.task_id)
    // 批2-乙+SSE（2026-10-26）：异步任务秒回（同步等 LLM 会占死事件循环卡全站），
    // SSE 终态即时推送，断连重连一次后降级轮询兜底
    // 状态优先（2026-10-27）：done→秒开已有结果（不重烧 LLM）；running→挂 SSE 等终态；
    // error/none→才 POST 起新 job——修「结果已就绪但页面挂着重试，用户反复点=反复重跑」
    const st: any = await api.get('/experience/generate-draft/status', { params: { task_id: dbId } })
    const d0 = st?.data ?? {}
    if (d0.status === 'done' && d0.result) {
      applyDraft(d0.result); draftVisible.value = true; finishDraftUI(task.id); return
    }
    if (d0.status === 'running') { watchDraftSSE(dbId); return }
    await api.post('/experience/generate-draft', { task_id: dbId })
    watchDraftSSE(dbId)
  } catch (e: any) {
    const msg = e?.response?.data?.detail || e?.response?.data?.message || e?.message || String(e)
    ElMessage.error('草稿生成启动失败：' + msg)
    generatingDraftIds.value.delete(task.id)
    generatingDraftIds.value = new Set(generatingDraftIds.value)
    hidePendingMsg()
  }
}

let _draftPollTimer: any = null
let _pollFails = 0   // 轮询降级连续失败计数（声明随轮询函数区放置）
function stopDraftPolling() {
  if (_draftPollTimer) { clearInterval(_draftPollTimer); _draftPollTimer = null }
}
function finishDraftUI(taskId: number) {
  stopDraftPolling()
  generatingDraftIds.value.delete(taskId)
  generatingDraftIds.value = new Set(generatingDraftIds.value)
  hidePendingMsg()
}
function pollDraftStatus(dbId: number) {
  stopDraftPolling()
  _draftPollTimer = setInterval(async () => {
    const tid = draftTask.value?.id
    try {
      const r: any = await api.get('/experience/generate-draft/status', { params: { task_id: dbId } })
      const d = r?.data ?? {}
      _pollFails = 0
      if (d.status === 'done' && d.result) {
        applyDraft(d.result)
        draftVisible.value = true
        finishDraftUI(tid)
      } else if (d.status === 'error') {
        ElMessage.error('草稿生成失败：' + (d.error || '未知错误'))
        finishDraftUI(tid)
      }
      // running：duration:0 灰条继续挂着，3s 后再查
    } catch {
      _pollFails += 1
      if (_pollFails >= 5) {   // 修"一次抖动即弃"：连续 5 次（15s）才认输
        ElMessage.error('草稿状态查询失败（连续 5 次）')
        finishDraftUI(tid)
      }
    }
  }, 3000)
}

// —— SSE 快通道（2026-10-26 方案 A）：终态即时推送；断流自动重连一次，
//    仍失败降级 3s 轮询（/generate-draft/status 兜底通道保留，推拉结合）——
function applyDraft(res: any) {
  draftForm.skill_name = res.skill_name || ''
  draftForm.skill_type = (res.skill_type === 'generic' || res.skill_type === 'specific') ? res.skill_type : 'specific'
  draftForm.skill_content = res.draft_content || ''
}
let _draftAbort: AbortController | null = null
function stopDraftWatch() {
  stopDraftPolling()
  if (_draftAbort) { try { _draftAbort.abort() } catch {} _draftAbort = null }
}
async function watchDraftSSE(dbId: number, attempt = 0) {
  const baseURL = (api.defaults?.baseURL || '').replace(/\/$/, '') || window.location.origin
  const token = getAuthToken()
  _draftAbort = new AbortController()
  try {
    // baseURL 已是 '/api'，路径不再叠 /api（曾错写成 baseURL+'/api/...' → /api/api/ 404）
    const resp = await fetch(`${baseURL}/experience/generate-draft/stream?task_id=${dbId}`, {
      headers: { 'Authorization': `Bearer ${token}` },
      signal: _draftAbort.signal,
    })
    if (!resp.ok || !resp.body) throw new Error(`stream HTTP ${resp.status}`)
    const reader = resp.body.getReader()
    const decoder = new TextDecoder()
    let buf = ''
    let terminal = false
    while (true) {
      const { done, value } = await reader.read()
      if (done) break
      buf += decoder.decode(value, { stream: true })
      let idx
      while ((idx = buf.indexOf('\n\n')) >= 0) {
        const chunk = buf.slice(0, idx); buf = buf.slice(idx + 2)
        const line = chunk.split('\n').find(l => l.startsWith('data: '))
        if (!line) continue   // ": ping" 心跳直接忽略
        const d = JSON.parse(line.slice(6))
        if (d.type === 'done' && d.result) {
          applyDraft(d.result)
          draftVisible.value = true
          finishDraftUI(draftTask.value?.id)
          terminal = true
        } else if (d.type === 'error') {
          ElMessage.error('草稿生成失败：' + (d.message || '未知错误'))
          finishDraftUI(draftTask.value?.id)
          terminal = true
        } else if (d.type === 'none' || d.type === 'timeout') {
          terminal = true   // 后端没了/超时：走轮询兜底
          pollDraftStatus(dbId)
        }
      }
      if (terminal) return
    }
    // 流自然断开仍无终态（代理闲置断连等）
    if (attempt === 0) { await new Promise(r => setTimeout(r, 1000)); watchDraftSSE(dbId, 1) }
    else pollDraftStatus(dbId)
  } catch (e: any) {
    if (e?.name === 'AbortError') return   // 组件卸载主动掐，安静退出
    if (attempt === 0) { await new Promise(r => setTimeout(r, 1000)); watchDraftSSE(dbId, 1) }
    else pollDraftStatus(dbId)
  }
}

async function onSubmitDraft() {
  const task = draftTask.value
  if (!task) return
  if (!draftForm.skill_name.trim()) { ElMessage.warning('请填写 Skill 名称'); return }
  if (!draftForm.skill_content.trim() || draftForm.skill_content.length < 10) {
    ElMessage.warning('SKILL.md 内容不能为空（至少 10 字）'); return
  }
  submitting.value = true
  try {
    const dbId = await fetchTaskDbId(task.task_id)
    await api.post('/experience/submit', {
      task_id: dbId,
      skill_name: draftForm.skill_name.trim(),
      skill_type: draftForm.skill_type,
      skill_content: draftForm.skill_content,
      system_id: task.system_id,
    })
    ElMessage.success('已提交经验沉淀请求，等待管理员审核')
    draftVisible.value = false
  } catch (e: any) {
    const msg = e?.response?.data?.detail || e?.response?.data?.message || e?.message || String(e)
    ElMessage.error('提交失败：' + msg)
  } finally {
    submitting.value = false
  }
}

const route = useRoute()
const auth = useAuthStore()
const isPresetAdmin = computed(() => auth.user?.username === 'admin')
const delDlg = ref(false)
const delPurge = ref(false)
const deleting = ref(false)
const delTarget = ref<any>(null)
function openDeleteTask(row: any) { delTarget.value = row; delPurge.value = false; delDlg.value = true }
async function doDeleteTask() {
  deleting.value = true
  try {
    const r: any = await api.delete(`/admin/tasks/${delTarget.value.id}${delPurge.value ? '?purge=true' : ''}`)
    const d = r?.data || {}
    ElMessage.success(`已删除 ${d.task_id || ''}${(d.cascade_r || []).length ? `（连带 ${d.cascade_r.length} 条合成记录）` : ''}${(d.purged || []).length ? `，清除 ${d.purged.length} 项磁盘/容器` : ''}`)
    delDlg.value = false
    loadTasks()
  } catch (e: any) {
    ElMessage.error(e?.message || '删除失败')
  } finally { deleting.value = false }
}
async function loadUserOptions() {
  // 提交人下拉=真实提交过任务的人（去重），而非全体用户——筛了必有所得
  if (!auth.isAdmin) return
  try {
    const res: any = await api.get('/compile/tasks', { params: { page: 1, page_size: 100 } })
    const seen = new Set<string>()
    for (const t of (res.tasks || [])) if (t.username) seen.add(t.username)
    userOptions.value = [...seen].sort()
  } catch { /* 拉不到就留空下拉，不炸页面 */ }
}
onMounted(async () => {
  await loadTasks()
  loadUserOptions()
  loadExistingTickets()
  // T12 通知深链：/tasks?focus=<task_id> 自动打开该任务日志（消费后即清参数，防刷新重弹）
  const f = route.query.focus as string
  if (f) {
    const hit = tasks.value.find((t: any) => t.task_id === f)
    if (hit) viewLog(hit)
    const q = new URLSearchParams(location.search); q.delete('focus')
    history.replaceState(null, '', location.pathname + (q.toString() ? '?' + q.toString() : ''))
  }
})
onBeforeUnmount(() => { stopDraftWatch(); hidePendingMsg() })   // 卸载停流+收全局灰条（duration:0 不随路由销毁）

</script>

<style scoped>
.page-title { font-size: 18px; font-weight: 600; margin-bottom: 4px }
.page-sub { color: var(--text3); font-size: 12.5px; margin-bottom: 18px }
.card { background: var(--card); border: 1px solid var(--border); border-radius: 10px; padding: 18px; margin-bottom: 16px }
.muted { color: var(--text3); font-size: 12px }
.artifact-tip { line-height: 1.7; font-size: 12.5px; max-width: 340px }
.llm-stats-line { margin: 0 0 10px; padding: 8px 12px; background: #f0f9ff; border: 1px solid #bae6fd; border-radius: 8px; font-size: 12.5px; color: #075985; line-height: 1.6 }
.term { background: #0f172a; color: #cbd5e1; border-radius: 8px; padding: 14px; font-family: monospace; font-size: 12.5px; max-height: 400px; overflow: auto; line-height: 1.7 }
.log-line.ok { color: #4ade80 }
.log-line.err { color: #f87171 }
.log-line.warn { color: #fbbf24 }
.log-line.dim { color: #64748b }
.log-line.info { color: #cbd5e1 }
</style>