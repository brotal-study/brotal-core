import { create } from 'zustand'
import {
  DEFAULT_LOCAL_CAPABILITIES,
  getCapabilities,
  getQuota,
  getSystemVersion,
  registerApiClientHooks,
  type Capabilities,
  type CloudLimitDetail,
  type QuotaStatus,
  type SystemVersionInfo,
} from '../api/client'
import {
  bulkApproveCareer,
  createManualCourse,
  deleteCourse,
  getCareer,
  getProfile,
  installPack,
  listPacks,
  listUserCourses,
  patchCourseStatus,
  patchProfile,
  type CourseProgressSummary,
} from '../api/curriculum'
import type { CareerManifest, Course, CourseStatus, PackSummary } from '../api/types'
import {
  getCloudAccessToken,
  initCloudAuthSession,
  signOutCloud,
  type AuthUser,
} from '../cloud/supabase'
import { useStudyStore } from './useStudyStore'

export type Theme = 'dark' | 'light'
export type CurriculumMode = 'realistic' | 'free'
export type ProfileMode = 'career' | 'free'
export type CourseFilter = 'all' | 'active' | 'pack'

export interface LocalProfile {
  name: string
  mode: ProfileMode
  careerId: string | null
}

export interface ManualCourse {
  id: string
  code: string
  name: string
  credits: number
  category: string
}

interface AppState {
  // Capacidades del servidor (GET /api/v1/capabilities) y arranque unificado local/cloud
  capabilities: Capabilities
  capabilitiesLoaded: boolean
  authChecked: boolean
  authUser: AuthUser | null
  authNotice: string | null
  bootstrap: () => Promise<void>
  signOut: () => Promise<void>
  clearAuthNotice: () => void

  // Estado de cuota y modales Cloud (solo activos en APP_MODE=cloud)
  quota: QuotaStatus | null
  quotaLoading: boolean
  refreshQuota: () => Promise<void>
  cloudLimitModal: CloudLimitDetail | null
  openCloudLimitModal: (detail: CloudLimitDetail) => void
  dismissCloudLimitModal: () => void
  upgradeModalOpen: boolean
  openUpgradeModal: () => void
  closeUpgradeModal: () => void

  // Inicializacion desde FastAPI
  hydrated: boolean
  hydrate: () => Promise<void>

  // Tema (localStorage.brotal_theme + sincronizado en SQLite user_profile.theme)
  theme: Theme
  setTheme: (t: Theme) => void
  toggleTheme: () => void

  // Perfil y estado de malla/ramos persistidos via FastAPI
  profile: LocalProfile | null
  statuses: Record<string, CourseStatus>
  manualCourses: ManualCourse[]
  installedPacks: Record<string, string> // course_code -> version
  curriculumMode: CurriculumMode
  activeCourseId: string | null
  saveProfile: (p: LocalProfile) => void
  setStatus: (courseId: string, s: CourseStatus) => void
  approveUpTo: (semester: number) => void
  setCurriculumMode: (m: CurriculumMode) => void
  setActiveCourse: (id: string | null) => void
  addManualCourse: (c: Omit<ManualCourse, 'id'>) => string
  removeManualCourse: (id: string) => void
  install: (courseCode: string, packId: string) => Promise<void>

  // Datos de malla y packs disponibles
  career: CareerManifest | null
  packs: Record<string, PackSummary> // por course_code
  courseProgress: Record<string, CourseProgressSummary> // por course_code
  loadCareer: () => Promise<void>

  // Version instalada y verificacion ligera de actualizaciones (solo local)
  systemVersion: SystemVersionInfo | null
  loadSystemVersion: () => Promise<void>
}

const initialTheme = (): Theme =>
  localStorage.getItem('brotal_theme') === 'light' ? 'light' : 'dark'

function applyTheme(t: Theme) {
  localStorage.setItem('brotal_theme', t)
  document.documentElement.classList.toggle('dark', t === 'dark')
}

let bootstrapPromise: Promise<void> | null = null
let quotaInFlight: Promise<void> | null = null
let activeCloudUserId: string | null = null
let authUnsubscribe: (() => void) | null = null

export const useAppStore = create<AppState>()((set, get) => ({
  capabilities: DEFAULT_LOCAL_CAPABILITIES,
  capabilitiesLoaded: false,
  authChecked: false,
  authUser: null,
  authNotice: null,

  bootstrap: async () => {
    if (bootstrapPromise) return bootstrapPromise
    bootstrapPromise = (async () => {
      let caps = DEFAULT_LOCAL_CAPABILITIES
      try {
        caps = await getCapabilities()
      } catch {
        caps = DEFAULT_LOCAL_CAPABILITIES
      }

      set({
        capabilities: caps,
        capabilitiesLoaded: true,
      })

      if (caps.auth_required) {
        if (authUnsubscribe) {
          authUnsubscribe()
          authUnsubscribe = null
        }

        let initialResolved = false
        await new Promise<void>((resolveInitial) => {
          void initCloudAuthSession((user) => {
            const prevUserId = activeCloudUserId
            const nextUserId = user?.id ?? null

            if (user) {
              activeCloudUserId = nextUserId
              set({ authUser: user, authChecked: true, authNotice: null })
              if (prevUserId !== nextUserId || !get().hydrated) {
                set({ hydrated: false })
                void Promise.all([get().hydrate(), get().refreshQuota()])
              }
            } else {
              activeCloudUserId = null
              useStudyStore.setState({ tree: null, selectedNodeId: null, status: 'idle' })
              set({
                authUser: null,
                authChecked: true,
                hydrated: true,
                profile: null,
                career: null,
                packs: {},
                courseProgress: {},
                statuses: {},
                manualCourses: [],
                installedPacks: {},
                activeCourseId: null,
                quota: null,
                cloudLimitModal: null,
                upgradeModalOpen: false,
              })
            }

            if (!initialResolved) {
              initialResolved = true
              resolveInitial()
            }
          })
            .then((unsub) => {
              authUnsubscribe = unsub
            })
            .catch(() => {
              activeCloudUserId = null
              set({ authUser: null, authChecked: true, hydrated: true })
              if (!initialResolved) {
                initialResolved = true
                resolveInitial()
              }
            })
        })
        return
      }

      // Modo local: sin auth ni cuotas, mantiene flujo historico intacto
      set({ authChecked: true, authUser: null })
      await get().hydrate()
      if (caps.updater_enabled) {
        void get().loadSystemVersion()
      }
    })()

    return bootstrapPromise
  },

  signOut: async () => {
    activeCloudUserId = null
    await signOutCloud()
    useStudyStore.setState({ tree: null, selectedNodeId: null, status: 'idle' })
    set({
      authUser: null,
      authNotice: null,
      hydrated: true,
      profile: null,
      career: null,
      packs: {},
      courseProgress: {},
      statuses: {},
      manualCourses: [],
      installedPacks: {},
      activeCourseId: null,
      quota: null,
      cloudLimitModal: null,
      upgradeModalOpen: false,
    })
  },

  clearAuthNotice: () => set({ authNotice: null }),

  quota: null,
  quotaLoading: false,
  refreshQuota: async () => {
    const state = get()
    if (!state.capabilities.quota_enabled) return
    if (state.capabilities.auth_required && !state.authUser) return
    if (quotaInFlight) return quotaInFlight

    quotaInFlight = (async () => {
      set({ quotaLoading: true })
      try {
        const status = await getQuota()
        set({ quota: status })
      } catch {
        // Silencioso para no interrumpir la vista actual
      } finally {
        set({ quotaLoading: false })
        quotaInFlight = null
      }
    })()

    return quotaInFlight
  },

  cloudLimitModal: null,
  openCloudLimitModal: (detail) => set({ cloudLimitModal: detail }),
  dismissCloudLimitModal: () => set({ cloudLimitModal: null }),
  upgradeModalOpen: false,
  openUpgradeModal: () => set({ upgradeModalOpen: true, cloudLimitModal: null }),
  closeUpgradeModal: () => set({ upgradeModalOpen: false }),

  hydrated: false,
  hydrate: async () => {
    const state = get()
    if (state.capabilities.auth_required && !state.authUser) {
      set({ hydrated: true })
      return
    }
    try {
      const [apiProf, userCourses] = await Promise.all([getProfile(), listUserCourses()])
      applyTheme(apiProf.theme)
      useStudyStore.setState({
        cooldownMode: apiProf.cooldown_mode,
        explanationStyle: apiProf.explanation_style ?? 'narrative',
        questionStyle: apiProf.question_style ?? 'direct',
      })

      const manualCourses: ManualCourse[] = []
      const statuses: Record<string, CourseStatus> = {}
      const installedPacks: Record<string, string> = {}

      for (const c of userCourses) {
        if (c.manual) {
          manualCourses.push({
            id: c.id,
            code: c.code,
            name: c.name,
            credits: c.credits,
            category: c.category,
          })
          statuses[c.id] = c.status
        } else {
          const key = c.course_code ?? c.id
          statuses[key] = c.status
          if (c.pack_version) {
            installedPacks[key] = c.pack_version
          }
        }
      }

      const isCloud = get().capabilities.mode === 'cloud'
      const hasConfiguredProfile = isCloud
        ? apiProf.career_id !== null ||
          apiProf.curriculum_mode === 'free' ||
          userCourses.length > 0
        : apiProf.career_id !== null ||
          apiProf.curriculum_mode === 'free' ||
          apiProf.display_name !== 'Estudiante' ||
          userCourses.length > 0

      const profile: LocalProfile | null = hasConfiguredProfile
        ? {
            name: apiProf.display_name,
            mode: apiProf.career_id ? 'career' : 'free',
            careerId: apiProf.career_id,
          }
        : null

      set({
        hydrated: true,
        theme: apiProf.theme,
        profile,
        curriculumMode: apiProf.curriculum_mode,
        manualCourses,
        statuses,
        installedPacks,
      })

      if (profile?.mode === 'career' && profile.careerId) {
        await get().loadCareer()
      }
    } catch {
      set({ hydrated: true })
    }
  },

  theme: initialTheme(),
  setTheme: (theme) => {
    applyTheme(theme)
    set({ theme })
    const st = get()
    if (st.capabilities.auth_required && !st.authUser) return
    void patchProfile({ theme }).catch(() => undefined)
  },
  toggleTheme: () => get().setTheme(get().theme === 'dark' ? 'light' : 'dark'),

  profile: null,
  statuses: {},
  manualCourses: [],
  installedPacks: {},
  curriculumMode: 'realistic',
  activeCourseId: null,
  saveProfile: (profile) => {
    const prev = get().profile
    const changedTrack = prev && (prev.mode !== profile.mode || prev.careerId !== profile.careerId)
    const nextCurriculumMode: CurriculumMode =
      profile.mode === 'free' ? 'free' : get().curriculumMode
    set({
      profile,
      curriculumMode: nextCurriculumMode,
      ...(changedTrack ? { statuses: {}, activeCourseId: null } : {}),
      career: changedTrack ? null : get().career,
    })
    void patchProfile({
      display_name: profile.name,
      career_id: profile.mode === 'career' ? profile.careerId : null,
      curriculum_mode: nextCurriculumMode,
    }).catch(() => undefined)
  },
  setStatus: (id, s) => {
    set((st) => ({ statuses: { ...st.statuses, [id]: s } }))
    void patchCourseStatus(id, s).catch(() => undefined)
  },
  approveUpTo: (semester) => {
    const career = get().career
    if (!career) return
    const next = { ...get().statuses }
    for (const sem of career.semesters)
      if (sem.number <= semester)
        for (const c of sem.courses) if (!c.optional) next[c.code] = 'passed'
    set({ statuses: next })
    void bulkApproveCareer(career.id, semester, 'passed').catch(() => undefined)
  },
  setCurriculumMode: (curriculumMode) => {
    set({ curriculumMode })
    void patchProfile({ curriculum_mode: curriculumMode }).catch(() => undefined)
  },
  setActiveCourse: (activeCourseId) => set({ activeCourseId }),
  addManualCourse: (c) => {
    const id = `manual-${Date.now().toString(36)}`
    set((st) => ({ manualCourses: [...st.manualCourses, { ...c, id }] }))
    void createManualCourse({ ...c, id }).catch(() => undefined)
    return id
  },
  removeManualCourse: (id) => {
    set((st) => {
      const { [id]: _drop, ...rest } = st.statuses
      void _drop
      return { manualCourses: st.manualCourses.filter((m) => m.id !== id), statuses: rest }
    })
    void deleteCourse(id).catch(() => undefined)
  },
  install: async (courseCode, packId) => {
    const res = await installPack(packId)
    set((st) => ({
      installedPacks: { ...st.installedPacks, [courseCode]: res.version },
      statuses: {
        ...st.statuses,
        [courseCode]: 'active',
      },
    }))
  },

  career: null,
  packs: {},
  courseProgress: {},
  loadCareer: async () => {
    const p = get().profile
    if (!p || p.mode !== 'career' || !p.careerId) {
      set({ career: null, packs: {}, courseProgress: {} })
      return
    }
    const [careerDetail, packs] = await Promise.all([
      getCareer(p.careerId),
      listPacks(p.careerId),
    ])
    set((st) => ({
      career: careerDetail,
      packs: Object.fromEntries(packs.map((k) => [k.course_code, k])),
      courseProgress: careerDetail?.course_progress ?? st.courseProgress,
      statuses: careerDetail ? { ...st.statuses, ...careerDetail.statuses } : st.statuses,
      installedPacks: careerDetail
        ? { ...st.installedPacks, ...careerDetail.installed_packs }
        : st.installedPacks,
    }))
  },

  systemVersion: null,
  loadSystemVersion: async () => {
    if (!get().capabilities.updater_enabled) return
    try {
      const info = await getSystemVersion()
      set({ systemVersion: info })
    } catch {
      // Silencioso si el backend no responde o no hay red
    }
  },
}))

registerApiClientHooks({
  isCloudAuthEnabled: () => useAppStore.getState().capabilities.auth_required,
  isQuotaEnabled: () => useAppStore.getState().capabilities.quota_enabled,
  getAccessToken: () => getCloudAccessToken(),
  onCloudLimit: (detail) => {
    const st = useAppStore.getState()
    if (detail.code === 'QUOTA_EXCEEDED' && st.quota && typeof detail.remaining_pct === 'number') {
      useAppStore.setState({
        quota: {
          ...st.quota,
          remaining_pct: detail.remaining_pct,
          reset_at: detail.reset_at ?? st.quota.reset_at,
        },
        cloudLimitModal: detail,
      })
    } else {
      st.openCloudLimitModal(detail)
    }
    void st.refreshQuota()
  },
  onUnauthorized: () => {
    const st = useAppStore.getState()
    if (!st.capabilities.auth_required || !st.authUser) return
    activeCloudUserId = null
    void signOutCloud()
    useStudyStore.setState({ tree: null, selectedNodeId: null, status: 'idle' })
    useAppStore.setState({
      authUser: null,
      authNotice: 'Tu sesión expiró. Vuelve a ingresar para continuar.',
      profile: null,
      career: null,
      quota: null,
      cloudLimitModal: null,
      upgradeModalOpen: false,
    })
  },
  onQuotaRefreshNeeded: () => {
    void useAppStore.getState().refreshQuota()
  },
})

/** Lista unificada de ramos segun el perfil (malla o manuales). */
export function selectCourses(s: Pick<AppState, 'career' | 'profile' | 'manualCourses'>): Course[] {
  if (s.profile?.mode === 'career' && s.career) {
    return s.career.semesters.flatMap((sem) =>
      sem.courses.map((c) => ({ ...c, id: c.code, semester: sem.number })),
    )
  }
  return s.manualCourses.map((m) => ({
    ...m,
    prerequisites: [],
    semester: null,
    manual: true,
  }))
}

export const DEFAULT_CATEGORIES = [
  { id: 'inf', label: 'Informática', color: '#2E7D5B' },
  { id: 'mat', label: 'Matemáticas y Ciencias', color: '#2B5B84' },
  { id: 'eng', label: 'Inglés', color: '#8C6D1F' },
  { id: 'gen', label: 'Formación Fundamental', color: '#8A335C' },
]

export const STATUS_LABEL: Record<CourseStatus, string> = {
  pending: 'Pendiente',
  active: 'Cursando',
  passed: 'Aprobado',
  archived: 'Archivado',
}
