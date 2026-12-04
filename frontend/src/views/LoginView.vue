<script setup lang="ts">
import { computed, onUnmounted, ref } from 'vue'
import { api, ApiError } from '@/api/client'
import { useAppState } from '@/composables/useAppState'
import { useTheme } from '@/composables/useTheme'
import { formatDurationSec } from '@/utils/format'
import Icon from '@/components/Icon.vue'

const { authMe, checkAuth } = useAppState()
const { theme, cycleTheme } = useTheme()

const password = ref('')
const showPassword = ref(false)
const submitting = ref(false)
const errorMsg = ref<string | null>(null)
const lockoutSec = ref(0)

let countdownTimer: number | null = null

function clearCountdown() {
  if (countdownTimer !== null) {
    window.clearInterval(countdownTimer)
    countdownTimer = null
  }
}

function startLockout(seconds: number) {
  clearCountdown()
  lockoutSec.value = Math.max(1, Math.ceil(seconds))
  countdownTimer = window.setInterval(() => {
    if (lockoutSec.value <= 1) {
      lockoutSec.value = 0
      clearCountdown()
    } else {
      lockoutSec.value -= 1
    }
  }, 1000)
}

onUnmounted(() => {
  clearCountdown()
})

const isLocked = computed(() => lockoutSec.value > 0)

async function onSubmit() {
  if (submitting.value || isLocked.value) return
  if (!password.value.trim()) {
    errorMsg.value = '请输入访问密码'
    return
  }
  submitting.value = true
  errorMsg.value = null
  try {
    await api.login(password.value)
    password.value = ''
    await checkAuth()
  } catch (err) {
    if (err instanceof ApiError) {
      if (err.status === 429) {
        const sec = err.retryAfterSec ?? 60
        startLockout(sec)
        errorMsg.value = err.message || '登录尝试过于频繁，请稍后再试'
      } else {
        errorMsg.value = err.message || '密码错误，请重试'
      }
    } else {
      errorMsg.value = '登录请求失败，请检查网络连接'
    }
  } finally {
    submitting.value = false
  }
}
</script>

<template>
  <div class="relative flex min-h-screen flex-col items-center justify-center bg-slate-50 px-4 py-12 dark:bg-slate-950">
    <!-- Theme Toggle Corner -->
    <button
      type="button"
      class="fixed top-4 right-4 inline-flex items-center gap-1.5 rounded-lg border border-slate-200 bg-white px-2.5 py-1.5 text-xs font-medium text-slate-600 shadow-xs hover:bg-slate-50 dark:border-slate-800 dark:bg-slate-900 dark:text-slate-300 dark:hover:bg-slate-800"
      title="切换主题"
      @click="cycleTheme"
    >
      <Icon
        :name="theme === 'light' ? 'sun' : theme === 'dark' ? 'moon' : 'monitor'"
        :size="14"
      />
      <span>{{ theme === 'light' ? '浅色' : theme === 'dark' ? '深色' : '跟随系统' }}</span>
    </button>

    <div class="w-full max-w-sm">
      <div class="mb-6 flex flex-col items-center text-center">
        <div class="flex h-12 w-12 items-center justify-center rounded-2xl bg-sky-600 text-white shadow-md shadow-sky-600/20">
          <Icon name="switch" :size="24" />
        </div>
        <h1 class="mt-4 text-xl font-bold tracking-tight text-slate-900 dark:text-white">
          CDT-switcher 控制台
        </h1>
        <p class="mt-1 text-sm text-slate-500 dark:text-slate-400">
          多账号阿里云 ECS / CDT 自动轮换调度中心
        </p>
      </div>

      <form
        class="rounded-2xl border border-slate-200 bg-white p-6 shadow-sm dark:border-slate-800 dark:bg-slate-900"
        @submit.prevent="onSubmit"
      >
        <div class="mb-4">
          <label
            for="login-password"
            class="mb-1.5 block text-xs font-medium text-slate-700 dark:text-slate-300"
          >
            管理密码
          </label>
          <div class="relative">
            <div class="pointer-events-none absolute inset-y-0 left-0 flex items-center pl-3 text-slate-400">
              <Icon name="lock" :size="16" />
            </div>
            <input
              id="login-password"
              v-model="password"
              :type="showPassword ? 'text' : 'password'"
              autocomplete="current-password"
              autofocus
              :disabled="submitting || isLocked"
              placeholder="请输入 Web UI 访问密码"
              class="w-full rounded-lg border border-slate-300 bg-white py-2.5 pr-10 pl-9 text-sm text-slate-900 placeholder:text-slate-400 focus:border-sky-500 focus:ring-2 focus:ring-sky-500/20 focus:outline-none disabled:cursor-not-allowed disabled:opacity-60 dark:border-slate-700 dark:bg-slate-950 dark:text-slate-100"
            />
            <button
              type="button"
              tabindex="-1"
              class="absolute inset-y-0 right-0 flex items-center pr-3 text-slate-400 hover:text-slate-600 dark:hover:text-slate-200"
              :aria-label="showPassword ? '隐藏密码' : '显示密码'"
              @click="showPassword = !showPassword"
            >
              <Icon :name="showPassword ? 'eye-off' : 'eye'" :size="16" />
            </button>
          </div>
        </div>

        <div
          v-if="errorMsg || isLocked"
          class="mb-4 flex items-start gap-2 rounded-lg border px-3 py-2.5 text-xs"
          :class="
            isLocked
              ? 'border-amber-200 bg-amber-50 text-amber-800 dark:border-amber-500/30 dark:bg-amber-500/10 dark:text-amber-200'
              : 'border-rose-200 bg-rose-50 text-rose-700 dark:border-rose-500/30 dark:bg-rose-500/10 dark:text-rose-200'
          "
        >
          <Icon name="alert" :size="15" class="mt-0.5 shrink-0" />
          <div class="leading-relaxed">
            <div v-if="errorMsg">{{ errorMsg }}</div>
            <div v-if="isLocked" class="mt-0.5 font-mono font-semibold">
              锁定冷却剩余：{{ formatDurationSec(lockoutSec) }}
            </div>
          </div>
        </div>

        <button
          type="submit"
          :disabled="submitting || isLocked"
          class="flex w-full items-center justify-center gap-2 rounded-lg bg-sky-600 px-4 py-2.5 text-sm font-semibold text-white shadow-xs transition hover:bg-sky-700 focus:ring-2 focus:ring-sky-500/30 disabled:cursor-not-allowed disabled:opacity-50"
        >
          <span
            v-if="submitting"
            class="h-4 w-4 animate-spin rounded-full border-2 border-white/40 border-t-white"
          />
          {{ isLocked ? `请等待 ${formatDurationSec(lockoutSec)}` : submitting ? '验证中...' : '登录控制台' }}
        </button>
      </form>

      <div class="mt-5 flex items-center justify-center gap-2 text-xs text-slate-400 dark:text-slate-500">
        <span>CDT-switcher</span>
        <span v-if="authMe?.version" class="font-mono">v{{ authMe.version }}</span>
        <span v-if="authMe?.read_only">· 只读模式</span>
      </div>
    </div>
  </div>
</template>
