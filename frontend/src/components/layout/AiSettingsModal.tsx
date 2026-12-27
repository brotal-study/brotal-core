import { useEffect, useState } from 'react'
import { Link } from 'react-router-dom'
import {
  BookOpen,
  Check,
  Cpu,
  ExternalLink,
  Heart,
  HelpCircle,
  KeyRound,
  LogOut,
  Server,
  ShieldCheck,
  Sparkles,
  User,
  X,
} from 'lucide-react'
import {
  getProfile,
  getProvidersSettings,
  patchProfile,
  putProvidersSettings,
  type ExplanationStyle,
  type ProvidersSettings,
  type QuestionStyle,
} from '../../api/curriculum'
import { SUPPORT_URL, formatPlanExpiryDate } from '../../cloud/config'
import { useAppStore } from '../../store/useAppStore'
import { useStudyStore } from '../../store/useStudyStore'

interface Props {
  open: boolean
  onClose: () => void
}

const PROVIDERS: {
  id: 'auto' | 'groq' | 'gemini' | 'ollama'
  label: string
  desc: string
}[] = [
  { id: 'auto', label: 'Automático (Pool gratuito)', desc: 'Rota entre Groq, Gemini Free y Ollama local' },
  { id: 'groq', label: 'Groq Cloud (Free Tier)', desc: 'llama-3.3-70b-versatile / gpt-oss-120b' },
  { id: 'gemini', label: 'Google Gemini Free', desc: 'gemini-2.5-flash (AI Studio)' },
  { id: 'ollama', label: 'Ollama 100% Local', desc: 'Modelos locales en http://127.0.0.1:11434' },
]

const EXPLANATION_STYLES: {
  id: ExplanationStyle
  label: string
  desc: string
}[] = [
  {
    id: 'narrative',
    label: 'Narrativo (Metáfora)',
    desc: 'Historia conversada usando la metáfora del mundo del ramo',
  },
  {
    id: 'direct',
    label: 'Directo y Técnico',
    desc: 'Explicación técnica directa al grano, sin "Imagina..." ni metáforas',
  },
  {
    id: 'structured',
    label: 'Estructurado',
    desc: 'Concepto central -> causa-efecto -> ejemplo concreto',
  },
]

const QUESTION_STYLES: {
  id: QuestionStyle
  label: string
  desc: string
}[] = [
  {
    id: 'direct',
    label: 'Directas de examen',
    desc: 'Preguntas breves, precisas y directas de 1 a 2 líneas',
  },
  {
    id: 'scenario',
    label: 'Caso aplicado / Escenario',
    desc: 'Preguntas basadas en un caso o situación práctica con contexto',
  },
]

export default function AiSettingsModal({ open, onClose }: Props) {
  const capabilities = useAppStore((s) => s.capabilities)
  const authUser = useAppStore((s) => s.authUser)
  const profile = useAppStore((s) => s.profile)
  const quota = useAppStore((s) => s.quota)
  const signOut = useAppStore((s) => s.signOut)
  const openUpgradeModal = useAppStore((s) => s.openUpgradeModal)
  const systemVersion = useAppStore((s) => s.systemVersion)
  const storeExpStyle = useStudyStore((s) => s.explanationStyle)
  const storeQStyle = useStudyStore((s) => s.questionStyle)

  const isCloud = capabilities.mode === 'cloud' || !capabilities.byok_enabled
  const showOllama = capabilities.ollama_enabled && !isCloud

  const [settings, setSettings] = useState<ProvidersSettings | null>(null)
  const [provider, setProvider] = useState<'auto' | 'groq' | 'gemini' | 'ollama'>('auto')
  const [explanationStyle, setExplanationStyle] = useState<ExplanationStyle>(storeExpStyle)
  const [questionStyle, setQuestionStyle] = useState<QuestionStyle>(storeQStyle)
  const [groqKey, setGroqKey] = useState('')
  const [geminiKey, setGeminiKey] = useState('')
  const [ollamaUrl, setOllamaUrl] = useState('http://127.0.0.1:11434')
  const [ollamaModel, setOllamaModel] = useState('llama3.2')
  const [busy, setBusy] = useState(false)
  const [savedMsg, setSavedMsg] = useState<string | null>(null)
  const [errMsg, setErrMsg] = useState<string | null>(null)

  useEffect(() => {
    if (!open) return
    setSavedMsg(null)
    setErrMsg(null)
    setGroqKey('')
    setGeminiKey('')

    if (isCloud) {
      void getProfile()
        .then((prof) => {
          const exp = prof.explanation_style ?? 'narrative'
          const qst = prof.question_style ?? 'direct'
          setExplanationStyle(exp)
          setQuestionStyle(qst)
          useStudyStore.setState({ explanationStyle: exp, questionStyle: qst })
        })
        .catch(() => setErrMsg('No se pudieron cargar tus preferencias.'))
      return
    }

    void Promise.all([getProvidersSettings(), getProfile()])
      .then(([res, prof]) => {
        setSettings(res)
        setProvider(res.ai_provider)
        setOllamaUrl(res.models.ollama_url || 'http://127.0.0.1:11434')
        setOllamaModel(res.models.ollama || 'llama3.2')
        const exp = prof.explanation_style ?? 'narrative'
        const qst = prof.question_style ?? 'direct'
        setExplanationStyle(exp)
        setQuestionStyle(qst)
        useStudyStore.setState({ explanationStyle: exp, questionStyle: qst })
      })
      .catch(() => setErrMsg('No se pudo cargar la configuración de IA.'))
  }, [open, isCloud])

  if (!open) return null

  const save = async (e: React.FormEvent) => {
    e.preventDefault()
    setBusy(true)
    setSavedMsg(null)
    setErrMsg(null)
    try {
      if (isCloud) {
        await patchProfile({
          explanation_style: explanationStyle,
          question_style: questionStyle,
        })
        useStudyStore.setState({ explanationStyle, questionStyle })
        setSavedMsg('Preferencias pedagógicas guardadas.')
        return
      }

      const payload: Record<string, string> = {
        ai_provider: provider,
        ollama_url: ollamaUrl.trim(),
        ollama_model: ollamaModel.trim() || 'llama3.2',
      }
      if (groqKey.trim()) payload.groq_api_key = groqKey.trim()
      if (geminiKey.trim()) payload.gemini_api_key = geminiKey.trim()

      const [updated] = await Promise.all([
        putProvidersSettings(payload),
        patchProfile({
          explanation_style: explanationStyle,
          question_style: questionStyle,
        }),
      ])
      useStudyStore.setState({ explanationStyle, questionStyle })
      setSettings(updated)
      setGroqKey('')
      setGeminiKey('')
      setSavedMsg('Preferencias pedagógicas y claves guardadas localmente.')
    } catch {
      setErrMsg('No se pudo guardar la configuración.')
    } finally {
      setBusy(false)
    }
  }

  const clearKey = async (which: 'groq_api_key' | 'gemini_api_key') => {
    if (isCloud) return
    setBusy(true)
    try {
      const updated = await putProvidersSettings({ [which]: '' })
      setSettings(updated)
      setSavedMsg('Clave eliminada de ~/.brotal/.env.')
    } finally {
      setBusy(false)
    }
  }

  const handleSignOut = async () => {
    onClose()
    await signOut()
  }

  const handleOpenUpgrade = () => {
    onClose()
    openUpgradeModal()
  }

  const displayVersion = systemVersion?.current_version || capabilities.version
  const expiryLabel = formatPlanExpiryDate(quota?.plan_expires_at)

  return (
    <div className="fixed inset-0 z-50 flex items-center justify-center bg-black/50 p-4" onClick={onClose}>
      <div
        role="dialog"
        aria-label={isCloud ? 'Preferencias y cuenta' : 'Configuración de IA'}
        onClick={(e) => e.stopPropagation()}
        className="flex max-h-[90vh] w-full max-w-lg flex-col overflow-y-auto rounded-lg border border-slate-200 bg-white p-5 shadow-xl dark:border-slate-800 dark:bg-slate-900"
      >
        <header className="flex items-start justify-between gap-3 border-b border-slate-200 pb-3 dark:border-slate-800">
          <div className="flex items-center gap-2">
            {isCloud ? (
              <User size={18} className="text-slate-600 dark:text-slate-300" />
            ) : (
              <Cpu size={18} className="text-slate-600 dark:text-slate-300" />
            )}
            <div>
              <h2 className="text-base font-semibold">
                {isCloud ? 'Preferencias y Cuenta' : 'Configuración de IA (BYOK · Costo $0)'}
              </h2>
              <p className="text-xs text-slate-500">
                {isCloud ? (
                  'Tus preferencias de estudio y progreso se guardan en tu cuenta de Brotal Web.'
                ) : (
                  <>
                    Claves guardadas fuera del repositorio en <code className="font-mono">~/.brotal/.env</code> (0600).
                  </>
                )}
              </p>
            </div>
          </div>
          <button
            type="button"
            aria-label="Cerrar"
            onClick={onClose}
            className="rounded p-1 hover:bg-slate-200 dark:hover:bg-slate-800"
          >
            <X size={18} />
          </button>
        </header>

        <form onSubmit={save} className="mt-4 flex flex-col gap-4">
          {isCloud ? (
            <section className="flex flex-col gap-3 rounded-md border border-slate-200 bg-slate-50 p-3.5 text-xs dark:border-slate-800 dark:bg-slate-950/60">
              <div className="flex flex-wrap items-start justify-between gap-2">
                <div className="min-w-0">
                  <div className="truncate text-sm font-semibold text-slate-900 dark:text-slate-100">
                    {profile?.name ?? authUser?.displayName ?? 'Estudiante'}
                  </div>
                  {authUser?.email && (
                    <div className="truncate text-xs text-slate-500 dark:text-slate-400">
                      {authUser.email}
                    </div>
                  )}
                </div>
                {quota && !quota.unlimited_local && (
                  <span
                    className={`rounded border px-2 py-0.5 text-[11px] font-semibold ${
                      quota.plan === 'plus'
                        ? 'border-indigo-300 bg-indigo-50 text-indigo-800 dark:border-indigo-700 dark:bg-indigo-950/70 dark:text-indigo-200'
                        : 'border-slate-300 bg-white text-slate-700 dark:border-slate-700 dark:bg-slate-900 dark:text-slate-200'
                    }`}
                  >
                    {quota.plan === 'plus'
                      ? `Plan Plus${expiryLabel ? ` · hasta ${expiryLabel}` : ''}`
                      : 'Plan Free'}
                  </span>
                )}
              </div>

              <div className="flex flex-wrap items-center gap-2 border-t border-slate-200 pt-2.5 dark:border-slate-800">
                <Link
                  to="/onboarding"
                  onClick={onClose}
                  className="inline-flex items-center gap-1 rounded border border-slate-300 bg-white px-2.5 py-1.5 text-xs font-medium text-slate-700 hover:bg-slate-100 dark:border-slate-700 dark:bg-slate-900 dark:text-slate-200 dark:hover:bg-slate-800"
                >
                  <User size={13} />
                  <span>Editar perfil / carrera</span>
                </Link>
                {capabilities.quota_enabled && (
                  <button
                    type="button"
                    onClick={handleOpenUpgrade}
                    className="inline-flex items-center gap-1 rounded border border-indigo-300 bg-indigo-50 px-2.5 py-1.5 text-xs font-medium text-indigo-800 hover:bg-indigo-100 dark:border-indigo-700 dark:bg-indigo-950/60 dark:text-indigo-200 dark:hover:bg-indigo-900/70"
                  >
                    <Sparkles size={13} />
                    <span>{quota?.plan === 'plus' ? 'Ver detalles de Plus' : 'Ver Plan Plus'}</span>
                  </button>
                )}
                {authUser && (
                  <button
                    type="button"
                    onClick={() => void handleSignOut()}
                    className="ml-auto inline-flex items-center gap-1 rounded border border-rose-300 bg-white px-2.5 py-1.5 text-xs font-medium text-rose-700 hover:bg-rose-50 dark:border-rose-800 dark:bg-slate-900 dark:text-rose-300 dark:hover:bg-rose-950/50"
                  >
                    <LogOut size={13} />
                    <span>Cerrar sesión</span>
                  </button>
                )}
              </div>
            </section>
          ) : (
            settings && (
              <div className="flex flex-wrap items-center justify-between gap-2 rounded-md border border-slate-200 bg-slate-50 px-3 py-2 text-xs dark:border-slate-700 dark:bg-slate-800/60">
                <span className="inline-flex items-center gap-1.5 font-medium">
                  <ShieldCheck size={14} className="text-emerald-600 dark:text-emerald-400" />
                  Motor activo:{' '}
                  <strong className="font-mono">
                    {settings.active_provider} ({settings.active_model})
                  </strong>
                </span>
                <Link
                  to="/onboarding"
                  onClick={onClose}
                  className="inline-flex items-center gap-1 text-slate-600 underline hover:text-slate-900 dark:text-slate-300 dark:hover:text-white"
                >
                  <User size={12} /> Editar perfil / carrera
                </Link>
              </div>
            )
          )}

          {!isCloud && (
            <div>
              <label className="mb-1.5 block text-xs font-semibold uppercase tracking-wide text-slate-500">
                Modo de enrutamiento
              </label>
              <div className="grid grid-cols-1 gap-2 sm:grid-cols-2">
                {PROVIDERS.map((p) => (
                  <button
                    key={p.id}
                    type="button"
                    onClick={() => setProvider(p.id)}
                    className={`flex flex-col items-start rounded-md border p-2.5 text-left text-xs ${
                      provider === p.id
                        ? 'border-slate-900 bg-slate-900 text-white dark:border-slate-100 dark:bg-slate-100 dark:text-slate-900'
                        : 'border-slate-300 hover:bg-slate-100 dark:border-slate-700 dark:hover:bg-slate-800'
                    }`}
                  >
                    <span className="font-semibold">{p.label}</span>
                    <span className={`mt-0.5 text-[11px] ${provider === p.id ? 'opacity-80' : 'text-slate-500'}`}>
                      {p.desc}
                    </span>
                  </button>
                ))}
              </div>
            </div>
          )}

          <div className="flex flex-col gap-3 rounded-md border border-slate-200 p-3 dark:border-slate-800">
            <div>
              <label className="mb-1.5 flex items-center gap-1.5 text-xs font-semibold uppercase tracking-wide text-slate-500">
                <BookOpen size={13} /> Estilo de explicación
              </label>
              <div className="grid grid-cols-1 gap-2 sm:grid-cols-3">
                {EXPLANATION_STYLES.map((st) => (
                  <button
                    key={st.id}
                    type="button"
                    onClick={() => setExplanationStyle(st.id)}
                    className={`flex flex-col items-start rounded-md border p-2 text-left text-xs ${
                      explanationStyle === st.id
                        ? 'border-indigo-600 bg-indigo-600 text-white dark:border-indigo-500 dark:bg-indigo-500'
                        : 'border-slate-300 hover:bg-slate-100 dark:border-slate-700 dark:hover:bg-slate-800'
                    }`}
                  >
                    <span className="font-semibold">{st.label}</span>
                    <span
                      className={`mt-0.5 text-[11px] leading-snug ${
                        explanationStyle === st.id ? 'opacity-90' : 'text-slate-500'
                      }`}
                    >
                      {st.desc}
                    </span>
                  </button>
                ))}
              </div>
            </div>

            <div>
              <label className="mb-1.5 flex items-center gap-1.5 text-xs font-semibold uppercase tracking-wide text-slate-500">
                <HelpCircle size={13} /> Estilo de preguntas
              </label>
              <div className="grid grid-cols-1 gap-2 sm:grid-cols-2">
                {QUESTION_STYLES.map((qs) => (
                  <button
                    key={qs.id}
                    type="button"
                    onClick={() => setQuestionStyle(qs.id)}
                    className={`flex flex-col items-start rounded-md border p-2 text-left text-xs ${
                      questionStyle === qs.id
                        ? 'border-indigo-600 bg-indigo-600 text-white dark:border-indigo-500 dark:bg-indigo-500'
                        : 'border-slate-300 hover:bg-slate-100 dark:border-slate-700 dark:hover:bg-slate-800'
                    }`}
                  >
                    <span className="font-semibold">{qs.label}</span>
                    <span
                      className={`mt-0.5 text-[11px] leading-snug ${
                        questionStyle === qs.id ? 'opacity-90' : 'text-slate-500'
                      }`}
                    >
                      {qs.desc}
                    </span>
                  </button>
                ))}
              </div>
            </div>
          </div>

          {!isCloud && (
            <>
              <div className="flex flex-col gap-3 rounded-md border border-slate-200 p-3 dark:border-slate-800">
                <div className="flex items-center justify-between">
                  <span className="inline-flex items-center gap-1.5 text-xs font-semibold">
                    <KeyRound size={14} /> Groq API Key
                  </span>
                  {settings?.providers.groq ? (
                    <span className="inline-flex items-center gap-2 text-xs text-emerald-600 dark:text-emerald-400">
                      <Check size={13} /> Configurada
                      <button
                        type="button"
                        onClick={() => clearKey('groq_api_key')}
                        className="text-[11px] text-slate-500 underline hover:text-rose-600"
                      >
                        Borrar
                      </button>
                    </span>
                  ) : (
                    <span className="text-xs text-slate-400">No configurada</span>
                  )}
                </div>
                <input
                  type="password"
                  value={groqKey}
                  onChange={(e) => setGroqKey(e.target.value)}
                  placeholder={settings?.providers.groq ? '•••••••• (dejar vacío para conservar)' : 'gsk_...'}
                  className="rounded border border-slate-300 bg-white px-2.5 py-1.5 font-mono text-xs dark:border-slate-700 dark:bg-slate-950"
                />
              </div>

              <div className="flex flex-col gap-3 rounded-md border border-slate-200 p-3 dark:border-slate-800">
                <div className="flex items-center justify-between">
                  <span className="inline-flex items-center gap-1.5 text-xs font-semibold">
                    <KeyRound size={14} /> Gemini API Key (Google AI Studio)
                  </span>
                  {settings?.providers.gemini ? (
                    <span className="inline-flex items-center gap-2 text-xs text-emerald-600 dark:text-emerald-400">
                      <Check size={13} /> Configurada
                      <button
                        type="button"
                        onClick={() => clearKey('gemini_api_key')}
                        className="text-[11px] text-slate-500 underline hover:text-rose-600"
                      >
                        Borrar
                      </button>
                    </span>
                  ) : (
                    <span className="text-xs text-slate-400">No configurada</span>
                  )}
                </div>
                <input
                  type="password"
                  value={geminiKey}
                  onChange={(e) => setGeminiKey(e.target.value)}
                  placeholder={settings?.providers.gemini ? '•••••••• (dejar vacío para conservar)' : 'AIza...'}
                  className="rounded border border-slate-300 bg-white px-2.5 py-1.5 font-mono text-xs dark:border-slate-700 dark:bg-slate-950"
                />
              </div>
            </>
          )}

          {showOllama && (
            <div className="flex flex-col gap-2 rounded-md border border-slate-200 p-3 dark:border-slate-800">
              <div className="flex items-center justify-between">
                <span className="inline-flex items-center gap-1.5 text-xs font-semibold">
                  <Server size={14} /> Ollama Local
                </span>
                <span className="text-xs text-slate-500">
                  {settings?.providers.ollama ? 'Activo' : 'Opcional'}
                </span>
              </div>
              <div className="grid grid-cols-1 gap-2 sm:grid-cols-2">
                <label className="flex flex-col gap-1 text-xs">
                  <span className="text-slate-500">URL</span>
                  <input
                    type="text"
                    value={ollamaUrl}
                    onChange={(e) => setOllamaUrl(e.target.value)}
                    placeholder="http://127.0.0.1:11434"
                    className="rounded border border-slate-300 bg-white px-2.5 py-1.5 font-mono text-xs dark:border-slate-700 dark:bg-slate-950"
                  />
                </label>
                <label className="flex flex-col gap-1 text-xs">
                  <span className="text-slate-500">Modelo</span>
                  <input
                    type="text"
                    value={ollamaModel}
                    onChange={(e) => setOllamaModel(e.target.value)}
                    placeholder="llama3.2"
                    className="rounded border border-slate-300 bg-white px-2.5 py-1.5 font-mono text-xs dark:border-slate-700 dark:bg-slate-950"
                  />
                </label>
              </div>
            </div>
          )}

          {savedMsg && <p className="text-xs font-medium text-emerald-600 dark:text-emerald-400">{savedMsg}</p>}
          {errMsg && <p className="text-xs font-medium text-rose-600 dark:text-rose-400">{errMsg}</p>}

          {!isCloud && (
            <div className="flex items-center justify-between gap-2 rounded-md border border-slate-200/80 bg-slate-50/70 px-3 py-2 text-[11px] text-slate-600 dark:border-slate-800 dark:bg-slate-950/50 dark:text-slate-400">
              <span>100% libre y local (AGPLv3)</span>
              <a
                href={SUPPORT_URL}
                target="_blank"
                rel="noopener noreferrer"
                className="inline-flex items-center gap-1 font-medium text-slate-700 underline hover:text-slate-950 dark:text-slate-300 dark:hover:text-white"
              >
                <Heart size={12} className="shrink-0" />
                <span>Apoya el desarrollo open-source de Brotal</span>
                <ExternalLink size={11} className="shrink-0" />
              </a>
            </div>
          )}

          <div className="flex flex-wrap items-center justify-between gap-2 border-t border-slate-200 pt-3 dark:border-slate-800">
            <span className="font-mono text-[11px] text-slate-400 dark:text-slate-500">
              {displayVersion ? `${isCloud ? 'Brotal Web' : 'Brotal'} v${displayVersion}` : ''}
            </span>
            <div className="flex gap-2">
              <button
                type="button"
                onClick={onClose}
                className="rounded-md border border-slate-300 px-3 py-1.5 text-xs hover:bg-slate-100 dark:border-slate-700 dark:hover:bg-slate-800"
              >
                Cerrar
              </button>
              <button
                type="submit"
                disabled={busy}
                className="rounded-md bg-slate-900 px-4 py-1.5 text-xs font-medium text-white hover:bg-slate-700 disabled:opacity-50 dark:bg-slate-100 dark:text-slate-900 dark:hover:bg-slate-300"
              >
                {busy ? 'Guardando...' : isCloud ? 'Guardar preferencias' : 'Guardar configuración'}
              </button>
            </div>
          </div>
        </form>
      </div>
    </div>
  )
}
