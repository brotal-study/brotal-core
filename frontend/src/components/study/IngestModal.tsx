import { useEffect, useRef, useState } from 'react'
import { useLocation, useNavigate } from 'react-router-dom'
import {
  AlertTriangle,
  ArrowRight,
  CheckCircle2,
  Code2,
  FilePlus2,
  FileText,
  GitBranch,
  Info,
  Languages,
  Layers,
  RefreshCw,
  ShieldAlert,
  Sigma,
  Sparkles,
  Trash2,
  Upload,
  X,
} from 'lucide-react'
import { ApiError, CloudLimitError } from '../../api/client'
import {
  getCourseFiles,
  ingestLocalFiles,
  type IngestEngineType,
  type IngestJobProgress,
  type IngestLocalResponse,
  type IngestMode,
} from '../../api/curriculum'
import { useAppStore } from '../../store/useAppStore'
import { useStudyStore } from '../../store/useStudyStore'
import { ProgressBar, useTimedProgress } from '../common/ProgressIndicator'

interface Props {
  open: boolean
  onClose: () => void
  defaultCode?: string
  defaultTitle?: string
  careerId?: string | null
  onIngested?: (res: IngestLocalResponse) => void
}

function isAbortError(err: unknown): boolean {
  return err instanceof DOMException && err.name === 'AbortError'
}

export default function IngestModal({
  open,
  onClose,
  defaultCode = '',
  defaultTitle = '',
  careerId = null,
  onIngested,
}: Props) {
  const navigate = useNavigate()
  const location = useLocation()
  const {
    capabilities,
    quota,
    openUpgradeModal,
    installedPacks,
    setStatus,
    setActiveCourse,
    hydrate,
  } = useAppStore()
  const { tree: currentTree, load: loadStudyTree } = useStudyStore()

  const isCloud = capabilities.mode === 'cloud'
  const isPlus = quota?.plan === 'plus'

  const [code, setCode] = useState(defaultCode)
  const [title, setTitle] = useState(defaultTitle)
  const [metaphor, setMetaphor] = useState('')
  const [files, setFiles] = useState<File[]>([])
  const [mode, setMode] = useState<IngestMode>('append')
  const [engineType, setEngineType] = useState<IngestEngineType>('auto')
  const [existingFilesCount, setExistingFilesCount] = useState(0)
  const [busy, setBusy] = useState(false)
  const [elapsedSec, setElapsedSec] = useState(0)
  const [asyncJob, setAsyncJob] = useState<IngestJobProgress | null>(null)
  const [err, setErr] = useState<string | null>(null)
  const [isUploadLimitErr, setIsUploadLimitErr] = useState(false)
  const [result, setResult] = useState<IngestLocalResponse | null>(null)
  const abortRef = useRef<AbortController | null>(null)

  const targetCode = (code.trim() || defaultCode).toUpperCase()
  const hasTreeNodes = Boolean(
    currentTree &&
      currentTree.nodes.length > 0 &&
      (currentTree.course_code.toUpperCase() === targetCode ||
        currentTree.course_id.toUpperCase() === targetCode),
  )
  const hasExistingContent =
    Boolean(targetCode && installedPacks[targetCode]) || hasTreeNodes || existingFilesCount > 0

  const effectiveMode: IngestMode = hasExistingContent ? mode : 'replace'
  const totalSelectedBytes = files.reduce((acc, f) => acc + f.size, 0)
  const showLargeBatchTip =
    effectiveMode === 'replace' && (files.length >= 6 || totalSelectedBytes > 4 * 1024 * 1024)

  const ingestProgress = useTimedProgress(
    busy && asyncJob === null,
    showLargeBatchTip
      ? [
          { atPct: 0, label: 'Extrayendo texto y secciones de tus archivos...' },
          { atPct: 18, label: 'Indexando contenido completo en SQLite FTS5...' },
          { atPct: 36, label: 'Sintetizando bloques temáticos por lotes con IA (Multi-Pasada)...' },
          { atPct: 82, label: 'Ensamblando el árbol en columnas y guardando el ramo...' },
        ]
      : [
          { atPct: 0, label: 'Extrayendo texto y secciones de tus archivos...' },
          { atPct: 24, label: 'Indexando contenido completo en SQLite FTS5...' },
          { atPct: 48, label: 'Diseñando el árbol de estudio y talleres con IA...' },
          { atPct: 80, label: 'Validando ejercicios y guardando el ramo...' },
        ],
    showLargeBatchTip ? 45000 : 22000,
  )

  useEffect(() => {
    if (open) {
      setCode(defaultCode)
      setTitle(defaultTitle)
      setMetaphor('')
      setFiles([])
      setMode('append')
      setEngineType('auto')
      setAsyncJob(null)
      setErr(null)
      setIsUploadLimitErr(false)
      setResult(null)
    } else if (abortRef.current) {
      abortRef.current.abort()
      abortRef.current = null
    }
  }, [open, defaultCode, defaultTitle])

  useEffect(
    () => () => {
      abortRef.current?.abort()
      abortRef.current = null
    },
    [],
  )

  useEffect(() => {
    if (!open || !targetCode) {
      setExistingFilesCount(0)
      return
    }
    let cancelled = false
    getCourseFiles(targetCode)
      .then((res) => {
        if (!cancelled) setExistingFilesCount(res.files.length)
      })
      .catch(() => {
        if (!cancelled) setExistingFilesCount(0)
      })
    return () => {
      cancelled = true
    }
  }, [open, targetCode])

  useEffect(() => {
    if (!busy) {
      setElapsedSec(0)
      return
    }
    const start = Date.now()
    const timer = setInterval(() => {
      setElapsedSec(Math.floor((Date.now() - start) / 1000))
    }, 500)
    return () => clearInterval(timer)
  }, [busy])

  if (!open) return null

  const activeStep = elapsedSec < 2 ? 1 : elapsedSec < 4 ? 2 : 3
  const displayedPct = asyncJob ? asyncJob.progress_pct : ingestProgress.pct
  const displayedLabel = asyncJob
    ? asyncJob.stage_label || (asyncJob.status === 'queued' ? 'En cola para procesamiento...' : 'Procesando tus apuntes...')
    : ingestProgress.label

  const handleClose = () => {
    if (busy) return
    onClose()
  }

  const onFileSelect = (e: React.ChangeEvent<HTMLInputElement>) => {
    const selected = Array.from(e.target.files ?? [])
    if (selected.length > 0) {
      setFiles((prev) => [...prev, ...selected])
      setErr(null)
      setIsUploadLimitErr(false)
    }
  }

  const removeFile = (idx: number) => {
    setFiles((prev) => prev.filter((_, i) => i !== idx))
    setIsUploadLimitErr(false)
  }

  const handleSubmit = async (e: React.FormEvent) => {
    e.preventDefault()
    if (files.length === 0) {
      setErr('Selecciona al menos un archivo (.pdf, .pptx, .docx, .md o .txt).')
      return
    }
    abortRef.current?.abort()
    const ctrl = new AbortController()
    abortRef.current = ctrl

    setBusy(true)
    setAsyncJob(null)
    setErr(null)
    setIsUploadLimitErr(false)
    try {
      const res = await ingestLocalFiles(
        {
          course_code: code.trim() || defaultCode || 'LOCAL101',
          title: title.trim() || defaultTitle || 'Ramo Local',
          career_id: careerId,
          world_metaphor: metaphor.trim() || undefined,
          mode: effectiveMode,
          engine_type: engineType,
          files,
        },
        {
          signal: ctrl.signal,
          onJobProgress: (job) => {
            if (!ctrl.signal.aborted) {
              setAsyncJob(job)
            }
          },
        },
      )
      if (ctrl.signal.aborted) return
      setResult(res)
      setStatus(res.course_code, 'active')
      await hydrate()
      onIngested?.(res)
    } catch (exc) {
      if (isAbortError(exc) || ctrl.signal.aborted) return
      if (exc instanceof CloudLimitError) {
        setErr(exc.message)
      } else if (exc instanceof ApiError) {
        setErr(exc.message)
        if (exc.status === 413) {
          setIsUploadLimitErr(true)
        }
      } else {
        setErr(exc instanceof Error ? exc.message : 'Error al procesar los archivos.')
      }
    } finally {
      if (abortRef.current === ctrl) {
        abortRef.current = null
        setBusy(false)
        setAsyncJob(null)
      }
    }
  }

  const goToTree = async () => {
    if (!result) return
    const targetKey = defaultCode || result.course_code || result.course_id
    const targetPath = `/course/${encodeURIComponent(targetKey)}`
    setActiveCourse(targetKey)
    setResult(null)
    setFiles([])
    setErr(null)
    setIsUploadLimitErr(false)
    onClose()
    if (location.pathname === targetPath) {
      await loadStudyTree(targetKey)
    } else {
      navigate(targetPath)
    }
  }

  return (
    <div className="fixed inset-0 z-50 flex items-center justify-center bg-black/50 p-4" onClick={handleClose}>
      <div
        role="dialog"
        aria-label={isCloud ? 'Crear árbol desde tus apuntes' : 'Crear árbol desde apuntes locales'}
        onClick={(e) => e.stopPropagation()}
        className="flex max-h-[90vh] w-full max-w-lg flex-col overflow-y-auto rounded-lg border border-slate-200 bg-white p-5 shadow-xl dark:border-slate-800 dark:bg-slate-900"
      >
        <header className="flex items-start justify-between gap-3 border-b border-slate-200 pb-3 dark:border-slate-800">
          <div className="flex items-center gap-2">
            <FilePlus2 size={18} className="text-slate-600 dark:text-slate-300" />
            <div>
              <h2 className="text-base font-semibold">
                {isCloud ? 'Subir Apuntes del Ramo' : 'Ingesta Local de Apuntes (BYOF)'}
              </h2>
              <p className="text-xs text-slate-500">
                {isCloud
                  ? 'Procesa tus archivos y genera un árbol de 6 a 16 nodos conversados.'
                  : 'Extrae secciones a SQLite FTS5 y genera un árbol de 6 a 16 nodos conversados.'}
              </p>
            </div>
          </div>
          <button
            type="button"
            disabled={busy}
            aria-label="Cerrar"
            onClick={handleClose}
            className="rounded p-1 hover:bg-slate-200 disabled:opacity-40 dark:hover:bg-slate-800"
          >
            <X size={18} />
          </button>
        </header>

        {!result ? (
          <form onSubmit={handleSubmit} className="mt-4 flex flex-col gap-4">
            <div className="flex items-start gap-2 rounded-md border border-slate-200 bg-slate-50 px-3 py-2 text-xs text-slate-600 dark:border-slate-700 dark:bg-slate-800/60 dark:text-slate-300">
              <ShieldAlert size={15} className="mt-0.5 shrink-0" />
              <span>
                {isCloud ? (
                  <>
                    Tus archivos originales son privados para generar tu árbol y <strong>nunca</strong> se
                    publican ni comparten con otros estudiantes.
                  </>
                ) : (
                  <>
                    Tus archivos originales se procesan en local y <strong>nunca</strong> se incluyen ni se
                    exportan en un Course Pack comunitario.
                  </>
                )}
              </span>
            </div>

            <div className="grid grid-cols-1 gap-3 sm:grid-cols-3">
              <label className="flex flex-col gap-1 text-xs">
                <span className="font-medium text-slate-600 dark:text-slate-300">Código</span>
                <input
                  type="text"
                  required
                  value={code}
                  onChange={(e) => setCode(e.target.value)}
                  placeholder="INF2236"
                  className="rounded border border-slate-300 bg-white px-2.5 py-1.5 font-mono text-xs dark:border-slate-700 dark:bg-slate-950"
                />
              </label>
              <label className="flex flex-col gap-1 text-xs sm:col-span-2">
                <span className="font-medium text-slate-600 dark:text-slate-300">Nombre del ramo</span>
                <input
                  type="text"
                  required
                  value={title}
                  onChange={(e) => setTitle(e.target.value)}
                  placeholder="Programación Avanzada en Java"
                  className="rounded border border-slate-300 bg-white px-2.5 py-1.5 text-xs dark:border-slate-700 dark:bg-slate-950"
                />
              </label>
            </div>

            <label className="flex flex-col gap-1 text-xs">
              <span className="font-medium text-slate-600 dark:text-slate-300">
                Metáfora del mundo (opcional)
              </span>
              <input
                type="text"
                value={metaphor}
                onChange={(e) => setMetaphor(e.target.value)}
                placeholder="Ej. Fábrica Modular JVM (clases como moldes y objetos en la línea de ensamblaje)"
                className="rounded border border-slate-300 bg-white px-2.5 py-1.5 text-xs dark:border-slate-700 dark:bg-slate-950"
              />
            </label>

            <div className="flex flex-col gap-1.5">
              <span className="text-xs font-medium text-slate-600 dark:text-slate-300">
                Motor de estudio
              </span>
              <div
                className="grid grid-cols-1 gap-1.5 sm:grid-cols-2"
                role="radiogroup"
                aria-label="Motor de estudio"
              >
                <button
                  type="button"
                  role="radio"
                  aria-checked={engineType === 'auto'}
                  onClick={() => setEngineType('auto')}
                  className={`inline-flex items-center justify-center gap-1.5 rounded-md border px-2.5 py-2 text-xs font-medium transition sm:col-span-2 ${
                    engineType === 'auto'
                      ? 'border-indigo-600 bg-indigo-50/80 text-indigo-950 dark:border-indigo-500 dark:bg-indigo-950/50 dark:text-indigo-100'
                      : 'border-slate-300 text-slate-700 hover:bg-slate-50 dark:border-slate-700 dark:text-slate-300 dark:hover:bg-slate-800/50'
                  }`}
                >
                  <Sparkles size={13} className="shrink-0 text-indigo-600 dark:text-indigo-400" />
                  <span>Auto (recomendado)</span>
                </button>

                <button
                  type="button"
                  role="radio"
                  aria-checked={engineType === 'concept_tree'}
                  onClick={() => setEngineType('concept_tree')}
                  className={`inline-flex items-center justify-center gap-1.5 rounded-md border px-2.5 py-2 text-xs font-medium transition ${
                    engineType === 'concept_tree'
                      ? 'border-indigo-600 bg-indigo-50/80 text-indigo-950 dark:border-indigo-500 dark:bg-indigo-950/50 dark:text-indigo-100'
                      : 'border-slate-300 text-slate-700 hover:bg-slate-50 dark:border-slate-700 dark:text-slate-300 dark:hover:bg-slate-800/50'
                  }`}
                >
                  <GitBranch size={13} className="shrink-0 text-emerald-600 dark:text-emerald-400" />
                  <span>Árbol Conceptual</span>
                </button>

                <button
                  type="button"
                  role="radio"
                  aria-checked={engineType === 'code_lab'}
                  onClick={() => setEngineType('code_lab')}
                  className={`inline-flex items-center justify-center gap-1.5 rounded-md border px-2.5 py-2 text-xs font-medium transition ${
                    engineType === 'code_lab'
                      ? 'border-indigo-600 bg-indigo-50/80 text-indigo-950 dark:border-indigo-500 dark:bg-indigo-950/50 dark:text-indigo-100'
                      : 'border-slate-300 text-slate-700 hover:bg-slate-50 dark:border-slate-700 dark:text-slate-300 dark:hover:bg-slate-800/50'
                  }`}
                >
                  <Code2 size={13} className="shrink-0 text-sky-600 dark:text-sky-400" />
                  <span>Code Lab (código/SQL)</span>
                </button>

                <button
                  type="button"
                  role="radio"
                  aria-checked={engineType === 'math_lab'}
                  onClick={() => setEngineType('math_lab')}
                  className={`inline-flex items-center justify-center gap-1.5 rounded-md border px-2.5 py-2 text-xs font-medium transition ${
                    engineType === 'math_lab'
                      ? 'border-indigo-600 bg-indigo-50/80 text-indigo-950 dark:border-indigo-500 dark:bg-indigo-950/50 dark:text-indigo-100'
                      : 'border-slate-300 text-slate-700 hover:bg-slate-50 dark:border-slate-700 dark:text-slate-300 dark:hover:bg-slate-800/50'
                  }`}
                >
                  <Sigma size={13} className="shrink-0 text-violet-600 dark:text-violet-400" />
                  <span>Math Lab (matemática/finanzas)</span>
                </button>

                <button
                  type="button"
                  role="radio"
                  aria-checked={engineType === 'language_studio'}
                  onClick={() => setEngineType('language_studio')}
                  className={`inline-flex items-center justify-center gap-1.5 rounded-md border px-2.5 py-2 text-xs font-medium transition ${
                    engineType === 'language_studio'
                      ? 'border-indigo-600 bg-indigo-50/80 text-indigo-950 dark:border-indigo-500 dark:bg-indigo-950/50 dark:text-indigo-100'
                      : 'border-slate-300 text-slate-700 hover:bg-slate-50 dark:border-slate-700 dark:text-slate-300 dark:hover:bg-slate-800/50'
                  }`}
                >
                  <Languages size={13} className="shrink-0 text-teal-600 dark:text-teal-400" />
                  <span>Language Studio (idiomas)</span>
                </button>
              </div>
            </div>

            {hasExistingContent && (
              <div className="flex flex-col gap-2">
                <span className="text-xs font-medium text-slate-600 dark:text-slate-300">
                  Modo de actualización del ramo
                </span>
                <div className="grid grid-cols-1 gap-2 sm:grid-cols-2" role="radiogroup" aria-label="Modo de ingesta">
                  <button
                    type="button"
                    role="radio"
                    aria-checked={mode === 'append'}
                    onClick={() => setMode('append')}
                    className={`flex flex-col items-start gap-1 rounded-md border p-2.5 text-left text-xs transition ${
                      mode === 'append'
                        ? 'border-indigo-600 bg-indigo-50/70 text-indigo-950 dark:border-indigo-500 dark:bg-indigo-950/40 dark:text-indigo-100'
                        : 'border-slate-300 hover:bg-slate-50 dark:border-slate-700 dark:hover:bg-slate-800/50'
                    }`}
                  >
                    <span className="inline-flex items-center gap-1.5 font-semibold">
                      <Layers size={14} className="text-indigo-600 dark:text-indigo-400" />
                      Agregar al ramo (conserva tu progreso)
                    </span>
                    <span className="text-[11px] text-slate-600 dark:text-slate-400">
                      Suma archivos nuevos y añade 2 a 6 nodos conectados sin borrar tu progreso 0/3 a 3/3.
                    </span>
                  </button>

                  <button
                    type="button"
                    role="radio"
                    aria-checked={mode === 'replace'}
                    onClick={() => setMode('replace')}
                    className={`flex flex-col items-start gap-1 rounded-md border p-2.5 text-left text-xs transition ${
                      mode === 'replace'
                        ? 'border-amber-600 bg-amber-50/70 text-amber-950 dark:border-amber-500 dark:bg-amber-950/40 dark:text-amber-100'
                        : 'border-slate-300 hover:bg-slate-50 dark:border-slate-700 dark:hover:bg-slate-800/50'
                    }`}
                  >
                    <span className="inline-flex items-center gap-1.5 font-semibold">
                      <RefreshCw size={14} className="text-amber-600 dark:text-amber-400" />
                      Reemplazar todo (reconstruye desde cero)
                    </span>
                    <span className="text-[11px] text-slate-600 dark:text-slate-400">
                      Sustituye todos los archivos anteriores y regenera el árbol completo.
                    </span>
                  </button>
                </div>

                {mode === 'replace' && (
                  <div className="flex items-center gap-2 rounded border border-amber-300 bg-amber-50 px-2.5 py-1.5 text-[11px] text-amber-900 dark:border-amber-800 dark:bg-amber-950/50 dark:text-amber-200">
                    <AlertTriangle size={13} className="shrink-0 text-amber-600 dark:text-amber-400" />
                    <span>
                      Advertencia: se reemplazarán los archivos indexados previos y se reconstruirán los nodos desde cero.
                    </span>
                  </div>
                )}
              </div>
            )}

            <div className="flex flex-col gap-2">
              <div className="flex flex-wrap items-center justify-between gap-2">
                <span className="text-xs font-medium text-slate-600 dark:text-slate-300">
                  Archivos de apuntes (.pdf, .pptx, .docx, .md, .txt)
                </span>
                {isCloud && (
                  <span className="text-[11px] text-slate-500 dark:text-slate-400">
                    {isPlus ? 'Límite Plus: 25 MB / 150 pág.' : 'Límite Free: 5 MB / 30 pág.'}
                  </span>
                )}
              </div>
              <label className="flex cursor-pointer flex-col items-center justify-center gap-1.5 rounded-md border border-dashed border-slate-400 p-4 text-center text-xs hover:bg-slate-50 dark:border-slate-700 dark:hover:bg-slate-800/50">
                <Upload size={18} className="text-slate-500" />
                <span className="font-medium">Seleccionar archivos de tu equipo</span>
                <span className="text-[11px] text-slate-500">
                  {isCloud
                    ? 'Extracción automática por página o diapositiva'
                    : 'Sin PyTorch · Extracción instantánea por página/slide'}
                </span>
                <input
                  type="file"
                  multiple
                  accept=".pdf,.pptx,.docx,.md,.txt"
                  onChange={onFileSelect}
                  className="hidden"
                />
              </label>

              {files.length > 0 && (
                <ul className="max-h-36 divide-y divide-slate-200 overflow-y-auto rounded border border-slate-200 text-xs dark:divide-slate-800 dark:border-slate-800">
                  {files.map((f, i) => (
                    <li key={`${f.name}-${i}`} className="flex items-center justify-between px-3 py-1.5">
                      <span className="inline-flex items-center gap-1.5 truncate">
                        <FileText size={13} className="shrink-0 text-slate-500" />
                        <span className="truncate">{f.name}</span>
                        <span className="text-[11px] text-slate-400">({Math.max(1, Math.round(f.size / 1024))} KB)</span>
                      </span>
                      <button
                        type="button"
                        disabled={busy}
                        onClick={() => removeFile(i)}
                        className="text-slate-400 hover:text-rose-600 disabled:opacity-40"
                        aria-label={`Quitar ${f.name}`}
                      >
                        <Trash2 size={13} />
                      </button>
                    </li>
                  ))}
                </ul>
              )}

              {showLargeBatchTip && (
                <div
                  role="note"
                  className="flex items-start gap-2 rounded-md border border-sky-200 bg-sky-50/80 px-3 py-2 text-[11px] text-sky-900 dark:border-sky-800/80 dark:bg-sky-950/40 dark:text-sky-200"
                >
                  <Info size={14} className="mt-0.5 shrink-0 text-sky-600 dark:text-sky-400" />
                  <span>
                    Seleccionaste {files.length} archivo(s) (
                    {totalSelectedBytes >= 1024 * 1024
                      ? `${(totalSelectedBytes / (1024 * 1024)).toFixed(1)} MB`
                      : `${Math.max(1, Math.round(totalSelectedBytes / 1024))} KB`}
                    ). Brotal activará automáticamente <strong>Ingesta Multi-Pasada por bloques</strong> para maximizar
                    la cobertura real del árbol en columnas paralelas (y siempre podrás sumar material nuevo más adelante
                    con <strong>Agregar al árbol</strong>).
                  </span>
                </div>
              )}
            </div>

            {busy && (
              <div className="flex flex-col gap-2">
                <ProgressBar pct={displayedPct} label={displayedLabel} elapsedSec={elapsedSec} />
                {asyncJob ? (
                  <div
                    role="status"
                    aria-live="polite"
                    className="flex flex-wrap items-center justify-between gap-2 rounded-md border border-indigo-200/70 bg-indigo-50/40 px-3 py-2 text-[11px] text-indigo-950 dark:border-indigo-800/60 dark:bg-indigo-950/25 dark:text-indigo-200"
                  >
                    <span className="font-medium">
                      {asyncJob.status === 'queued'
                        ? 'En cola de procesamiento en segundo plano...'
                        : 'Procesamiento en segundo plano en curso...'}
                    </span>
                    <span className="font-mono text-[10px] opacity-75">
                      {Math.max(0, Math.min(100, Math.round(asyncJob.progress_pct)))}%
                    </span>
                  </div>
                ) : (
                  <ol className="space-y-1 rounded-md border border-indigo-200/70 bg-indigo-50/40 px-3 py-2 text-[11px] text-indigo-950 dark:border-indigo-800/60 dark:bg-indigo-950/25 dark:text-indigo-200">
                    <li className={activeStep >= 1 ? 'font-semibold' : 'opacity-60'}>
                      1. Extrayendo texto de {files.length} archivo(s)
                    </li>
                    <li className={activeStep >= 2 ? 'font-semibold' : 'opacity-60'}>
                      2. Indexando secciones en SQLite FTS5
                    </li>
                    <li className={activeStep >= 3 ? 'font-semibold' : 'opacity-60'}>
                      {showLargeBatchTip
                        ? '3. Sintetizando bloques con IA (Multi-Pasada) y ensamblando el árbol...'
                        : '3. Generando árbol y exámenes con IA...'}
                    </li>
                  </ol>
                )}
              </div>
            )}

            {err && (
              <div className="flex flex-col gap-1.5 rounded-md border border-rose-300 bg-rose-50 px-3 py-2 text-xs text-rose-800 dark:border-rose-800 dark:bg-rose-950/40 dark:text-rose-200">
                <p className="font-medium">{err}</p>
                {isCloud && isUploadLimitErr && !isPlus && (
                  <button
                    type="button"
                    onClick={openUpgradeModal}
                    className="inline-flex w-fit items-center gap-1 font-semibold text-indigo-700 underline hover:text-indigo-600 dark:text-indigo-300 dark:hover:text-indigo-200"
                  >
                    <Sparkles size={12} />
                    <span>Ver Plan Plus (hasta 25 MB / 150 páginas)</span>
                  </button>
                )}
              </div>
            )}

            <div className="flex justify-end gap-2 border-t border-slate-200 pt-3 dark:border-slate-800">
              <button
                type="button"
                disabled={busy}
                onClick={handleClose}
                className="rounded-md border border-slate-300 px-3 py-1.5 text-xs hover:bg-slate-100 disabled:opacity-50 dark:border-slate-700 dark:hover:bg-slate-800"
              >
                Cancelar
              </button>
              <button
                type="submit"
                disabled={busy || files.length === 0}
                className="inline-flex items-center gap-1.5 rounded-md bg-slate-900 px-4 py-1.5 text-xs font-medium text-white hover:bg-slate-700 disabled:opacity-50 dark:bg-slate-100 dark:text-slate-900 dark:hover:bg-slate-300"
              >
                {busy
                  ? 'Procesando...'
                  : effectiveMode === 'append'
                    ? 'Agregar material al árbol'
                    : 'Generar árbol de estudio'}
              </button>
            </div>
          </form>
        ) : (
          <div className="mt-4 flex flex-col gap-4">
            <div className="flex items-start gap-2.5 rounded-md border border-emerald-300 bg-emerald-50 p-3 text-xs text-emerald-900 dark:border-emerald-800 dark:bg-emerald-950/40 dark:text-emerald-200">
              <CheckCircle2 size={18} className="mt-0.5 shrink-0 text-emerald-600 dark:text-emerald-400" />
              <div>
                <div className="text-sm font-semibold">
                  {result.mode === 'append'
                    ? `Se agregaron ${result.added_nodes ?? 0} nodos nuevos · ${result.node_count} nodos en total (${result.chunks_indexed} ${isCloud ? 'secciones indexadas' : 'secciones en FTS5'})`
                    : `Árbol generado: ${result.node_count} nodos (${result.chunks_indexed} ${isCloud ? 'secciones indexadas' : 'secciones en FTS5'})`}
                </div>
                <p className="mt-0.5">
                  Motor activado:{' '}
                  <strong>
                    {result.engine_type === 'code_lab'
                      ? `Code Lab${result.detected_language && result.detected_language !== 'text' ? ` (${result.detected_language.toUpperCase()})` : ''}`
                      : result.engine_type === 'math_lab'
                        ? `Math Lab${result.detected_language && result.detected_language !== 'text' ? ` (${result.detected_language.toUpperCase()})` : ''}`
                        : result.engine_type === 'language_studio'
                          ? 'Language Studio (EN)'
                          : 'Árbol Conceptual'}
                  </strong>{' '}
                  · IA: <code className="font-mono">{result.provider}</code> · Modo:{' '}
                  <strong>{result.mode === 'append' ? 'Incremental (progreso conservado)' : 'Árbol completo'}</strong>
                  {result.multi_pass && (
                    <>
                      {' '}
                      <span className="inline-flex items-center gap-1 rounded-full border border-emerald-300 bg-emerald-100 px-2 py-0.5 text-[11px] font-semibold text-emerald-900 dark:border-emerald-700 dark:bg-emerald-900/70 dark:text-emerald-100">
                        <Layers size={11} className="shrink-0" />
                        Multi-Pasada ({result.batches_processed ?? 2} bloques)
                      </span>
                    </>
                  )}
                  {typeof result.coverage_pct === 'number' && (
                    <>
                      {' '}
                      · Cobertura en árbol:{' '}
                      <strong
                        className={
                          result.coverage_pct < 85
                            ? 'text-amber-700 dark:text-amber-300'
                            : 'text-emerald-800 dark:text-emerald-200'
                        }
                      >
                        {result.coverage_pct}%
                      </strong>
                      {typeof result.sampled_chunks === 'number' && typeof result.total_chunks === 'number' && (
                        <span className="text-[11px] opacity-80">
                          {' '}
                          ({result.sampled_chunks}/{result.total_chunks} secc.)
                        </span>
                      )}
                    </>
                  )}
                </p>
              </div>
            </div>

            {result.coverage_warning && (
              <div
                role="status"
                className="flex items-start gap-2.5 rounded-md border border-amber-300 bg-amber-50 p-3 text-xs text-amber-950 dark:border-amber-800 dark:bg-amber-950/40 dark:text-amber-200"
              >
                <AlertTriangle size={16} className="mt-0.5 shrink-0 text-amber-600 dark:text-amber-400" />
                <div>
                  <div className="font-semibold">
                    Cobertura parcial en el árbol ({result.coverage_pct ?? 0}%)
                  </div>
                  <p className="mt-0.5 leading-relaxed">{result.coverage_warning}</p>
                </div>
              </div>
            )}

            {result.warnings && result.warnings.length > 0 && (
              <div
                role="status"
                className="rounded-md border border-amber-300 bg-amber-50/80 p-3 text-xs text-amber-950 dark:border-amber-800/80 dark:bg-amber-950/35 dark:text-amber-200"
              >
                <div className="mb-1 flex items-center gap-1.5 font-semibold">
                  <AlertTriangle size={14} className="shrink-0 text-amber-600 dark:text-amber-400" />
                  <span>
                    {result.fallback_used
                      ? `Avisos de ingesta (${result.fallback_batches?.length ?? 0} lote(s) en respaldo local)`
                      : `Avisos de ingesta (${result.warnings.length})`}
                  </span>
                </div>
                <ul className="space-y-1 text-[11px] leading-relaxed">
                  {result.warnings.map((w, idx) => (
                    <li key={idx}>{w}</li>
                  ))}
                </ul>
              </div>
            )}

            {result.skipped_files && result.skipped_files.length > 0 && (
              <div className="rounded-md border border-amber-300 bg-amber-50/70 p-3 text-xs text-amber-950 dark:border-amber-800/80 dark:bg-amber-950/30 dark:text-amber-200">
                <div className="mb-1 flex items-center gap-1.5 font-semibold">
                  <AlertTriangle size={14} className="shrink-0 text-amber-600 dark:text-amber-400" />
                  <span>Archivos omitidos ({result.skipped_files.length})</span>
                </div>
                <ul className="space-y-1 text-[11px]">
                  {result.skipped_files.map((sf, idx) => (
                    <li key={`${sf.filename}-${idx}`}>
                      <strong className="font-mono">{sf.filename}</strong>: {sf.reason}
                    </li>
                  ))}
                </ul>
              </div>
            )}

            <div>
              <h3 className="mb-1.5 text-xs font-semibold uppercase tracking-wide text-slate-500">
                Archivos procesados ({result.processed_files.length})
              </h3>
              <ul className="divide-y divide-slate-200 rounded border border-slate-200 text-xs dark:divide-slate-800 dark:border-slate-800">
                {result.processed_files.map((pf, idx) => (
                  <li key={idx} className="flex items-center justify-between px-3 py-2">
                    <span className="inline-flex items-center gap-1.5 font-medium">
                      <FileText size={13} className="text-slate-500" />
                      {pf.filename}
                    </span>
                    <span className="font-mono text-[11px] text-slate-500">
                      {pf.sections} secc. · {pf.chars} chars
                    </span>
                  </li>
                ))}
              </ul>
            </div>

            <div className="flex flex-wrap justify-end gap-2">
              <button
                type="button"
                onClick={() => {
                  setResult(null)
                  setFiles([])
                }}
                className="rounded-md border border-slate-300 px-3 py-2 text-xs hover:bg-slate-100 dark:border-slate-700 dark:hover:bg-slate-800"
              >
                Subir más archivos
              </button>
              <button
                type="button"
                onClick={goToTree}
                className="inline-flex items-center justify-center gap-2 rounded-md bg-slate-900 px-4 py-2 text-sm font-medium text-white hover:bg-slate-700 dark:bg-slate-100 dark:text-slate-900 dark:hover:bg-slate-300"
              >
                Estudiar ramo ahora <ArrowRight size={16} />
              </button>
            </div>
          </div>
        )}
      </div>
    </div>
  )
}
