import { useEffect, useMemo, useRef, useState } from 'react'
import {
  AlertCircle,
  Calculator,
  CheckCircle2,
  Eye,
  Info,
  RotateCcw,
  Sigma,
} from 'lucide-react'
import type { ChallengeType, EvalPrompt } from '../../api/study'
import MathText from '../common/MathText'

export type MathChallengeType = 'numeric_solve' | 'step_derivation' | 'math_error'

export function isMathChallenge(type?: ChallengeType | string | null): type is MathChallengeType {
  return type === 'numeric_solve' || type === 'step_derivation' || type === 'math_error'
}

export interface MathExerciseInputProps {
  prompt: EvalPrompt
  index: number
  value: string
  onChange: (nextValue: string) => void
}

interface QuickSnippet {
  label: string
  insert: string
  cursorOffset?: number
  title: string
}

const MATH_QUICK_SNIPPETS: QuickSnippet[] = [
  { label: 'a/b', insert: '\\frac{}{}', cursorOffset: 6, title: 'Fracción \\frac{}{}' },
  { label: '√x', insert: '\\sqrt{}', cursorOffset: 6, title: 'Raíz cuadrada \\sqrt{}' },
  { label: '∑', insert: '\\sum_{i=1}^{n} ', title: 'Sumatoria \\sum' },
  { label: '∫', insert: '\\int ', title: 'Integral \\int' },
  { label: 'x^n', insert: '^{}', cursorOffset: 2, title: 'Exponente ^' },
  { label: 'x_i', insert: '_{}', cursorOffset: 2, title: 'Subíndice _' },
  { label: '±', insert: '\\pm ', title: 'Más menos \\pm' },
  { label: '≤', insert: '\\le ', title: 'Menor o igual \\le' },
  { label: '≥', insert: '\\ge ', title: 'Mayor o igual \\ge' },
  { label: 'μ', insert: '\\mu', title: 'Media poblacional \\mu' },
  { label: 'σ', insert: '\\sigma', title: 'Desviación estándar \\sigma' },
  { label: 'λ', insert: '\\lambda', title: 'Parámetro \\lambda' },
]

function asRecord(v: unknown): Record<string, unknown> {
  if (v && typeof v === 'object' && !Array.isArray(v)) {
    return v as Record<string, unknown>
  }
  return {}
}

function asString(v: unknown): string {
  return typeof v === 'string' ? v.trim() : ''
}

const JUNK_MATH_UNITS = new Set([
  'null',
  'none',
  'n/a',
  'na',
  'adimensional',
  'dimensionless',
  'unidades',
  'unidad',
  'unit',
  'units',
  'z',
  'z-score',
  'z score',
  'puntaje z',
  'probabilidad',
  'probability',
  'sin unidad',
  'sin unidades',
  'ninguna',
  'ninguno',
  'proporcion',
  'proporción',
  'ratio',
  'razon',
  'razón',
  'valor',
  'numero',
  'número',
  '-',
  '—',
])

function sanitizeMathUnit(v: unknown): string {
  const cleaned = asString(v)
  if (!cleaned) return ''
  const norm = cleaned
    .replace(/^[()[\]{}"']+|[()[\]{}"']+$/g, '')
    .replace(/\s+/g, ' ')
    .trim()
    .toLowerCase()
  if (!norm || JUNK_MATH_UNITS.has(norm)) return ''
  return cleaned
}

function asStringArray(v: unknown): string[] {
  if (!Array.isArray(v)) return []
  return v
    .filter((x): x is string => typeof x === 'string')
    .map((x) => x.trim())
    .filter((x) => x.length > 0)
}

function insertAtTextareaCursor(
  textarea: HTMLTextAreaElement | null,
  currentValue: string,
  snippet: string,
  cursorOffset?: number,
  onChange?: (next: string) => void,
) {
  if (!onChange) return
  if (!textarea) {
    onChange(currentValue + snippet)
    return
  }
  const start = textarea.selectionStart ?? currentValue.length
  const end = textarea.selectionEnd ?? currentValue.length
  const next = currentValue.slice(0, start) + snippet + currentValue.slice(end)
  onChange(next)
  const targetPos = start + (cursorOffset ?? snippet.length)
  window.requestAnimationFrame(() => {
    textarea.focus()
    textarea.setSelectionRange(targetPos, targetPos)
  })
}

function parseNumericSerialized(raw: string): { finalAnswer: string; steps: string } {
  const trimmed = (raw || '').trim()
  if (!trimmed) return { finalAnswer: '', steps: '' }

  const lines = raw.split('\n')
  const firstMatch = lines[0]?.match(/^\s*Respuesta\s+final\s*:\s*(.*)$/i)
  if (firstMatch) {
    const finalAnswer = (firstMatch[1] ?? '').trim()
    const rest = lines.slice(1).join('\n')
    const devMatch = rest.match(/^\s*Desarrollo\s*:\s*\n?([\s\S]*)$/i)
    const steps = devMatch ? devMatch[1] : rest.trim()
    return { finalAnswer, steps }
  }
  return { finalAnswer: trimmed, steps: '' }
}

function serializeNumericAnswer(finalAnswer: string, steps: string): string {
  const cleanFinal = finalAnswer.trim()
  const cleanSteps = steps.trim()
  if (!cleanFinal && !cleanSteps) return ''
  if (!cleanSteps) return `Respuesta final: ${cleanFinal}`
  return `Respuesta final: ${cleanFinal}\nDesarrollo:\n${cleanSteps}`
}

function parseMathErrorSerialized(raw: string): {
  noError: boolean
  selectedIdx: number | null
  correction: string
} {
  const trimmed = (raw || '').trim()
  if (!trimmed) return { noError: false, selectedIdx: null, correction: '' }
  if (/^sin\s+error$/i.test(trimmed)) {
    return { noError: true, selectedIdx: null, correction: '' }
  }
  const stepMatch = trimmed.match(/paso\s+con\s+error\s*:\s*paso\s*(\d+)/i) ?? trimmed.match(/paso\s*(\d+)/i)
  const selectedIdx = stepMatch ? Math.max(0, Number(stepMatch[1]) - 1) : null
  const corrMatch = trimmed.match(/correcci[oó]n\s*:\s*([\s\S]*)$/i)
  const correction = corrMatch ? corrMatch[1].trim() : ''
  return { noError: false, selectedIdx, correction }
}

function serializeMathErrorAnswer(
  noError: boolean,
  selectedIdx: number | null,
  correction: string,
): string {
  if (noError) return 'Sin error'
  if (selectedIdx === null) return ''
  const cleanCorr = correction.trim()
  if (!cleanCorr) return `Paso con error: Paso ${selectedIdx + 1}`
  return `Paso con error: Paso ${selectedIdx + 1}\nCorrección: ${cleanCorr}`
}

function NumericSolveExercise({
  prompt,
  index,
  value,
  onChange,
}: {
  prompt: EvalPrompt
  index: number
  value: string
  onChange: (nextValue: string) => void
}) {
  const data = asRecord(prompt.interaction_data)
  const unit = sanitizeMathUnit(data.unit)
  const requiresSteps = Boolean(data.requires_steps ?? true)

  const [finalAnswer, setFinalAnswer] = useState('')
  const [steps, setSteps] = useState('')
  const lastEmittedRef = useRef<string | null>(null)
  const stepsRef = useRef<HTMLTextAreaElement | null>(null)

  useEffect(() => {
    if (lastEmittedRef.current !== null && value === lastEmittedRef.current) return
    const parsed = parseNumericSerialized(value)
    setFinalAnswer(parsed.finalAnswer)
    setSteps(parsed.steps)
    lastEmittedRef.current = value
  }, [value])

  const emit = (nextFinal: string, nextSteps: string) => {
    setFinalAnswer(nextFinal)
    setSteps(nextSteps)
    const serialized = serializeNumericAnswer(nextFinal, nextSteps)
    lastEmittedRef.current = serialized
    onChange(serialized)
  }

  const hasPreview = finalAnswer.trim().length > 0 || steps.trim().length > 0

  return (
    <div className="flex min-w-0 flex-col gap-3">
      <div className="flex flex-col gap-1.5">
        <label
          htmlFor={`math-num-${prompt.id}`}
          className="flex items-center justify-between gap-2 text-xs font-medium text-slate-700 dark:text-slate-200"
        >
          <span className="inline-flex items-center gap-1.5">
            <Calculator size={13} className="text-violet-600 dark:text-violet-400" />
            Respuesta numérica final
          </span>
          <span className="text-[11px] font-normal text-slate-500 dark:text-slate-400">
            Acepta fracciones (3/4), porcentajes (75%), 1.5e-3, sqrt(2), ln(10), 120.000
          </span>
        </label>
        <div className="flex items-center gap-2">
          <input
            id={`math-num-${prompt.id}`}
            type="text"
            inputMode="decimal"
            value={finalAnswer}
            onChange={(e) => emit(e.target.value, steps)}
            aria-label={`Respuesta numérica pregunta ${index + 1}`}
            placeholder="Ej: 0.75, 3/4, 75%, 120.000, sqrt(2)"
            className="min-w-0 flex-1 rounded-md border border-slate-300 bg-white px-3 py-2 font-mono text-sm text-slate-900 focus:outline-none focus-visible:ring-2 focus-visible:ring-violet-500 dark:border-slate-600 dark:bg-slate-900 dark:text-slate-100"
          />
          {unit && (
            <span className="shrink-0 rounded-md border border-violet-300 bg-violet-50 px-2.5 py-2 font-mono text-xs font-semibold text-violet-900 dark:border-violet-700/80 dark:bg-violet-950/50 dark:text-violet-200">
              {unit}
            </span>
          )}
        </div>
      </div>

      <div className="flex flex-col gap-1.5">
        <div className="flex flex-wrap items-center justify-between gap-1.5">
          <label
            htmlFor={`math-steps-${prompt.id}`}
            className="text-xs font-medium text-slate-700 dark:text-slate-200"
          >
            Desarrollo paso a paso{' '}
            <span className="font-normal text-slate-500 dark:text-slate-400">
              ({requiresSteps ? 'recomendado/evaluado' : 'opcional'})
            </span>
          </label>
          <div className="flex flex-wrap items-center gap-1" role="toolbar" aria-label="Símbolos matemáticos rápidos">
            {MATH_QUICK_SNIPPETS.slice(0, 6).map((sn) => (
              <button
                key={sn.label}
                type="button"
                title={sn.title}
                onClick={() =>
                  insertAtTextareaCursor(stepsRef.current, steps, sn.insert, sn.cursorOffset, (next) =>
                    emit(finalAnswer, next),
                  )
                }
                className="rounded border border-slate-300 bg-slate-50 px-1.5 py-0.5 font-mono text-[11px] font-medium text-slate-700 hover:bg-violet-50 hover:text-violet-900 dark:border-slate-700 dark:bg-slate-800 dark:text-slate-200 dark:hover:bg-violet-950/60"
              >
                {sn.label}
              </button>
            ))}
          </div>
        </div>
        <textarea
          ref={stepsRef}
          id={`math-steps-${prompt.id}`}
          value={steps}
          onChange={(e) => emit(finalAnswer, e.target.value)}
          rows={3}
          aria-label={`Desarrollo paso a paso pregunta ${index + 1}`}
          placeholder="Plantea la fórmula, sustituye los datos y muestra los pasos intermedios (puedes usar $...$ en LaTeX)..."
          className="w-full rounded-md border border-slate-300 bg-white p-2.5 text-sm text-slate-900 focus:outline-none focus-visible:ring-2 focus-visible:ring-violet-500 dark:border-slate-600 dark:bg-slate-900 dark:text-slate-100"
        />
      </div>

      {hasPreview && (
        <div className="flex flex-col gap-1.5 rounded-md border border-violet-200/80 bg-violet-50/40 px-3 py-2 text-xs dark:border-violet-800/60 dark:bg-violet-950/25">
          <span className="inline-flex items-center gap-1 text-[10px] font-semibold uppercase tracking-wide text-violet-700 dark:text-violet-300">
            <Eye size={11} />
            Vista previa KaTeX
          </span>
          {finalAnswer.trim() && (
            <div className="flex flex-wrap items-center gap-1.5 text-slate-900 dark:text-slate-100">
              <span className="font-medium text-slate-600 dark:text-slate-400">Resultado:</span>
              <MathText text={finalAnswer.trim()} inline renderBareLatex />
              {unit && <span className="font-mono text-[11px] text-slate-600 dark:text-slate-400">{unit}</span>}
            </div>
          )}
          {steps.trim() && (
            <div className="whitespace-pre-wrap text-slate-800 dark:text-slate-200">
              <MathText text={steps} renderBareLatex />
            </div>
          )}
        </div>
      )}
    </div>
  )
}

function StepDerivationExercise({
  prompt,
  index,
  value,
  onChange,
}: {
  prompt: EvalPrompt
  index: number
  value: string
  onChange: (nextValue: string) => void
}) {
  const data = asRecord(prompt.interaction_data)
  const variables = useMemo(() => asStringArray(data.variables), [data.variables])
  const textareaRef = useRef<HTMLTextAreaElement | null>(null)

  return (
    <div className="flex min-w-0 flex-col gap-2.5">
      {variables.length > 0 && (
        <div className="flex flex-wrap items-center gap-1.5 text-xs">
          <span className="text-[11px] font-medium text-slate-500 dark:text-slate-400">
            Variables sugeridas:
          </span>
          {variables.map((v) => (
            <button
              key={v}
              type="button"
              title={`Insertar variable ${v}`}
              onClick={() =>
                insertAtTextareaCursor(textareaRef.current, value ?? '', v, v.length, onChange)
              }
              className="rounded border border-violet-200 bg-violet-50 px-2 py-0.5 font-mono text-[11px] font-semibold text-violet-900 hover:bg-violet-100 dark:border-violet-800/80 dark:bg-violet-950/50 dark:text-violet-200 dark:hover:bg-violet-900/60"
            >
              {v}
            </button>
          ))}
        </div>
      )}

      <div
        className="flex flex-wrap items-center gap-1 rounded-md border border-slate-200 bg-slate-50/80 p-1.5 dark:border-slate-700 dark:bg-slate-800/60"
        role="toolbar"
        aria-label="Barra de inserción rápida LaTeX"
      >
        <span className="mr-1 inline-flex items-center gap-1 px-1 text-[10px] font-semibold uppercase tracking-wide text-slate-500 dark:text-slate-400">
          <Sigma size={11} />
          Insertar
        </span>
        {MATH_QUICK_SNIPPETS.map((sn) => (
          <button
            key={sn.label}
            type="button"
            title={sn.title}
            onClick={() =>
              insertAtTextareaCursor(
                textareaRef.current,
                value ?? '',
                sn.insert,
                sn.cursorOffset,
                onChange,
              )
            }
            className="rounded border border-slate-300 bg-white px-2 py-0.5 font-mono text-xs font-medium text-slate-800 hover:border-violet-400 hover:bg-violet-50 hover:text-violet-900 dark:border-slate-600 dark:bg-slate-900 dark:text-slate-200 dark:hover:border-violet-500 dark:hover:bg-violet-950/60"
          >
            {sn.label}
          </button>
        ))}
      </div>

      <textarea
        ref={textareaRef}
        value={value ?? ''}
        onChange={(e) => onChange(e.target.value)}
        rows={5}
        aria-label={`Desarrollo matemático pregunta ${index + 1}`}
        placeholder="Escribe tu planteamiento y desarrollo paso a paso. Puedes mezclar texto con fórmulas $...$ o bloques $$...$$..."
        className="w-full rounded-md border border-slate-300 bg-white p-2.5 font-mono text-xs leading-relaxed text-slate-900 focus:outline-none focus-visible:ring-2 focus-visible:ring-violet-500 dark:border-slate-600 dark:bg-slate-900 dark:text-slate-100"
      />

      {(value ?? '').trim().length > 0 && (
        <div className="flex flex-col gap-1.5 rounded-md border border-violet-200/80 bg-violet-50/40 px-3 py-2 text-sm dark:border-violet-800/60 dark:bg-violet-950/25">
          <span className="inline-flex items-center gap-1 text-[10px] font-semibold uppercase tracking-wide text-violet-700 dark:text-violet-300">
            <Eye size={11} />
            Vista previa KaTeX en vivo
          </span>
          <div className="whitespace-pre-wrap leading-relaxed text-slate-900 dark:text-slate-100">
            <MathText text={value ?? ''} renderBareLatex />
          </div>
        </div>
      )}
    </div>
  )
}

function MathErrorExercise({
  prompt,
  index,
  value,
  onChange,
}: {
  prompt: EvalPrompt
  index: number
  value: string
  onChange: (nextValue: string) => void
}) {
  const data = asRecord(prompt.interaction_data)
  const steps = useMemo(() => asStringArray(data.steps), [data.steps])
  const allowNoError = data.allow_no_error !== false

  const [noError, setNoError] = useState(false)
  const [selectedIdx, setSelectedIdx] = useState<number | null>(null)
  const [correction, setCorrection] = useState('')
  const lastEmittedRef = useRef<string | null>(null)
  const corrRef = useRef<HTMLTextAreaElement | null>(null)

  useEffect(() => {
    if (lastEmittedRef.current !== null && value === lastEmittedRef.current) return
    const parsed = parseMathErrorSerialized(value)
    setNoError(parsed.noError)
    setSelectedIdx(parsed.selectedIdx)
    setCorrection(parsed.correction)
    lastEmittedRef.current = value
  }, [value])

  if (steps.length === 0) {
    return (
      <div className="flex flex-col gap-2">
        <div className="flex items-center gap-1.5 rounded border border-slate-200 bg-slate-50 px-2.5 py-1.5 text-xs text-slate-600 dark:border-slate-700 dark:bg-slate-800/60 dark:text-slate-300">
          <Info size={13} className="shrink-0" />
          <span>Identifica el paso erróneo del desarrollo y escribe la corrección matemática.</span>
        </div>
        <textarea
          value={value ?? ''}
          onChange={(e) => onChange(e.target.value)}
          rows={3}
          aria-label={`Corrección matemática pregunta ${index + 1}`}
          placeholder="Indica qué paso tiene error y cómo debe escribirse correctamente..."
          className="w-full rounded-md border border-slate-300 bg-white p-2.5 text-sm text-slate-900 focus:outline-none focus-visible:ring-2 focus-visible:ring-amber-500 dark:border-slate-600 dark:bg-slate-900 dark:text-slate-100"
        />
      </div>
    )
  }

  const emit = (nextNoError: boolean, nextIdx: number | null, nextCorr: string) => {
    setNoError(nextNoError)
    setSelectedIdx(nextIdx)
    setCorrection(nextCorr)
    const serialized = serializeMathErrorAnswer(nextNoError, nextIdx, nextCorr)
    lastEmittedRef.current = serialized
    onChange(serialized)
  }

  const handleSelectStep = (stepIdx: number) => {
    if (selectedIdx === stepIdx && !noError) {
      emit(false, null, '')
      return
    }
    emit(false, stepIdx, correction)
  }

  const handleToggleNoError = () => {
    if (noError) {
      emit(false, null, '')
    } else {
      emit(true, null, '')
    }
  }

  return (
    <div className="flex min-w-0 flex-col gap-3">
      <p className="text-xs text-slate-600 dark:text-slate-300">
        Haz clic en el paso donde detectes un error algebraico, de signo o conceptual (o marca &quot;Sin error&quot; si todos son válidos).
      </p>

      <div className="flex flex-col gap-2" role="radiogroup" aria-label={`Pasos de la resolución pregunta ${index + 1}`}>
        {steps.map((stepText, stepIdx) => {
          const isSelected = !noError && selectedIdx === stepIdx
          const cleanStepLabel = stepText.replace(/^\s*Paso\s*\d+\s*[:.)\-]\s*/i, '').trim()
          return (
            <button
              key={stepIdx}
              type="button"
              role="radio"
              aria-checked={isSelected}
              onClick={() => handleSelectStep(stepIdx)}
              className={`flex items-start gap-2.5 rounded-md border px-3 py-2.5 text-left text-sm transition ${
                isSelected
                  ? 'border-amber-500 bg-amber-50/90 text-slate-950 ring-1 ring-amber-400 dark:border-amber-500 dark:bg-amber-950/45 dark:text-slate-100'
                  : 'border-slate-200 bg-slate-50/70 text-slate-800 hover:border-slate-400 hover:bg-white dark:border-slate-700 dark:bg-slate-800/50 dark:text-slate-200 dark:hover:border-slate-500 dark:hover:bg-slate-800'
              }`}
            >
              <span
                className={`mt-0.5 inline-flex shrink-0 items-center gap-1 rounded px-1.5 py-0.5 font-mono text-[11px] font-semibold ${
                  isSelected
                    ? 'bg-amber-600 text-white dark:bg-amber-500 dark:text-slate-950'
                    : 'bg-slate-200 text-slate-700 dark:bg-slate-700 dark:text-slate-200'
                }`}
              >
                {isSelected && <AlertCircle size={11} />}
                Paso {stepIdx + 1}
              </span>
              <span className="min-w-0 flex-1 leading-relaxed">
                <MathText text={cleanStepLabel || stepText} />
              </span>
            </button>
          )
        })}
      </div>

      <div className="flex flex-wrap items-center gap-2">
        {allowNoError && (
          <button
            type="button"
            aria-pressed={noError}
            onClick={handleToggleNoError}
            className={`inline-flex items-center gap-1.5 rounded-md border px-3 py-1.5 text-xs font-semibold transition ${
              noError
                ? 'border-emerald-500 bg-emerald-50 text-emerald-900 dark:border-emerald-600 dark:bg-emerald-950/50 dark:text-emerald-200'
                : 'border-slate-300 bg-white text-slate-700 hover:bg-slate-100 dark:border-slate-600 dark:bg-slate-900 dark:text-slate-200 dark:hover:bg-slate-800'
            }`}
          >
            <CheckCircle2 size={13} />
            Sin error (resolución correcta)
          </button>
        )}

        {(noError || selectedIdx !== null) && (
          <button
            type="button"
            onClick={() => emit(false, null, '')}
            className="inline-flex items-center gap-1 rounded border border-slate-300 bg-white px-2.5 py-1.5 text-xs text-slate-600 hover:bg-slate-100 dark:border-slate-600 dark:bg-slate-900 dark:text-slate-300 dark:hover:bg-slate-800"
          >
            <RotateCcw size={12} />
            Limpiar selección
          </button>
        )}
      </div>

      {!noError && selectedIdx !== null && (
        <div className="flex flex-col gap-2 rounded-md border border-amber-200 bg-amber-50/40 p-3 dark:border-amber-800/70 dark:bg-amber-950/20">
          <div className="flex flex-wrap items-center justify-between gap-1.5">
            <label
              htmlFor={`math-err-corr-${prompt.id}`}
              className="text-xs font-semibold text-amber-950 dark:text-amber-200"
            >
              Corrección del Paso {selectedIdx + 1}:
            </label>
            <div className="flex flex-wrap items-center gap-1">
              {MATH_QUICK_SNIPPETS.slice(0, 6).map((sn) => (
                <button
                  key={sn.label}
                  type="button"
                  title={sn.title}
                  onClick={() =>
                    insertAtTextareaCursor(corrRef.current, correction, sn.insert, sn.cursorOffset, (next) =>
                      emit(false, selectedIdx, next),
                    )
                  }
                  className="rounded border border-amber-300 bg-white px-1.5 py-0.5 font-mono text-[11px] font-medium text-amber-900 hover:bg-amber-100 dark:border-amber-700 dark:bg-slate-900 dark:text-amber-200 dark:hover:bg-amber-950/60"
                >
                  {sn.label}
                </button>
              ))}
            </div>
          </div>

          <textarea
            ref={corrRef}
            id={`math-err-corr-${prompt.id}`}
            value={correction}
            onChange={(e) => emit(false, selectedIdx, e.target.value)}
            rows={2}
            aria-label={`Corrección del paso ${selectedIdx + 1}`}
            placeholder="Escribe cómo debería quedar el paso corregido (puedes usar LaTeX $...$ o expresión directa)..."
            className="w-full rounded-md border border-amber-300 bg-white p-2 text-sm text-slate-900 focus:outline-none focus-visible:ring-2 focus-visible:ring-amber-500 dark:border-amber-700 dark:bg-slate-900 dark:text-slate-100"
          />

          {correction.trim().length > 0 && (
            <div className="rounded border border-violet-200/80 bg-white/80 px-2.5 py-1.5 text-xs text-slate-900 dark:border-violet-800/60 dark:bg-slate-900/70 dark:text-slate-100">
              <span className="mr-1.5 font-semibold text-violet-700 dark:text-violet-300">Vista previa:</span>
              <MathText text={correction} inline renderBareLatex />
            </div>
          )}
        </div>
      )}
    </div>
  )
}

export default function MathExerciseInput({
  prompt,
  index,
  value,
  onChange,
}: MathExerciseInputProps) {
  const ct = (prompt.challenge_type ?? 'numeric_solve') as MathChallengeType

  if (ct === 'numeric_solve') {
    return (
      <NumericSolveExercise prompt={prompt} index={index} value={value} onChange={onChange} />
    )
  }

  if (ct === 'step_derivation') {
    return (
      <StepDerivationExercise prompt={prompt} index={index} value={value} onChange={onChange} />
    )
  }

  return <MathErrorExercise prompt={prompt} index={index} value={value} onChange={onChange} />
}
