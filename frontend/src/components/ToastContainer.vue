<script setup lang="ts">
import { useToast } from '@/composables/useToast'
import Icon from './Icon.vue'

const { toasts, dismiss } = useToast()

function toneClasses(tone: 'success' | 'error' | 'info' | 'warning') {
  switch (tone) {
    case 'success':
      return 'border-emerald-200 bg-white text-slate-900 dark:border-emerald-500/30 dark:bg-slate-900 dark:text-slate-100'
    case 'error':
      return 'border-rose-200 bg-white text-slate-900 dark:border-rose-500/30 dark:bg-slate-900 dark:text-slate-100'
    case 'warning':
      return 'border-amber-200 bg-white text-slate-900 dark:border-amber-500/30 dark:bg-slate-900 dark:text-slate-100'
    default:
      return 'border-sky-200 bg-white text-slate-900 dark:border-sky-500/30 dark:bg-slate-900 dark:text-slate-100'
  }
}

function iconColor(tone: 'success' | 'error' | 'info' | 'warning') {
  switch (tone) {
    case 'success':
      return 'text-emerald-500'
    case 'error':
      return 'text-rose-500'
    case 'warning':
      return 'text-amber-500'
    default:
      return 'text-sky-500'
  }
}
</script>

<template>
  <div
    class="pointer-events-none fixed right-4 bottom-16 z-50 flex w-full max-w-sm flex-col gap-2 sm:bottom-5"
    aria-live="polite"
  >
    <div
      v-for="t in toasts"
      :key="t.id"
      class="pointer-events-auto flex items-start gap-3 rounded-lg border px-3.5 py-3 shadow-lg backdrop-blur"
      :class="toneClasses(t.tone)"
    >
      <Icon
        :name="t.tone === 'success' ? 'check' : t.tone === 'info' ? 'info' : 'alert'"
        :size="18"
        class="mt-0.5"
        :class="iconColor(t.tone)"
      />
      <div class="min-w-0 flex-1 text-sm">
        <div class="font-medium leading-snug">{{ t.title }}</div>
        <div v-if="t.detail" class="mt-0.5 text-xs text-slate-500 dark:text-slate-400 break-words">
          {{ t.detail }}
        </div>
      </div>
      <button
        type="button"
        class="rounded p-0.5 text-slate-400 hover:bg-slate-100 hover:text-slate-600 dark:hover:bg-slate-800 dark:hover:text-slate-200"
        aria-label="关闭通知"
        @click="dismiss(t.id)"
      >
        <Icon name="close" :size="14" />
      </button>
    </div>
  </div>
</template>
