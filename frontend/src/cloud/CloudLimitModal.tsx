import { useEffect } from 'react'
import { CalendarClock, CheckCircle2, PauseCircle, Sparkles, X } from 'lucide-react'
import { useAppStore } from '../store/useAppStore'
import { formatResetDateTime } from './config'

export default function CloudLimitModal() {
  const capabilities = useAppStore((s) => s.capabilities)
  const detail = useAppStore((s) => s.cloudLimitModal)
  const dismiss = useAppStore((s) => s.dismissCloudLimitModal)
  const openUpgradeModal = useAppStore((s) => s.openUpgradeModal)
  const quota = useAppStore((s) => s.quota)

  useEffect(() => {
    if (!detail) return
    const onKey = (e: KeyboardEvent) => {
      if (e.key === 'Escape') dismiss()
    }
    window.addEventListener('keydown', onKey)
    return () => window.removeEventListener('keydown', onKey)
  }, [detail, dismiss])

  if (!detail || capabilities.mode !== 'cloud') {
    return null
  }

  const isBudgetPaused = detail.code === 'SERVICE_BUDGET_PAUSED'
  const isPlus = (detail.plan ?? quota?.plan) === 'plus'
  const resetText = formatResetDateTime(detail.reset_at, isBudgetPaused)

  return (
    <div
      className="fixed inset-0 z-[65] flex items-center justify-center bg-black/55 p-4"
      onClick={dismiss}
    >
      <div
        role="dialog"
        aria-modal="true"
        aria-label={
          isBudgetPaused
            ? 'Generaciones IA pausadas temporalmente'
            : 'Cuota semanal de IA alcanzada'
        }
        onClick={(e) => e.stopPropagation()}
        className="w-full max-w-md rounded-md border border-slate-200 bg-white p-5 dark:border-slate-800 dark:bg-slate-900"
      >
        <header className="flex items-start justify-between gap-3 border-b border-slate-200 pb-3 dark:border-slate-800">
          <div className="flex items-start gap-2.5">
            {isBudgetPaused ? (
              <PauseCircle size={20} className="mt-0.5 shrink-0 text-amber-600 dark:text-amber-400" />
            ) : (
              <CalendarClock size={20} className="mt-0.5 shrink-0 text-amber-600 dark:text-amber-400" />
            )}
            <div>
              <h2 className="text-base font-semibold leading-snug">
                {isBudgetPaused
                  ? 'Generaciones IA en pausa por hoy'
                  : 'Alcanzaste tu cuota semanal de IA'}
              </h2>
              <p className="mt-0.5 text-xs text-slate-500 dark:text-slate-400">
                Tu texto y tu progreso actual se conservan intactos.
              </p>
            </div>
          </div>
          <button
            type="button"
            aria-label="Cerrar aviso"
            onClick={dismiss}
            className="rounded p-1 text-slate-500 hover:bg-slate-100 hover:text-slate-900 dark:text-slate-400 dark:hover:bg-slate-800 dark:hover:text-slate-100"
          >
            <X size={18} />
          </button>
        </header>

        <div className="mt-4 space-y-3 text-sm leading-relaxed text-slate-700 dark:text-slate-200">
          <p className="text-xs leading-relaxed text-slate-600 dark:text-slate-300">
            {detail.message}
          </p>

          <div className="rounded-md border border-emerald-200 bg-emerald-50/75 p-3 text-xs text-emerald-950 dark:border-emerald-800/80 dark:bg-emerald-950/35 dark:text-emerald-200">
            <div className="flex items-start gap-2">
              <CheckCircle2 size={15} className="mt-0.5 shrink-0 text-emerald-600 dark:text-emerald-400" />
              <div className="space-y-1">
                <p className="font-semibold">Lo que puedes seguir usando sin límite:</p>
                <p className="leading-relaxed">
                  Tus ramos y árboles ya generados, historial de lectura, Course Packs del catálogo
                  y ejercicios interactivos de verificación directa.
                </p>
              </div>
            </div>
          </div>

          <div className="rounded-md border border-slate-200 bg-slate-50 px-3 py-2 text-xs text-slate-600 dark:border-slate-800 dark:bg-slate-950/60 dark:text-slate-300">
            {isBudgetPaused ? (
              <span>
                Reapertura automática del plan gratuito: <strong>{resetText}</strong>.
              </span>
            ) : (
              <span>
                Próxima recarga semanal automática: <strong>{resetText}</strong>.
              </span>
            )}
          </div>
        </div>

        <footer className="mt-5 flex flex-wrap items-center justify-end gap-2 border-t border-slate-200 pt-3 dark:border-slate-800">
          <button
            type="button"
            onClick={dismiss}
            className="rounded-md border border-slate-300 px-3.5 py-2 text-xs font-medium text-slate-700 hover:bg-slate-100 dark:border-slate-700 dark:text-slate-200 dark:hover:bg-slate-800"
          >
            Seguir estudiando
          </button>
          {!isPlus && (
            <button
              type="button"
              onClick={openUpgradeModal}
              className="inline-flex items-center gap-1.5 rounded-md bg-indigo-600 px-3.5 py-2 text-xs font-semibold text-white hover:bg-indigo-500 dark:bg-indigo-500 dark:hover:bg-indigo-400"
            >
              <Sparkles size={13} className="shrink-0" />
              <span>Ver Plan Plus</span>
            </button>
          )}
        </footer>
      </div>
    </div>
  )
}
