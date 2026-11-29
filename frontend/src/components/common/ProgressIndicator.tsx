import { useEffect, useState } from 'react'

export interface ProgressStage {
  atPct: number
  label: string
}

/**
 * Progreso asintotico suave (8% -> 94%) para llamadas de IA/red sin SSE real,
 * con etiquetas por etapa y avance continuo para evitar sensacion de congelamiento.
 */
export function useTimedProgress(
  active: boolean,
  stages: readonly ProgressStage[],
  expectedMs = 8000,
): { pct: number; label: string } {
  const [pct, setPct] = useState(0)

  useEffect(() => {
    if (!active) {
      setPct(0)
      return
    }
    const startedAt = Date.now()
    setPct(8)

    const tau = Math.max(1200, expectedMs * 0.48)
    const id = window.setInterval(() => {
      const elapsed = Date.now() - startedAt
      const next = Math.min(94, Math.max(8, Math.round(8 + 86 * (1 - Math.exp(-elapsed / tau)))))
      setPct((prev) => Math.max(prev, next))
    }, 180)

    return () => window.clearInterval(id)
  }, [active, expectedMs])

  let label = stages[0]?.label ?? 'Procesando...'
  for (const st of stages) {
    if (pct >= st.atPct) {
      label = st.label
    }
  }

  return { pct, label }
}

export function ProgressRing({
  pct,
  size = 14,
  className = '',
}: {
  pct: number
  size?: number
  className?: string
}) {
  const clamped = Math.max(4, Math.min(100, Math.round(pct)))
  const strokeWidth = size <= 14 ? 2.2 : 2.5
  const radius = (size - strokeWidth) / 2
  const circumference = 2 * Math.PI * radius
  const dashOffset = circumference * (1 - clamped / 100)

  return (
    <svg
      width={size}
      height={size}
      viewBox={`0 0 ${size} ${size}`}
      aria-hidden="true"
      className={`shrink-0 -rotate-90 ${className}`}
    >
      <circle
        cx={size / 2}
        cy={size / 2}
        r={radius}
        fill="none"
        stroke="currentColor"
        strokeOpacity={0.22}
        strokeWidth={strokeWidth}
      />
      <circle
        cx={size / 2}
        cy={size / 2}
        r={radius}
        fill="none"
        stroke="currentColor"
        strokeWidth={strokeWidth}
        strokeLinecap="round"
        strokeDasharray={circumference}
        strokeDashoffset={dashOffset}
        className="transition-[stroke-dashoffset] duration-200 ease-out"
      />
    </svg>
  )
}

export function ProgressBar({
  pct,
  label,
  compact = false,
  tone = 'indigo',
  className = '',
}: {
  pct: number
  label?: string
  compact?: boolean
  tone?: 'indigo' | 'emerald'
  className?: string
}) {
  const clamped = Math.max(4, Math.min(100, Math.round(pct)))
  const barColor =
    tone === 'emerald'
      ? 'bg-emerald-600 dark:bg-emerald-500'
      : 'bg-indigo-600 dark:bg-indigo-500'
  const ringColor =
    tone === 'emerald'
      ? 'text-emerald-600 dark:text-emerald-400'
      : 'text-indigo-600 dark:text-indigo-400'

  return (
    <div
      role="status"
      aria-live="polite"
      className={`rounded-lg border border-indigo-200/80 bg-indigo-50/75 dark:border-indigo-800/70 dark:bg-indigo-950/35 ${
        compact ? 'px-3 py-2' : 'px-3.5 py-2.5'
      } ${className}`}
    >
      <div className="flex items-center justify-between gap-2 text-xs">
        <span className="flex min-w-0 items-center gap-2 font-medium text-indigo-900 dark:text-indigo-200">
          <ProgressRing pct={clamped} size={14} className={ringColor} />
          <span className="truncate">{label || 'Procesando...'}</span>
        </span>
        <span className="shrink-0 font-mono text-[11px] font-semibold tabular-nums text-indigo-700 dark:text-indigo-300">
          {clamped}%
        </span>
      </div>
      <div className="mt-1.5 h-1.5 w-full overflow-hidden rounded-full bg-indigo-200/80 dark:bg-indigo-900/70">
        <div
          className={`h-full rounded-full transition-all duration-300 ease-out ${barColor}`}
          style={{ width: `${clamped}%` }}
        />
      </div>
    </div>
  )
}
