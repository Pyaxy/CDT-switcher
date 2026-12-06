import { createRoot } from 'react-dom/client'
import { App } from '@/console/app'
import { initialTheme } from '@/console/state'
import './console.css'
import './console/motion.css'

const theme = initialTheme()
const dark = theme === 'dark' || (theme === 'system' && matchMedia('(prefers-color-scheme: dark)').matches)
document.documentElement.classList.toggle('dark', dark)
document.documentElement.style.colorScheme = dark ? 'dark' : 'light'

createRoot(document.getElementById('app')!).render(<App />)
