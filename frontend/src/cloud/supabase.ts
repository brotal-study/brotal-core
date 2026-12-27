// Cliente aislado de Supabase Auth. Solo se carga e inicializa en modo cloud si existen
// VITE_SUPABASE_URL y VITE_SUPABASE_ANON_KEY. En modo local nunca se importa ni ejecuta.
import type { Session, SupabaseClient, User } from '@supabase/supabase-js'
import { SUPABASE_ANON_KEY, SUPABASE_URL, isSupabaseConfigured } from './config'

export interface AuthUser {
  id: string
  email: string | null
  displayName: string
  avatarUrl: string | null
}

let clientPromise: Promise<SupabaseClient | null> | null = null
let cachedSession: Session | null = null

export function extractAuthUser(user: User | null | undefined): AuthUser | null {
  if (!user?.id) return null
  const meta = (user.user_metadata ?? {}) as Record<string, unknown>
  const rawName =
    (typeof meta.full_name === 'string' && meta.full_name.trim()) ||
    (typeof meta.name === 'string' && meta.name.trim()) ||
    (typeof meta.display_name === 'string' && meta.display_name.trim()) ||
    (user.email && user.email.includes('@') ? user.email.split('@', 1)[0].trim() : '') ||
    'Estudiante'
  const avatarUrl =
    (typeof meta.avatar_url === 'string' && meta.avatar_url.trim()) ||
    (typeof meta.picture === 'string' && meta.picture.trim()) ||
    null
  return {
    id: user.id,
    email: user.email ?? null,
    displayName: rawName.slice(0, 80),
    avatarUrl,
  }
}

export async function getSupabaseClient(): Promise<SupabaseClient | null> {
  if (!isSupabaseConfigured()) return null
  if (!clientPromise) {
    clientPromise = import('@supabase/supabase-js')
      .then(({ createClient }) =>
        createClient(SUPABASE_URL, SUPABASE_ANON_KEY, {
          auth: {
            persistSession: true,
            autoRefreshToken: true,
            detectSessionInUrl: true,
          },
        }),
      )
      .catch(() => {
        clientPromise = null
        return null
      })
  }
  return clientPromise
}

export function setCachedSession(session: Session | null): void {
  cachedSession = session
}

export async function getCloudAccessToken(): Promise<string | null> {
  if (!isSupabaseConfigured()) return null
  const nowSec = Math.floor(Date.now() / 1000)
  if (
    cachedSession?.access_token &&
    typeof cachedSession.expires_at === 'number' &&
    cachedSession.expires_at > nowSec + 60
  ) {
    return cachedSession.access_token
  }
  const client = await getSupabaseClient()
  if (!client) return null
  const { data, error } = await client.auth.getSession()
  if (error) {
    cachedSession = null
    return null
  }
  cachedSession = data.session ?? null
  return cachedSession?.access_token ?? null
}

export async function initCloudAuthSession(
  onSessionChange: (user: AuthUser | null, session: Session | null) => void,
): Promise<() => void> {
  const client = await getSupabaseClient()
  if (!client) {
    cachedSession = null
    onSessionChange(null, null)
    return () => undefined
  }

  const { data } = await client.auth.getSession()
  cachedSession = data.session ?? null
  onSessionChange(extractAuthUser(cachedSession?.user), cachedSession)

  const {
    data: { subscription },
  } = client.auth.onAuthStateChange((_event, session) => {
    cachedSession = session
    onSessionChange(extractAuthUser(session?.user), session)
  })

  return () => {
    subscription.unsubscribe()
  }
}

export async function signInWithGoogle(): Promise<{ error: string | null }> {
  const client = await getSupabaseClient()
  if (!client) {
    return {
      error: 'Autenticación Cloud no configurada en este entorno.',
    }
  }
  const { error } = await client.auth.signInWithOAuth({
    provider: 'google',
    options: {
      redirectTo: window.location.origin,
    },
  })
  return { error: error ? error.message : null }
}

export async function signInWithMagicLink(email: string): Promise<{ error: string | null }> {
  const cleanEmail = email.trim()
  if (!cleanEmail) {
    return { error: 'Ingresa un correo electrónico válido.' }
  }
  const client = await getSupabaseClient()
  if (!client) {
    return {
      error: 'Autenticación Cloud no configurada en este entorno.',
    }
  }
  const { error } = await client.auth.signInWithOtp({
    email: cleanEmail,
    options: {
      emailRedirectTo: window.location.origin,
    },
  })
  return { error: error ? error.message : null }
}

export async function signOutCloud(): Promise<void> {
  cachedSession = null
  const client = await getSupabaseClient()
  if (!client) return
  await client.auth.signOut().catch(() => undefined)
}
