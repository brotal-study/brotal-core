import { useState } from 'react'
import {
  AlertCircle,
  BookOpen,
  Check,
  CheckCircle2,
  ExternalLink,
  GitBranch,
  LogIn,
  Mail,
  ShieldCheck,
  Terminal,
} from 'lucide-react'
import ThemeToggle from '../components/layout/ThemeToggle'
import { useAppStore } from '../store/useAppStore'
import { GITHUB_REPO_URL, isSupabaseConfigured } from './config'
import { signInWithGoogle, signInWithMagicLink } from './supabase'

export default function AuthGate() {
  const capabilities = useAppStore((s) => s.capabilities)
  const authNotice = useAppStore((s) => s.authNotice)
  const clearAuthNotice = useAppStore((s) => s.clearAuthNotice)

  const [email, setEmail] = useState('')
  const [googleBusy, setGoogleBusy] = useState(false)
  const [magicBusy, setMagicBusy] = useState(false)
  const [magicSentTo, setMagicSentTo] = useState<string | null>(null)
  const [errorMsg, setErrorMsg] = useState<string | null>(null)

  if (!capabilities.auth_required) {
    return null
  }

  const supabaseReady = isSupabaseConfigured()

  const handleGoogleSignIn = async () => {
    setErrorMsg(null)
    clearAuthNotice()
    setGoogleBusy(true)
    try {
      const { error } = await signInWithGoogle()
      if (error) {
        setErrorMsg(error)
        setGoogleBusy(false)
      }
    } catch {
      setErrorMsg('No se pudo iniciar el acceso con Google. Intenta nuevamente.')
      setGoogleBusy(false)
    }
  }

  const handleMagicLinkSubmit = async (e: React.FormEvent) => {
    e.preventDefault()
    const trimmed = email.trim()
    if (!trimmed) return
    setErrorMsg(null)
    clearAuthNotice()
    setMagicSentTo(null)
    setMagicBusy(true)
    try {
      const { error } = await signInWithMagicLink(trimmed)
      if (error) {
        setErrorMsg(error)
      } else {
        setMagicSentTo(trimmed)
      }
    } catch {
      setErrorMsg('No se pudo enviar el enlace de acceso. Verifica tu correo e intenta de nuevo.')
    } finally {
      setMagicBusy(false)
    }
  }

  return (
    <div className="flex min-h-screen flex-col bg-slate-50 text-slate-900 dark:bg-slate-950 dark:text-slate-100">
      <header className="flex items-center justify-between border-b border-slate-200 bg-white px-4 py-3 sm:px-6 dark:border-slate-800 dark:bg-slate-950">
        <div className="flex items-center gap-2">
          <GitBranch size={18} className="shrink-0 text-emerald-600 dark:text-emerald-400" />
          <span className="text-sm font-semibold tracking-tight">Brotal</span>
          <span className="rounded border border-slate-300 bg-slate-100 px-1.5 py-0.5 font-mono text-[10px] font-semibold uppercase tracking-wide text-slate-600 dark:border-slate-700 dark:bg-slate-900 dark:text-slate-300">
            Web
          </span>
          {capabilities.version && (
            <span className="hidden font-mono text-[11px] text-slate-400 sm:inline dark:text-slate-500">
              v{capabilities.version}
            </span>
          )}
        </div>
        <div className="flex items-center gap-2">
          <a
            href={GITHUB_REPO_URL}
            target="_blank"
            rel="noopener noreferrer"
            className="inline-flex items-center gap-1 rounded border border-slate-300 px-2.5 py-1 text-xs font-medium text-slate-700 hover:bg-slate-100 dark:border-slate-700 dark:text-slate-300 dark:hover:bg-slate-800"
          >
            <span>Open-Source</span>
            <ExternalLink size={12} className="shrink-0" />
          </a>
          <ThemeToggle />
        </div>
      </header>

      <main className="mx-auto flex w-full max-w-4xl flex-1 items-center px-4 py-8 sm:px-6 sm:py-12">
        <div className="grid w-full grid-cols-1 gap-6 lg:grid-cols-12 lg:items-stretch">
          {/* Columna izquierda: explicacion honesta y transparente */}
          <section className="order-2 flex flex-col justify-between gap-6 rounded-md border border-slate-200 bg-white p-6 lg:order-1 lg:col-span-7 dark:border-slate-800 dark:bg-slate-900">
            <div className="space-y-4">
              <div className="space-y-2">
                <p className="font-mono text-xs font-medium uppercase tracking-wider text-emerald-700 dark:text-emerald-400">
                  Estudio activo a ciegas
                </p>
                <h1 className="text-2xl font-semibold leading-tight tracking-tight sm:text-3xl">
                  Transforma tus apuntes en árboles de estudio, sin configurar claves
                </h1>
                <p className="text-sm leading-relaxed text-slate-600 dark:text-slate-300">
                  Brotal Web te permite entrar desde cualquier navegador con un plan gratuito real,
                  sin tarjeta de crédito y con progreso guardado en tu cuenta.
                </p>
              </div>

              <div className="border-t border-slate-200 pt-4 dark:border-slate-800">
                <h2 className="mb-3 text-xs font-semibold uppercase tracking-wide text-slate-500 dark:text-slate-400">
                  Qué incluye el plan gratuito (sin tarjeta)
                </h2>
                <ul className="space-y-2.5 text-sm text-slate-700 dark:text-slate-200">
                  <li className="flex items-start gap-2.5">
                    <Check size={16} className="mt-0.5 shrink-0 text-emerald-600 dark:text-emerald-400" />
                    <span>
                      <strong>Lectura y práctica ilimitadas:</strong> malla, árboles ya procesados,
                      Course Packs comunitarios y ejercicios interactivos no consumen cuota.
                    </span>
                  </li>
                  <li className="flex items-start gap-2.5">
                    <Check size={16} className="mt-0.5 shrink-0 text-emerald-600 dark:text-emerald-400" />
                    <span>
                      <strong>Cuota semanal de IA recargable:</strong> genera árboles nuevos desde
                      PDF/PPTX/DOCX, usa el tutor y evalúate con IA cada semana (se recarga cada lunes).
                    </span>
                  </li>
                  <li className="flex items-start gap-2.5">
                    <ShieldCheck size={16} className="mt-0.5 shrink-0 text-emerald-600 dark:text-emerald-400" />
                    <span>
                      <strong>Privacidad de tus apuntes:</strong> tu progreso y archivos originales
                      son privados y nunca se publican ni comparten con otros estudiantes.
                    </span>
                  </li>
                </ul>
              </div>
            </div>

            <div className="rounded-md border border-slate-200 bg-slate-50 p-4 dark:border-slate-800 dark:bg-slate-950/70">
              <div className="flex items-start gap-2.5">
                <Terminal size={16} className="mt-0.5 shrink-0 text-slate-600 dark:text-slate-300" />
                <div className="space-y-1.5 text-xs leading-relaxed text-slate-600 dark:text-slate-300">
                  <p className="font-semibold text-slate-900 dark:text-slate-100">
                    ¿Prefieres correrlo 100% local y sin cuotas?
                  </p>
                  <p>
                    Brotal es software libre (AGPLv3). Puedes ejecutarlo en tu computador con tus
                    propias claves gratuitas (Groq/Gemini) u Ollama local, sin cuenta ni límites.
                  </p>
                  <a
                    href={GITHUB_REPO_URL}
                    target="_blank"
                    rel="noopener noreferrer"
                    className="inline-flex items-center gap-1.5 font-medium text-indigo-700 underline hover:text-indigo-600 dark:text-indigo-400 dark:hover:text-indigo-300"
                  >
                    <BookOpen size={13} className="shrink-0" />
                    <span>Ver Brotal Core en GitHub</span>
                    <ExternalLink size={12} className="shrink-0" />
                  </a>
                </div>
              </div>
            </div>
          </section>

          {/* Columna derecha: acceso Google + Magic Link opcional */}
          <section className="order-1 flex flex-col justify-center rounded-md border border-slate-200 bg-white p-6 lg:order-2 lg:col-span-5 dark:border-slate-800 dark:bg-slate-900">
            <div className="space-y-5">
              <div>
                <h2 className="text-lg font-semibold">Ingresar a Brotal</h2>
                <p className="mt-1 text-xs text-slate-500 dark:text-slate-400">
                  Usa tu cuenta de Google o recibe un enlace de acceso directo en tu correo.
                </p>
              </div>

              {authNotice && (
                <div
                  role="status"
                  className="flex items-start gap-2 rounded-md border border-amber-300 bg-amber-50 px-3 py-2 text-xs text-amber-950 dark:border-amber-800 dark:bg-amber-950/40 dark:text-amber-200"
                >
                  <AlertCircle size={15} className="mt-0.5 shrink-0 text-amber-600 dark:text-amber-400" />
                  <span>{authNotice}</span>
                </div>
              )}

              {!supabaseReady && (
                <div
                  role="alert"
                  className="flex items-start gap-2 rounded-md border border-amber-300 bg-amber-50 px-3 py-2.5 text-xs text-amber-950 dark:border-amber-800 dark:bg-amber-950/40 dark:text-amber-200"
                >
                  <AlertCircle size={15} className="mt-0.5 shrink-0 text-amber-600 dark:text-amber-400" />
                  <span>
                    Falta configurar <code className="font-mono">VITE_SUPABASE_URL</code> y{' '}
                    <code className="font-mono">VITE_SUPABASE_ANON_KEY</code> para habilitar el
                    inicio de sesión en esta instancia Cloud.
                  </span>
                </div>
              )}

              <button
                type="button"
                disabled={!supabaseReady || googleBusy || magicBusy}
                onClick={handleGoogleSignIn}
                className="inline-flex min-h-[44px] w-full items-center justify-center gap-2 rounded-md bg-slate-900 px-4 py-2.5 text-sm font-medium text-white transition-colors hover:bg-slate-700 disabled:cursor-not-allowed disabled:opacity-50 dark:bg-slate-100 dark:text-slate-900 dark:hover:bg-slate-300"
              >
                <LogIn size={16} className="shrink-0" />
                <span>{googleBusy ? 'Redirigiendo a Google...' : 'Continuar con Google'}</span>
              </button>

              <div className="flex items-center gap-3 text-xs text-slate-400 dark:text-slate-500">
                <span className="h-px flex-1 bg-slate-200 dark:bg-slate-800" />
                <span>o enlace mágico por correo</span>
                <span className="h-px flex-1 bg-slate-200 dark:bg-slate-800" />
              </div>

              <form onSubmit={handleMagicLinkSubmit} className="flex flex-col gap-3">
                <label className="flex flex-col gap-1.5 text-xs font-medium text-slate-700 dark:text-slate-300">
                  <span>Correo electrónico (opcional)</span>
                  <input
                    id="auth-email"
                    name="email"
                    type="email"
                    required
                    disabled={!supabaseReady || magicBusy || googleBusy}
                    value={email}
                    onChange={(e) => setEmail(e.target.value)}
                    placeholder="nombre@universidad.cl"
                    autoComplete="email"
                    className="min-h-[42px] w-full rounded-md border border-slate-300 bg-white px-3 py-2 text-sm text-slate-900 placeholder:text-slate-400 focus:border-slate-500 focus:outline-none disabled:opacity-50 dark:border-slate-700 dark:bg-slate-950 dark:text-slate-100 dark:placeholder:text-slate-500"
                  />
                </label>

                <button
                  type="submit"
                  disabled={!supabaseReady || !email.trim() || magicBusy || googleBusy}
                  className="inline-flex min-h-[42px] w-full items-center justify-center gap-2 rounded-md border border-slate-300 bg-white px-4 py-2 text-sm font-medium text-slate-900 transition-colors hover:bg-slate-100 disabled:cursor-not-allowed disabled:opacity-50 dark:border-slate-700 dark:bg-slate-900 dark:text-slate-100 dark:hover:bg-slate-800"
                >
                  <Mail size={15} className="shrink-0" />
                  <span>{magicBusy ? 'Enviando enlace...' : 'Enviar enlace mágico'}</span>
                </button>
              </form>

              {magicSentTo && (
                <div
                  role="status"
                  className="flex items-start gap-2 rounded-md border border-emerald-300 bg-emerald-50 px-3 py-2.5 text-xs text-emerald-950 dark:border-emerald-800 dark:bg-emerald-950/40 dark:text-emerald-200"
                >
                  <CheckCircle2 size={15} className="mt-0.5 shrink-0 text-emerald-600 dark:text-emerald-400" />
                  <span>
                    Enviamos un enlace de acceso a <strong>{magicSentTo}</strong>. Revisa tu bandeja
                    de entrada o correo no deseado para entrar.
                  </span>
                </div>
              )}

              {errorMsg && (
                <div
                  role="alert"
                  className="flex items-start gap-2 rounded-md border border-rose-300 bg-rose-50 px-3 py-2 text-xs text-rose-900 dark:border-rose-800 dark:bg-rose-950/40 dark:text-rose-200"
                >
                  <AlertCircle size={15} className="mt-0.5 shrink-0 text-rose-600 dark:text-rose-400" />
                  <span>{errorMsg}</span>
                </div>
              )}

              <p className="text-[11px] leading-relaxed text-slate-500 dark:text-slate-400">
                Sin tarjeta de crédito ni cobros automáticos. Puedes exportar tus Course Packs o
                pasarte a la versión local open-source cuando quieras.
              </p>
            </div>
          </section>
        </div>
      </main>
    </div>
  )
}
