# Guía de Despliegue — Brotal Cloud (Producción y Beta Cerrada)

Despliegue paso a paso del stack MVP de **Brotal Cloud** (~`$5–$7 USD/mes` de base fija) manteniendo intacto `APP_MODE=local` (`./brotal`, `$0`, sin cuentas).

| Capa | Servicio recomendado | Plan inicial | Costo base |
| :--- | :--- | :--- | :--- |
| **Frontend SPA** | Cloudflare Pages | Free | `$0` |
| **Base de datos + Auth** | Supabase (PostgreSQL + Auth) | Free (50.000 MAU) | `$0` |
| **Caché global TTS** | Cloudflare R2 (`egress $0`) | Free (10 GB) | `$0` |
| **Backend API (FastAPI)** | Railway o Fly.io (`Dockerfile`) | 512 MB–1 GB sin *cold starts* | `~$5–$7/mes` |
| **Pagos Chile (Pase 30d)** | Mercado Pago Checkout Pro | Comisión por transacción | `$0` fijo |

---

## 1. Base de Datos y Autenticación en Supabase (`$0`)

1. Crea un proyecto nuevo en [Supabase](https://supabase.com) en región **`sa-east-1` (São Paulo)** para baja latencia en Chile/LatAm.
2. En **Authentication → Providers**:
   - Activa **Google OAuth** (recomendado para estudiantes) y opcionalmente **Email / Magic Link**.
   - En **Authentication → URL Configuration**:
     - **Site URL:** `https://app.brotal.cl`
     - **Redirect URLs:** agrega `https://app.brotal.cl/**` (y `http://localhost:5173/**` si pruebas staging local).
3. Copia tus credenciales desde **Project Settings**:
   - **Database → Connection string (Transaction/Session Pooler):** guárdala como `DATABASE_URL` con `?sslmode=require`.
   - **API:** `SUPABASE_URL`, `SUPABASE_ANON_KEY` (para el frontend) y `SUPABASE_JWKS_URL` (`https://<project-ref>.supabase.co/auth/v1/.well-known/jwks.json`). Si tu proyecto firma con HS256, copia también **JWT Secret** (`SUPABASE_JWT_SECRET`).
4. **Esquema inicial:**
   - Al arrancar el backend en `APP_MODE=cloud`, `init_db()` aplica `backend/app/db/schema_postgres.sql` de forma idempotente (con `pg_advisory_xact_lock` seguro entre múltiples workers).
   - Opcionalmente puedes ejecutar `backend/app/db/schema_postgres.sql` directo en **Supabase SQL Editor** antes del primer deploy.
5. **Endurecimiento recomendado:** el frontend nunca escribe tablas directamente en Supabase (solo obtiene JWT de Auth y habla con FastAPI). Mantén RLS activo o sin políticas públicas `anon` en las tablas de aplicación.

---

## 2. Caché de Audio TTS en Cloudflare R2 (`$0`)

1. En **Cloudflare Dashboard → R2 Object Storage**, crea el bucket **`brotal-tts-cache`**.
2. Crea un **R2 API Token** con permiso **Object Read & Write** acotado únicamente al bucket `brotal-tts-cache`.
3. Guarda las variables para el backend:
   - `R2_ENDPOINT=https://<account-id>.r2.cloudflarestorage.com`
   - `R2_BUCKET=brotal-tts-cache`
   - `R2_ACCESS_KEY_ID=...`
   - `R2_SECRET_ACCESS_KEY=...`
   - `R2_REGION=auto`
   - *(Opcional)* `R2_PUBLIC_URL=https://tts.brotal.cl` si conectas un dominio público al bucket.

Los audios se almacenan deduplicados por clave `tts/{sha256(voice+texto)}.mp3`, evitando llamadas repetidas a `edge-tts` entre estudiantes.

---

## 3. Backend FastAPI en Railway o Fly.io (`~$5–$7/mes`)

El repositorio incluye un [`Dockerfile`](../Dockerfile) multi-stage en la raíz (`python:3.12-slim`, `pip install ".[cloud]"`, usuario no-root `brotal`, `uvicorn` con `WEB_CONCURRENCY=2` y `HEALTHCHECK` en `/health`).

Usa [`.env.cloud.example`](../.env.cloud.example) como plantilla de variables de entorno obligatorias:
`APP_MODE=cloud`, `DATABASE_URL`, `CORS_ORIGINS`, `CLOUD_FRONTEND_URL`, `CLOUD_API_PUBLIC_URL`, `SUPABASE_JWKS_URL` (y/o `SUPABASE_JWT_SECRET`), `GROQ_API_KEY`, `GEMINI_API_KEY`, `CLOUD_DAILY_BUDGET_USD`, `R2_*`, `MP_ACCESS_TOKEN`, `MP_WEBHOOK_SECRET`.

### Opción A — Railway
1. Crea un servicio nuevo desde el repositorio GitHub (`brotal-core`). Railway detecta el `Dockerfile` automáticamente.
2. Carga todas las variables desde `.env.cloud.example` en **Variables**.
3. En **Settings → Deploy**:
   - **Healthcheck Path:** `/health`
   - **Start Command:** dejar vacío (usa el `CMD` del `Dockerfile` que respeta `$PORT` y `$WEB_CONCURRENCY`).
4. Conecta tu dominio personalizado (ej. `api.brotal.cl`).

### Opción B — Fly.io
```bash
# 1. Inicializar app sin desplegar aun (elige region scl o gru)
fly launch --no-deploy --dockerfile Dockerfile --region scl

# 2. Cargar secretos de produccion (completa tus valores reales)
fly secrets set \
  APP_MODE=cloud \
  WEB_CONCURRENCY=2 \
  CORS_ORIGINS="https://app.brotal.cl" \
  CLOUD_FRONTEND_URL="https://app.brotal.cl" \
  CLOUD_API_PUBLIC_URL="https://api.brotal.cl" \
  DATABASE_URL="postgresql://..." \
  SUPABASE_URL="https://<ref>.supabase.co" \
  SUPABASE_JWKS_URL="https://<ref>.supabase.co/auth/v1/.well-known/jwks.json" \
  GROQ_API_KEY="..." \
  GEMINI_API_KEY="..." \
  CLOUD_DAILY_BUDGET_USD="1.50" \
  R2_ENDPOINT="https://<account-id>.r2.cloudflarestorage.com" \
  R2_BUCKET="brotal-tts-cache" \
  R2_ACCESS_KEY_ID="..." \
  R2_SECRET_ACCESS_KEY="..." \
  MP_ACCESS_TOKEN="..." \
  MP_WEBHOOK_SECRET="..."

# 3. Desplegar (configura min_machines_running = 1 y 512 MB - 1 GB RAM para evitar cold starts)
fly deploy
```

### Verificación rápida del Backend
```bash
curl -fsS https://api.brotal.cl/health
# Esperado: {"status":"ok","version":"1.6.1"}

curl -fsS https://api.brotal.cl/api/v1/capabilities
# Esperado: {"mode":"cloud","auth_required":true,"byok_enabled":false,"ollama_enabled":false,"updater_enabled":false,"quota_enabled":true,"version":"1.6.1"}
```

---

## 4. Frontend en Cloudflare Pages (`$0`)

1. En **Cloudflare Dashboard → Workers & Pages → Create → Pages → Connect to Git**, selecciona `brotal-core`.
2. Configuración de build:
   - **Root directory:** `frontend`
   - **Build command:** `npm run build`
   - **Build output directory:** `dist`
3. Variables de entorno de build (Production):
   - `VITE_API_BASE_URL=https://api.brotal.cl`
   - `VITE_SUPABASE_URL=https://<project-ref>.supabase.co`
   - `VITE_SUPABASE_ANON_KEY=<tu-anon-key>`
   - `VITE_SUPPORT_URL=https://github.com/brotal-study/brotal-core/issues` *(o tu canal de soporte beta)*
4. Conecta el dominio `app.brotal.cl` y verifica que coincida exactamente con `CORS_ORIGINS`, `CLOUD_FRONTEND_URL` y las Redirect URLs de Supabase Auth.

---

## 5. Pagos: Activación Manual (Día 1) y Mercado Pago Checkout Pro

### Activación manual instantánea (beta / becas / transferencias)
Desde el contenedor desplegado (o con `DATABASE_URL` y `APP_MODE=cloud` en local):

```bash
# Railway:
railway run python backend/scripts/grant_plus.py --email estudiante@uni.cl --days 30 --reason manual

# Fly.io:
fly ssh console -C "python /app/backend/scripts/grant_plus.py --email estudiante@uni.cl --days 30 --reason manual"

# Con clave externa idempotente y monto auditado (ej. transferencia bancaria):
python backend/scripts/grant_plus.py \
  --email estudiante@uni.cl \
  --days 30 \
  --reason transfer_cl \
  --amount-clp 5990 \
  --external-id transfer:2026-12-26:001
```

### Webhook automático de Mercado Pago Checkout Pro
1. En [Mercado Pago Developers](https://www.mercadopago.cl/developers/panel), crea una aplicación de **Checkout Pro**.
2. Copia tu **Access Token** de producción a `MP_ACCESS_TOKEN`.
3. En **Webhooks**:
   - **URL de producción:** `https://api.brotal.cl/api/v1/webhooks/mercadopago`
   - **Eventos:** activa **`Pagos` (`payment`)**.
   - Copia la **clave secreta** generada a `MP_WEBHOOK_SECRET`.
4. El endpoint verifica siempre la firma HMAC (`x-signature` + `x-request-id`), consulta el estado real `approved` directo a `GET /v1/payments/{id}` y acredita los 30 días de forma idempotente vía `billing_events (external_id UNIQUE)`.
5. **Extensión futura (Polar.sh / suscripciones):** solo requiere agregar un nuevo `BillingProvider` en `backend/app/cloud/billing.py` que invoque `grant_plus_days(...)`; la tabla `users` (`plan`, `plan_expires_at`, `plan_source`) no cambia.

---

## 6. Checklist de Beta Cerrada (20–30 Estudiantes · 7 Días)

### Antes de invitar a los 20–30 estudiantes
- [ ] `GET /health` y `GET /api/v1/capabilities` responden HTTP 200 con `mode: "cloud"`.
- [ ] Login con Google OAuth / Magic Link en `https://app.brotal.cl` crea registro limpio en `users` y `user_profile`.
- [ ] Subida de apuntes (`POST /api/v1/courses/ingest-local`) devuelve `202 Accepted` y completa vía `GET /api/v1/jobs/{id}` sin timeouts.
- [ ] Audio TTS guarda objetos en Cloudflare R2 (`tts/*.mp3`) y la segunda reproducción marca *cache hit*.
- [ ] `CLOUD_DAILY_BUDGET_USD` fijado conservadoramente (ej. `1.50`–`3.00` USD/día durante la beta).
- [ ] Al menos 1 prueba real de activación manual (`grant_plus.py`) y 1 prueba de checkout/webhook (o sandbox) confirmando que `GET /api/v1/quota` sube al instante a `plan: "plus"` y que al vencer vuelve a `free` sin perder cursos ni progreso.
- [ ] Confirmado que `APP_MODE=local` (`./brotal --check`) sigue 100% libre y funcional sin login ni cuotas.

### Durante los 7 días de beta
- [ ] Revisar diariamente alertas de `503 SERVICE_BUDGET_PAUSED` y `429 QUOTA_EXCEEDED`.
- [ ] Validar que las evaluaciones deterministas (`math_verifier`, `word_order`, `categorize`) y lecturas de packs no descuentan cuota (`quota_units = 0`).
- [ ] Recolectar feedback cualitativo: ¿alcanzaron 100 u/semana para estudio normal? ¿Qué acción consumió más rápido la cuota?

### Consultas SQL para calibrar costos reales desde `usage_events` (PostgreSQL)

#### A. Costo promedio semanal real por estudiante activo y tasa de caché
```sql
WITH weekly_per_user AS (
  SELECT
    DATE_TRUNC('week', created_at AT TIME ZONE 'America/Santiago')::date AS week_start,
    plan,
    user_id,
    COUNT(*) AS total_events,
    SUM(quota_units) AS total_units,
    SUM(input_tokens) AS total_input_tokens,
    SUM(output_tokens) AS total_output_tokens,
    SUM(cost_microusd) / 1000000.0 AS cost_usd,
    SUM(CASE WHEN cache_hit = 1 THEN 1 ELSE 0 END)::numeric / NULLIF(COUNT(*), 0) AS cache_hit_rate
  FROM usage_events
  WHERE created_at >= NOW() - INTERVAL '30 days'
  GROUP BY 1, 2, 3
)
SELECT
  week_start,
  plan,
  COUNT(DISTINCT user_id) AS active_users,
  ROUND(AVG(total_units)::numeric, 1) AS avg_units_per_user,
  ROUND(AVG(cost_usd)::numeric, 4) AS avg_cost_usd_per_user,
  ROUND(PERCENTILE_CONT(0.95) WITHIN GROUP (ORDER BY cost_usd)::numeric, 4) AS p95_cost_usd_per_user,
  ROUND(SUM(cost_usd)::numeric, 4) AS total_week_cost_usd,
  ROUND(AVG(cache_hit_rate) * 100, 1) AS avg_cache_hit_pct
FROM weekly_per_user
GROUP BY 1, 2
ORDER BY week_start DESC, plan;
```

#### B. Costo real por tipo de acción y modelo (para calibrar pesos `ACTION_QUOTA_COSTS`)
```sql
SELECT
  action,
  provider,
  model,
  COUNT(*) AS events,
  SUM(CASE WHEN cache_hit = 1 THEN 1 ELSE 0 END) AS cache_hits,
  SUM(quota_units) AS total_units,
  ROUND((SUM(cost_microusd) / 1000000.0)::numeric, 4) AS total_cost_usd,
  ROUND((AVG(cost_microusd) / 1000000.0)::numeric, 6) AS avg_cost_usd_per_event
FROM usage_events
WHERE created_at >= NOW() - INTERVAL '14 days'
GROUP BY 1, 2, 3
ORDER BY total_cost_usd DESC;
```

#### C. Gasto diario del tier Free vs. techo `CLOUD_DAILY_BUDGET_USD`
```sql
SELECT
  usage_date,
  COUNT(DISTINCT user_id) AS free_active_users,
  SUM(quota_units) AS free_units,
  SUM(CASE WHEN degraded = 1 THEN 1 ELSE 0 END) AS degraded_events,
  ROUND((SUM(cost_microusd) / 1000000.0)::numeric, 4) AS free_cost_usd
FROM usage_events
WHERE plan = 'free'
  AND created_at >= NOW() - INTERVAL '14 days'
GROUP BY 1
ORDER BY usage_date DESC;
```

#### D. Auditoría de activaciones y recaudación (`billing_events`)
```sql
SELECT
  provider,
  kind,
  COUNT(*) AS events,
  SUM(days_granted) AS total_days_granted,
  SUM(amount_clp) AS total_clp
FROM billing_events
GROUP BY 1, 2
ORDER BY total_clp DESC, events DESC;
```
