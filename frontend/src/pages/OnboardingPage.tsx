import { useEffect, useState } from 'react'
import { useNavigate } from 'react-router-dom'
import {
  ArrowLeft,
  ArrowRight,
  Check,
  Compass,
  ExternalLink,
  Eye,
  EyeOff,
  GraduationCap,
  Info,
  KeyRound,
  Server,
  ShieldCheck,
} from 'lucide-react'
import {
  getProvidersSettings,
  listCareers,
  putProvidersSettings,
  type ProvidersSettings,
} from '../api/curriculum'
import type { CareerSummary } from '../api/types'
import { useAppStore } from '../store/useAppStore'

const GEMINI_KEYS_URL = 'https://aistudio.google.com/apikey'
const GROQ_KEYS_URL = 'https://console.groq.com/keys'

export default function OnboardingPage() {
  const navigate = useNavigate()
  const { capabilities, authUser, profile, saveProfile, systemVersion } = useAppStore()
  const isCloud = capabilities.mode === 'cloud' || !capabilities.byok_enabled
  const [step, setStep] = useState<1 | 2>(1)
  const [name, setName] = useState(profile?.name ?? authUser?.displayName ?? '')
  const [careers, setCareers] = useState<CareerSummary[]>([])
  const [careerId, setCareerId] = useState(profile?.careerId ?? '')
  const [uni, setUni] = useState('PUCV')

  const [providersSettings, setProvidersSettings] = useState<ProvidersSettings | null>(null)
  const [geminiKey, setGeminiKey] = useState('')
  const [groqKey, setGroqKey] = useState('')
  const [showGemini, setShowGemini] = useState(false)
  const [showGroq, setShowGroq] = useState(false)
  const [busy, setBusy] = useState(false)
  const [errMsg, setErrMsg] = useState<string | null>(null)

  useEffect(() => {
    listCareers().then((c) => {
      setCareers(c)
      const fallback = c[0]
      setCareerId((cur) => {
        const valid = c.find((item) => item.id === cur)
        const nextId = valid?.id ?? fallback?.id ?? ''
        const nextUni = valid?.university_short ?? fallback?.university_short ?? 'PUCV'
        setUni(nextUni)
        return nextId
      })
    })
    if (!isCloud) {
      getProvidersSettings()
        .then((res) => setProvidersSettings(res))
        .catch(() => undefined)
    }
  }, [isCloud])

  const countries = [...new Set(careers.map((c) => c.country))]
  const country = countries[0] ?? 'CL'
  const universities = [...new Map(careers.map((c) => [c.university_short, c.university])).entries()]
  const careerOpts = careers.filter((c) => c.university_short === uni)

  const hasGeminiConfigured = Boolean(providersSettings?.providers.gemini)
  const hasGroqConfigured = Boolean(providersSettings?.providers.groq)
  const hasConfiguredCloudKey = hasGeminiConfigured || hasGroqConfigured
  const hasTypedKey = Boolean(geminiKey.trim() || groqKey.trim())

  const configuredNames = [
    hasGeminiConfigured ? 'Gemini' : null,
    hasGroqConfigured ? 'Groq' : null,
  ].filter(Boolean)

  const finishAndEnter = async (saveKeys: boolean) => {
    if (!careerId) return
    setBusy(true)
    setErrMsg(null)
    try {
      if (!isCloud && saveKeys && hasTypedKey) {
        const payload: {
          ai_provider: 'auto'
          gemini_api_key?: string
          groq_api_key?: string
        } = { ai_provider: 'auto' }
        if (geminiKey.trim()) payload.gemini_api_key = geminiKey.trim()
        if (groqKey.trim()) payload.groq_api_key = groqKey.trim()
        const updated = await putProvidersSettings(payload)
        setProvidersSettings(updated)
      }
      saveProfile({
        name: name.trim() || authUser?.displayName || 'Estudiante',
        mode: 'career',
        careerId,
      })
      await useAppStore.getState().loadCareer()
      navigate('/')
    } catch {
      setErrMsg(
        isCloud
          ? 'No se pudo guardar tu perfil. Intenta nuevamente.'
          : 'No se pudo guardar la clave de IA. Verifica que Brotal esté activo e intenta nuevamente.',
      )
    } finally {
      setBusy(false)
    }
  }

  const handleStep1Submit = (e: React.FormEvent) => {
    e.preventDefault()
    if (!careerId) return
    setErrMsg(null)
    if (isCloud) {
      void finishAndEnter(false)
      return
    }
    setStep(2)
  }

  const handleStep2Submit = (e: React.FormEvent) => {
    e.preventDefault()
    if (!hasTypedKey && !hasConfiguredCloudKey) return
    void finishAndEnter(true)
  }

  const field =
    'w-full rounded-md border border-slate-300 bg-white px-3 py-2 text-sm text-slate-900 dark:border-slate-700 dark:bg-slate-900 dark:text-slate-100'

  return (
    <main className="mx-auto flex max-w-xl flex-col gap-5 px-4 py-8 sm:py-10">
      <div
        role="note"
        className="flex items-start gap-2.5 rounded-lg border border-amber-300/80 bg-amber-50/80 px-3.5 py-2.5 text-xs text-amber-950 dark:border-amber-700/60 dark:bg-amber-950/35 dark:text-amber-200"
      >
        <Info size={15} className="mt-0.5 shrink-0 text-amber-600 dark:text-amber-400" />
        <p className="leading-relaxed">
          <span className="mr-1.5 inline-block rounded bg-amber-200/80 px-1.5 py-0.5 text-[10px] font-semibold uppercase tracking-wide text-amber-900 dark:bg-amber-900/70 dark:text-amber-200">
            Alpha
          </span>
          {systemVersion?.current_version || capabilities.version
            ? `v${systemVersion?.current_version || capabilities.version} · `
            : ''}
          Modo activo: Malla Ing. Informática + tus propios apuntes; pronto podrás crear tus propias carreras y cursos.
        </p>
      </div>

      <div>
        <h1 className="text-2xl font-semibold">
          {isCloud
            ? profile
              ? 'Tu perfil y carrera'
              : 'Configura tu malla'
            : profile
              ? 'Perfil local'
              : 'Bienvenido a Brotal'}
        </h1>
        <p className="mt-1 text-sm text-slate-500 dark:text-slate-400">
          {isCloud
            ? 'Tu progreso y árboles de estudio se sincronizan automáticamente en tu cuenta.'
            : 'Tu perfil vive solo en este dispositivo. No hay cuentas ni login.'}
        </p>
      </div>

      {!isCloud && (
        <nav aria-label="Pasos de configuración inicial" className="grid grid-cols-2 gap-2">
          <button
            type="button"
            onClick={() => setStep(1)}
            aria-current={step === 1 ? 'step' : undefined}
            className={`flex items-center gap-2 rounded-lg border px-3 py-2 text-left text-xs font-medium transition ${
              step === 1
                ? 'border-slate-900 bg-slate-900 text-white dark:border-slate-100 dark:bg-slate-100 dark:text-slate-900'
                : 'border-slate-200 bg-slate-50 text-slate-700 hover:bg-slate-100 dark:border-slate-800 dark:bg-slate-900/60 dark:text-slate-300 dark:hover:bg-slate-800'
            }`}
          >
            <span className="inline-flex h-5 w-5 shrink-0 items-center justify-center rounded-full border border-current text-[11px] font-semibold">
              {step > 1 ? <Check size={12} /> : '1'}
            </span>
            <span>Perfil y malla</span>
          </button>
          <button
            type="button"
            onClick={() => careerId && setStep(2)}
            disabled={!careerId}
            aria-current={step === 2 ? 'step' : undefined}
            className={`flex items-center gap-2 rounded-lg border px-3 py-2 text-left text-xs font-medium transition disabled:cursor-not-allowed disabled:opacity-50 ${
              step === 2
                ? 'border-slate-900 bg-slate-900 text-white dark:border-slate-100 dark:bg-slate-100 dark:text-slate-900'
                : 'border-slate-200 bg-slate-50 text-slate-700 hover:bg-slate-100 dark:border-slate-800 dark:bg-slate-900/60 dark:text-slate-300 dark:hover:bg-slate-800'
            }`}
          >
            <span className="inline-flex h-5 w-5 shrink-0 items-center justify-center rounded-full border border-current text-[11px] font-semibold">
              {hasConfiguredCloudKey ? <Check size={12} /> : '2'}
            </span>
            <span>Conecta tu IA gratis</span>
          </button>
        </nav>
      )}

      {step === 1 || isCloud ? (
        <form onSubmit={handleStep1Submit} className="flex flex-col gap-5">
          <label className="flex flex-col gap-1.5 text-sm font-medium">
            {isCloud ? 'Nombre para mostrar' : 'Nombre local'}
            <input
              className={field}
              value={name}
              onChange={(e) => setName(e.target.value)}
              placeholder="Cómo quieres que te llamemos"
              maxLength={40}
            />
          </label>

          <fieldset className="grid gap-3 sm:grid-cols-2">
            <legend className="mb-2 text-sm font-medium">¿Cómo vas a estudiar?</legend>
            <button
              type="button"
              aria-pressed={true}
              className="flex flex-col items-start gap-1 rounded-lg border border-slate-900 p-4 text-left ring-1 ring-slate-900 dark:border-slate-100 dark:ring-slate-100"
            >
              <GraduationCap size={20} />
              <span className="text-sm font-semibold">Mi carrera</span>
              <span className="text-xs text-slate-500 dark:text-slate-400">
                Elige tu malla y sube tus propios apuntes en cada ramo.
              </span>
            </button>

            <button
              type="button"
              disabled
              aria-disabled="true"
              title="Próximamente: pronto podrás crear tus propias carreras y cursos"
              className="flex cursor-not-allowed flex-col items-start gap-1 rounded-lg border border-slate-200 bg-slate-50/80 p-4 text-left opacity-65 dark:border-slate-800 dark:bg-slate-900/50"
            >
              <div className="flex w-full items-center justify-between gap-2">
                <Compass size={20} className="text-slate-400 dark:text-slate-500" />
                <span className="rounded-full border border-slate-300 bg-white px-2 py-0.5 text-[10px] font-semibold uppercase tracking-wide text-slate-500 dark:border-slate-700 dark:bg-slate-800 dark:text-slate-400">
                  Próximamente
                </span>
              </div>
              <span className="text-sm font-semibold text-slate-600 dark:text-slate-400">
                Estudio por mi cuenta / Modo Libre
              </span>
              <span className="text-xs text-slate-500 dark:text-slate-500">
                Pronto podrás crear tus propias carreras y cursos libres.
              </span>
            </button>
          </fieldset>

          <div className="flex flex-col gap-2">
            <div className="grid gap-3 sm:grid-cols-3">
              <label className="flex flex-col gap-1.5 text-sm font-medium">
                País
                <select className={`${field} disabled:opacity-70`} value={country} disabled>
                  <option value={country}>{country === 'CL' ? 'Chile' : country}</option>
                </select>
              </label>
              <label className="flex flex-col gap-1.5 text-sm font-medium">
                Universidad
                <select
                  className={`${field} disabled:opacity-70`}
                  value={uni}
                  disabled={universities.length <= 1}
                  onChange={(e) => {
                    const nextUni = e.target.value
                    setUni(nextUni)
                    const first = careers.find((c) => c.university_short === nextUni)
                    if (first) setCareerId(first.id)
                  }}
                >
                  {universities.map(([short]) => (
                    <option key={short} value={short}>
                      {short}
                    </option>
                  ))}
                </select>
              </label>
              <label className="flex flex-col gap-1.5 text-sm font-medium">
                Carrera
                <select
                  className={`${field} disabled:opacity-70`}
                  value={careerId}
                  disabled={careerOpts.length <= 1}
                  onChange={(e) => setCareerId(e.target.value)}
                >
                  {careerOpts.map((c) => (
                    <option key={c.id} value={c.id}>
                      {c.name}
                      {c.plan_ref ? ` (${c.plan_ref})` : ''}
                    </option>
                  ))}
                </select>
              </label>
            </div>
            <p className="text-xs text-slate-500 dark:text-slate-400">
              Malla disponible en esta Alpha: Ingeniería en Informática (PUCV). Puedes cargar tus apuntes en cualquier
              ramo.
            </p>
          </div>

          {errMsg && (
            <p role="alert" className="text-xs font-medium text-rose-600 dark:text-rose-400">
              {errMsg}
            </p>
          )}

          <div className="flex flex-col gap-2 sm:flex-row sm:items-center sm:justify-end">
            {!isCloud && profile && hasConfiguredCloudKey && (
              <button
                type="button"
                disabled={busy || !careerId}
                onClick={() => void finishAndEnter(false)}
                className="inline-flex items-center justify-center gap-2 rounded-md border border-slate-300 px-4 py-2.5 text-sm font-medium hover:bg-slate-100 disabled:opacity-50 dark:border-slate-700 dark:hover:bg-slate-800"
              >
                Guardar y volver a Mi Malla
              </button>
            )}
            <button
              type="submit"
              disabled={busy || !careerId}
              className="inline-flex items-center justify-center gap-2 rounded-md bg-slate-900 px-4 py-2.5 text-sm font-medium text-white hover:bg-slate-700 disabled:opacity-50 dark:bg-slate-100 dark:text-slate-900 dark:hover:bg-slate-300"
            >
              {isCloud
                ? busy
                  ? 'Guardando...'
                  : 'Guardar y entrar a Mi Malla'
                : 'Continuar: configurar IA gratis'}
              <ArrowRight size={16} />
            </button>
          </div>
        </form>
      ) : (
        <form onSubmit={handleStep2Submit} className="flex flex-col gap-4">
          <section className="rounded-lg border border-slate-200 bg-slate-50/70 p-4 dark:border-slate-800 dark:bg-slate-900/60">
            <div className="flex items-start gap-2.5">
              <KeyRound size={18} className="mt-0.5 shrink-0 text-indigo-600 dark:text-indigo-400" />
              <div className="space-y-1">
                <h2 className="text-sm font-semibold">Conecta al menos una API Key gratuita (Gemini o Groq)</h2>
                <p className="text-xs leading-relaxed text-slate-600 dark:text-slate-300">
                  Brotal usa IA para transformar tus apuntes en árboles de estudio y evaluarte paso a paso como un tutor
                  personal. Es gratis con tu propia clave y se guarda solo en tu computador (
                  <code className="font-mono">~/.brotal/.env</code>), nunca se comparte.
                </p>
              </div>
            </div>
          </section>

          {hasConfiguredCloudKey && (
            <div
              role="status"
              className="flex items-center gap-2 rounded-md border border-emerald-300 bg-emerald-50 px-3 py-2 text-xs font-medium text-emerald-900 dark:border-emerald-800 dark:bg-emerald-950/40 dark:text-emerald-200"
            >
              <ShieldCheck size={15} className="shrink-0 text-emerald-600 dark:text-emerald-400" />
              <span>
                Ya tienes IA configurada ({configuredNames.join(' y ')}). Puedes entrar directo o agregar la otra clave
                como respaldo.
              </span>
            </div>
          )}

          <div className="flex flex-col gap-3">
            {/* Google Gemini */}
            <div className="flex flex-col gap-2.5 rounded-lg border border-slate-200 bg-white p-4 dark:border-slate-800 dark:bg-slate-900/70">
              <div className="flex flex-wrap items-center justify-between gap-2">
                <div className="flex items-center gap-2">
                  <span className="text-sm font-semibold">Google Gemini (Gratis)</span>
                  <span className="rounded-full bg-indigo-100 px-2 py-0.5 text-[10px] font-semibold uppercase tracking-wide text-indigo-700 dark:bg-indigo-950 dark:text-indigo-300">
                    Recomendado
                  </span>
                </div>
                {hasGeminiConfigured ? (
                  <span className="inline-flex items-center gap-1 text-xs font-medium text-emerald-600 dark:text-emerald-400">
                    <Check size={13} /> Configurada
                  </span>
                ) : (
                  <span className="text-xs text-slate-400">Sin configurar</span>
                )}
              </div>
              <div className="flex flex-wrap items-center justify-between gap-2 text-xs text-slate-500 dark:text-slate-400">
                <span>Inicia sesión con Google, pulsa &quot;Create API Key&quot; y pégala abajo.</span>
                <a
                  href={GEMINI_KEYS_URL}
                  target="_blank"
                  rel="noopener noreferrer"
                  className="inline-flex items-center gap-1 font-medium text-indigo-600 underline hover:text-indigo-500 dark:text-indigo-400 dark:hover:text-indigo-300"
                >
                  Obtener clave gratis en Google AI Studio
                  <ExternalLink size={12} />
                </a>
              </div>
              <div className="relative">
                <input
                  type={showGemini ? 'text' : 'password'}
                  value={geminiKey}
                  onChange={(e) => setGeminiKey(e.target.value)}
                  autoComplete="off"
                  spellCheck={false}
                  aria-label="Gemini API Key"
                  placeholder={
                    hasGeminiConfigured
                      ? '•••••••• (dejar vacío para conservar la actual)'
                      : 'Pega aquí tu clave de Gemini (empieza con AIza...)'
                  }
                  className={`${field} pr-10 font-mono text-xs`}
                />
                <button
                  type="button"
                  onClick={() => setShowGemini((v) => !v)}
                  aria-label={showGemini ? 'Ocultar clave de Gemini' : 'Mostrar clave de Gemini'}
                  className="absolute right-2 top-1/2 -translate-y-1/2 rounded p-1 text-slate-500 hover:bg-slate-100 dark:hover:bg-slate-800"
                >
                  {showGemini ? <EyeOff size={15} /> : <Eye size={15} />}
                </button>
              </div>
            </div>

            {/* Groq Cloud */}
            <div className="flex flex-col gap-2.5 rounded-lg border border-slate-200 bg-white p-4 dark:border-slate-800 dark:bg-slate-900/70">
              <div className="flex flex-wrap items-center justify-between gap-2">
                <span className="text-sm font-semibold">Groq Cloud (Gratis · Muy rápido)</span>
                {hasGroqConfigured ? (
                  <span className="inline-flex items-center gap-1 text-xs font-medium text-emerald-600 dark:text-emerald-400">
                    <Check size={13} /> Configurada
                  </span>
                ) : (
                  <span className="text-xs text-slate-400">Sin configurar</span>
                )}
              </div>
              <div className="flex flex-wrap items-center justify-between gap-2 text-xs text-slate-500 dark:text-slate-400">
                <span>Crea una cuenta gratis, genera una &quot;API Key&quot; y pégala abajo.</span>
                <a
                  href={GROQ_KEYS_URL}
                  target="_blank"
                  rel="noopener noreferrer"
                  className="inline-flex items-center gap-1 font-medium text-indigo-600 underline hover:text-indigo-500 dark:text-indigo-400 dark:hover:text-indigo-300"
                >
                  Obtener clave gratis en Groq Console
                  <ExternalLink size={12} />
                </a>
              </div>
              <div className="relative">
                <input
                  type={showGroq ? 'text' : 'password'}
                  value={groqKey}
                  onChange={(e) => setGroqKey(e.target.value)}
                  autoComplete="off"
                  spellCheck={false}
                  aria-label="Groq API Key"
                  placeholder={
                    hasGroqConfigured
                      ? '•••••••• (dejar vacío para conservar la actual)'
                      : 'Pega aquí tu clave de Groq (empieza con gsk_...)'
                  }
                  className={`${field} pr-10 font-mono text-xs`}
                />
                <button
                  type="button"
                  onClick={() => setShowGroq((v) => !v)}
                  aria-label={showGroq ? 'Ocultar clave de Groq' : 'Mostrar clave de Groq'}
                  className="absolute right-2 top-1/2 -translate-y-1/2 rounded p-1 text-slate-500 hover:bg-slate-100 dark:hover:bg-slate-800"
                >
                  {showGroq ? <EyeOff size={15} /> : <Eye size={15} />}
                </button>
              </div>
            </div>
          </div>

          <p className="text-xs text-slate-500 dark:text-slate-400">
            Con solo una de las dos es suficiente (si pegas ambas, Brotal alterna automáticamente si una alcanza su
            límite diario). Luego podrás cambiarlas en cualquier momento desde el ícono de engranaje arriba a la
            derecha.
          </p>

          {errMsg && (
            <p role="alert" className="text-xs font-medium text-rose-600 dark:text-rose-400">
              {errMsg}
            </p>
          )}

          <div className="flex flex-col gap-3 border-t border-slate-200 pt-4 dark:border-slate-800">
            <div className="flex flex-wrap items-center justify-between gap-2">
              <button
                type="button"
                disabled={busy}
                onClick={() => setStep(1)}
                className="inline-flex items-center justify-center gap-1.5 rounded-md border border-slate-300 px-3.5 py-2 text-sm font-medium hover:bg-slate-100 disabled:opacity-50 dark:border-slate-700 dark:hover:bg-slate-800"
              >
                <ArrowLeft size={15} />
                Volver
              </button>

              <button
                type="submit"
                disabled={busy || !careerId || (!hasTypedKey && !hasConfiguredCloudKey)}
                className="inline-flex items-center justify-center gap-2 rounded-md bg-slate-900 px-4 py-2 text-sm font-medium text-white hover:bg-slate-700 disabled:cursor-not-allowed disabled:opacity-45 dark:bg-slate-100 dark:text-slate-900 dark:hover:bg-slate-300"
              >
                {busy
                  ? 'Guardando...'
                  : hasTypedKey || !hasConfiguredCloudKey
                    ? 'Guardar clave y entrar a Mi Malla'
                    : 'Entrar a Mi Malla'}
                <ArrowRight size={16} />
              </button>
            </div>

            <button
              type="button"
              disabled={busy || !careerId}
              onClick={() => void finishAndEnter(false)}
              className="inline-flex w-full items-center justify-center gap-2 rounded-md border border-slate-300 bg-slate-50 px-3.5 py-2 text-xs font-medium text-slate-700 hover:bg-slate-100 disabled:opacity-50 dark:border-slate-700 dark:bg-slate-900/70 dark:text-slate-200 dark:hover:bg-slate-800"
            >
              <Server size={14} />
              Configurar después / usar Ollama local
            </button>

            {!hasTypedKey && !hasConfiguredCloudKey && (
              <p className="text-center text-[11px] text-slate-500 dark:text-slate-400">
                Pega una clave gratuita arriba para activar el botón principal, o entra ahora con &quot;Configurar
                después / usar Ollama local&quot;.
              </p>
            )}
          </div>
        </form>
      )}
    </main>
  )
}
