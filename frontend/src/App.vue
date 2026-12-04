<script setup lang="ts">
import { onMounted } from 'vue'
import { useAppState } from '@/composables/useAppState'
import { useTheme } from '@/composables/useTheme'
import AppShell from '@/components/AppShell.vue'
import ToastContainer from '@/components/ToastContainer.vue'
import ActivityView from '@/views/ActivityView.vue'
import AnalyticsView from '@/views/AnalyticsView.vue'
import LoginView from '@/views/LoginView.vue'
import NodesView from '@/views/NodesView.vue'
import OverviewView from '@/views/OverviewView.vue'
import SettingsView from '@/views/SettingsView.vue'

useTheme()
const {
  authLoading,
  authInitError,
  isAuthenticated,
  activeTab,
  checkAuth,
} = useAppState()

onMounted(() => {
  void checkAuth()
})
</script>

<template>
  <!-- Initial Auth Probe -->
  <div
    v-if="authLoading"
    class="flex min-h-screen flex-col items-center justify-center gap-3 bg-slate-50 text-slate-500 dark:bg-slate-950 dark:text-slate-400"
  >
    <div class="h-8 w-8 animate-spin rounded-full border-2 border-slate-300 border-t-sky-600 dark:border-slate-700 dark:border-t-sky-400" />
    <span class="text-xs font-medium">正在连接 CDT-switcher 控制台...</span>
  </div>

  <!-- Connection Failed Before Auth -->
  <div
    v-else-if="authInitError"
    class="flex min-h-screen flex-col items-center justify-center bg-slate-50 px-4 dark:bg-slate-950"
  >
    <div class="w-full max-w-sm rounded-2xl border border-slate-200 bg-white p-6 text-center shadow-sm dark:border-slate-800 dark:bg-slate-900">
      <div class="text-base font-semibold text-slate-900 dark:text-white">
        无法连接到管理服务
      </div>
      <p class="mt-2 text-xs leading-relaxed text-slate-500 dark:text-slate-400">
        {{ authInitError }}
      </p>
      <button
        type="button"
        class="mt-4 inline-flex items-center justify-center rounded-lg bg-sky-600 px-4 py-2 text-xs font-semibold text-white hover:bg-sky-700"
        @click="checkAuth"
      >
        重试连接
      </button>
    </div>
  </div>

  <!-- Login View -->
  <LoginView v-else-if="!isAuthenticated" />

  <!-- Main Authenticated Console -->
  <AppShell v-else>
    <OverviewView v-if="activeTab === 'overview'" />
    <NodesView v-else-if="activeTab === 'nodes'" />
    <AnalyticsView v-else-if="activeTab === 'analytics'" />
    <ActivityView v-else-if="activeTab === 'activity'" />
    <SettingsView v-else-if="activeTab === 'settings'" />
  </AppShell>

  <ToastContainer />
</template>
