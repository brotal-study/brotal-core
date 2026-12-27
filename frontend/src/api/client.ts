// Cliente HTTP centralizado con soporte de capacidades, Bearer JWT en cloud,
// intercepcion 429 QUOTA_EXCEEDED / 503 SERVICE_BUDGET_PAUSED y refresco de cuota.
import { resolveApiUrl } from '../cloud/config'

export interface Capabilities {
  mode: 'local' | 'cloud'
  auth_required: boolean
  byok_enabled: boolean
  ollama_enabled: boolean
  updater_enabled: boolean
  quota_enabled: boolean
  version: string
}

export const DEFAULT_LOCAL_CAPABILITIES: Capabilities = {
  mode: 'local',
  auth_required: false,
  byok_enabled: true,
  ollama_enabled: true,
  updater_enabled: true,
  quota_enabled: false,
  version: '',
}

export type UserPlan = 'local' | 'free' | 'plus'

export interface QuotaStatus {
  unlimited_local: boolean
  plan: UserPlan
  remaining_pct: number
  reset_at: string | null
  plan_expires_at: string | null
}

export type CloudLimitCode = 'QUOTA_EXCEEDED' | 'SERVICE_BUDGET_PAUSED'

export interface CloudLimitDetail {
  code: CloudLimitCode
  status: 429 | 503
  message: string
  reset_at: string | null
  remaining_pct?: number
  action?: string
  plan?: UserPlan
  week_start_date?: string
}

export class CloudLimitError extends Error {
  status: 429 | 503
  code: CloudLimitCode
  detail: CloudLimitDetail

  constructor(detail: CloudLimitDetail) {
    super(detail.message)
    this.name = 'CloudLimitError'
    this.status = detail.status
    this.code = detail.code
    this.detail = detail
  }
}

export class AuthRequiredError extends Error {
  status = 401

  constructor(message = 'Sesión expirada o no autenticada.') {
    super(message)
    this.name = 'AuthRequiredError'
  }
}

export class ApiError extends Error {
  status: number
  detail?: unknown

  constructor(message: string, status: number, detail?: unknown) {
    super(message)
    this.name = 'ApiError'
    this.status = status
    this.detail = detail
  }
}

export interface ApiRequestInit extends RequestInit {
  skipAuth?: boolean
  isAiAction?: boolean
}

interface ClientRuntimeHooks {
  isCloudAuthEnabled: () => boolean
  isQuotaEnabled: () => boolean
  getAccessToken: () => Promise<string | null>
  onCloudLimit: (detail: CloudLimitDetail) => void
  onUnauthorized: () => void
  onQuotaRefreshNeeded: () => void
}

const hooks: ClientRuntimeHooks = {
  isCloudAuthEnabled: () => false,
  isQuotaEnabled: () => false,
  getAccessToken: async () => null,
  onCloudLimit: () => undefined,
  onUnauthorized: () => undefined,
  onQuotaRefreshNeeded: () => undefined,
}

export function registerApiClientHooks(next: Partial<ClientRuntimeHooks>): void {
  Object.assign(hooks, next)
}

export function notifyQuotaRefresh(): void {
  if (hooks.isQuotaEnabled()) {
    hooks.onQuotaRefreshNeeded()
  }
}

const AI_ACTION_POST_PATTERNS: RegExp[] = [
  /\/api\/v1\/courses\/ingest-local(?:\?|$)/,
  /\/api\/v1\/courses\/[^/]+\/exam-route(?:\/day-check(?:\/evaluate)?)?(?:\?|$)/,
  /\/api\/v1\/study\/[^/]+\/[^/]+\/(?:evaluate|regenerate-story|regenerate-questions|language-chat|storyboard|cinema-reel)(?:\?|$)/,
  /\/api\/v1\/study\/stt(?:\?|$)/,
  /\/api\/v1\/chat\/[^/]+(?:\?|$)/,
]

function isQuotaConsumingRequest(path: string, method: string, explicit?: boolean): boolean {
  if (typeof explicit === 'boolean') return explicit
  const upper = method.toUpperCase()
  if (upper !== 'POST') return false
  return AI_ACTION_POST_PATTERNS.some((re) => re.test(path))
}

function extractCloudLimitDetail(status: number, body: unknown): CloudLimitDetail | null {
  if (status !== 429 && status !== 503) return null
  if (!body || typeof body !== 'object') return null

  const root = body as Record<string, unknown>
  const candidate =
    root.detail && typeof root.detail === 'object'
      ? (root.detail as Record<string, unknown>)
      : root

  const rawCode = typeof candidate.code === 'string' ? candidate.code.trim() : ''
  if (status === 429 && rawCode === 'QUOTA_EXCEEDED') {
    const message =
      typeof candidate.message === 'string' && candidate.message.trim()
        ? candidate.message.trim()
        : 'Alcanzaste tu cuota semanal de generaciones IA. Tu contenido ya cargado y ejercicios interactivos siguen disponibles sin límite.'
    return {
      code: 'QUOTA_EXCEEDED',
      status: 429,
      message,
      reset_at: typeof candidate.reset_at === 'string' ? candidate.reset_at : null,
      remaining_pct: typeof candidate.remaining_pct === 'number' ? candidate.remaining_pct : 0,
      action: typeof candidate.action === 'string' ? candidate.action : undefined,
      plan:
        candidate.plan === 'free' || candidate.plan === 'plus' || candidate.plan === 'local'
          ? candidate.plan
          : undefined,
      week_start_date:
        typeof candidate.week_start_date === 'string' ? candidate.week_start_date : undefined,
    }
  }

  if (status === 503 && rawCode === 'SERVICE_BUDGET_PAUSED') {
    const message =
      typeof candidate.message === 'string' && candidate.message.trim()
        ? candidate.message.trim()
        : 'Las generaciones IA del plan gratuito están pausadas temporalmente por hoy. Puedes seguir estudiando tus cursos cargados y ejercicios interactivos sin límite.'
    return {
      code: 'SERVICE_BUDGET_PAUSED',
      status: 503,
      message,
      reset_at: typeof candidate.reset_at === 'string' ? candidate.reset_at : null,
      action: typeof candidate.action === 'string' ? candidate.action : undefined,
    }
  }

  return null
}

export async function readApiErrorMessage(res: Response): Promise<{ message: string; detail?: unknown }> {
  const fallback = `${res.status} ${res.statusText}`.trim()
  try {
    const text = await res.text()
    if (!text.trim()) return { message: fallback }
    try {
      const parsed = JSON.parse(text) as Record<string, unknown>
      if (typeof parsed.detail === 'string' && parsed.detail.trim()) {
        return { message: parsed.detail.trim(), detail: parsed.detail }
      }
      if (parsed.detail && typeof parsed.detail === 'object') {
        const inner = parsed.detail as Record<string, unknown>
        if (typeof inner.message === 'string' && inner.message.trim()) {
          return { message: inner.message.trim(), detail: inner }
        }
      }
      if (typeof parsed.message === 'string' && parsed.message.trim()) {
        return { message: parsed.message.trim(), detail: parsed }
      }
      return { message: fallback, detail: parsed }
    } catch {
      return { message: `${res.status} ${text.trim()}` }
    }
  } catch {
    return { message: fallback }
  }
}

export async function apiFetch(path: string, init?: ApiRequestInit): Promise<Response> {
  const { skipAuth, isAiAction, ...fetchInit } = init ?? {}
  const headers = new Headers(fetchInit.headers)

  if (!skipAuth && hooks.isCloudAuthEnabled()) {
    const token = await hooks.getAccessToken()
    if (token) {
      headers.set('Authorization', `Bearer ${token}`)
    }
  }

  const res = await fetch(resolveApiUrl(path), {
    ...fetchInit,
    headers,
  })

  if (res.status === 429 || res.status === 503) {
    let parsed: unknown = null
    try {
      parsed = await res.clone().json()
    } catch {
      parsed = null
    }
    const limitDetail = extractCloudLimitDetail(res.status, parsed)
    if (limitDetail) {
      hooks.onCloudLimit(limitDetail)
      throw new CloudLimitError(limitDetail)
    }
  }

  if (res.status === 401 && !skipAuth && hooks.isCloudAuthEnabled()) {
    hooks.onUnauthorized()
    throw new AuthRequiredError()
  }

  const method = fetchInit.method ?? 'GET'
  if (res.ok && hooks.isQuotaEnabled() && isQuotaConsumingRequest(path, method, isAiAction)) {
    hooks.onQuotaRefreshNeeded()
  }

  return res
}

export async function api<T>(path: string, init?: ApiRequestInit): Promise<T> {
  const headers = new Headers(init?.headers)
  const isFormData = typeof FormData !== 'undefined' && init?.body instanceof FormData
  if (!isFormData && !headers.has('Content-Type')) {
    headers.set('Content-Type', 'application/json')
  }

  const res = await apiFetch(path, {
    ...init,
    headers,
  })

  if (!res.ok) {
    const { message, detail } = await readApiErrorMessage(res)
    throw new ApiError(message, res.status, detail)
  }

  return (await res.json()) as T
}

export interface SystemVersionInfo {
  current_version: string
  latest_version: string | null
  update_available: boolean
  release_url: string
  release_name: string | null
  published_at: string | null
  checked_at: string | null
  cached: boolean
  install_method: 'git' | 'zip'
  platform: 'windows' | 'macos' | 'linux'
}

export const getHealth = () =>
  api<{ status: string; version: string }>('/health', { skipAuth: true })

export const getSystemVersion = () =>
  api<SystemVersionInfo>('/api/system/version', { skipAuth: true })

export const getCapabilities = () =>
  api<Capabilities>('/api/v1/capabilities', { skipAuth: true })

export const getQuota = () => api<QuotaStatus>('/api/v1/quota')

export interface BillingCheckoutResponse {
  provider: string
  kind: string
  checkout_url: string
  sandbox_url?: string | null
  external_reference: string
  preference_id?: string | null
  amount_clp: number
  days_granted: number
}

export const createBillingCheckout = (kind: 'pass_30d' = 'pass_30d') =>
  api<BillingCheckoutResponse>('/api/v1/billing/checkout', {
    method: 'POST',
    body: JSON.stringify({ kind }),
  })
