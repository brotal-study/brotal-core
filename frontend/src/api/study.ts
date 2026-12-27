// Capa de datos de estudio (arbol + evaluacion) conectada a FastAPI (/api/v1/*).
import {
  AuthRequiredError,
  CloudLimitError,
  api,
  apiFetch,
  notifyQuotaRefresh,
} from './client'

export type Branch = 'theory' | 'practice'
export type CooldownMode = 'semester' | 'urgency'
export type ChallengeType =
  | 'concept'
  | 'trace'
  | 'debug'
  | 'implement'
  | 'fill_blank'
  | 'translate'
  | 'speaking_prompt'
  | 'word_order'
  | 'categorize'
  | 'find_error'
  | 'dictation'
  | 'numeric_solve'
  | 'step_derivation'
  | 'math_error'
export type CodeLanguage = 'java' | 'sql' | 'python' | 'c' | 'r' | 'en' | 'text'
export type EngineType = 'concept_tree' | 'code_lab' | 'language_studio' | 'math_lab'
export type TtsLang = 'en' | 'es'
export type TtsAccent = 'us' | 'gb' | 'au'
export type TtsVoiceRole = 'default' | 'teacher' | 'partner'
export type LanguageChatMode = 'missions' | 'exam_3parts'
export type LanguageSpeakerRole = 'teacher' | 'partner'

export interface EvalPrompt {
  id: string
  question: string
  rubric_points: string[]
  challenge_type?: ChallengeType | null
  language?: CodeLanguage | null
  starter_code?: string | null
  interaction_data?: Record<string, unknown> | null
}

export interface PackNode {
  id: string
  parent_ids: string[]
  branch: Branch
  block: string
  title: string
  summary: string
  story_script: string
  eval_prompts: EvalPrompt[]
  storyboard_ref: string | null
}

/** Espeja la tabla node_progress (docs/CONTRATO-V0.1.md, seccion 4). */
export interface NodeProgress {
  node_id: string
  mastery_level: number // 0..3 (retencion honesta)
  next_review_at: string | null // ISO; si es futuro => cooldown activo
  training_reps: number // practica (no sube mastery)
  best_score: number
  last_score: number | null
  last_practiced_at: string | null
  consecutive_fails?: number
}

export interface CourseTree {
  course_id: string
  course_code: string
  title: string
  engine_type?: EngineType | string
  world_metaphor: string | null
  nodes: PackNode[]
  progress: Record<string, NodeProgress>
}

export interface AnswerItem {
  prompt_id: string
  text: string
}

export interface EvaluateRequest {
  /** Respuestas por id de pregunta, en el orden mezclado en que se respondieron. */
  answers: AnswerItem[]
  cooldown_mode: CooldownMode
  /** Puntos de rubrica marcados como cubiertos (`${prompt_id}::${indice}`). Si se omite, evalua con IA en backend. */
  covered_points?: string[]
}

export interface PointFeedback {
  prompt_id: string
  point_index: number
  point: string
  covered: boolean
}

export interface CodeFixItem {
  broken_snippet: string
  fixed_snippet: string
  why: string
}

export type PromptReviewStatus = 'passed' | 'partial' | 'failed'

export interface PromptReviewItem {
  prompt_id: string
  status: PromptReviewStatus
  diagnosis: string
  code_fixes?: CodeFixItem[]
  corrected_solution?: string | null
}

export interface EvaluateResponse {
  score: number // 1.0 .. 10.0
  passed: boolean // score >= 7.0
  counted_mastery: boolean // true si subio 0/3 -> 3/3
  feedback: PointFeedback[]
  progress: NodeProgress
  imprecisions?: string[]
  re_explanation?: string | null
  evaluated_by?: string
  prompt_reviews?: PromptReviewItem[]
  routing_suggestion?: string | null
  demoted?: boolean
  demotion_warning?: boolean
  questions_upgraded?: boolean
  updated_eval_prompts?: EvalPrompt[] | null
}

export interface RegenerateStoryResponse {
  course_id: string
  node_id: string
  story_script: string
  provider: string
}

export interface RegenerateQuestionsResponse {
  course_id: string
  node_id: string
  eval_prompts: EvalPrompt[]
  provider: string
}

export interface SuggestedNode {
  id: string
  title: string
}

export interface ChatMessage {
  id: number
  course_id: string
  node_id: string | null
  role: 'user' | 'assistant'
  content: string
  created_at: string
}

export interface ChatResponse {
  user_message: ChatMessage
  assistant_message: ChatMessage
  provider: string
  suggested_nodes?: SuggestedNode[]
}

export interface LanguageChatTurn {
  role: 'user' | 'assistant'
  content: string
}

export interface LanguageChatRequest {
  message?: string
  history?: LanguageChatTurn[]
  missions?: string[]
  turn_index?: number
  start?: boolean
  finish?: boolean
  mode?: LanguageChatMode
}

export interface LanguageChatSummaryItem {
  said: string
  better: string
  why: string
}

export interface LanguageChatSessionSummary {
  headline?: string
  score_hint?: string
  score_10?: number | null
  passed?: boolean | null
  items: LanguageChatSummaryItem[]
}

export interface LanguageChatResponse {
  reply_en: string
  translation_es: string
  inline_correction_es?: string | null
  example_en?: string | null
  missions: string[]
  missions_completed: number[]
  lexical_chips: string[]
  sentence_starter?: string | null
  session_summary?: LanguageChatSessionSummary | null
  mode?: LanguageChatMode | string
  speaker_role?: LanguageSpeakerRole
  part_index?: number | null
  part_label?: string
  provider: string
}

export interface StudySttResponse {
  text: string
  provider: string
}

export class SttApiError extends Error {
  status: number

  constructor(message: string, status: number) {
    super(message)
    this.name = 'SttApiError'
    this.status = status
  }
}

export interface ExamRouteRequest {
  exam_date: string
  hours_per_day: number
  goal?: string
  exam_topics?: string
  extra_round?: boolean
}

export interface DayCheckRequest {
  node_ids: string[]
  day_label?: string
}

export interface DayCheckQuestion {
  id: string
  node_id: string
  node_title: string
  question: string
  challenge_type: string
  rubric_points: string[]
}

export interface DayCheckResponse {
  day_label: string
  questions: DayCheckQuestion[]
  provider: string
}

export interface DayCheckEvalRequest {
  day_label: string
  questions: DayCheckQuestion[]
  answers: AnswerItem[]
}

export interface DayCheckWeakNode {
  node_id: string
  title: string
  reason: string
  suggested_minutes: number
}

export interface DayCheckEvalResponse {
  score: number
  passed: boolean
  summary: string
  weak_nodes: DayCheckWeakNode[]
  recommend_extra_round: boolean
  provider: string
}

export interface ExamRouteStep {
  node_id: string | null
  node_title: string
  branch: string
  action: 'study_and_eval' | 'spaced_review' | 'practice_exam' | 'custom' | string
  target_mastery: number
  estimated_minutes: number
  reason: string
}

export interface ExamRouteDay {
  day_label: string
  date: string
  focus: string
  steps: ExamRouteStep[]
}

export interface ExamRouteResponse {
  course_id: string
  course_title: string
  exam_date: string
  days_left: number
  hours_per_day: number
  goal: string
  exam_topics: string
  strategy_summary: string
  recommended_cooldown_mode: CooldownMode
  days: ExamRouteDay[]
  uncovered_topics: string[]
  provider: string
  updated_at: string
}

export type StoryboardVariant =
  | 'execution_trace'
  | 'oop_dispatch'
  | 'error_contrast'
  | 'data_structure'
  | 'sql_pipeline'

export interface StoryboardSubgoal {
  id: string
  label: string
}

export interface StoryboardCheckpoint {
  enabled: boolean
  question: string
  options: string[]
  correct_index: number
  explanation: string
}

export interface StoryboardStep {
  index: number
  subgoal_id: string
  active_lines: number[]
  caption: string
  sentence_index?: number | null
  checkpoint?: StoryboardCheckpoint | null
  state: Record<string, unknown>
}

export interface NodeStoryboardResponse {
  course_id: string
  node_id: string
  variant: StoryboardVariant
  language: string
  title: string
  source_code: string
  fixed_code?: string | null
  subgoals: StoryboardSubgoal[]
  steps: StoryboardStep[]
  provider: string
  updated_at: string
}

export interface StoryboardStreamProgress {
  stage: 'analyzing' | 'generating' | 'validating' | 'done' | 'error'
  pct: number
  label: string
}

export type CinemaActKind = 'hook' | 'analogy' | 'mechanism' | 'payoff' | 'takeaway'
export type CinemaVisualMode = 'kinetic_blocks' | 'code_morph'

export interface CinemaVisualNode {
  id: string
  label: string
  sublabel: string
  tone: string // 'indigo' | 'emerald' | 'amber' | 'rose' | 'sky' | 'slate'
  status: string // 'active' | 'problem' | 'solved' | 'new' | 'core'
  trigger_word?: string
  reveal_at?: number | null
}

export interface CinemaAct {
  index: number
  kind: CinemaActKind
  title: string
  narration_es: string
  estimated_sec: number
  visual_mode: CinemaVisualMode
  headline: string
  kicker?: string
  accent_words?: string[]
  previous_echo?: string
  nodes: CinemaVisualNode[]
  flow_label: string
  code_before?: string | null
  code_after?: string | null
  pills: string[]
  audio_url?: string | null
}

export interface NodeCinemaReelResponse {
  course_id: string
  node_id: string
  title: string
  acts: CinemaAct[]
  provider: string
  updated_at: string
}

export interface CinemaReelStreamProgress {
  stage: 'analyzing' | 'scripting' | 'synthesizing_audio' | 'done' | 'error'
  pct: number
  label: string
}

export const PASS_SCORE = 7.0
export const MAX_MASTERY = 3
export const COOLDOWN_MS: Record<CooldownMode, number> = {
  semester: 7 * 24 * 60 * 60 * 1000,
  urgency: 30 * 1000,
}

export const inCooldown = (p: NodeProgress, now = Date.now()): boolean =>
  p.next_review_at !== null && new Date(p.next_review_at).getTime() > now

/** GET /api/v1/courses/{course_id}/tree -> nodos + node_progress. null si el ramo no tiene Pack. */
export async function getTree(courseId: string): Promise<CourseTree | null> {
  const res = await apiFetch(`/api/v1/courses/${encodeURIComponent(courseId)}/tree`)
  if (res.status === 404) return null
  if (!res.ok) throw new Error(`${res.status} ${res.statusText}`)
  return (await res.json()) as CourseTree
}

/** POST /api/v1/courses/{course_id}/reset-progress */
export async function resetProgress(courseId: string): Promise<void> {
  await api<{ course_id: string; reset: boolean }>(
    `/api/v1/courses/${encodeURIComponent(courseId)}/reset-progress`,
    { method: 'POST' },
  )
}

/** POST /api/v1/study/{course_id}/{node_id}/evaluate */
export async function evaluate(
  courseId: string,
  nodeId: string,
  req: EvaluateRequest,
): Promise<EvaluateResponse> {
  return api<EvaluateResponse>(
    `/api/v1/study/${encodeURIComponent(courseId)}/${encodeURIComponent(nodeId)}/evaluate`,
    {
      method: 'POST',
      body: JSON.stringify(req),
    },
  )
}

/** POST /api/v1/study/{course_id}/{node_id}/regenerate-story */
export async function regenerateStory(
  courseId: string,
  nodeId: string,
): Promise<RegenerateStoryResponse> {
  return api<RegenerateStoryResponse>(
    `/api/v1/study/${encodeURIComponent(courseId)}/${encodeURIComponent(nodeId)}/regenerate-story`,
    { method: 'POST' },
  )
}

/** POST /api/v1/study/{course_id}/{node_id}/regenerate-questions */
export async function regenerateQuestions(
  courseId: string,
  nodeId: string,
): Promise<RegenerateQuestionsResponse> {
  return api<RegenerateQuestionsResponse>(
    `/api/v1/study/${encodeURIComponent(courseId)}/${encodeURIComponent(nodeId)}/regenerate-questions`,
    { method: 'POST' },
  )
}

export interface TtsSentenceTiming {
  text: string
  start: number
  end: number
}

export interface TtsWordTiming {
  text: string
  start: number
  end: number
}

export interface TtsTimingsResponse {
  course_id: string
  node_id: string
  sentences?: TtsSentenceTiming[]
  words?: TtsWordTiming[]
  timings?: TtsSentenceTiming[]
}

export interface TtsTimingsData {
  sentences: TtsSentenceTiming[]
  words: TtsWordTiming[]
}

/** POST /api/v1/study/{course_id}/{node_id}/tts -> Blob MP3 */
export async function fetchNodeTtsBlob(
  courseId: string,
  nodeId: string,
  signal?: AbortSignal,
): Promise<Blob> {
  const res = await apiFetch(
    `/api/v1/study/${encodeURIComponent(courseId)}/${encodeURIComponent(nodeId)}/tts`,
    { method: 'POST', signal },
  )
  if (!res.ok) throw new Error(`${res.status} ${res.statusText}`)
  return res.blob()
}

/** POST /api/v1/study/{course_id}/tts-phrase -> Blob MP3 */
export async function fetchPhraseTtsBlob(
  courseId: string,
  text: string,
  lang: TtsLang = 'en',
  accent: TtsAccent = 'us',
  signal?: AbortSignal,
  voiceRole: TtsVoiceRole = 'default',
): Promise<Blob> {
  const res = await apiFetch(
    `/api/v1/study/${encodeURIComponent(courseId)}/tts-phrase`,
    {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ text, lang, accent, voice_role: voiceRole }),
      signal,
    },
  )
  if (!res.ok) throw new Error(`${res.status} ${res.statusText}`)
  return res.blob()
}

/** POST /api/v1/study/stt -> transcripción de audio con Groq Whisper (503 si falta GROQ_API_KEY). */
export async function transcribeStudyAudio(
  blob: Blob,
  opts?: {
    language?: string
    promptHint?: string
    filename?: string
    signal?: AbortSignal
  },
): Promise<StudySttResponse> {
  const inferredName = blob.type.includes('ogg')
    ? 'speech.ogg'
    : blob.type.includes('mp4')
      ? 'speech.mp4'
      : 'speech.webm'
  const filename = opts?.filename || inferredName
  const form = new FormData()
  form.append('file', blob, filename)
  form.append('language', opts?.language ?? 'en')
  form.append('prompt_hint', opts?.promptHint ?? '')

  const res = await apiFetch('/api/v1/study/stt', {
    method: 'POST',
    body: form,
    signal: opts?.signal,
    isAiAction: true,
  })
  if (!res.ok) {
    let detail = `${res.status} ${res.statusText}`
    try {
      const data = (await res.json()) as { detail?: string }
      if (typeof data?.detail === 'string' && data.detail.trim()) {
        detail = data.detail.trim()
      }
    } catch {
      // Ignorar si no es JSON
    }
    throw new SttApiError(detail, res.status)
  }
  return (await res.json()) as StudySttResponse
}

/** GET /api/v1/study/{course_id}/{node_id}/tts-timings */
export async function fetchNodeTtsTimingsData(
  courseId: string,
  nodeId: string,
  signal?: AbortSignal,
): Promise<TtsTimingsData> {
  try {
    const res = await api<TtsTimingsResponse>(
      `/api/v1/study/${encodeURIComponent(courseId)}/${encodeURIComponent(nodeId)}/tts-timings`,
      { signal },
    )
    const sentences = Array.isArray(res.sentences)
      ? res.sentences
      : Array.isArray(res.timings)
        ? res.timings
        : []
    const words = Array.isArray(res.words) ? res.words : []
    return { sentences, words }
  } catch (err) {
    if (signal?.aborted) throw err
    return { sentences: [], words: [] }
  }
}

/** GET /api/v1/courses/{course_id}/exam-route -> ruta guardada o null si no existe. */
export async function getExamRoute(courseId: string): Promise<ExamRouteResponse | null> {
  const res = await apiFetch(`/api/v1/courses/${encodeURIComponent(courseId)}/exam-route`)
  if (res.status === 404) return null
  if (!res.ok) throw new Error(`${res.status} ${res.statusText}`)
  return (await res.json()) as ExamRouteResponse
}

/** POST /api/v1/courses/{course_id}/exam-route -> genera y guarda ruta de examen IA. */
export async function generateExamRoute(
  courseId: string,
  req: ExamRouteRequest,
): Promise<ExamRouteResponse> {
  return api<ExamRouteResponse>(`/api/v1/courses/${encodeURIComponent(courseId)}/exam-route`, {
    method: 'POST',
    body: JSON.stringify(req),
  })
}

/** POST /api/v1/courses/{course_id}/exam-route/day-check -> genera control integrador del dia. */
export async function generateDayCheck(
  courseId: string,
  req: DayCheckRequest,
): Promise<DayCheckResponse> {
  return api<DayCheckResponse>(
    `/api/v1/courses/${encodeURIComponent(courseId)}/exam-route/day-check`,
    {
      method: 'POST',
      body: JSON.stringify(req),
    },
  )
}

/** POST /api/v1/courses/{course_id}/exam-route/day-check/evaluate -> evalua control integrador del dia. */
export async function evaluateDayCheck(
  courseId: string,
  req: DayCheckEvalRequest,
): Promise<DayCheckEvalResponse> {
  return api<DayCheckEvalResponse>(
    `/api/v1/courses/${encodeURIComponent(courseId)}/exam-route/day-check/evaluate`,
    {
      method: 'POST',
      body: JSON.stringify(req),
    },
  )
}

export async function fetchNodeTtsTimings(
  courseId: string,
  nodeId: string,
): Promise<TtsSentenceTiming[]> {
  const data = await fetchNodeTtsTimingsData(courseId, nodeId)
  return data.sentences
}

/** GET /api/v1/chat/{course_id} */
export async function getChatHistory(courseId: string): Promise<ChatMessage[]> {
  return api<ChatMessage[]>(`/api/v1/chat/${encodeURIComponent(courseId)}`)
}

/** POST /api/v1/chat/{course_id} */
export async function sendChatMessage(
  courseId: string,
  message: string,
  nodeId?: string | null,
): Promise<ChatResponse> {
  return api<ChatResponse>(`/api/v1/chat/${encodeURIComponent(courseId)}`, {
    method: 'POST',
    body: JSON.stringify({ message, node_id: nodeId ?? null }),
  })
}

/** DELETE /api/v1/chat/{course_id} */
export async function clearChatHistory(courseId: string): Promise<void> {
  await api<{ course_id: string; deleted: number }>(
    `/api/v1/chat/${encodeURIComponent(courseId)}`,
    { method: 'DELETE' },
  )
}

/** POST /api/v1/study/{course_id}/{node_id}/language-chat */
export async function sendLanguagePracticeChat(
  courseId: string,
  nodeId: string,
  req: LanguageChatRequest,
  signal?: AbortSignal,
): Promise<LanguageChatResponse> {
  return api<LanguageChatResponse>(
    `/api/v1/study/${encodeURIComponent(courseId)}/${encodeURIComponent(nodeId)}/language-chat`,
    {
      method: 'POST',
      body: JSON.stringify(req),
      signal,
    },
  )
}

/** GET /api/v1/study/{course_id}/{node_id}/storyboard -> storyboard guardado o null si 404. */
export async function getNodeStoryboard(
  courseId: string,
  nodeId: string,
  signal?: AbortSignal,
): Promise<NodeStoryboardResponse | null> {
  const res = await apiFetch(
    `/api/v1/study/${encodeURIComponent(courseId)}/${encodeURIComponent(nodeId)}/storyboard`,
    { signal },
  )
  if (res.status === 404) return null
  if (!res.ok) throw new Error(`${res.status} ${res.statusText}`)
  return (await res.json()) as NodeStoryboardResponse
}

/** POST /api/v1/study/{course_id}/{node_id}/storyboard?force=... */
export async function generateNodeStoryboard(
  courseId: string,
  nodeId: string,
  force = false,
  signal?: AbortSignal,
): Promise<NodeStoryboardResponse> {
  return api<NodeStoryboardResponse>(
    `/api/v1/study/${encodeURIComponent(courseId)}/${encodeURIComponent(nodeId)}/storyboard?force=${force ? 'true' : 'false'}`,
    { method: 'POST', signal },
  )
}

function isAbortError(err: unknown, signal?: AbortSignal): boolean {
  if (signal?.aborted) return true
  return err instanceof DOMException && err.name === 'AbortError'
}

/** GET /api/v1/study/{course_id}/{node_id}/storyboard/stream?force=... (SSE con fallback POST). */
export async function streamNodeStoryboard(
  courseId: string,
  nodeId: string,
  opts?: {
    force?: boolean
    onProgress?: (p: StoryboardStreamProgress) => void
    signal?: AbortSignal
  },
): Promise<NodeStoryboardResponse> {
  const force = Boolean(opts?.force)
  const onProgress = opts?.onProgress
  const signal = opts?.signal

  const parseSseDataLine = (rawLine: string): NodeStoryboardResponse | null => {
    const trimmed = rawLine.trim()
    if (!trimmed.startsWith('data:')) return null
    const jsonStr = trimmed.slice(5).trim()
    if (!jsonStr) return null
    const payload = JSON.parse(jsonStr) as {
      stage?: StoryboardStreamProgress['stage']
      pct?: number
      label?: string
      detail?: string
      storyboard?: NodeStoryboardResponse
    }
    if (payload.stage && typeof payload.pct === 'number') {
      onProgress?.({
        stage: payload.stage,
        pct: payload.pct,
        label: payload.label ?? '',
      })
    }
    if (payload.stage === 'error') {
      throw new Error(payload.label || payload.detail || 'Error en stream de storyboard')
    }
    if (payload.stage === 'done' && payload.storyboard) {
      return payload.storyboard
    }
    return null
  }

  try {
    const res = await apiFetch(
      `/api/v1/study/${encodeURIComponent(courseId)}/${encodeURIComponent(nodeId)}/storyboard/stream?force=${force ? 'true' : 'false'}`,
      {
        headers: { Accept: 'text/event-stream' },
        signal,
      },
    )
    if (!res.ok || !res.body) {
      throw new Error(`${res.status} ${res.statusText}`)
    }

    const reader = res.body.getReader()
    const decoder = new TextDecoder()
    let buffer = ''

    while (true) {
      const { value, done } = await reader.read()
      if (done) break
      buffer += decoder.decode(value, { stream: true })
      const lines = buffer.split('\n')
      buffer = lines.pop() ?? ''
      for (const line of lines) {
        const result = parseSseDataLine(line)
        if (result) {
          notifyQuotaRefresh()
          return result
        }
      }
    }

    buffer += decoder.decode()
    if (buffer.trim()) {
      for (const line of buffer.split('\n')) {
        const result = parseSseDataLine(line)
        if (result) {
          notifyQuotaRefresh()
          return result
        }
      }
    }

    throw new Error('Stream finalizado sin storyboard')
  } catch (err) {
    if (
      isAbortError(err, signal) ||
      err instanceof CloudLimitError ||
      err instanceof AuthRequiredError
    ) {
      throw err
    }
    onProgress?.({
      stage: 'generating',
      pct: 52,
      label: 'Construyendo pasos y estado en memoria...',
    })
    const storyboard = await generateNodeStoryboard(courseId, nodeId, force, signal)
    onProgress?.({
      stage: 'done',
      pct: 100,
      label: 'Animación lista',
    })
    return storyboard
  }
}

/** GET /api/v1/study/{course_id}/{node_id}/cinema-reel -> reel guardado o null si 404. */
export async function getNodeCinemaReel(
  courseId: string,
  nodeId: string,
  signal?: AbortSignal,
): Promise<NodeCinemaReelResponse | null> {
  const res = await apiFetch(
    `/api/v1/study/${encodeURIComponent(courseId)}/${encodeURIComponent(nodeId)}/cinema-reel`,
    { signal },
  )
  if (res.status === 404) return null
  if (!res.ok) throw new Error(`${res.status} ${res.statusText}`)
  return (await res.json()) as NodeCinemaReelResponse
}

/** POST /api/v1/study/{course_id}/{node_id}/cinema-reel?force=... */
export async function generateNodeCinemaReel(
  courseId: string,
  nodeId: string,
  force = false,
  signal?: AbortSignal,
): Promise<NodeCinemaReelResponse> {
  return api<NodeCinemaReelResponse>(
    `/api/v1/study/${encodeURIComponent(courseId)}/${encodeURIComponent(nodeId)}/cinema-reel?force=${force ? 'true' : 'false'}`,
    { method: 'POST', signal },
  )
}

/** GET /api/v1/study/{course_id}/{node_id}/cinema-reel/stream?force=... (SSE con fallback POST). */
export async function streamNodeCinemaReel(
  courseId: string,
  nodeId: string,
  opts?: {
    force?: boolean
    signal?: AbortSignal
    onProgress?: (p: CinemaReelStreamProgress) => void
  },
): Promise<NodeCinemaReelResponse> {
  const force = Boolean(opts?.force)
  const onProgress = opts?.onProgress
  const signal = opts?.signal

  const parseSseDataLine = (rawLine: string): NodeCinemaReelResponse | null => {
    const trimmed = rawLine.trim()
    if (!trimmed.startsWith('data:')) return null
    const jsonStr = trimmed.slice(5).trim()
    if (!jsonStr) return null
    const payload = JSON.parse(jsonStr) as {
      stage?: CinemaReelStreamProgress['stage']
      pct?: number
      label?: string
      detail?: string
      reel?: NodeCinemaReelResponse
    }
    if (payload.stage && typeof payload.pct === 'number') {
      onProgress?.({
        stage: payload.stage,
        pct: payload.pct,
        label: payload.label ?? '',
      })
    }
    if (payload.stage === 'error') {
      throw new Error(payload.label || payload.detail || 'Error en stream de Modo Cine')
    }
    if (payload.stage === 'done' && payload.reel) {
      return payload.reel
    }
    return null
  }

  try {
    const res = await apiFetch(
      `/api/v1/study/${encodeURIComponent(courseId)}/${encodeURIComponent(nodeId)}/cinema-reel/stream?force=${force ? 'true' : 'false'}`,
      {
        headers: { Accept: 'text/event-stream' },
        signal,
      },
    )
    if (!res.ok || !res.body) {
      throw new Error(`${res.status} ${res.statusText}`)
    }

    const reader = res.body.getReader()
    const decoder = new TextDecoder()
    let buffer = ''

    while (true) {
      const { value, done } = await reader.read()
      if (done) break
      buffer += decoder.decode(value, { stream: true })
      const lines = buffer.split('\n')
      buffer = lines.pop() ?? ''
      for (const line of lines) {
        const result = parseSseDataLine(line)
        if (result) {
          notifyQuotaRefresh()
          return result
        }
      }
    }

    buffer += decoder.decode()
    if (buffer.trim()) {
      for (const line of buffer.split('\n')) {
        const result = parseSseDataLine(line)
        if (result) {
          notifyQuotaRefresh()
          return result
        }
      }
    }

    throw new Error('Stream finalizado sin Cinema Reel')
  } catch (err) {
    if (
      isAbortError(err, signal) ||
      err instanceof CloudLimitError ||
      err instanceof AuthRequiredError
    ) {
      throw err
    }
    onProgress?.({
      stage: 'scripting',
      pct: 55,
      label: 'Escribiendo guion y sintetizando narración...',
    })
    const reel = await generateNodeCinemaReel(courseId, nodeId, force, signal)
    onProgress?.({
      stage: 'done',
      pct: 100,
      label: 'Mini-video listo',
    })
    return reel
  }
}

/** Nota 1.0..10.0 proporcional a puntos cubiertos (promedio simple sobre todos los puntos). */
export function scoreFromFeedback(feedback: { covered: boolean }[]): number {
  if (feedback.length === 0) return 1
  const ratio = feedback.filter((f) => f.covered).length / feedback.length
  return Math.round((1 + 9 * ratio) * 10) / 10
}

// ---------------- Pre-evaluador local de apoyo en UI (v0.1) ----------------

const norm = (s: string) =>
  s
    .toLowerCase()
    .normalize('NFD')
    .replace(/[\u0300-\u036f]/g, '')

const STOP = new Set(
  (
    'identifica explica menciona distingue relaciona justifica define describe ejemplo valido ' +
    'para como este esta esto sobre entre desde cada tiene tambien porque cual cuales ' +
    'que los las una uno unos unas del con por sus ser son sin mas muy'
  ).split(' '),
)

function keywords(point: string): { stems: string[]; acronyms: string[] } {
  const acronyms = (point.match(/\b[A-Z][A-Z0-9-]{1,}\b/g) ?? []).map(norm)
  const stems = norm(point)
    .split(/[^a-z0-9]+/)
    .filter((w) => w.length >= 4 && !STOP.has(w))
    .map((w) => w.slice(0, 5))
  return { stems: [...new Set(stems)], acronyms }
}

export function previewGrade(node: PackNode, answers: Record<string, string>): PointFeedback[] {
  return node.eval_prompts.flatMap((q) => {
    const text = norm(answers[q.id] ?? '')
    const words = text.split(/[^a-z0-9]+/)
    return q.rubric_points.map((point, point_index) => {
      const { stems, acronyms } = keywords(point)
      const hasAcr = acronyms.every((a) => words.includes(a))
      const hit = stems.filter((s) => words.some((w) => w.startsWith(s))).length
      const ok = text.length > 0 && hasAcr && (stems.length === 0 || hit / stems.length >= 0.5)
      return { prompt_id: q.id, point_index, point, covered: ok }
    })
  })
}
