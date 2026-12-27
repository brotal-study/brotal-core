import { useEffect, useState } from 'react'
import {
  AlertCircle,
  Check,
  Copy,
  CreditCard,
  ExternalLink,
  GitBranch,
  Loader2,
  Sparkles,
  X,
} from 'lucide-react'
import { ApiError, createBillingCheckout } from '../api/client'
import { useAppStore } from '../store/useAppStore'
import {
  GITHUB_REPO_URL,
  PLUS_CHECKOUT_URL,
  PLUS_EXAM_PASS_URL,
  SUPPORT_URL,
  formatPlanExpiryDate,
  formatWeeklyResetDay,
} from './config'

export default function UpgradeModal() {
  const capabilities = useAppStore((s) => s.capabilities)
  const open = useAppStore((s) => s.upgradeModalOpen)
  const close = useAppStore((s) => s.closeUpgradeModal)
  const quota = useAppStore((s) => s.quota)
  const authUser = useAppStore((s) => s.authUser)
  const [copiedEmail, setCopiedEmail] = useState(false)
  const [checkoutLoading, setCheckoutLoading] = useState(false)
  const [checkoutError, setCheckoutError] = useState<string | null>(null)
  const [checkoutUnavailable, setCheckoutUnavailable] = useState(false)

  useEffect(() => {
    if (!open) {
      setCheckoutError(null)
      setCheckoutUnavailable(false)
      setCheckoutLoading(false)
      return
    }
    const onKey = (e: KeyboardEvent) => {
      if (e.key === 'Escape') close()
    }
    window.addEventListener('keydown', onKey)
    return () => window.removeEventListener('keydown', onKey)
  }, [open, close])

  if (!open || capabilities.mode !== 'cloud') {
    return null
  }

  const isPlus = quota?.plan === 'plus'
  const expiryLabel = formatPlanExpiryDate(quota?.plan_expires_at)
  const resetDay = formatWeeklyResetDay(quota?.reset_at)
  const hasStaticFallbackUrl = Boolean(PLUS_CHECKOUT_URL)
  const hasDistinctExamPassUrl = Boolean(
    PLUS_EXAM_PASS_URL && PLUS_EXAM_PASS_URL !== PLUS_CHECKOUT_URL,
  )

  const handleCopyEmail = async () => {
    if (!authUser?.email) return
    try {
      await navigator.clipboard.writeText(authUser.email)
      setCopiedEmail(true)
      window.setTimeout(() => setCopiedEmail(false), 2000)
    } catch {
      // Ignorar si el portapapeles no esta disponible
    }
  }

  const handleStartCheckout = async () => {
    if (checkoutLoading) return
    setCheckoutLoading(true)
    setCheckoutError(null)
    setCheckoutUnavailable(false)

    try {
      const session = await createBillingCheckout('pass_30d')
      if (!session.checkout_url) {
        throw new Error('No se recibió el enlace de pago de Mercado Pago.')
      }
      window.location.assign(session.checkout_url)
    } catch (err) {
      if (err instanceof ApiError && err.status === 503) {
        if (hasStaticFallbackUrl) {
          window.open(PLUS_CHECKOUT_URL, '_blank', 'noopener,noreferrer')
        } else {
          setCheckoutUnavailable(true)
        }
      } else {
        const message =
          err instanceof Error && err.message.trim()
            ? err.message
            : 'No pudimos iniciar el checkout. Intenta nuevamente en unos segundos.'
        setCheckoutError(message)
      }
      setCheckoutLoading(false)
    }
  }

  return (
    <div
      className="fixed inset-0 z-[60] flex items-center justify-center bg-black/55 p-4"
      onClick={close}
    >
      <div
        role="dialog"
        aria-modal="true"
        aria-label="Comparación de planes Free y Plus"
        onClick={(e) => e.stopPropagation()}
        className="flex max-h-[90vh] w-full max-w-2xl flex-col overflow-y-auto rounded-md border border-slate-200 bg-white p-5 sm:p-6 dark:border-slate-800 dark:bg-slate-900"
      >
        <header className="flex items-start justify-between gap-3 border-b border-slate-200 pb-4 dark:border-slate-800">
          <div className="space-y-1">
            <div className="flex flex-wrap items-center gap-2">
              <Sparkles size={17} className="shrink-0 text-indigo-600 dark:text-indigo-400" />
              <h2 className="text-base font-semibold sm:text-lg">Brotal Free vs. Plan Plus</h2>
            </div>
            <p className="text-xs leading-relaxed text-slate-600 dark:text-slate-300">
              Cobro transparente para cubrir costos reales de IA y servidor. Sin tarjeta en Free ni
              bloqueos sobre tu progreso ya creado.
            </p>
          </div>
          <button
            type="button"
            aria-label="Cerrar comparación de planes"
            onClick={close}
            className="rounded p-1 text-slate-500 hover:bg-slate-100 hover:text-slate-900 dark:text-slate-400 dark:hover:bg-slate-800 dark:hover:text-slate-100"
          >
            <X size={18} />
          </button>
        </header>

        {quota && !quota.unlimited_local && (
          <div className="mt-4 flex flex-wrap items-center justify-between gap-2 rounded-md border border-slate-200 bg-slate-50 px-3.5 py-2.5 text-xs dark:border-slate-800 dark:bg-slate-950/70">
            <span>
              Plan actual:{' '}
              <strong className="font-semibold text-slate-900 dark:text-slate-100">
                {isPlus ? 'Plus' : 'Free'}
              </strong>
              {isPlus && expiryLabel ? ` (vigente hasta el ${expiryLabel})` : ''}
            </span>
            <span className="text-slate-600 dark:text-slate-300">
              {Math.round(quota.remaining_pct)}% de cuota semanal disponible · recarga {resetDay}
            </span>
          </div>
        )}

        <div className="mt-4 grid grid-cols-1 gap-4 sm:grid-cols-2">
          {/* Plan Free */}
          <section className="flex flex-col justify-between gap-4 rounded-md border border-slate-200 bg-white p-4 dark:border-slate-800 dark:bg-slate-950/40">
            <div className="space-y-3">
              <div className="flex items-baseline justify-between gap-2 border-b border-slate-200 pb-3 dark:border-slate-800">
                <div>
                  <h3 className="text-sm font-semibold">Plan Free</h3>
                  <p className="text-xs text-slate-500 dark:text-slate-400">Sin tarjeta de crédito</p>
                </div>
                <span className="font-mono text-base font-semibold">$0</span>
              </div>

              <ul className="space-y-2 text-xs leading-relaxed text-slate-700 dark:text-slate-200">
                <li className="flex items-start gap-2">
                  <Check size={14} className="mt-0.5 shrink-0 text-emerald-600 dark:text-emerald-400" />
                  <span>Lectura de mallas, árboles y packs comunitarios ilimitados</span>
                </li>
                <li className="flex items-start gap-2">
                  <Check size={14} className="mt-0.5 shrink-0 text-emerald-600 dark:text-emerald-400" />
                  <span>Ejercicios interactivos y verificación determinista sin consumo de cuota</span>
                </li>
                <li className="flex items-start gap-2">
                  <Check size={14} className="mt-0.5 shrink-0 text-emerald-600 dark:text-emerald-400" />
                  <span>Cuota semanal de IA que se recarga automáticamente cada lunes</span>
                </li>
                <li className="flex items-start gap-2">
                  <Check size={14} className="mt-0.5 shrink-0 text-emerald-600 dark:text-emerald-400" />
                  <span>Subida de apuntes hasta 5 MB / 30 páginas por carga</span>
                </li>
              </ul>
            </div>

            {!isPlus && (
              <div className="rounded border border-slate-200 bg-slate-50 px-3 py-1.5 text-center text-xs font-medium text-slate-600 dark:border-slate-800 dark:bg-slate-900 dark:text-slate-300">
                Tu plan actual
              </div>
            )}
          </section>

          {/* Plan Plus */}
          <section className="flex flex-col justify-between gap-4 rounded-md border border-indigo-400 bg-indigo-50/40 p-4 dark:border-indigo-700 dark:bg-indigo-950/25">
            <div className="space-y-3">
              <div className="flex items-baseline justify-between gap-2 border-b border-indigo-200/80 pb-3 dark:border-indigo-800/80">
                <div>
                  <h3 className="text-sm font-semibold text-indigo-950 dark:text-indigo-100">Plan Plus</h3>
                  <p className="text-xs text-indigo-800/80 dark:text-indigo-300/85">
                    Pase 30 días (pago único sin renovación)
                  </p>
                </div>
                <div className="shrink-0 text-right">
                  <span className="whitespace-nowrap font-mono text-sm font-semibold text-indigo-950 dark:text-indigo-100">
                    6x–8x cuota
                  </span>
                </div>
              </div>

              <ul className="space-y-2 text-xs leading-relaxed text-slate-800 dark:text-slate-200">
                <li className="flex items-start gap-2">
                  <Check size={14} className="mt-0.5 shrink-0 text-indigo-600 dark:text-indigo-400" />
                  <span>
                    <strong>5x a 10x más cuota semanal de IA</strong> para semanas de pruebas y
                    proyectos intensivos
                  </span>
                </li>
                <li className="flex items-start gap-2">
                  <Check size={14} className="mt-0.5 shrink-0 text-indigo-600 dark:text-indigo-400" />
                  <span>
                    <strong>Archivos grandes:</strong> sube apuntes de hasta 25 MB y 150 páginas por
                    ingesta
                  </span>
                </li>
                <li className="flex items-start gap-2">
                  <Check size={14} className="mt-0.5 shrink-0 text-indigo-600 dark:text-indigo-400" />
                  <span>
                    <strong>Sin pausas del cupo diario gratuito:</strong> disponibilidad prioritaria
                    en días de alta demanda
                  </span>
                </li>
                <li className="flex items-start gap-2">
                  <Check size={14} className="mt-0.5 shrink-0 text-indigo-600 dark:text-indigo-400" />
                  <span>
                    <strong>Sin tarjeta obligatoria:</strong> paga con débito, CuentaRUT o crédito
                    vía Mercado Pago; al vencer vuelve a Free sin perder datos
                  </span>
                </li>
              </ul>
            </div>

            <div className="flex flex-col gap-2">
              {isPlus && (
                <div className="rounded border border-indigo-300 bg-indigo-100/70 px-3 py-2 text-center text-xs font-semibold text-indigo-950 dark:border-indigo-700 dark:bg-indigo-900/50 dark:text-indigo-100">
                  Plan Plus activo{expiryLabel ? ` · hasta ${expiryLabel}` : ''}
                </div>
              )}

              {!checkoutUnavailable && (
                <button
                  type="button"
                  disabled={checkoutLoading}
                  onClick={() => void handleStartCheckout()}
                  className={
                    isPlus
                      ? 'inline-flex min-h-[38px] w-full items-center justify-center gap-1.5 rounded-md border border-indigo-400 bg-white px-3 py-1.5 text-xs font-medium text-indigo-900 transition-colors hover:bg-indigo-50 disabled:cursor-not-allowed disabled:opacity-60 dark:border-indigo-700 dark:bg-slate-900 dark:text-indigo-200 dark:hover:bg-indigo-950/60'
                      : 'inline-flex min-h-[40px] w-full items-center justify-center gap-1.5 rounded-md bg-indigo-600 px-3.5 py-2 text-xs font-semibold text-white transition-colors hover:bg-indigo-500 disabled:cursor-not-allowed disabled:opacity-60 dark:bg-indigo-500 dark:hover:bg-indigo-400'
                  }
                >
                  {checkoutLoading ? (
                    <>
                      <Loader2 size={14} className="shrink-0 animate-spin" />
                      <span>Abriendo Mercado Pago...</span>
                    </>
                  ) : (
                    <>
                      <CreditCard size={14} className="shrink-0" />
                      <span>
                        {isPlus
                          ? 'Extender 30 días más (Mercado Pago)'
                          : 'Activar Pase 30 días (Mercado Pago)'}
                      </span>
                    </>
                  )}
                </button>
              )}

              {!isPlus && hasDistinctExamPassUrl && !checkoutUnavailable && (
                <a
                  href={PLUS_EXAM_PASS_URL}
                  target="_blank"
                  rel="noopener noreferrer"
                  className="inline-flex min-h-[36px] w-full items-center justify-center gap-1.5 rounded-md border border-indigo-300 bg-white px-3 py-1.5 text-xs font-medium text-indigo-900 transition-colors hover:bg-indigo-50 dark:border-indigo-800 dark:bg-slate-900 dark:text-indigo-200 dark:hover:bg-indigo-950/60"
                >
                  <span>Enlace alternativo de pago</span>
                  <ExternalLink size={12} className="shrink-0" />
                </a>
              )}

              {checkoutError && (
                <div
                  role="alert"
                  className="flex items-start gap-2 rounded border border-rose-300 bg-rose-50 px-3 py-2 text-[11px] leading-relaxed text-rose-900 dark:border-rose-800 dark:bg-rose-950/40 dark:text-rose-200"
                >
                  <AlertCircle size={14} className="mt-0.5 shrink-0" />
                  <span>{checkoutError}</span>
                </div>
              )}

              {checkoutUnavailable && (
                <div className="space-y-2 rounded border border-indigo-200 bg-white p-3 text-xs dark:border-indigo-800/80 dark:bg-slate-900">
                  <p className="font-medium text-slate-900 dark:text-slate-100">
                    Activación Plus manual en beta
                  </p>
                  <p className="text-[11px] leading-relaxed text-slate-600 dark:text-slate-300">
                    El checkout automático aún no está habilitado en este servidor. Puedes
                    solicitar la activación de tu Pase 30 días indicando el correo de tu cuenta.
                  </p>
                  <div className="flex flex-wrap items-center gap-2 pt-0.5">
                    <a
                      href={SUPPORT_URL}
                      target="_blank"
                      rel="noopener noreferrer"
                      className="inline-flex items-center gap-1.5 rounded bg-indigo-600 px-3 py-1.5 text-xs font-medium text-white hover:bg-indigo-500 dark:bg-indigo-500 dark:hover:bg-indigo-400"
                    >
                      <span>Solicitar activación Plus</span>
                      <ExternalLink size={12} className="shrink-0" />
                    </a>
                    {authUser?.email && (
                      <button
                        type="button"
                        onClick={handleCopyEmail}
                        className="inline-flex items-center gap-1 rounded border border-slate-300 px-2.5 py-1.5 text-[11px] font-medium text-slate-700 hover:bg-slate-100 dark:border-slate-700 dark:text-slate-200 dark:hover:bg-slate-800"
                      >
                        {copiedEmail ? <Check size={12} /> : <Copy size={12} />}
                        <span>{copiedEmail ? 'Correo copiado' : 'Copiar mi correo'}</span>
                      </button>
                    )}
                  </div>
                </div>
              )}
            </div>
          </section>
        </div>

        <footer className="mt-5 flex flex-wrap items-center justify-between gap-3 border-t border-slate-200 pt-4 text-xs text-slate-500 dark:border-slate-800 dark:text-slate-400">
          <a
            href={GITHUB_REPO_URL}
            target="_blank"
            rel="noopener noreferrer"
            className="inline-flex items-center gap-1.5 text-slate-600 underline hover:text-slate-900 dark:text-slate-300 dark:hover:text-white"
          >
            <GitBranch size={13} className="shrink-0" />
            <span>¿Prefieres sin cuotas en tu propio equipo? Usa Brotal Core open-source</span>
            <ExternalLink size={11} className="shrink-0" />
          </a>
          <button
            type="button"
            onClick={close}
            className="rounded-md border border-slate-300 px-3 py-1.5 text-xs font-medium text-slate-700 hover:bg-slate-100 dark:border-slate-700 dark:text-slate-200 dark:hover:bg-slate-800"
          >
            Cerrar
          </button>
        </footer>
      </div>
    </div>
  )
}
