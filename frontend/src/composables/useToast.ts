import { ref } from 'vue'

export interface ToastItem {
  id: number
  tone: 'success' | 'error' | 'info' | 'warning'
  title: string
  detail?: string
}

const toasts = ref<ToastItem[]>([])
let seq = 1

export function useToast() {
  function push(
    tone: ToastItem['tone'],
    title: string,
    detail?: string,
    durationMs = 4000
  ) {
    const id = seq++
    toasts.value.push({ id, tone, title, detail })
    if (durationMs > 0) {
      window.setTimeout(() => {
        dismiss(id)
      }, durationMs)
    }
  }

  function dismiss(id: number) {
    toasts.value = toasts.value.filter((t) => t.id !== id)
  }

  return {
    toasts,
    dismiss,
    success: (title: string, detail?: string) => push('success', title, detail, 3800),
    error: (title: string, detail?: string) => push('error', title, detail, 5500),
    info: (title: string, detail?: string) => push('info', title, detail, 3600),
    warning: (title: string, detail?: string) => push('warning', title, detail, 4800),
  }
}
