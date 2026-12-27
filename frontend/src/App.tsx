import { useEffect } from 'react'
import { Navigate, Route, Routes } from 'react-router-dom'
import AuthGate from './cloud/AuthGate'
import CloudLimitModal from './cloud/CloudLimitModal'
import UpgradeModal from './cloud/UpgradeModal'
import TopBar from './components/layout/TopBar'
import UpdateBanner from './components/layout/UpdateBanner'
import CurriculumPage from './pages/CurriculumPage'
import CourseStudyPage from './pages/CourseStudyPage'
import OnboardingPage from './pages/OnboardingPage'
import { useAppStore } from './store/useAppStore'

export default function App() {
  const capabilities = useAppStore((s) => s.capabilities)
  const capabilitiesLoaded = useAppStore((s) => s.capabilitiesLoaded)
  const authChecked = useAppStore((s) => s.authChecked)
  const authUser = useAppStore((s) => s.authUser)
  const hydrated = useAppStore((s) => s.hydrated)
  const bootstrap = useAppStore((s) => s.bootstrap)
  const profile = useAppStore((s) => s.profile)
  const theme = useAppStore((s) => s.theme)
  const refreshQuota = useAppStore((s) => s.refreshQuota)

  useEffect(() => {
    void bootstrap()
  }, [bootstrap])

  useEffect(() => {
    if (capabilities.mode !== 'cloud' || !authUser) return
    const params = new URLSearchParams(window.location.search)
    const billingStatus = params.get('billing')
    if (!billingStatus) return

    void refreshQuota()
    const timer =
      billingStatus === 'success' || billingStatus === 'pending'
        ? window.setTimeout(() => {
            void refreshQuota()
          }, 2500)
        : null

    params.delete('billing')
    const qs = params.toString()
    const nextUrl = `${window.location.pathname}${qs ? `?${qs}` : ''}${window.location.hash}`
    window.history.replaceState({}, '', nextUrl)

    return () => {
      if (timer !== null) window.clearTimeout(timer)
    }
  }, [capabilities.mode, authUser, refreshQuota])

  useEffect(() => {
    document.documentElement.classList.toggle('dark', theme === 'dark')
  }, [theme])

  if (!capabilitiesLoaded || !authChecked) {
    return (
      <main className="flex min-h-screen items-center justify-center p-6 text-sm text-slate-500">
        Cargando Brotal...
      </main>
    )
  }

  if (capabilities.auth_required && !authUser) {
    return <AuthGate />
  }

  if (!hydrated) {
    return (
      <>
        <TopBar />
        <main className="p-6 text-sm text-slate-500">
          {capabilities.mode === 'cloud'
            ? 'Cargando tu espacio de estudio...'
            : 'Cargando perfil local...'}
        </main>
      </>
    )
  }

  return (
    <>
      <TopBar />
      {capabilities.updater_enabled && <UpdateBanner />}
      <Routes>
        <Route path="/onboarding" element={<OnboardingPage />} />
        <Route path="/" element={profile ? <CurriculumPage /> : <Navigate to="/onboarding" replace />} />
        <Route
          path="/course/:courseId"
          element={profile ? <CourseStudyPage /> : <Navigate to="/onboarding" replace />}
        />
        <Route path="*" element={<Navigate to="/" replace />} />
      </Routes>
      {capabilities.mode === 'cloud' && <CloudLimitModal />}
      {capabilities.mode === 'cloud' && <UpgradeModal />}
    </>
  )
}
