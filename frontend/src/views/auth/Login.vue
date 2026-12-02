<template>
  <div class="login-container">
    <div class="login-box">
      <div class="login-header">
        <div class="logo">龙</div>
        <h1>龙芯智能编译平台</h1>
        <p>LoongArch Smart Compile Platform</p>
      </div>

      <el-form
        ref="formRef"
        :model="form"
        :rules="rules"
        class="login-form"
        @submit.prevent="handleLogin"
      >
        <el-form-item prop="username">
          <el-input
            v-model="form.username"
            placeholder="用户名"
            prefix-icon="User"
            size="large"
            clearable
          />
        </el-form-item>

        <el-form-item prop="password">
          <el-input
            v-model="form.password"
            type="password"
            placeholder="密码"
            prefix-icon="Lock"
            size="large"
            show-password
            @keyup.enter="handleLogin"
          />
        </el-form-item>

        <div class="login-options">
          <el-checkbox v-model="form.remember">记住我</el-checkbox>
          <!-- 注册入口：后端开放开关决定显隐（12-01 审批流） -->
          <el-link v-if="allowSelfRegister" type="primary" underline="never" @click="openRegister">注册账号</el-link>
        </div>

        <el-form-item>
          <el-button
            type="primary"
            size="large"
            :loading="loading"
            class="login-btn"
            @click="handleLogin"
          >
            登 录
          </el-button>
        </el-form-item>
      </el-form>
      <div class="login-footer">
        登录即表示同意
        <el-link type="primary" underline="never" @click="openDisclaimer">《使用免责声明》</el-link>
      </div>
    </div>

    <!-- 免责声明弹层：正文取自静态文件 /disclaimer.txt，改文案不动代码 -->
    <el-dialog v-model="showDisclaimer" title="使用免责声明" width="720px" top="6vh">
      <div class="disclaimer-body">{{ disclaimerText || '加载中…' }}</div>
      <template #footer>
        <el-button @click="showDisclaimer = false">关闭</el-button>
      </template>
    </el-dialog>

    <!-- 注册弹窗（12-01 审批流：第一步签免责，第二步填资料；提交=待审批） -->
    <el-dialog v-if="allowSelfRegister" v-model="showRegister" title="注册账号" width="640px" top="6vh"
               :close-on-click-modal="false">
      <!-- 第一步：免责声明 -->
      <div v-if="regStep === 1">
        <p style="margin:0 0 8px;color:#666;font-size:13px">注册前请完整阅读并同意以下免责声明：</p>
        <div class="disclaimer-body" ref="regDisclaimerBox" @scroll="onRegDisclaimerScroll"
             style="border:1px solid #e4e7ed;border-radius:6px;padding:12px 16px;max-height:46vh">{{ regDisclaimerText || '加载中…' }}</div>
        <el-checkbox v-model="regAgreed" :disabled="!regDisclaimerRead" style="margin-top:10px">
          我已阅读并同意《使用免责声明》
          <span v-if="!regDisclaimerRead" style="color:#e6a23c;font-size:12px">（请先滚动阅读全文）</span>
        </el-checkbox>
      </div>
      <!-- 第二步：资料表 -->
      <el-form v-else :model="registerForm" :rules="registerRules" ref="regFormRef" label-width="80px">
        <el-form-item label="用户名" prop="username"><el-input v-model="registerForm.username" placeholder="3-50字符" /></el-form-item>
        <el-form-item label="姓名" prop="real_name"><el-input v-model="registerForm.real_name" placeholder="真实姓名" /></el-form-item>
        <el-form-item label="部门" prop="department"><el-input v-model="registerForm.department" placeholder="所在部门" /></el-form-item>
        <el-form-item label="邮箱" prop="email"><el-input v-model="registerForm.email" placeholder="用于联系，不公开" /></el-form-item>
        <el-form-item label="密码" prop="password"><el-input v-model="registerForm.password" type="password" placeholder="≥8位，含字母+数字+符号" show-password /></el-form-item>
        <el-form-item label="确认密码" prop="confirmPassword"><el-input v-model="registerForm.confirmPassword" type="password" placeholder="再次输入密码" show-password /></el-form-item>
      </el-form>
      <template #footer>
        <el-button @click="showRegister = false">取消</el-button>
        <el-button v-if="regStep === 2" @click="regStep = 1">上一步</el-button>
        <el-button v-if="regStep === 1" type="primary" :disabled="!regAgreed" @click="regStep = 2">同意并继续</el-button>
        <el-button v-else type="primary" @click="handleRegister" :loading="registerLoading">提交申请</el-button>
      </template>
    </el-dialog>
  </div>
</template>

<script setup lang="ts">
import { ref, reactive, onMounted } from 'vue'
import { useRouter } from 'vue-router'
import { useAuthStore } from '@/stores/auth'
import { ElMessage } from 'element-plus'
import api from '@/utils/request'

const router = useRouter()
const authStore = useAuthStore()

const formRef = ref()
const loading = ref(false)

const form = reactive({
  username: '',
  password: '',
  remember: false
})

const rules = {
  username: [
    { required: true, message: '请输入用户名', trigger: 'blur' },
    { min: 3, max: 50, message: '用户名长度3-50位', trigger: 'blur' }
  ],
  password: [
    { required: true, message: '请输入密码', trigger: 'blur' },
    { min: 6, message: '密码长度至少6位', trigger: 'blur' }
  ]
}

// 注册相关（12-01 审批流：入口开关由后端 register-config 决定，含免责签字两步弹窗）
const allowSelfRegister = ref(false)
const showRegister = ref(false)
const showDisclaimer = ref(false)
const disclaimerText = ref('')
async function openDisclaimer() {
  showDisclaimer.value = true
  if (!disclaimerText.value) {
    try {
      const r = await fetch('/disclaimer.txt')
      disclaimerText.value = r.ok ? await r.text() : '声明文件加载失败，请联系管理员'
    } catch {
      disclaimerText.value = '声明文件加载失败，请检查网络后重试'
    }
  }
}
const regStep = ref(1)
const regDisclaimerText = ref('')
const regDisclaimerVersion = ref('')
const regDisclaimerRead = ref(false)
const regAgreed = ref(false)
const regDisclaimerBox = ref<HTMLElement>()
function onRegDisclaimerScroll(e: Event) {
  const el = e.target as HTMLElement
  if (el.scrollTop + el.clientHeight >= el.scrollHeight - 8) regDisclaimerRead.value = true
}
async function fetchRegisterConfig() {
  try {
    const r: any = await api.get('/auth/register-config')
    allowSelfRegister.value = !!r.data?.open
    regDisclaimerText.value = r.data?.disclaimer_text || ''
    regDisclaimerVersion.value = r.data?.disclaimer_version || '?'
  } catch { /* 后端不可达=不显示注册入口（现状=关，安全侧默认） */ }
}
function openRegister() {
  regStep.value = 1
  regAgreed.value = false
  regDisclaimerRead.value = false
  showRegister.value = true
  // 兜底：内容不足一屏（无滚动条）时也算读完
  setTimeout(() => {
    const el = regDisclaimerBox.value
    if (el && el.scrollHeight <= el.clientHeight + 10) regDisclaimerRead.value = true
  }, 300)
}
onMounted(fetchRegisterConfig)
const registerLoading = ref(false)
const regFormRef = ref()
const registerForm = reactive({
  username: '',
  real_name: '',
  department: '',
  email: '',
  password: '',
  confirmPassword: ''
})

const registerRules = {
  username: [
    { required: true, message: '请输入用户名', trigger: 'blur' },
    { min: 3, max: 50, message: '用户名长度3-50位', trigger: 'blur' }
  ],
  real_name: [{ required: true, message: '请输入真实姓名', trigger: 'blur' }],
  department: [{ required: true, message: '请输入部门', trigger: 'blur' }],
  email: [
    { required: true, message: '请输入邮箱', trigger: 'blur' },
    { type: 'email', message: '邮箱格式不正确', trigger: 'blur' }
  ],
  password: [
    { required: true, message: '请输入密码', trigger: 'blur' },
    { min: 8, message: '密码长度至少8位', trigger: 'blur' },
    {
      validator: (_rule: any, value: string, callback: any) => {
        if (value && !(/[A-Za-z]/.test(value) && /\d/.test(value) && /[^A-Za-z0-9]/.test(value))) {
          callback(new Error('密码需含字母+数字+符号'))
        } else { callback() }
      }, trigger: 'blur'
    }
  ],
  confirmPassword: [
    { required: true, message: '请确认密码', trigger: 'blur' },
    {
      validator: (_rule: any, value: string, callback: any) => {
        if (value !== registerForm.password) {
          callback(new Error('两次密码输入不一致'))
        } else {
          callback()
        }
      },
      trigger: 'blur'
    }
  ]
}

async function handleLogin() {
  try {
    await formRef.value.validate()
  } catch {
    return
  }

  loading.value = true
  try {
    await authStore.login(form.username, form.password, form.remember)
    ElMessage.success('登录成功')
    router.push('/workbench')
  } catch (error: any) {
    const msg = error?.response?.data?.detail || '登录失败'
    ElMessage.error(msg)
  } finally {
    loading.value = false
  }
}

async function handleRegister() {
  try {
    await regFormRef.value.validate()
  } catch {
    return
  }

  registerLoading.value = true
  try {
    await authStore.register({
      username: registerForm.username,
      password: registerForm.password,
      email: registerForm.email,
      real_name: registerForm.real_name,
      department: registerForm.department,
      disclaimer_version: regDisclaimerVersion.value,
    })
    ElMessage.success('注册申请已提交，请等待管理员审批通过后登录')
    showRegister.value = false
    Object.assign(registerForm, { username: '', real_name: '', department: '', email: '', password: '', confirmPassword: '' })
  } catch (error: any) {
    const msg = error?.response?.data?.detail || '注册失败'
    ElMessage.error(msg)
    if (error?.response?.status === 428) regStep.value = 1  // 免责改版：回第一步重签
  } finally {
    registerLoading.value = false
  }
}
</script>

<style scoped>
.login-footer {
  text-align: center;
  font-size: 13px;
  color: #98a3b8;
  margin-top: 6px;
}
.disclaimer-body {
  max-height: 62vh;
  overflow-y: auto;
  white-space: pre-wrap;
  font-size: 13.5px;
  line-height: 1.8;
  color: #333;
}
.login-container {
  min-height: 100vh;
  display: flex;
  align-items: center;
  justify-content: center;
  background: linear-gradient(135deg, #667eea 0%, #764ba2 100%);
}

.login-box {
  width: 400px;
  padding: 40px;
  background: #fff;
  border-radius: 12px;
  box-shadow: 0 20px 60px rgba(0,0,0,0.3);
}

.login-header {
  text-align: center;
  margin-bottom: 30px;
}

.login-header .logo {
  width: 50px;
  height: 50px;
  margin: 0 auto 12px;
  background: linear-gradient(135deg, #3370ff, #5b8cff);
  border-radius: 12px;
  display: flex;
  align-items: center;
  justify-content: center;
  color: #fff;
  font-size: 24px;
  font-weight: 700;
}

.login-header h1 {
  font-size: 22px;
  margin: 0 0 4px;
  color: #303133;
}

.login-header p {
  font-size: 12px;
  color: #909399;
  margin: 0;
}

.login-form {
  margin-top: 20px;
}

.login-options {
  display: flex;
  justify-content: space-between;
  align-items: center;
  margin-bottom: 20px;
}

.login-btn {
  width: 100%;
  height: 44px;
  font-size: 16px;
}
</style>
