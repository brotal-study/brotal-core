import { useEffect, useState } from 'react'

export interface ProgressStage {
  atPct: number
  label: string
}

/**
 * Progreso asintotico suave (8% -> 95%) con tiempo transcurrido y texto vivo
 * para llamadas de IA/red sin SSE real. Nunca se queda congelado en una etapa vieja.
 */
export function useTimedProgress(
  active: boolean,
  stages: readonly ProgressStage[],
  expectedMs = 8000,
): { pct: number; label: string; elapsedSec: number } {
  const [pct, setPct] = useState(0)
  const [elapsedSec, setElapsedSec] = useState(0)

  useEffect(() => {
    if (!active) {
      setPct(0)
      setElapsedSec(0)
      return
    }
    const startedAt = Date.now()
    setPct(8)
    setElapsedSec(0)

    const tau = Math.max(1200, expectedMs * 0.5)
    const id = window.setInterval(() => {
      const elapsed = Date.now() - startedAt
      setElapsedSec(Math.floor(elapsed / 1000))
      const next = Math.min(95, Math.max(8, Math.round(8 + 87 * (1 - Math.exp(-elapsed / tau)))))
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
  if (active && pct >= 92 && elapsedSec * 1000 >= expectedMs) {
    label = 'Casi listo, esperando respuesta del servidor...'
  }

  return { pct, label, elapsedSec }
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
  const clamped = Math.max(6, Math.min(100, Math.round(pct)))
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
      className={`shrink-0 -rotate-90 ${clamped >= 90 ? 'animate-pulse' : ''} ${className}`}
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

/**
 * Unico indicador visual de progreso: solo la barra rellenandose con el % dentro.
 * Sin circulos ni spinners redundantes al lado.
 */
export function ProgressBar({
  pct,
  label,
  elapsedSec,
  compact = false,
  tone = 'indigo',
  className = '',
}: {
  pct: number
  label?: string
  elapsedSec?: number
  compact?: boolean
  tone?: 'indigo' | 'emerald'
  className?: string
}) {
  const clamped = Math.max(6, Math.min(100, Math.round(pct)))
  const barColor =
    tone === 'emerald'
      ? 'bg-emerald-600 dark:bg-emerald-500'
      : 'bg-indigo-600 dark:bg-indigo-500'

  return (
    <div
      role="status"
      aria-live="polite"
      className={`rounded-lg border border-indigo-200/80 bg-indigo-50/70 dark:border-indigo-800/70 dark:bg-indigo-950/35 ${
        compact ? 'px-3 py-2' : 'px-3.5 py-2.5'
      } ${className}`}
    >
      <div className="flex items-center justify-between gap-2 text-xs">
        <span className="truncate font-medium text-indigo-950 dark:text-indigo-200">
          {label || 'Procesando...'}
        </span>
        {typeof elapsedSec === 'number' && elapsedSec >= 3 && (
          <span className="shrink-0 font-mono text-[11px] tabular-nums text-indigo-700/80 dark:text-indigo-300/80">
            {elapsedSec}s
          </span>
        )}
      </div>
      <div
        className={`relative mt-1.5 w-full overflow-hidden rounded-full bg-indigo-200/85 dark:bg-slate-800 ${
          compact ? 'h-4' : 'h-5'
        }`}
      >
        <div
          className={`relative h-full overflow-hidden rounded-full transition-all duration-300 ease-out ${barColor}`}
          style={{ width: `${clamped}%` }}
        >
          <span className="absolute inset-0 animate-pulse bg-white/20" />
        </div>
        <span
          className={`pointer-events-none absolute inset-0 flex items-center justify-center font-mono text-[11px] font-bold tabular-nums drop-shadow-[0_1px_1px_rgba(0,0,0,0.35)] ${
            clamped >= 48
              ? 'text-white'
              : 'text-indigo-950 dark:text-slate-100'
          }`}
        >
          {clamped}%
        </span>
      </div>
    </div>
  )
}
