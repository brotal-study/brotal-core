import { Sparkles } from 'lucide-react'
import { useAppStore } from '../store/useAppStore'
import { formatWeeklyResetDay } from './config'

export default function QuotaBar() {
  const capabilities = useAppStore((s) => s.capabilities)
  const quota = useAppStore((s) => s.quota)
  const openUpgradeModal = useAppStore((s) => s.openUpgradeModal)

  if (!capabilities.quota_enabled || !quota || quota.unlimited_local) {
    return null
  }

  const pct = Math.max(0, Math.min(100, Math.round(quota.remaining_pct)))
  const resetDay = formatWeeklyResetDay(quota.reset_at)
  const isPlus = quota.plan === 'plus'
  const isLow = pct > 0 && pct <= 25
  const isEmpty = pct === 0

  const barTone = isEmpty
    ? 'bg-rose-600 dark:bg-rose-500'
    : isLow
      ? 'bg-amber-500 dark:bg-amber-400'
      : 'bg-emerald-600 dark:bg-emerald-500'

  const textTone = isEmpty
    ? 'text-rose-800 dark:text-rose-200'
    : isLow
      ? 'text-amber-900 dark:text-amber-200'
      : 'text-slate-600 dark:text-slate-300'

  return (
    <div
      role="status"
      aria-label="Estado de cuota semanal de IA"
      className="flex flex-wrap items-center justify-between gap-x-3 gap-y-1.5 border-t border-slate-200/90 bg-slate-50 px-4 py-1.5 text-xs dark:border-slate-800/90 dark:bg-slate-900/75"
    >
      <div className="flex min-w-0 flex-1 items-center gap-2.5">
        <div
          aria-hidden="true"
          className="h-1.5 w-16 shrink-0 overflow-hidden rounded-sm bg-slate-200 sm:w-24 dark:bg-slate-800"
        >
          <div className={`h-full transition-[width] duration-300 ${barTone}`} style={{ width: `${pct}%` }} />
        </div>
        <span className={`min-w-0 leading-snug ${textTone}`}>
          <strong className="font-semibold">{pct}% de tu cuota semanal disponible</strong> — se recarga{' '}
          {resetDay}
        </span>
      </div>

      <button
        type="button"
        onClick={openUpgradeModal}
        className={`inline-flex shrink-0 items-center gap-1 whitespace-nowrap rounded border px-2 py-0.5 text-[11px] font-medium transition-colors ${
          isPlus
            ? 'border-indigo-300 bg-indigo-50 text-indigo-800 hover:bg-indigo-100 dark:border-indigo-700 dark:bg-indigo-950/60 dark:text-indigo-200 dark:hover:bg-indigo-900/70'
            : 'border-slate-300 bg-white text-slate-700 hover:bg-slate-100 dark:border-slate-700 dark:bg-slate-900 dark:text-slate-200 dark:hover:bg-slate-800'
        }`}
      >
        <Sparkles size={12} className="shrink-0" />
        <span>{isPlus ? 'Plan Plus activo' : 'Plan Plus'}</span>
      </button>
    </div>
  )
}
