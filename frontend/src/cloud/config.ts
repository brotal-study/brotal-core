// Configuracion desacoplada de entorno Cloud/Local y formateo humano de fechas de cuota.

export const GITHUB_REPO_URL = 'https://github.com/brotal-study/brotal-core'

export const API_BASE_URL = (import.meta.env.VITE_API_BASE_URL ?? '').trim().replace(/\/+$/, '')
export const SUPABASE_URL = (import.meta.env.VITE_SUPABASE_URL ?? '').trim()
export const SUPABASE_ANON_KEY = (import.meta.env.VITE_SUPABASE_ANON_KEY ?? '').trim()
export const PLUS_CHECKOUT_URL = (import.meta.env.VITE_PLUS_CHECKOUT_URL ?? '').trim()
export const PLUS_EXAM_PASS_URL = (import.meta.env.VITE_PLUS_EXAM_PASS_URL ?? '').trim()
export const SUPPORT_URL = (import.meta.env.VITE_SUPPORT_URL ?? GITHUB_REPO_URL).trim() || GITHUB_REPO_URL

export function isSupabaseConfigured(): boolean {
  return Boolean(SUPABASE_URL && SUPABASE_ANON_KEY)
}

export function resolveApiUrl(path: string): string {
  if (/^https?:\/\//i.test(path)) return path
  if (!API_BASE_URL) return path
  return path.startsWith('/') ? `${API_BASE_URL}${path}` : `${API_BASE_URL}/${path}`
}

const WEEKDAY_NAMES_ES = [
  'el domingo',
  'el lunes',
  'el martes',
  'el miércoles',
  'el jueves',
  'el viernes',
  'el sábado',
] as const

/**
 * Devuelve una frase corta y humana para la barra de cuota semanal.
 * Ejemplo: "el lunes".
 */
export function formatWeeklyResetDay(resetAt: string | null | undefined): string {
  if (!resetAt) return 'el lunes'
  const date = new Date(resetAt)
  if (Number.isNaN(date.getTime())) return 'el lunes'
  return WEEKDAY_NAMES_ES[date.getDay()] ?? 'el lunes'
}

/**
 * Devuelve una descripcion humana para modales (ej. "lunes 28 de dic. a las 00:00" o "mañana").
 */
export function formatResetDateTime(resetAt: string | null | undefined, isDailyPause = false): string {
  if (!resetAt) return isDailyPause ? 'mañana' : 'el próximo lunes'
  const date = new Date(resetAt)
  if (Number.isNaN(date.getTime())) return isDailyPause ? 'mañana' : 'el próximo lunes'

  try {
    const formatted = new Intl.DateTimeFormat('es-CL', {
      weekday: 'long',
      day: 'numeric',
      month: 'short',
      hour: '2-digit',
      minute: '2-digit',
      hour12: false,
    }).format(date)
    return formatted.replace(/\.+$/, '')
  } catch {
    return isDailyPause ? 'mañana' : 'el próximo lunes'
  }
}

/** Formatea una fecha de expiracion del Plan Plus (ej. "26 de ene. de 2027"). */
export function formatPlanExpiryDate(expiresAt: string | null | undefined): string | null {
  if (!expiresAt) return null
  const date = new Date(expiresAt)
  if (Number.isNaN(date.getTime())) return null
  try {
    return new Intl.DateTimeFormat('es-CL', {
      day: 'numeric',
      month: 'short',
      year: 'numeric',
    }).format(date)
  } catch {
    return null
  }
}
