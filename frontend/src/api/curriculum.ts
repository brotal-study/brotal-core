// Capa de datos de perfil, malla, ramos y packs conectada a FastAPI (/api/v1/*).
import { ApiError, api, apiFetch, notifyQuotaRefresh, readApiErrorMessage } from './client'
import type { CareerManifest, CareerSummary, CourseStatus, PackSummary } from './types'

export type ExplanationStyle = 'narrative' | 'direct' | 'structured'
export type QuestionStyle = 'direct' | 'scenario'

export interface ApiProfile {
  id: number
  display_name: string
  career_id: string | null
  curriculum_mode: 'realistic' | 'free'
  cooldown_mode: 'semester' | 'urgency'
  theme: 'dark' | 'light'
  ai_provider: 'auto' | 'groq' | 'gemini' | 'ollama'
  explanation_style: ExplanationStyle
  question_style: QuestionStyle
  created_at: string
  providers: { groq: boolean; gemini: boolean; ollama: boolean }
}

export interface ApiProfilePatch {
  display_name?: string
  career_id?: string | null
  curriculum_mode?: 'realistic' | 'free'
  cooldown_mode?: 'semester' | 'urgency'
  theme?: 'dark' | 'light'
  ai_provider?: 'auto' | 'groq' | 'gemini' | 'ollama'
  explanation_style?: ExplanationStyle
  question_style?: QuestionStyle
}

export interface CourseProgressSummary {
  mastered: number
  total: number
  started: number
}

export interface CareerDetail extends CareerManifest {
  statuses: Record<string, CourseStatus>
  installed_packs: Record<string, string>
  course_progress?: Record<string, CourseProgressSummary>
  credits_total: number
  credits_passed: number
  courses_total: number
  courses_passed: number
}

export interface RegistryResponse {
  schema_version: string
  updated_at: string
  careers: CareerSummary[]
  packs: (PackSummary & { career_ids?: string[] })[]
}

export interface ApiCourse {
  id: string
  career_id: string | null
  course_code: string | null
  code: string
  title: string
  name: string
  credits: number
  category: string
  engine_type: string
  status: CourseStatus
  source_type: 'pack' | 'local'
  pack_version: string | null
  manual: boolean
  updated_at: string
}

/** GET /api/v1/profile */
export async function getProfile(): Promise<ApiProfile> {
  return api<ApiProfile>('/api/v1/profile')
}

/** PATCH /api/v1/profile */
export async function patchProfile(patch: ApiProfilePatch): Promise<ApiProfile> {
  return api<ApiProfile>('/api/v1/profile', {
    method: 'PATCH',
    body: JSON.stringify(patch),
  })
}

/** GET /api/v1/registry -> careers */
export async function listCareers(): Promise<CareerSummary[]> {
  const reg = await api<RegistryResponse>('/api/v1/registry')
  return reg.careers
}

/** GET /api/v1/careers/{id} */
export async function getCareer(id: string): Promise<CareerDetail | null> {
  const res = await apiFetch(`/api/v1/careers/${encodeURIComponent(id)}`)
  if (res.status === 404) return null
  if (!res.ok) {
    const { message, detail } = await readApiErrorMessage(res)
    throw new ApiError(message, res.status, detail)
  }
  return (await res.json()) as CareerDetail
}

/** GET /api/v1/registry -> packs filtrados por careerId */
export async function listPacks(careerId: string): Promise<PackSummary[]> {
  const reg = await api<RegistryResponse>('/api/v1/registry')
  return reg.packs.filter(
    (p) => (p.career_ids ?? p.metadata?.career_ids ?? []).includes(careerId),
  )
}

/** POST /api/v1/courses/install-pack */
export async function installPack(
  packId: string,
): Promise<{ pack_id: string; course_id: string; version: string }> {
  return api<{ pack_id: string; course_id: string; version: string }>(
    '/api/v1/courses/install-pack',
    {
      method: 'POST',
      body: JSON.stringify({ pack_id: packId }),
    },
  )
}

/** POST /api/v1/careers/{career_id}/bulk-status */
export async function bulkApproveCareer(
  careerId: string,
  upToSemester: number,
  status: CourseStatus = 'passed',
): Promise<{ updated_count: number }> {
  return api<{ updated_count: number }>(
    `/api/v1/careers/${encodeURIComponent(careerId)}/bulk-status`,
    {
      method: 'POST',
      body: JSON.stringify({ up_to_semester: upToSemester, status }),
    },
  )
}

/** GET /api/v1/courses */
export async function listUserCourses(status?: CourseStatus): Promise<ApiCourse[]> {
  const qs = status ? `?status=${encodeURIComponent(status)}` : ''
  return api<ApiCourse[]>(`/api/v1/courses${qs}`)
}

/** POST /api/v1/courses/manual */
export async function createManualCourse(course: {
  id?: string
  code: string
  name: string
  credits: number
  category: string
}): Promise<ApiCourse> {
  return api<ApiCourse>('/api/v1/courses/manual', {
    method: 'POST',
    body: JSON.stringify(course),
  })
}

/** PATCH /api/v1/courses/{course_id} */
export async function patchCourseStatus(
  courseId: string,
  status: CourseStatus,
): Promise<ApiCourse> {
  return api<ApiCourse>(`/api/v1/courses/${encodeURIComponent(courseId)}`, {
    method: 'PATCH',
    body: JSON.stringify({ status }),
  })
}

/** DELETE /api/v1/courses/{course_id} */
export async function deleteCourse(courseId: string): Promise<void> {
  await api<{ deleted: string }>(`/api/v1/courses/${encodeURIComponent(courseId)}`, {
    method: 'DELETE',
  })
}

export interface ProvidersSettings {
  ai_provider: 'auto' | 'groq' | 'gemini' | 'ollama'
  active_provider: string
  active_model: string
  providers: { groq: boolean; gemini: boolean; ollama: boolean }
  models: { groq: string; gemini: string; ollama: string; ollama_url: string }
}

export interface ProvidersSettingsUpdate {
  ai_provider?: 'auto' | 'groq' | 'gemini' | 'ollama'
  groq_api_key?: string
  gemini_api_key?: string
  ollama_url?: string
  groq_model?: string
  gemini_model?: string
  ollama_model?: string
}

/** GET /api/v1/settings/providers */
export async function getProvidersSettings(): Promise<ProvidersSettings> {
  return api<ProvidersSettings>('/api/v1/settings/providers')
}

/** PUT /api/v1/settings/providers */
export async function putProvidersSettings(
  update: ProvidersSettingsUpdate,
): Promise<ProvidersSettings> {
  return api<ProvidersSettings>('/api/v1/settings/providers', {
    method: 'PUT',
    body: JSON.stringify(update),
  })
}

export type IngestMode = 'append' | 'replace'
export type IngestEngineType = 'auto' | 'concept_tree' | 'code_lab' | 'language_studio' | 'math_lab'

export interface ProcessedFileSummary {
  filename: string
  sections: number
  chars: number
}

export interface IngestLocalResponse {
  course_id: string
  course_code: string
  title: string
  engine_type?: 'concept_tree' | 'code_lab' | 'language_studio' | 'math_lab' | string
  detected_language?: string
  status: CourseStatus
  mode?: IngestMode
  added_nodes?: number
  node_count: number
  chunks_indexed: number
  processed_files: ProcessedFileSummary[]
  skipped_files?: { filename: string; reason: string }[]
  provider: string
  world_metaphor: string
  total_chunks?: number
  sampled_chunks?: number
  total_chars?: number
  sampled_chars?: number
  coverage_pct?: number
  coverage_warning?: string | null
  multi_pass?: boolean
  batches_processed?: number
  fallback_used?: boolean
  fallback_batches?: number[]
  warnings?: string[]
}

export type IngestJobStatus = 'queued' | 'running' | 'completed' | 'failed'

export interface IngestJobAccepted {
  job_id: string
  id?: string
  status: IngestJobStatus
  course_id: string | null
  progress_pct: number
  stage_label: string
  poll_url: string
}

export interface IngestJobStatusResponse {
  job_id: string
  id: string
  course_id: string | null
  status: IngestJobStatus
  progress_pct: number
  stage_label: string
  result: IngestLocalResponse | null
  error_message: string | null
  created_at: string
  updated_at: string
}

export interface IngestJobProgress {
  job_id: string
  status: IngestJobStatus
  progress_pct: number
  stage_label: string
}

function sleepWithAbort(ms: number, signal?: AbortSignal): Promise<void> {
  if (signal?.aborted) {
    return Promise.reject(new DOMException('Aborted', 'AbortError'))
  }
  return new Promise((resolve, reject) => {
    const onAbort = () => {
      window.clearTimeout(timer)
      reject(new DOMException('Aborted', 'AbortError'))
    }
    const timer = window.setTimeout(() => {
      signal?.removeEventListener('abort', onAbort)
      resolve()
    }, ms)
    signal?.addEventListener('abort', onAbort, { once: true })
  })
}

/** GET /api/v1/jobs/{job_id} */
export async function getIngestJob(
  jobIdOrPollUrl: string,
  signal?: AbortSignal,
): Promise<IngestJobStatusResponse> {
  const path =
    jobIdOrPollUrl.startsWith('/') || /^https?:\/\//i.test(jobIdOrPollUrl)
      ? jobIdOrPollUrl
      : `/api/v1/jobs/${encodeURIComponent(jobIdOrPollUrl)}`
  return api<IngestJobStatusResponse>(path, { signal })
}

/** POST /api/v1/courses/ingest-local (multipart/form-data; soporta 200 local y 202 async en cloud) */
export async function ingestLocalFiles(
  params: {
    course_code: string
    title: string
    career_id?: string | null
    world_metaphor?: string
    mode?: IngestMode
    engine_type?: IngestEngineType
    files: File[]
  },
  opts?: {
    onJobProgress?: (progress: IngestJobProgress) => void
    signal?: AbortSignal
    pollIntervalMs?: number
  },
): Promise<IngestLocalResponse> {
  const form = new FormData()
  form.append('course_code', params.course_code)
  form.append('title', params.title)
  if (params.career_id) form.append('career_id', params.career_id)
  if (params.world_metaphor) form.append('world_metaphor', params.world_metaphor)
  form.append('mode', params.mode ?? 'replace')
  form.append('engine_type', params.engine_type ?? 'auto')
  for (const file of params.files) {
    form.append('files', file)
  }
  const res = await apiFetch('/api/v1/courses/ingest-local', {
    method: 'POST',
    body: form,
    signal: opts?.signal,
    isAiAction: true,
  })
  if (!res.ok) {
    const { message, detail } = await readApiErrorMessage(res)
    throw new ApiError(message, res.status, detail)
  }

  if (res.status === 202) {
    const accepted = (await res.json()) as IngestJobAccepted
    const pollTarget = accepted.poll_url || `/api/v1/jobs/${encodeURIComponent(accepted.job_id)}`
    const pollIntervalMs = Math.max(400, opts?.pollIntervalMs ?? 1000)

    opts?.onJobProgress?.({
      job_id: accepted.job_id,
      status: accepted.status,
      progress_pct: accepted.progress_pct,
      stage_label: accepted.stage_label || 'En cola para procesamiento...',
    })

    while (true) {
      await sleepWithAbort(pollIntervalMs, opts?.signal)
      const job = await getIngestJob(pollTarget, opts?.signal)
      opts?.onJobProgress?.({
        job_id: job.job_id,
        status: job.status,
        progress_pct: job.progress_pct,
        stage_label: job.stage_label || 'Procesando apuntes...',
      })

      if (job.status === 'completed') {
        notifyQuotaRefresh()
        if (!job.result) {
          throw new Error('El trabajo finalizó sin devolver el árbol generado.')
        }
        return job.result
      }

      if (job.status === 'failed') {
        notifyQuotaRefresh()
        throw new Error(
          job.error_message?.trim() || 'No se pudo completar el procesamiento de tus apuntes.',
        )
      }
    }
  }

  return (await res.json()) as IngestLocalResponse
}

export interface CourseFilesResponse {
  course_id: string
  files: ProcessedFileSummary[]
}

export interface DeleteCourseFileResponse {
  course_id: string
  deleted_file: string
  deleted_chunks: number
  remaining_files: number
  files: ProcessedFileSummary[]
}

/** GET /api/v1/courses/{course_id}/files */
export async function getCourseFiles(courseId: string): Promise<CourseFilesResponse> {
  return api<CourseFilesResponse>(`/api/v1/courses/${encodeURIComponent(courseId)}/files`)
}

/** DELETE /api/v1/courses/{course_id}/files/{filename} */
export async function deleteCourseFile(
  courseId: string,
  filename: string,
): Promise<DeleteCourseFileResponse> {
  return api<DeleteCourseFileResponse>(
    `/api/v1/courses/${encodeURIComponent(courseId)}/files/${encodeURIComponent(filename)}`,
    { method: 'DELETE' },
  )
}

/** DELETE /api/v1/courses/{course_id} — vacía completamente el árbol, archivos y progreso del ramo */
export async function deleteCourseTree(courseId: string): Promise<{ deleted: string }> {
  return api<{ deleted: string }>(`/api/v1/courses/${encodeURIComponent(courseId)}`, {
    method: 'DELETE',
  })
}
