import { useId, type ReactNode } from 'react'
import { ChevronDown } from 'lucide-react'
import { Button } from '@/components/ui/button'
import { DropdownMenu, DropdownMenuContent, DropdownMenuRadioGroup, DropdownMenuRadioItem, DropdownMenuTrigger } from '@/components/ui/dropdown-menu'
import { cn } from '@/utils/classes'
import './choice-menu.css'

type Choice<T extends string> = { value: T; label: string; icon?: ReactNode }

export function ChoiceMenu<T extends string>({ label, value, choices, onChange, align = 'start', iconOnly = false, triggerIcon, className }: {
  label: string; value: T; choices: readonly Choice<T>[]; onChange: (value: T) => void
  align?: 'start' | 'end'; iconOnly?: boolean; triggerIcon?: ReactNode; className?: string
}) {
  const labelId = useId()
  const selected = choices.find(choice => choice.value === value)
  return <DropdownMenu>
    <DropdownMenuTrigger asChild>
      <Button variant={iconOnly ? 'ghost' : 'outline'} size={iconOnly ? 'icon' : 'default'}
        className={cn('choice-trigger', className)} aria-label={label} aria-describedby={labelId} title={iconOnly ? label : undefined}>
        {triggerIcon ?? selected?.icon}
        <span id={labelId} className={iconOnly ? 'sr-only' : 'choice-selection'}>{selected?.label ?? value}</span>
        {!iconOnly && <ChevronDown className="choice-chevron" size={14} aria-hidden="true" />}
      </Button>
    </DropdownMenuTrigger>
    <DropdownMenuContent className="choice-menu" aria-label={label} align={align} sideOffset={6} collisionPadding={12}>
      <DropdownMenuRadioGroup value={value} onValueChange={next => {
        const choice = choices.find(item => item.value === next)
        if (choice && choice.value !== value) onChange(choice.value)
      }}>
        {choices.map(choice => <DropdownMenuRadioItem key={choice.value} value={choice.value}>
          {choice.icon}<span className="choice-option-label">{choice.label}</span>
        </DropdownMenuRadioItem>)}
      </DropdownMenuRadioGroup>
    </DropdownMenuContent>
  </DropdownMenu>
}
