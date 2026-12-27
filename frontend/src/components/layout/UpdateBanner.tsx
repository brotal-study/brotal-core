import { useState } from 'react'
import { ArrowUpCircle, X } from 'lucide-react'
import { useAppStore } from '../../store/useAppStore'
import UpdateModal from './UpdateModal'

const DISMISS_STORAGE_KEY = 'brotal_dismissed_update_version'

export default function UpdateBanner() {
  const updaterEnabled = useAppStore((s) => s.capabilities.updater_enabled)
  const systemVersion = useAppStore((s) => s.systemVersion)
  const [modalOpen, setModalOpen] = useState(false)
  const [dismissedVersion, setDismissedVersion] = useState<string | null>(() => {
    try {
      return sessionStorage.getItem(DISMISS_STORAGE_KEY)
    } catch {
      return null
    }
  })

  if (!updaterEnabled || !systemVersion?.update_available || !systemVersion.latest_version) {
    return null
  }

  const latest = systemVersion.latest_version
  if (dismissedVersion === latest) {
    return null
  }

  const dismiss = () => {
    setDismissedVersion(latest)
    try {
      sessionStorage.setItem(DISMISS_STORAGE_KEY, latest)
    } catch {
      // Ignorar si sessionStorage no esta disponible
    }
  }

  return (
    <>
      <div
        role="status"
        aria-live="polite"
        className="flex flex-wrap items-center justify-between gap-2 border-b border-indigo-200/80 bg-indigo-50/85 px-4 py-1.5 text-xs text-indigo-950 dark:border-indigo-800/60 dark:bg-indigo-950/45 dark:text-indigo-100"
      >
        <div className="flex flex-wrap items-center gap-2">
          <ArrowUpCircle size={15} className="shrink-0 text-indigo-600 dark:text-indigo-400" />
          <span className="font-medium">Nueva versión disponible (v{latest})</span>
          <span className="hidden text-indigo-800/75 sm:inline dark:text-indigo-300/80">
            · Tienes v{systemVersion.current_version} · Actualiza en 1 paso sin perder tu progreso
          </span>
        </div>
        <div className="ml-auto flex shrink-0 items-center gap-1.5">
          <button
            type="button"
            onClick={() => setModalOpen(true)}
            className="whitespace-nowrap rounded-md bg-indigo-600 px-2.5 py-1 text-xs font-semibold text-white transition hover:bg-indigo-500 dark:bg-indigo-500 dark:hover:bg-indigo-400"
          >
            Cómo actualizar
          </button>
          <button
            type="button"
            onClick={dismiss}
            aria-label="Cerrar aviso de actualización"
            title="Recordar más tarde"
            className="rounded p-1 text-indigo-700/80 hover:bg-indigo-200/60 hover:text-indigo-950 dark:text-indigo-300/80 dark:hover:bg-indigo-900/60 dark:hover:text-white"
          >
            <X size={14} />
          </button>
        </div>
      </div>

      <UpdateModal open={modalOpen} info={systemVersion} onClose={() => setModalOpen(false)} />
    </>
  )
}
