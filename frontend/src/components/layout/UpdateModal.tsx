import { useEffect, useState } from 'react'
import {
  ArrowUpCircle,
  Check,
  Copy,
  ExternalLink,
  Laptop,
  Monitor,
  ShieldCheck,
  Terminal,
  X,
} from 'lucide-react'
import type { SystemVersionInfo } from '../../api/client'

interface Props {
  open: boolean
  info: SystemVersionInfo
  onClose: () => void
}

type OsTab = 'windows' | 'unix'

export default function UpdateModal({ open, info, onClose }: Props) {
  const [osTab, setOsTab] = useState<OsTab>(info.platform === 'windows' ? 'windows' : 'unix')
  const [copied, setCopied] = useState(false)

  useEffect(() => {
    setOsTab(info.platform === 'windows' ? 'windows' : 'unix')
  }, [info.platform])

  useEffect(() => {
    if (!open) return
    const onKey = (e: KeyboardEvent) => {
      if (e.key === 'Escape') onClose()
    }
    window.addEventListener('keydown', onKey)
    return () => window.removeEventListener('keydown', onKey)
  }, [open, onClose])

  if (!open || !info.latest_version) return null

  const unixCmd = 'bash actualizar-brotal.sh'

  const copyCommand = async () => {
    try {
      await navigator.clipboard.writeText(unixCmd)
      setCopied(true)
      window.setTimeout(() => setCopied(false), 1800)
    } catch {
      // Silencioso si el navegador bloquea el portapapeles
    }
  }

  return (
    <div
      className="fixed inset-0 z-50 flex items-center justify-center bg-black/50 p-4"
      onClick={onClose}
    >
      <div
        role="dialog"
        aria-modal="true"
        aria-labelledby="update-modal-title"
        onClick={(e) => e.stopPropagation()}
        className="flex max-h-[90vh] w-full max-w-lg flex-col overflow-y-auto rounded-lg border border-slate-200 bg-white p-5 shadow-xl dark:border-slate-800 dark:bg-slate-900"
      >
        <header className="flex items-start justify-between gap-3 border-b border-slate-200 pb-3 dark:border-slate-800">
          <div className="flex items-center gap-2.5">
            <ArrowUpCircle size={20} className="shrink-0 text-indigo-600 dark:text-indigo-400" />
            <div>
              <h2 id="update-modal-title" className="text-base font-semibold text-slate-900 dark:text-slate-100">
                Nueva versión disponible (v{info.latest_version})
              </h2>
              <p className="text-xs text-slate-500 dark:text-slate-400">
                Versión instalada: <span className="font-mono">v{info.current_version}</span>
              </p>
            </div>
          </div>
          <button
            type="button"
            aria-label="Cerrar"
            onClick={onClose}
            className="rounded p-1 text-slate-500 hover:bg-slate-200 hover:text-slate-900 dark:text-slate-400 dark:hover:bg-slate-800 dark:hover:text-slate-100"
          >
            <X size={18} />
          </button>
        </header>

        <div className="mt-4 flex flex-col gap-4 text-sm text-slate-700 dark:text-slate-200">
          <div className="flex items-start gap-2.5 rounded-md border border-emerald-300/80 bg-emerald-50/80 p-3 text-xs text-emerald-950 dark:border-emerald-800/70 dark:bg-emerald-950/40 dark:text-emerald-200">
            <ShieldCheck size={16} className="mt-0.5 shrink-0 text-emerald-600 dark:text-emerald-400" />
            <div className="leading-relaxed">
              <p className="font-semibold">Tu progreso y tus claves están a salvo</p>
              <p className="mt-0.5 opacity-90">
                Tus ramos, árboles, apuntes (<code className="font-mono">~/.brotal/brotal.db</code>) y claves de IA (
                <code className="font-mono">~/.brotal/.env</code>) viven aparte del código. Antes de actualizar, el
                script crea un respaldo automático y conserva tus datos intactos.
              </p>
            </div>
          </div>

          <div>
            <div className="mb-2 flex items-center justify-between gap-2">
              <span className="text-xs font-semibold uppercase tracking-wide text-slate-500 dark:text-slate-400">
                Cómo actualizar en 1 paso
              </span>
              <div
                role="tablist"
                aria-label="Sistema operativo"
                className="inline-flex rounded-md border border-slate-200 bg-slate-100 p-0.5 text-xs dark:border-slate-700 dark:bg-slate-800"
              >
                <button
                  type="button"
                  role="tab"
                  aria-selected={osTab === 'windows'}
                  onClick={() => setOsTab('windows')}
                  className={`inline-flex items-center gap-1 rounded px-2.5 py-1 font-medium transition ${
                    osTab === 'windows'
                      ? 'bg-white text-slate-900 shadow-2xs dark:bg-slate-900 dark:text-slate-100'
                      : 'text-slate-600 hover:text-slate-900 dark:text-slate-400 dark:hover:text-slate-100'
                  }`}
                >
                  <Monitor size={12} />
                  Windows
                </button>
                <button
                  type="button"
                  role="tab"
                  aria-selected={osTab === 'unix'}
                  onClick={() => setOsTab('unix')}
                  className={`inline-flex items-center gap-1 rounded px-2.5 py-1 font-medium transition ${
                    osTab === 'unix'
                      ? 'bg-white text-slate-900 shadow-2xs dark:bg-slate-900 dark:text-slate-100'
                      : 'text-slate-600 hover:text-slate-900 dark:text-slate-400 dark:hover:text-slate-100'
                  }`}
                >
                  <Laptop size={12} />
                  Mac / Linux
                </button>
              </div>
            </div>

            {osTab === 'windows' ? (
              <ol className="flex flex-col gap-2 rounded-md border border-slate-200 bg-slate-50/70 p-3.5 text-xs leading-relaxed dark:border-slate-800 dark:bg-slate-950/50">
                <li className="flex gap-2">
                  <span className="inline-flex h-5 w-5 shrink-0 items-center justify-center rounded-full bg-indigo-600 text-[11px] font-semibold text-white dark:bg-indigo-500">
                    1
                  </span>
                  <span>
                    Cierra primero la ventana de{' '}
                    <code className="whitespace-nowrap font-mono font-semibold">iniciar-brotal.bat</code> (presiona una
                    tecla en ella) para evitar archivos en uso.
                  </span>
                </li>
                <li className="flex gap-2">
                  <span className="inline-flex h-5 w-5 shrink-0 items-center justify-center rounded-full bg-indigo-600 text-[11px] font-semibold text-white dark:bg-indigo-500">
                    2
                  </span>
                  <span>
                    Dentro de tu carpeta de Brotal, haz doble clic en{' '}
                    <code className="whitespace-nowrap rounded bg-slate-200 px-1.5 py-0.5 font-mono font-semibold text-slate-900 dark:bg-slate-800 dark:text-slate-100">
                      actualizar-brotal.bat
                    </code>
                    .
                  </span>
                </li>
                <li className="flex gap-2">
                  <span className="inline-flex h-5 w-5 shrink-0 items-center justify-center rounded-full bg-indigo-600 text-[11px] font-semibold text-white dark:bg-indigo-500">
                    3
                  </span>
                  <span>
                    Cuando termine, vuelve a abrir{' '}
                    <code className="whitespace-nowrap font-mono font-semibold">iniciar-brotal.bat</code> y sigue
                    estudiando donde quedaste.
                  </span>
                </li>
              </ol>
            ) : (
              <ol className="flex flex-col gap-2.5 rounded-md border border-slate-200 bg-slate-50/70 p-3.5 text-xs leading-relaxed dark:border-slate-800 dark:bg-slate-950/50">
                <li className="flex gap-2">
                  <span className="inline-flex h-5 w-5 shrink-0 items-center justify-center rounded-full bg-indigo-600 text-[11px] font-semibold text-white dark:bg-indigo-500">
                    1
                  </span>
                  <span>
                    Si Brotal está abierto en una terminal, ciérralo primero con{' '}
                    <kbd className="rounded border border-slate-300 bg-white px-1 py-0.5 font-mono text-[11px] dark:border-slate-700 dark:bg-slate-900">
                      Ctrl + C
                    </kbd>
                    .
                  </span>
                </li>
                <li className="flex flex-col gap-1.5">
                  <div className="flex gap-2">
                    <span className="inline-flex h-5 w-5 shrink-0 items-center justify-center rounded-full bg-indigo-600 text-[11px] font-semibold text-white dark:bg-indigo-500">
                      2
                    </span>
                    <span>
                      Abre la Terminal en tu carpeta de Brotal y ejecuta este comando (o haz doble clic en{' '}
                      <code className="whitespace-nowrap font-mono font-semibold">actualizar-brotal.sh</code>):
                    </span>
                  </div>
                  <div className="ml-7 flex items-center justify-between gap-2 rounded-md border border-slate-300 bg-slate-900 px-3 py-2 font-mono text-xs text-slate-100 dark:border-slate-700 dark:bg-slate-950">
                    <span className="inline-flex items-center gap-2 overflow-x-auto">
                      <Terminal size={13} className="shrink-0 text-indigo-400" />
                      <span>{unixCmd}</span>
                    </span>
                    <button
                      type="button"
                      onClick={() => void copyCommand()}
                      className="inline-flex shrink-0 items-center gap-1 rounded bg-slate-800 px-2 py-1 text-[11px] font-sans font-medium text-slate-200 hover:bg-slate-700"
                    >
                      {copied ? <Check size={12} className="text-emerald-400" /> : <Copy size={12} />}
                      {copied ? 'Copiado' : 'Copiar'}
                    </button>
                  </div>
                </li>
                <li className="flex gap-2">
                  <span className="inline-flex h-5 w-5 shrink-0 items-center justify-center rounded-full bg-indigo-600 text-[11px] font-semibold text-white dark:bg-indigo-500">
                    3
                  </span>
                  <span>
                    Al terminar, vuelve a iniciar Brotal con{' '}
                    <code className="whitespace-nowrap font-mono font-semibold">bash iniciar-brotal.sh</code> (o{' '}
                    <code className="whitespace-nowrap font-mono font-semibold">./brotal</code>).
                  </span>
                </li>
              </ol>
            )}
          </div>

          <p className="text-[11px] text-slate-500 dark:text-slate-400">
            {info.install_method === 'git'
              ? 'Modo detectado: repositorio Git. El actualizador usará git pull --ff-only sin descartar cambios locales.'
              : 'Modo detectado: instalación desde ZIP. El actualizador descargará la nueva versión desde GitHub preservando tus datos, .env y entornos.'}
          </p>
        </div>

        <footer className="mt-5 flex flex-wrap items-center justify-between gap-2 border-t border-slate-200 pt-3 dark:border-slate-800">
          <a
            href={info.release_url}
            target="_blank"
            rel="noopener noreferrer"
            className="inline-flex items-center gap-1.5 text-xs font-medium text-indigo-600 hover:underline dark:text-indigo-400"
          >
            Ver novedades en GitHub
            <ExternalLink size={13} />
          </a>
          <button
            type="button"
            onClick={onClose}
            className="rounded-md bg-slate-900 px-4 py-1.5 text-xs font-medium text-white hover:bg-slate-700 dark:bg-slate-100 dark:text-slate-900 dark:hover:bg-slate-300"
          >
            Entendido
          </button>
        </footer>
      </div>
    </div>
  )
}
