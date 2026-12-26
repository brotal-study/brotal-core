# Brotal (`v1.2-alpha`)

Motor open-source y local-first de estudio activo: convierte tus apuntes en árboles de habilidades (`0/3 -> 3/3`) con evaluación socrática a ciegas (aprobación `>= 7/10`), laboratorio de código interactivo (*Code Lab*), planificador de rutas de examen con detección de vacíos, voz neural sincronizada palabra por palabra y chat tutor transversal. Todo corre en tu propio computador, sin cuentas ni suscripciones (**costo `$0`**).

> **Versión Alpha (`v1.2`):** Modo activo actual: **Malla Ingeniería en Informática + tus propios apuntes** (PDF, PPTX, DOCX, MD o TXT). Pronto podrás crear tus propias carreras y cursos en Modo Libre.

---

## ¿No eres programador? Cómo probar Brotal en 3 pasos

No necesitas saber programar ni usar Git. Solo sigue estos 3 pasos:

### Paso 1: Comprueba o instala Python y Node.js (2 minutos)

Primero comprueba en **10 segundos** si ya los tienes instalados:
- **En Windows:** presiona la tecla Windows, escribe `cmd` y pulsa Enter.
- **En Mac:** presiona `Cmd + Espacio`, escribe `Terminal` y pulsa Enter.

Escribe estos dos comandos (uno por uno) y pulsa Enter:

```text
python --version
node -v
```

*(En Mac o Linux, si `python --version` no responde, prueba `python3 --version`.)*

Si ambos te muestran un número de versión —por ejemplo `Python 3.11+` (o `3.12`) y `v20+` (o `v22+`)—, **ya tienes todo listo y puedes saltar directo al Paso 2**.

Si falta alguno, descárgalo gratis desde su sitio oficial:
1. **Python (3.11 o superior):** [Descargar Python oficial](https://www.python.org/downloads/)
   - **MUY IMPORTANTE en Windows:** en la primera pantalla del instalador, **marca la casilla `Add python.exe to PATH`** (abajo) antes de hacer clic en *Install Now*.
2. **Node.js (versión LTS):** [Descargar Node.js LTS oficial](https://nodejs.org/)
   - Haz clic en el botón **LTS** e instala con *Siguiente -> Siguiente* hasta terminar.

### Paso 2: Descarga Brotal en ZIP (sin Git)

1. Haz clic aquí para descargar el proyecto comprimido: **[Descargar Brotal (ZIP)](https://github.com/brotal-study/brotal-core/archive/refs/heads/main.zip)** *(o desde el botón verde **Code -> Download ZIP** en GitHub)*.
2. Descomprime el archivo `.zip` en una carpeta fácil de encontrar (por ejemplo, tu Escritorio o Documentos).

### Paso 3: Abre Brotal con doble clic

Entra a la carpeta descomprimida y haz **doble clic** según tu sistema:

- **Windows:** doble clic en **`iniciar-brotal.bat`**
- **Mac / Linux:** doble clic en **`iniciar-brotal.sh`** *(si tu sistema lo abre como texto en vez de ejecutarlo, abre la Terminal, arrastra `iniciar-brotal.sh` dentro o ejecuta `bash iniciar-brotal.sh`)*

La primera vez tardará **1 a 2 minutos** mientras instala los componentes automáticamente. Al terminar, Brotal se abrirá solo en tu navegador (`http://localhost:5173`) y la pantalla de bienvenida te guiará para pegar tu clave gratuita de IA (**Gemini** o **Groq**, o usar **Ollama local**).

### ¿Cómo actualizar Brotal sin perder tu progreso ni tus claves?

Cuando exista una nueva versión, Brotal te avisará de forma discreta en la interfaz (y al abrir el lanzador). Para actualizar en **1 paso**:

1. **Cierra Brotal** si está abierto (presiona una tecla en `iniciar-brotal.bat` o `Ctrl + C` en la terminal).
2. Ejecuta el actualizador dentro de tu carpeta de Brotal:
   - **Windows:** doble clic en **`actualizar-brotal.bat`**
   - **Mac / Linux:** ejecuta **`bash actualizar-brotal.sh`** *(o doble clic en `actualizar-brotal.sh`)*
3. Vuelve a abrir `iniciar-brotal.bat` / `iniciar-brotal.sh`.

> **Tus datos y API keys siempre están a salvo:** tu progreso, árboles y apuntes (`~/.brotal/brotal.db`) y tus claves de IA (`~/.brotal/.env`) viven fuera del código. El actualizador funciona tanto en descargas **ZIP** como en clones **Git** (`git pull --ff-only`), respalda automáticamente tu base de datos y `.env` antes de actualizar en `~/.brotal/backups/` y conserva intactos tus entornos y archivos locales.

---

## Para desarrolladores

### Arranque rápido en 1 comando

```bash
./brotal           # Producción local: compila frontend si falta, levanta FastAPI en :8000 y abre el navegador
./brotal --dev     # Desarrollo: levanta FastAPI (:8000) + Vite (:5173) con hot-reload
./brotal --check   # Verificación rápida: comprueba /health, / y /api/v1/profile (HTTP 200)
./iniciar-brotal.sh # Lanzador guiado para Linux/macOS (verifica Python 3.11+ y Node 20+ y ejecuta ./brotal --dev)
```

*(En Windows también puedes usar `iniciar-brotal.bat` para levantar FastAPI `:8000` + Vite `:5173` automáticamente.)*

### Instalación manual y tests

Clona el repositorio:

```bash
git clone https://github.com/brotal-study/brotal-core.git
cd brotal-core
```

Backend (`Python 3.11+`):

```bash
cd backend
python3 -m venv .venv && source .venv/bin/activate
pip install -e ".[dev]"
uvicorn app.main:app --reload      # http://localhost:8000/health
pytest -q && ruff check app tests
```

Frontend (`Node.js 20+ LTS`):

```bash
cd frontend
npm install
npm run dev                         # http://localhost:5173
npm run build
```

Validar contratos y fixtures:

```bash
python3 scripts/validate_fixtures.py
```

### Estructura del proyecto

```text
VERSION                Versión centralizada de Brotal (leída por el backend, los lanzadores y el actualizador)
iniciar-brotal.bat     Lanzador 1-clic para Windows (verifica Python/Node, avisa si hay actualización y abre :5173)
iniciar-brotal.sh      Lanzador 1-clic / 1-comando para Linux y macOS (reutiliza ./brotal)
actualizar-brotal.bat  Actualizador seguro 1-clic para Windows (soporta ZIP y Git, preserva datos y .env)
actualizar-brotal.sh   Actualizador seguro para Linux y macOS (soporta ZIP y Git, preserva datos y .env)
brotal                 Launcher CLI en 1 comando (producción, --dev y --check)
backend/               Python 3.11+ · FastAPI · SQLite (FTS5) · Pydantic v2 · edge-tts · pypdf/pptx/docx
frontend/              Vite · React · TypeScript · Tailwind · @xyflow/react · CodeMirror · lucide-react · zustand
plugins/               Módulos opcionales (p. ej. pronounce-ipa)
fixtures/              demo_career.json (CareerManifest) y demo_pack.json (CoursePack)
scripts/               validate_fixtures.py y update_brotal.py
docs/                  Contrato técnico y notas de arquitectura
```

### Probar y contribuir

Brotal está abierto tanto a **estudiantes testers** de cualquier universidad o instituto técnico como a **desarrolladores** (incluyendo quienes programan asistidos por Claude Code, Cursor o Antigravity):

- **¿Quieres probar Brotal con tus propios ramos o reportar un bug/mejora UX?** Abre un reporte usando nuestras plantillas en [`.github/ISSUE_TEMPLATE/`](.github/ISSUE_TEMPLATE/) ([Reporte de Bug](.github/ISSUE_TEMPLATE/bug_report.md) o [Idea / Mejora](.github/ISSUE_TEMPLATE/feature_idea.md)).
- **¿Quieres aportar código o una malla (`CareerManifest`) de tu carrera?** Revisa el flujo **Issue -> Fork -> Branch -> PR** en [`CONTRIBUTING.md`](CONTRIBUTING.md).
- **¿Usas agentes de IA para programar?** Asegúrate de que tu agente lea [`CLAUDE.md`](CLAUDE.md) (y [`AGENTS.md`](AGENTS.md)) antes de tocar el repositorio.

---

## Capturas de pantalla

### Árbol de habilidades interactivo, Modo Cine y voz neural (`edge-tts`)
![Árbol de habilidades en modo oscuro](docs/screenshots/arbol-ia-oscuro.jpg)

### Enrutamiento multi-IA gratuito (BYOK · Costo `$0`: Groq, Gemini Free y Ollama local)
![Configuración de IA BYOK](docs/screenshots/config-ia-byok.jpg)

### Malla curricular interactiva y soporte completo Claro / Oscuro
![Malla curricular modo claro](docs/screenshots/malla-claro.jpg)

## ¿Por qué existe Brotal?

Hoy casi todos los estudiantes usamos la IA como un chat pasivo que resume PDFs o directamente nos resuelve la tarea. Eso genera una peligrosa **ilusión de competencia**: al leer la respuesta de la IA todo parece claro, pero frente a la hoja en blanco del examen no sabemos por dónde empezar.

**Brotal invierte el rol de la IA:** en lugar de responder por ti, toma tus propios apuntes, diseña un árbol de habilidades progresivo y actúa como un **examinador a ciegas y tutor socrático**. No desbloqueas el siguiente concepto hasta demostrar dominio real (`>= 7/10` sin mirar el apunte y superando 3 rondas de retención `0/3 -> 3/3`). Todo corriendo en tu propia máquina (**local-first**, sin cuentas ni servidores externos) y con **costo `$0` (BYOK)** para cualquier estudiante.

## Capacidades principales

- **Local-first y sin login:** todo tu progreso, historial de intentos y árboles viven localmente en SQLite (`~/.brotal/brotal.db`).
- **BYOK, costo `$0`:** pool multi-IA gratuito con rotación y fallback automático entre **Groq** (`llama-3.3-70b-versatile` / `openai/gpt-oss-120b`), **Gemini Free** (`gemini-2.5-flash`) y **Ollama local** (`http://127.0.0.1:11434`). Configura tus claves en la bienvenida inicial o desde el ícono de engranaje en la barra superior (`~/.brotal/.env` con permisos `0600`, fuera del repositorio).
- **Ingesta local BYOF e incremental (`append` / `replace`, sin PyTorch):** sube tus propios `.pdf`, `.pptx`, `.docx`, `.md` o `.txt` para indexarlos en SQLite FTS5 y generar o expandir árboles de habilidades por unidad sin perder tu progreso previo.
- **Code Lab interactivo:** editor integrado con CodeMirror (`Java`, `SQL`, `Python`, `C`), detección automática del tipo de ramo, retos prácticos (`debug`, `trace`, `implement`) y evaluación a ciegas con rúbrica de *Senior Dev* (sin entregar esqueletos resueltos en retos básicos de implementación).
- **Ruta de examen IA:** ingresa la fecha de tu certamen/examen, horas disponibles y temario oficial; Brotal cruza el temario contra los nodos de tu árbol, detecta **vacíos de contenido** y arma un cronograma día a día priorizando nodos pendientes o en riesgo.
- **Voz neural (`edge-tts`) palabra por palabra:** lectura fluida con caché SHA-256 en disco, resaltado sincronizado sin saltos de layout, cancelación limpia y progreso porcentual compacto.
- **Chat Tutor con Markdown y navegación:** tutor contextual anclado al ramo que cita tus apuntes indexados (FTS5), renderiza Markdown/código, permite preguntar directo desde la explicación/evaluación y navegar a los nodos del árbol.
- **Malla curricular (`CareerManifest`):** seguimiento interactivo por malla universitaria en JSON (activo en Alpha v1.2: Ingeniería en Informática PUCV + tus propios apuntes; Modo Libre y creación de carreras/cursos marcados como *Próximamente*).
- **Licencia:** [AGPLv3](LICENSE).

## Reglas permanentes de UI, privacidad y copyright

- **Cero emojis en la interfaz (`frontend/src`):** solo íconos SVG de `lucide-react`.
- **Tema Claro/Oscuro** siempre soportado (`localStorage.brotal_theme`).
- **Sin login ni cuentas:** Perfil Local en SQLite.
- **Privacidad y copyright:** nunca subas al repositorio notas personales, nombres de terceros, claves reales ni archivos `.pdf`/`.pptx`/`.docx` con copyright.
