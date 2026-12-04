<script setup lang="ts">
import { computed, ref, watch } from 'vue'
import Icon from './Icon.vue'

const props = withDefaults(
  defineProps<{
    open: boolean
    title: string
    description: string
    confirmLabel?: string
    cancelLabel?: string
    danger?: boolean
    requireText?: string
    loading?: boolean
  }>(),
  {
    confirmLabel: '确认执行',
    cancelLabel: '取消',
    danger: false,
    requireText: '',
    loading: false,
  }
)

const emit = defineEmits<{
  (e: 'confirm'): void
  (e: 'close'): void
}>()

const typedText = ref('')

watch(
  () => props.open,
  (val) => {
    if (val) {
      typedText.value = ''
    }
  }
)

const canConfirm = computed(() => {
  if (props.loading) return false
  if (!props.requireText) return true
  return typedText.value.trim().toUpperCase() === props.requireText.toUpperCase()
})

function onConfirm() {
  if (!canConfirm.value) return
  emit('confirm')
}
</script>

<template>
  <Teleport to="body">
    <div
      v-if="open"
      class="fixed inset-0 z-50 flex items-center justify-center bg-slate-950/60 p-4 backdrop-blur-xs"
      @click.self="!loading && emit('close')"
    >
      <div
        class="w-full max-w-md rounded-xl border border-slate-200 bg-white shadow-2xl dark:border-slate-800 dark:bg-slate-900"
        role="dialog"
        aria-modal="true"
      >
        <div class="flex items-start gap-3 border-b border-slate-100 px-5 py-4 dark:border-slate-800">
          <div
            class="mt-0.5 flex h-9 w-9 shrink-0 items-center justify-center rounded-lg"
            :class="
              danger
                ? 'bg-rose-50 text-rose-600 dark:bg-rose-500/15 dark:text-rose-400'
                : 'bg-sky-50 text-sky-600 dark:bg-sky-500/15 dark:text-sky-400'
            "
          >
            <Icon :name="danger ? 'shield-alert' : 'alert'" :size="18" />
          </div>
          <div class="min-w-0 flex-1">
            <h3 class="text-base font-semibold text-slate-900 dark:text-slate-100">
              {{ title }}
            </h3>
            <p class="mt-1 text-sm leading-relaxed text-slate-600 dark:text-slate-400">
              {{ description }}
            </p>
          </div>
          <button
            type="button"
            :disabled="loading"
            class="rounded-md p-1 text-slate-400 hover:bg-slate-100 hover:text-slate-600 disabled:opacity-40 dark:hover:bg-slate-800 dark:hover:text-slate-200"
            aria-label="关闭"
            @click="emit('close')"
          >
            <Icon name="close" :size="16" />
          </button>
        </div>

        <div v-if="requireText" class="px-5 pt-4">
          <label class="block text-xs font-medium text-slate-600 dark:text-slate-400">
            此操作将立即触发高危指令，请输入
            <code
              class="mx-1 rounded bg-rose-50 px-1.5 py-0.5 font-mono font-semibold text-rose-600 dark:bg-rose-500/15 dark:text-rose-300"
            >{{ requireText }}</code>
            以确认：
          </label>
          <input
            v-model="typedText"
            type="text"
            :placeholder="`输入 ${requireText}`"
            autocomplete="off"
            class="mt-2 w-full rounded-lg border border-slate-300 bg-white px-3 py-2 font-mono text-sm text-slate-900 placeholder:text-slate-400 focus:border-rose-500 focus:ring-2 focus:ring-rose-500/20 focus:outline-none dark:border-slate-700 dark:bg-slate-950 dark:text-slate-100"
            @keydown.enter="onConfirm"
          />
        </div>

        <div class="flex items-center justify-end gap-2.5 px-5 py-4">
          <button
            type="button"
            :disabled="loading"
            class="rounded-lg border border-slate-200 bg-white px-3.5 py-2 text-sm font-medium text-slate-700 hover:bg-slate-50 disabled:opacity-50 dark:border-slate-700 dark:bg-slate-800 dark:text-slate-200 dark:hover:bg-slate-700"
            @click="emit('close')"
          >
            {{ cancelLabel }}
          </button>
          <button
            type="button"
            :disabled="!canConfirm"
            class="inline-flex items-center gap-2 rounded-lg px-3.5 py-2 text-sm font-medium text-white shadow-xs transition disabled:cursor-not-allowed disabled:opacity-45"
            :class="
              danger
                ? 'bg-rose-600 hover:bg-rose-700 focus:ring-2 focus:ring-rose-500/30'
                : 'bg-sky-600 hover:bg-sky-700 focus:ring-2 focus:ring-sky-500/30'
            "
            @click="onConfirm"
          >
            <span
              v-if="loading"
              class="h-3.5 w-3.5 animate-spin rounded-full border-2 border-white/40 border-t-white"
            />
            {{ confirmLabel }}
          </button>
        </div>
      </div>
    </div>
  </Teleport>
</template>
