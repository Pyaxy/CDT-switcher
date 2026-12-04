<script setup lang="ts">
import { computed, ref } from 'vue'
import { useAppState } from '@/composables/useAppState'
import { useTheme } from '@/composables/useTheme'
import type { NavTab } from '@/types/api'
import {
  formatRelativeAge,
  getGlobalStateMeta,
  toneBadgeClasses,
  toneDotClasses,
} from '@/utils/format'
import Icon from './Icon.vue'

const {
  authMe,
  status,
  activeTab,
  nowMs,
  currentPollIntervalMs,
  fetchStatus,
} = useAppState()
const { theme, setTheme } = useTheme()

const sidebarCollapsed = ref(false)
const mobileDrawerOpen = ref(false)
const manualRefreshing = ref(false)

const navItems: Array<{ id: NavTab; label: string; icon: 'dashboard' | 'nodes' | 'analytics' | 'activity' | 'settings' }> = [
  { id: 'overview', label: '总览', icon: 'dashboard' },
  { id: 'nodes', label: '节点管理', icon: 'nodes' },
  { id: 'analytics', label: '趋势分析', icon: 'analytics' },
  { id: 'activity', label: '活动与日志', icon: 'activity' },
  { id: 'settings', label: '配置与系统', icon: 'settings' },
]

const currentTitle = computed(
  () => navItems.find((item) => item.id === activeTab.value)?.label ?? '总览'
)

const stateMeta = computed(() =>
  getGlobalStateMeta(status.value?.state ?? 'UNKNOWN')
)

const isFastPolling = computed(() => currentPollIntervalMs.value <= 2500)

function selectTab(tab: NavTab) {
  activeTab.value = tab
  mobileDrawerOpen.value = false
}

async function onManualRefresh() {
  manualRefreshing.value = true
  try {
    await fetchStatus(false)
  } finally {
    manualRefreshing.value = false
  }
}
</script>

<template>
  <div class="min-h-screen bg-slate-50 text-slate-900 dark:bg-slate-950 dark:text-slate-100">
    <!-- Desktop Sidebar -->
    <aside
      class="fixed inset-y-0 left-0 z-30 hidden flex-col border-r border-slate-200 bg-white transition-all duration-200 lg:flex dark:border-slate-800 dark:bg-slate-900"
      :class="sidebarCollapsed ? 'w-[68px]' : 'w-60'"
    >
      <div class="flex h-14 items-center justify-between border-b border-slate-200/80 px-3.5 dark:border-slate-800">
        <div class="flex min-w-0 items-center gap-2.5">
          <div class="flex h-8 w-8 shrink-0 items-center justify-center rounded-lg bg-sky-600 text-white shadow-xs">
            <Icon name="switch" :size="17" />
          </div>
          <div v-if="!sidebarCollapsed" class="min-w-0">
            <div class="truncate text-sm font-bold tracking-tight text-slate-900 dark:text-white">
              CDT-switcher
            </div>
            <div class="truncate font-mono text-[11px] text-slate-500 dark:text-slate-400">
              v{{ authMe?.version || '—' }}
            </div>
          </div>
        </div>
        <button
          type="button"
          class="rounded-md p-1 text-slate-400 hover:bg-slate-100 hover:text-slate-700 dark:hover:bg-slate-800 dark:hover:text-slate-200"
          :title="sidebarCollapsed ? '展开侧边栏' : '收起侧边栏'"
          @click="sidebarCollapsed = !sidebarCollapsed"
        >
          <Icon :name="sidebarCollapsed ? 'chevron-right' : 'chevron-left'" :size="16" />
        </button>
      </div>

      <nav class="flex-1 space-y-1 p-2.5">
        <button
          v-for="item in navItems"
          :key="item.id"
          type="button"
          class="flex w-full items-center gap-2.5 rounded-lg px-2.5 py-2 text-sm font-medium transition"
          :class="
            activeTab === item.id
              ? 'bg-sky-50 text-sky-700 dark:bg-sky-500/15 dark:text-sky-300'
              : 'text-slate-600 hover:bg-slate-100 hover:text-slate-900 dark:text-slate-400 dark:hover:bg-slate-800/80 dark:hover:text-slate-100'
          "
          :title="sidebarCollapsed ? item.label : undefined"
          @click="selectTab(item.id)"
        >
          <Icon :name="item.icon" :size="18" />
          <span v-if="!sidebarCollapsed" class="truncate">{{ item.label }}</span>
        </button>
      </nav>

      <div class="border-t border-slate-200/80 p-2.5 dark:border-slate-800">
        <div
          v-if="!sidebarCollapsed"
          class="mb-2 flex items-center justify-between rounded-lg bg-slate-50 px-2.5 py-2 text-xs dark:bg-slate-950/70"
        >
          <span class="text-slate-500 dark:text-slate-400">轮询频率</span>
          <span class="inline-flex items-center gap-1.5 font-mono font-medium text-slate-700 dark:text-slate-200">
            <span
              class="h-1.5 w-1.5 rounded-full"
              :class="isFastPolling ? 'bg-sky-500 animate-pulse-dot' : 'bg-emerald-500'"
            />
            {{ isFastPolling ? '2s 加速' : '10s 常规' }}
          </span>
        </div>

        <div
          class="flex items-center rounded-lg border border-slate-200 bg-slate-50 p-0.5 dark:border-slate-800 dark:bg-slate-950"
          :class="sidebarCollapsed ? 'flex-col gap-0.5' : 'grid grid-cols-3'"
        >
          <button
            v-for="mode in ([
              { key: 'light', icon: 'sun', label: '浅色' },
              { key: 'dark', icon: 'moon', label: '深色' },
              { key: 'system', icon: 'monitor', label: '跟随系统' },
            ] as const)"
            :key="mode.key"
            type="button"
            class="flex items-center justify-center gap-1 rounded-md py-1.5 text-xs font-medium transition"
            :class="
              theme === mode.key
                ? 'bg-white text-slate-900 shadow-xs dark:bg-slate-800 dark:text-white'
                : 'text-slate-500 hover:text-slate-800 dark:text-slate-400 dark:hover:text-slate-200'
            "
            :title="mode.label"
            @click="setTheme(mode.key)"
          >
            <Icon :name="mode.icon" :size="14" />
          </button>
        </div>
      </div>
    </aside>

    <!-- Mobile Drawer Overlay -->
    <div
      v-if="mobileDrawerOpen"
      class="fixed inset-0 z-40 bg-slate-950/50 backdrop-blur-xs lg:hidden"
      @click="mobileDrawerOpen = false"
    >
      <div
        class="flex h-full w-64 flex-col bg-white shadow-xl dark:bg-slate-900"
        @click.stop
      >
        <div class="flex h-14 items-center justify-between border-b border-slate-200 px-4 dark:border-slate-800">
          <div class="flex items-center gap-2">
            <div class="flex h-7 w-7 items-center justify-center rounded-lg bg-sky-600 text-white">
              <Icon name="switch" :size="15" />
            </div>
            <span class="text-sm font-bold">CDT-switcher</span>
          </div>
          <button
            type="button"
            class="rounded-md p-1 text-slate-400 hover:bg-slate-100 dark:hover:bg-slate-800"
            aria-label="关闭导航"
            @click="mobileDrawerOpen = false"
          >
            <Icon name="close" :size="18" />
          </button>
        </div>

        <nav class="flex-1 space-y-1 p-3">
          <button
            v-for="item in navItems"
            :key="item.id"
            type="button"
            class="flex w-full items-center gap-3 rounded-lg px-3 py-2.5 text-sm font-medium"
            :class="
              activeTab === item.id
                ? 'bg-sky-50 text-sky-700 dark:bg-sky-500/15 dark:text-sky-300'
                : 'text-slate-600 hover:bg-slate-100 dark:text-slate-300 dark:hover:bg-slate-800'
            "
            @click="selectTab(item.id)"
          >
            <Icon :name="item.icon" :size="18" />
            <span>{{ item.label }}</span>
          </button>
        </nav>

        <div class="border-t border-slate-200 p-3 dark:border-slate-800">
          <div class="mb-2 text-xs text-slate-500 dark:text-slate-400">
            主题外观 · v{{ authMe?.version || '—' }}
          </div>
          <div class="grid grid-cols-3 gap-1 rounded-lg border border-slate-200 bg-slate-50 p-1 dark:border-slate-800 dark:bg-slate-950">
            <button
              v-for="mode in ([
                { key: 'light', icon: 'sun', label: '浅色' },
                { key: 'dark', icon: 'moon', label: '深色' },
                { key: 'system', icon: 'monitor', label: '系统' },
              ] as const)"
              :key="mode.key"
              type="button"
              class="flex items-center justify-center gap-1 rounded-md py-1.5 text-xs font-medium"
              :class="
                theme === mode.key
                  ? 'bg-white text-slate-900 shadow-xs dark:bg-slate-800 dark:text-white'
                  : 'text-slate-500 dark:text-slate-400'
              "
              @click="setTheme(mode.key)"
            >
              <Icon :name="mode.icon" :size="13" />
              <span>{{ mode.label }}</span>
            </button>
          </div>
        </div>
      </div>
    </div>

    <!-- Main Container -->
    <div
      class="flex min-h-screen flex-col transition-all duration-200"
      :class="sidebarCollapsed ? 'lg:pl-[68px]' : 'lg:pl-60'"
    >
      <!-- Topbar -->
      <header class="sticky top-0 z-20 flex h-14 items-center justify-between gap-3 border-b border-slate-200/80 bg-white/90 px-4 backdrop-blur dark:border-slate-800 dark:bg-slate-900/90 lg:px-6">
        <div class="flex min-w-0 items-center gap-3">
          <button
            type="button"
            class="rounded-lg p-1.5 text-slate-500 hover:bg-slate-100 lg:hidden dark:text-slate-400 dark:hover:bg-slate-800"
            aria-label="打开菜单"
            @click="mobileDrawerOpen = true"
          >
            <Icon name="menu" :size="20" />
          </button>
          <h1 class="truncate text-base font-semibold tracking-tight text-slate-900 dark:text-white">
            {{ currentTitle }}
          </h1>
          <span
            v-if="authMe?.read_only"
            class="hidden items-center rounded-md bg-amber-50 px-2 py-0.5 text-xs font-medium text-amber-700 ring-1 ring-inset ring-amber-600/20 sm:inline-flex dark:bg-amber-500/15 dark:text-amber-300"
          >
            只读模式
          </span>
        </div>

        <div class="flex items-center gap-2 sm:gap-3">
          <span
            v-if="status"
            class="hidden items-center gap-1.5 rounded-full px-2.5 py-1 text-xs font-medium ring-1 ring-inset sm:inline-flex"
            :class="toneBadgeClasses(stateMeta.tone)"
          >
            <span
              class="h-1.5 w-1.5 rounded-full"
              :class="[
                toneDotClasses(stateMeta.tone),
                status.state === 'TRANSITION' ? 'animate-pulse-dot' : '',
              ]"
            />
            {{ stateMeta.shortLabel || stateMeta.label }}
          </span>

          <span
            v-if="status?.generated_at"
            class="hidden text-xs text-slate-500 tabular-nums md:inline dark:text-slate-400"
          >
            快照：{{ formatRelativeAge(status.generated_at, nowMs) }}
          </span>

          <button
            type="button"
            class="inline-flex items-center gap-1.5 rounded-lg border border-slate-200 bg-white px-2.5 py-1.5 text-xs font-medium text-slate-700 hover:bg-slate-50 dark:border-slate-700 dark:bg-slate-800 dark:text-slate-200 dark:hover:bg-slate-700"
            title="立即刷新状态"
            @click="onManualRefresh"
          >
            <Icon
              name="refresh"
              :size="14"
              :class="manualRefreshing ? 'animate-spin' : ''"
            />
            <span class="hidden sm:inline">刷新</span>
          </button>
        </div>
      </header>

      <!-- Content -->
      <main class="mx-auto w-full max-w-7xl flex-1 px-4 py-5 pb-20 lg:px-6 lg:pb-8">
        <slot />
      </main>
    </div>

    <!-- Mobile Bottom Navigation -->
    <nav class="fixed inset-x-0 bottom-0 z-20 flex h-14 items-center justify-around border-t border-slate-200 bg-white/95 px-1 backdrop-blur lg:hidden dark:border-slate-800 dark:bg-slate-900/95">
      <button
        v-for="item in navItems"
        :key="item.id"
        type="button"
        class="flex flex-1 flex-col items-center justify-center gap-0.5 py-1 text-[11px] font-medium"
        :class="
          activeTab === item.id
            ? 'text-sky-600 dark:text-sky-400'
            : 'text-slate-500 dark:text-slate-400'
        "
        @click="selectTab(item.id)"
      >
        <Icon :name="item.icon" :size="18" />
        <span class="truncate">{{ item.label.slice(0, 4) }}</span>
      </button>
    </nav>
  </div>
</template>
