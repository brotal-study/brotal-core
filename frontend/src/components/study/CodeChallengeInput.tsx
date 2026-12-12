import { useEffect, useMemo, useRef, useState } from 'react'
import CodeMirror from '@uiw/react-codemirror'
import { java } from '@codemirror/lang-java'
import { sql } from '@codemirror/lang-sql'
import { python } from '@codemirror/lang-python'
import { cpp } from '@codemirror/lang-cpp'
import { oneDark } from '@codemirror/theme-one-dark'
import {
  ArrowUpDown,
  Bug,
  Calculator,
  Code2,
  Eye,
  EyeOff,
  Headphones,
  Languages,
  LayoutGrid,
  Lightbulb,
  Mic,
  MicOff,
  PenLine,
  RotateCcw,
  SearchCheck,
  Sigma,
  Square,
  Terminal,
  Volume2,
} from 'lucide-react'
import MathText from '../common/MathText'
import { ProgressRing, useTimedProgress } from '../common/ProgressIndicator'
import {
  fetchPhraseTtsBlob,
  SttApiError,
  transcribeStudyAudio,
  type ChallengeType,
  type CodeLanguage,
  type EvalPrompt,
  type TtsAccent,
} from '../../api/study'
import { useAppStore } from '../../store/useAppStore'
import LanguageExerciseInput from './LanguageExerciseInput'
import MathExerciseInput, { isMathChallenge } from './MathExerciseInput'

export type SupportLevel = 'guided' | 'transition' | 'exam'

export type InteractiveLanguageChallengeType =
  | 'word_order'
  | 'categorize'
  | 'find_error'
  | 'dictation'

export function isInteractiveLanguageChallenge(
  type?: ChallengeType | string | null,
): type is InteractiveLanguageChallengeType {
  return (
    type === 'word_order' ||
    type === 'categorize' ||
    type === 'find_error' ||
    type === 'dictation'
  )
}

interface SpeechRecognitionResultAlternativeLike {
  transcript: string
}

interface SpeechRecognitionResultLike {
  isFinal: boolean
  0: SpeechRecognitionResultAlternativeLike
  length: number
}

interface SpeechRecognitionEventLike {
  resultIndex: number
  results: ArrayLike<SpeechRecognitionResultLike>
}

interface SpeechRecognitionInstance {
  lang: string
  continuous: boolean
  interimResults: boolean
  onresult: ((event: SpeechRecognitionEventLike) => void) | null
  onerror: (() => void) | null
  onend: (() => void) | null
  start: () => void
  stop: () => void
  abort: () => void
}

type SpeechRecognitionConstructor = new () => SpeechRecognitionInstance

function getSpeechRecognitionCtor(): SpeechRecognitionConstructor | null {
  if (typeof window === 'undefined') return null
  const win = window as unknown as {
    SpeechRecognition?: SpeechRecognitionConstructor
    webkitSpeechRecognition?: SpeechRecognitionConstructor
  }
  return win.SpeechRecognition ?? win.webkitSpeechRecognition ?? null
}

function isMediaRecorderAvailable(): boolean {
  return (
    typeof window !== 'undefined' &&
    typeof MediaRecorder !== 'undefined' &&
    typeof navigator !== 'undefined' &&
    Boolean(navigator.mediaDevices?.getUserMedia)
  )
}

function pickSupportedAudioMimeType(): { mimeType: string; filename: string } {
  const candidates = [
    { mimeType: 'audio/webm;codecs=opus', filename: 'speech.webm' },
    { mimeType: 'audio/webm', filename: 'speech.webm' },
    { mimeType: 'audio/ogg;codecs=opus', filename: 'speech.ogg' },
    { mimeType: 'audio/ogg', filename: 'speech.ogg' },
  ]
  if (typeof MediaRecorder !== 'undefined' && typeof MediaRecorder.isTypeSupported === 'function') {
    for (const c of candidates) {
      if (MediaRecorder.isTypeSupported(c.mimeType)) return c
    }
  }
  return { mimeType: '', filename: 'speech.webm' }
}

interface Props {
  prompt: EvalPrompt
  index: number
  value: string
  onChange: (nextValue: string) => void
  courseId?: string
  engineType?: string
  supportLevel?: SupportLevel
  accent?: TtsAccent
  onAccentChange?: (accent: TtsAccent) => void
}

export function getLanguageExtension(language?: CodeLanguage | string | null) {
  const normalized = (language ?? 'java').toLowerCase()
  if (normalized === 'sql') return [sql()]
  if (normalized === 'python' || normalized === 'r' || normalized === 'rlang' || normalized === 'r-lang') {
    return [python()]
  }
  if (normalized === 'c' || normalized === 'cpp' || normalized === 'c++') return [cpp()]
  if (normalized === 'java') return [java()]
  return []
}

function isPlaceholderComment(code: string): boolean {
  const s = code.trim()
  if (!s) return true
  const lines = s
    .split('\n')
    .map((l) => l.trim())
    .filter(Boolean)
  if (lines.length !== 1) return false
  const ln = lines[0]
  return (
    ln.startsWith('//') ||
    ln.startsWith('--') ||
    ln.startsWith('#') ||
    (ln.startsWith('/*') && ln.endsWith('*/'))
  )
}

function expandSingleLineBraceCode(rawCode: string): string {
  let indent = 0
  const outLines: string[] = []
  let buf = ''
  let parenDepth = 0
  let inStr: string | null = null
  let escape = false

  const flushLine = () => {
    const line = buf.replace(/[ \t]+/g, ' ').trim()
    buf = ''
    if (line) {
      outLines.push('    '.repeat(indent) + line)
    }
  }

  for (let i = 0; i < rawCode.length; i++) {
    const ch = rawCode[i]
    if (inStr !== null) {
      buf += ch
      if (escape) {
        escape = false
      } else if (ch === '\\') {
        escape = true
      } else if (ch === inStr) {
        inStr = null
      }
      continue
    }
    if (ch === '"' || ch === "'") {
      inStr = ch
      buf += ch
      continue
    }
    if (ch === '/' && rawCode[i + 1] === '*') {
      const endComment = rawCode.indexOf('*/', i + 2)
      if (endComment === -1) {
        buf += rawCode.slice(i)
        break
      }
      if (buf.trim()) flushLine()
      buf = rawCode.slice(i, endComment + 2)
      flushLine()
      i = endComment + 1
      continue
    }
    if (ch === '/' && rawCode[i + 1] === '/') {
      const endLn = rawCode.indexOf('\n', i + 2)
      if (buf.trim()) flushLine()
      if (endLn === -1) {
        buf = rawCode.slice(i)
        flushLine()
        break
      }
      buf = rawCode.slice(i, endLn)
      flushLine()
      i = endLn
      continue
    }
    if (ch === '(') {
      parenDepth += 1
      buf += ch
    } else if (ch === ')') {
      parenDepth = Math.max(0, parenDepth - 1)
      buf += ch
    } else if (ch === '{' && parenDepth === 0) {
      const cur = buf.trimEnd()
      buf = cur ? `${cur} {` : '{'
      flushLine()
      indent += 1
    } else if (ch === '}' && parenDepth === 0) {
      flushLine()
      indent = Math.max(0, indent - 1)
      let j = i + 1
      while (j < rawCode.length && (rawCode[j] === ' ' || rawCode[j] === '\t')) j++
      if (j < rawCode.length && rawCode[j] === ';') {
        outLines.push('    '.repeat(indent) + '};')
        i = j
        continue
      }
      outLines.push('    '.repeat(indent) + '}')
    } else if (ch === ';' && parenDepth === 0) {
      buf += ';'
      flushLine()
    } else if (ch === '\n') {
      flushLine()
    } else {
      buf += ch
    }
  }
  flushLine()
  return outLines.join('\n')
}

export function formatMultilineStarterCode(
  starterCode?: string | null,
  language?: CodeLanguage | string | null,
): string {
  const cleaned = (starterCode ?? '').trim()
  if (!cleaned || isPlaceholderComment(cleaned)) return cleaned

  const lang = (language ?? 'java').toLowerCase()
  const rawLines = cleaned
    .split('\n')
    .map((l) => l.trim())
    .filter(Boolean)
  const nonCommentLines = rawLines.filter(
    (l) =>
      !l.startsWith('//') &&
      !l.startsWith('--') &&
      !l.startsWith('#') &&
      !(l.startsWith('/*') && l.endsWith('*/')),
  )

  if (lang === 'sql' || (!cleaned.includes('{') && /\bSELECT\b[\s\S]+\bFROM\b/i.test(cleaned))) {
    if (nonCommentLines.length <= 1) {
      return cleaned
        .replace(
          /\s+\b((?:INNER|LEFT|RIGHT|FULL)\s+JOIN|JOIN|FROM|WHERE|GROUP\s+BY|HAVING|ORDER\s+BY|LIMIT|VALUES|SET)\b/gi,
          '\n$1',
        )
        .trim()
    }
    return cleaned
  }

  let needsBraceExpand =
    nonCommentLines.length <= 1 &&
    (cleaned.includes('{') || (cleaned.match(/;/g)?.length ?? 0) >= 2)
  if (!needsBraceExpand && nonCommentLines.length <= 2) {
    needsBraceExpand = nonCommentLines.some(
      (l) => l.includes('{') && l.includes('}') && l.includes(';'),
    )
  }

  if (needsBraceExpand) {
    return expandSingleLineBraceCode(cleaned)
  }
  return cleaned
}

function escapeRegExp(s: string): string {
  return s.replace(/[.*+?^${}()|[\]\\]/g, '\\$&')
}

export function sanitizeCodePrompt(
  question: string,
  starterCode?: string | null,
  language?: CodeLanguage | string | null,
): { question: string; starterCode: string } {
  const qOrig = (question ?? '').trim()
  const rawStarter = (starterCode ?? '').trim()
  const formattedStarter = formatMultilineStarterCode(rawStarter, language)

  if (!rawStarter || isPlaceholderComment(rawStarter)) {
    return { question: qOrig, starterCode: formattedStarter }
  }

  let qClean = qOrig.replace(/```[\s\S]*?```/g, ' ')

  const strippedComments = rawStarter
    .replace(/\/\*[\s\S]*?\*\//g, ' ')
    .split('\n')
    .map((l) => l.replace(/\/\/.*$/, '').trim())
    .filter((l) => l && !l.startsWith('--') && !l.startsWith('#'))
    .join('\n')

  const candidates = [rawStarter, formattedStarter, strippedComments].filter(Boolean)
  for (const cand of candidates) {
    const tokens = cand.trim().split(/\s+/).filter(Boolean)
    if (tokens.length >= 3) {
      const pat = new RegExp(
        `[:\\s]*\`?${tokens.map(escapeRegExp).join('\\s+')}\`?`,
        'gi',
      )
      qClean = qClean.replace(pat, ' ')
    }
  }

  qClean = qClean.replace(
    /[:\n]\s*`?(?:import\s+[\w.]+;\s*)*(?:(?:public|private|protected|static|final|abstract)\s+)*(?:class|interface|void|int|double|float|long|boolean|String|List|Map|Set)\b[\s\S]*\{[\s\S]*\}[\s;]*`?\s*$/,
    '.',
  )
  qClean = qClean.replace(/[:\n]\s*`?SELECT\s+[\s\S]+\s+FROM\s+[\s\S]+;?\s*`?\s*$/i, '.')

  qClean = qClean
    .replace(/^\s*\d+[.)\-:]\s*/, '')
    .replace(/[ \t]+/g, ' ')
    .replace(/\n{2,}/g, '\n')
    .trim()
    .replace(/\s*:\s*$/, '.')
    .replace(/\.{2,}$/, '.')
    .trim()

  if (qClean.length < 10) {
    qClean =
      'Analiza el código del editor, identifica el problema técnico y resuélvelo según los criterios del nodo.'
  }

  return { question: qClean, starterCode: formattedStarter }
}

/** Detecta si el enunciado pide un numero concreto de oraciones (p. ej. "two sentences", "2 oraciones"). */
function detectRequestedSentences(question: string): string | null {
  const m = question.match(
    /\b(one|two|three|four|five|six|\d+(?:\s*[-–]\s*\d+)?)\s+(?:complete\s+|full\s+|short\s+)?(?:sentences?|oraciones?)\b/i,
  )
  return m ? m[1].replace(/\s+/g, '') : null
}

function buildGuidedHint(
  challengeType: ChallengeType,
  rubricPoints: string[],
  question = '',
): string {
  const focus = rubricPoints[0] ? ` Enfoque evaluado: ${rubricPoints[0]}.` : ''
  if (challengeType === 'fill_blank') {
    return (
      'Fíjate si el sujeto es singular o plural, si el sustantivo es contable o incontable y si la oración es afirmativa, negativa o pregunta.' +
      focus
    )
  }
  if (challengeType === 'translate') {
    return (
      'Orden natural en inglés: Sujeto + Auxiliar/Verbo + Complemento (nunca omitas el pronombre sujeto y verifica tercera persona singular).' +
      focus
    )
  }
  const requested = detectRequestedSentences(question)
  return (
    (requested
      ? `Responde con la cantidad de oraciones que pide el enunciado (${requested}): respuesta directa en inglés y, si cabe, un detalle o ejemplo concreto.`
      : 'Estructura sugerida: respuesta directa en inglés, luego un detalle o ejemplo concreto, en oraciones completas.') +
    focus
  )
}

const DEFAULT_DICTATION_QUESTION =
  'Escucha el audio en inglés y transcribe exactamente lo que oyes (en inglés).'

/** Evita que un enunciado de dictado filtre la frase respuesta (`audio_text`). */
export function sanitizeDictationQuestion(question: string, audioText?: string | null): string {
  const q = (question || '').trim()
  const audio = (audioText || '').trim()
  if (!q) return DEFAULT_DICTATION_QUESTION

  const normQ = q.toLowerCase().replace(/[^a-z0-9\s]/g, ' ').replace(/\s+/g, ' ').trim()
  const normA = audio.toLowerCase().replace(/[^a-z0-9\s]/g, ' ').replace(/\s+/g, ' ').trim()

  if (normA && normQ.includes(normA)) {
    return DEFAULT_DICTATION_QUESTION
  }
  const words = normA.split(' ').filter(Boolean)
  if (words.length >= 3 && normQ.includes(words.slice(0, 3).join(' '))) {
    return DEFAULT_DICTATION_QUESTION
  }
  const quoted = q.match(/['"«»“”]([^'"«»“”]{8,})['"«»“”]/)
  if (quoted && quoted[1].trim().split(/\s+/).length >= 3) {
    return DEFAULT_DICTATION_QUESTION
  }
  return q
}

const TTS_MINI_STAGES = [{ atPct: 0, label: 'Generando audio...' }] as const
const STT_MINI_STAGES = [{ atPct: 0, label: 'Transcribiendo...' }] as const

export default function CodeChallengeInput({
  prompt,
  index,
  value,
  onChange,
  courseId = 'default',
  engineType,
  supportLevel = 'guided',
  accent,
  onAccentChange,
}: Props) {
  const theme = useAppStore((s) => s.theme)
  const challengeType: ChallengeType = (prompt.challenge_type ?? 'concept') as ChallengeType
  const rawDictationAudio =
    challengeType === 'dictation' &&
    prompt.interaction_data &&
    typeof prompt.interaction_data.audio_text === 'string'
      ? prompt.interaction_data.audio_text
      : ''
  const { question: cleanQuestion, starterCode } = useMemo(() => {
    const res = sanitizeCodePrompt(prompt.question, prompt.starter_code, prompt.language)
    if (challengeType === 'dictation') {
      return {
        question: sanitizeDictationQuestion(res.question, rawDictationAudio),
        starterCode: res.starterCode,
      }
    }
    return res
  }, [prompt.question, prompt.starter_code, prompt.language, challengeType, rawDictationAudio])
  const langLabel = (prompt.language && prompt.language !== 'text' ? prompt.language : 'java').toUpperCase()

  const extensions = useMemo(() => getLanguageExtension(prompt.language), [prompt.language])
  const cmTheme = theme === 'dark' ? oneDark : 'light'

  const [localAccent, setLocalAccent] = useState<TtsAccent>('us')
  const activeAccent: TtsAccent = accent ?? localAccent
  const handleSelectAccent = (nextAccent: TtsAccent) => {
    setLocalAccent(nextAccent)
    onAccentChange?.(nextAccent)
  }

  const [loadingTts, setLoadingTts] = useState(false)
  const [playingTts, setPlayingTts] = useState(false)
  const [textRevealed, setTextRevealed] = useState(false)
  const [showTranslation, setShowTranslation] = useState(false)
  const [dictating, setDictating] = useState(false)
  const [transcribing, setTranscribing] = useState(false)
  const ttsProgress = useTimedProgress(loadingTts, TTS_MINI_STAGES, 3200)
  const sttProgress = useTimedProgress(transcribing, STT_MINI_STAGES, 3200)
  const [recordingSeconds, setRecordingSeconds] = useState(0)
  const [micNotice, setMicNotice] = useState<string | null>(null)

  const audioRef = useRef<HTMLAudioElement | null>(null)
  const blobUrlRef = useRef<string | null>(null)
  const abortRef = useRef<AbortController | null>(null)
  const recognitionRef = useRef<SpeechRecognitionInstance | null>(null)
  const mediaRecorderRef = useRef<MediaRecorder | null>(null)
  const mediaStreamRef = useRef<MediaStream | null>(null)
  const mediaChunksRef = useRef<Blob[]>([])
  const recordingTimerRef = useRef<number | null>(null)
  const sttAbortRef = useRef<AbortController | null>(null)
  const discardRecordingRef = useRef(false)
  const forceWebSpeechRef = useRef(false)
  const latestValueRef = useRef(value)
  latestValueRef.current = value

  const mediaRecorderSupported = useMemo(() => isMediaRecorderAvailable(), [])
  const speechRecognitionSupported = useMemo(() => getSpeechRecognitionCtor() !== null, [])
  const micSupported = mediaRecorderSupported || speechRecognitionSupported

  const playbackRate =
    supportLevel === 'guided' ? 0.8 : supportLevel === 'transition' ? 0.95 : 1.0

  const clearRecordingTimer = () => {
    if (recordingTimerRef.current !== null) {
      window.clearInterval(recordingTimerRef.current)
      recordingTimerRef.current = null
    }
  }

  const releaseMediaStream = () => {
    if (mediaStreamRef.current) {
      mediaStreamRef.current.getTracks().forEach((t) => t.stop())
      mediaStreamRef.current = null
    }
  }

  const stopPhraseAudio = () => {
    if (abortRef.current) {
      abortRef.current.abort()
      abortRef.current = null
    }
    if (audioRef.current) {
      audioRef.current.pause()
      audioRef.current.currentTime = 0
      audioRef.current = null
    }
    if (blobUrlRef.current) {
      URL.revokeObjectURL(blobUrlRef.current)
      blobUrlRef.current = null
    }
    if (typeof window !== 'undefined' && 'speechSynthesis' in window) {
      window.speechSynthesis.cancel()
    }
    setLoadingTts(false)
    setPlayingTts(false)
  }

  const stopDictation = (discardAudio = false) => {
    clearRecordingTimer()
    if (discardAudio) {
      discardRecordingRef.current = true
      if (sttAbortRef.current) {
        sttAbortRef.current.abort()
        sttAbortRef.current = null
      }
      setTranscribing(false)
    }
    if (mediaRecorderRef.current) {
      const rec = mediaRecorderRef.current
      mediaRecorderRef.current = null
      try {
        if (rec.state !== 'inactive') rec.stop()
      } catch {
        // Ignorar si ya estaba detenido
      }
      if (discardAudio) {
        releaseMediaStream()
      }
    } else if (discardAudio) {
      releaseMediaStream()
    }
    if (recognitionRef.current) {
      try {
        recognitionRef.current.stop()
      } catch {
        // Ignorar si ya estaba detenido
      }
      recognitionRef.current = null
    }
    setDictating(false)
    setRecordingSeconds(0)
  }

  useEffect(() => {
    setTextRevealed(false)
  }, [prompt.id, supportLevel])

  useEffect(() => {
    return () => {
      stopPhraseAudio()
      stopDictation(true)
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [prompt.id])

  const playEnglishPhrase = async () => {
    if (playingTts || loadingTts) {
      stopPhraseAudio()
      return
    }
    const spokenText = cleanQuestion.replace(/^\[[^\]]+\]\s*/, '').trim() || cleanQuestion
    if (!spokenText) return

    setLoadingTts(true)
    const controller = new AbortController()
    abortRef.current = controller

    try {
      const blob = await fetchPhraseTtsBlob(
        courseId || 'default',
        spokenText.slice(0, 1200),
        'en',
        activeAccent,
        controller.signal,
      )
      if (controller.signal.aborted) return
      const url = URL.createObjectURL(blob)
      blobUrlRef.current = url
      const audio = new Audio(url)
      audio.playbackRate = playbackRate
      audioRef.current = audio
      audio.onended = () => {
        setPlayingTts(false)
      }
      audio.onerror = () => {
        setPlayingTts(false)
      }
      setLoadingTts(false)
      setPlayingTts(true)
      await audio.play()
    } catch {
      if (controller.signal.aborted) return
      setLoadingTts(false)
      if (typeof window !== 'undefined' && 'speechSynthesis' in window) {
        window.speechSynthesis.cancel()
        const utter = new SpeechSynthesisUtterance(spokenText)
        utter.lang = activeAccent === 'gb' ? 'en-GB' : 'en-US'
        utter.rate = playbackRate
        utter.onend = () => setPlayingTts(false)
        utter.onerror = () => setPlayingTts(false)
        setPlayingTts(true)
        window.speechSynthesis.speak(utter)
      } else {
        setPlayingTts(false)
      }
    }
  }

  const appendTranscript = (transcript: string) => {
    const clean = transcript.trim()
    if (!clean) return
    const prev = (latestValueRef.current ?? '').trimEnd()
    const next = prev ? `${prev} ${clean}` : clean
    latestValueRef.current = next
    onChange(next)
  }

  const startWebSpeechDictation = () => {
    const Ctor = getSpeechRecognitionCtor()
    if (!Ctor) {
      setMicNotice('Tu navegador no soporta dictado por voz; escribe tu respuesta en el cuadro de texto.')
      return
    }
    try {
      const recognition = new Ctor()
      recognition.lang = activeAccent === 'gb' ? 'en-GB' : 'en-US'
      recognition.continuous = true
      recognition.interimResults = false
      recognition.onresult = (event: SpeechRecognitionEventLike) => {
        const chunks: string[] = []
        for (let i = event.resultIndex; i < event.results.length; i++) {
          const res = event.results[i]
          if (res.isFinal && res[0]?.transcript) {
            chunks.push(res[0].transcript.trim())
          }
        }
        const transcript = chunks.filter(Boolean).join(' ').trim()
        if (transcript) {
          appendTranscript(transcript)
        }
      }
      recognition.onerror = () => {
        clearRecordingTimer()
        setDictating(false)
        setRecordingSeconds(0)
        recognitionRef.current = null
        setMicNotice('No se pudo capturar audio con el navegador. Revisa permisos o escribe tu respuesta.')
      }
      recognition.onend = () => {
        clearRecordingTimer()
        setDictating(false)
        setRecordingSeconds(0)
        recognitionRef.current = null
      }
      recognitionRef.current = recognition
      setRecordingSeconds(0)
      setDictating(true)
      clearRecordingTimer()
      recordingTimerRef.current = window.setInterval(() => {
        setRecordingSeconds((s) => s + 1)
      }, 1000)
      recognition.start()
    } catch {
      clearRecordingTimer()
      setDictating(false)
      setRecordingSeconds(0)
      recognitionRef.current = null
      setMicNotice('No se pudo iniciar el dictado por voz en este navegador.')
    }
  }

  const toggleDictation = async () => {
    if (transcribing) return
    if (dictating) {
      stopDictation(false)
      return
    }
    setMicNotice(null)
    stopPhraseAudio()

    if (!mediaRecorderSupported || forceWebSpeechRef.current) {
      startWebSpeechDictation()
      return
    }

    try {
      const stream = await navigator.mediaDevices.getUserMedia({ audio: true })
      mediaStreamRef.current = stream
      const { mimeType, filename } = pickSupportedAudioMimeType()
      const recorder = mimeType
        ? new MediaRecorder(stream, { mimeType })
        : new MediaRecorder(stream)
      mediaChunksRef.current = []
      discardRecordingRef.current = false

      recorder.ondataavailable = (ev: BlobEvent) => {
        if (ev.data && ev.data.size > 0) {
          mediaChunksRef.current.push(ev.data)
        }
      }

      recorder.onerror = () => {
        clearRecordingTimer()
        releaseMediaStream()
        mediaRecorderRef.current = null
        setDictating(false)
        setRecordingSeconds(0)
        setMicNotice('Ocurrió un error al grabar audio. Intenta nuevamente.')
      }

      recorder.onstop = () => {
        clearRecordingTimer()
        releaseMediaStream()
        mediaRecorderRef.current = null
        setDictating(false)
        setRecordingSeconds(0)

        if (discardRecordingRef.current) {
          mediaChunksRef.current = []
          return
        }

        const chunks = mediaChunksRef.current
        mediaChunksRef.current = []
        const blobType = recorder.mimeType || mimeType || 'audio/webm'
        const audioBlob = new Blob(chunks, { type: blobType })
        if (audioBlob.size === 0) {
          setMicNotice('No se capturó audio suficiente. Intenta hablar nuevamente.')
          return
        }

        const ctrl = new AbortController()
        sttAbortRef.current = ctrl
        setTranscribing(true)

        const promptHint = cleanQuestion.replace(/^\[[^\]]+\]\s*/, '').trim().slice(0, 200)
        void transcribeStudyAudio(audioBlob, {
          language: 'en',
          promptHint,
          filename,
          signal: ctrl.signal,
        })
          .then((res) => {
            if (ctrl.signal.aborted) return
            const text = (res.text ?? '').trim()
            if (text) {
              appendTranscript(text)
            } else {
              setMicNotice('No se detectó voz clara en la grabación. Intenta de nuevo.')
            }
          })
          .catch((err: unknown) => {
            if (ctrl.signal.aborted) return
            if (err instanceof SttApiError && err.status === 503) {
              forceWebSpeechRef.current = true
              if (speechRecognitionSupported) {
                setMicNotice(
                  'STT en servidor no disponible (configura GROQ_API_KEY). Se activó el respaldo del navegador: pulsa "Dictar respuesta" de nuevo.',
                )
              } else {
                setMicNotice(
                  'STT en servidor no disponible (falta GROQ_API_KEY) y este navegador no soporta dictado local.',
                )
              }
            } else {
              setMicNotice('No se pudo transcribir el audio. Intenta de nuevo o escribe tu respuesta.')
            }
          })
          .finally(() => {
            if (sttAbortRef.current === ctrl) {
              sttAbortRef.current = null
              setTranscribing(false)
            }
          })
      }

      mediaRecorderRef.current = recorder
      setRecordingSeconds(0)
      setDictating(true)
      clearRecordingTimer()
      recordingTimerRef.current = window.setInterval(() => {
        setRecordingSeconds((s) => s + 1)
      }, 1000)
      recorder.start()
    } catch {
      releaseMediaStream()
      clearRecordingTimer()
      setDictating(false)
      setRecordingSeconds(0)
      setMicNotice('Permiso de micrófono denegado o dispositivo no disponible. Revisa permisos o escribe tu respuesta.')
    }
  }

  if (isMathChallenge(challengeType)) {
    const mathBadge =
      challengeType === 'numeric_solve'
        ? {
            label: 'Cálculo numérico',
            icon: <Calculator size={12} />,
            cls: 'border border-violet-300 bg-violet-50 text-violet-900 dark:border-violet-700/80 dark:bg-violet-950/50 dark:text-violet-200',
          }
        : challengeType === 'step_derivation'
          ? {
              label: 'Desarrollo paso a paso',
              icon: <Sigma size={12} />,
              cls: 'border border-indigo-300 bg-indigo-50 text-indigo-900 dark:border-indigo-700/80 dark:bg-indigo-950/50 dark:text-indigo-200',
            }
          : {
              label: 'Análisis de error',
              icon: <SearchCheck size={12} />,
              cls: 'border border-amber-300 bg-amber-50 text-amber-900 dark:border-amber-700/80 dark:bg-amber-950/50 dark:text-amber-200',
            }

    return (
      <div className="flex min-w-0 flex-col gap-2.5 rounded-md border border-slate-200 bg-white p-3 dark:border-slate-700 dark:bg-slate-900/60">
        <div className="flex flex-wrap items-center gap-1.5">
          <span
            className={`inline-flex items-center gap-1 rounded px-2 py-0.5 text-[11px] font-semibold ${mathBadge.cls}`}
          >
            {mathBadge.icon}
            {mathBadge.label}
          </span>
          <span className="rounded border border-slate-300 bg-slate-100 px-1.5 py-0.5 font-mono text-[10px] font-semibold uppercase text-slate-700 dark:border-slate-600 dark:bg-slate-800 dark:text-slate-300">
            MATH
          </span>
        </div>

        <span className="break-words text-sm font-medium text-slate-900 dark:text-slate-100">
          {index + 1}. <MathText text={cleanQuestion} inline />
        </span>

        <MathExerciseInput
          prompt={prompt}
          index={index}
          value={value}
          onChange={onChange}
        />
      </div>
    )
  }

  if (isInteractiveLanguageChallenge(challengeType)) {
    const interactiveBadge =
      challengeType === 'word_order'
        ? {
            label: 'Ordenar palabras',
            icon: <ArrowUpDown size={12} />,
            cls: 'border border-teal-300 bg-teal-50 text-teal-900 dark:border-teal-700/80 dark:bg-teal-950/50 dark:text-teal-200',
          }
        : challengeType === 'categorize'
          ? {
              label: 'Categorizar',
              icon: <LayoutGrid size={12} />,
              cls: 'border border-sky-300 bg-sky-50 text-sky-900 dark:border-sky-700/80 dark:bg-sky-950/50 dark:text-sky-200',
            }
          : challengeType === 'find_error'
            ? {
                label: 'Encontrar error',
                icon: <SearchCheck size={12} />,
                cls: 'border border-amber-300 bg-amber-50 text-amber-900 dark:border-amber-700/80 dark:bg-amber-950/50 dark:text-amber-200',
              }
            : {
                label: 'Dictado',
                icon: <Headphones size={12} />,
                cls: 'border border-indigo-300 bg-indigo-50 text-indigo-900 dark:border-indigo-700/80 dark:bg-indigo-950/50 dark:text-indigo-200',
              }

    return (
      <div className="flex min-w-0 flex-col gap-2.5 rounded-md border border-slate-200 bg-white p-3 dark:border-slate-700 dark:bg-slate-900/60">
        <div className="flex flex-wrap items-center justify-between gap-2">
          <div className="flex flex-wrap items-center gap-1.5">
            <span
              className={`inline-flex items-center gap-1 rounded px-2 py-0.5 text-[11px] font-semibold ${interactiveBadge.cls}`}
            >
              {interactiveBadge.icon}
              {interactiveBadge.label}
            </span>
            <span className="rounded border border-slate-300 bg-slate-100 px-1.5 py-0.5 font-mono text-[10px] font-semibold uppercase text-slate-700 dark:border-slate-600 dark:bg-slate-800 dark:text-slate-300">
              EN
            </span>
          </div>

          {challengeType === 'dictation' && (
            <div
              className="inline-flex rounded border border-slate-300 bg-slate-50 p-0.5 dark:border-slate-600 dark:bg-slate-800"
              role="group"
              aria-label="Acento en inglés"
            >
              {(['us', 'gb'] as const).map((acc) => (
                <button
                  key={acc}
                  type="button"
                  aria-pressed={activeAccent === acc}
                  onClick={() => handleSelectAccent(acc)}
                  className={`rounded px-1.5 py-0.5 font-mono text-[10px] font-semibold uppercase transition ${
                    activeAccent === acc
                      ? 'bg-slate-900 text-white dark:bg-slate-100 dark:text-slate-900'
                      : 'text-slate-600 hover:bg-slate-200/70 dark:text-slate-300 dark:hover:bg-slate-700'
                  }`}
                >
                  {acc === 'us' ? 'US' : 'UK'}
                </button>
              ))}
            </div>
          )}
        </div>

        <span className="break-words text-sm font-medium text-slate-900 dark:text-slate-100">
          {index + 1}. {cleanQuestion}
        </span>

        <LanguageExerciseInput
          prompt={prompt}
          index={index}
          value={value}
          onChange={onChange}
          courseId={courseId}
          accent={activeAccent}
          onAccentChange={handleSelectAccent}
          supportLevel={supportLevel}
        />
      </div>
    )
  }

  const isLanguageChallenge =
    challengeType === 'fill_blank' ||
    challengeType === 'translate' ||
    challengeType === 'speaking_prompt' ||
    (engineType === 'language_studio' && prompt.language === 'en')

  if (isLanguageChallenge) {
    const isSpeaking = challengeType === 'speaking_prompt'
    const isTranslate = challengeType === 'translate'
    const questionEs =
      typeof prompt.interaction_data?.question_es === 'string'
        ? prompt.interaction_data.question_es.trim()
        : ''
    const hideQuestionInitially = isSpeaking && supportLevel === 'exam' && !textRevealed

    const badgeConfig = isSpeaking
      ? {
          label: 'Speaking / Respuesta en inglés',
          icon: <Mic size={12} />,
          cls: 'border border-violet-300 bg-violet-50 text-violet-900 dark:border-violet-700/80 dark:bg-violet-950/50 dark:text-violet-200',
        }
      : isTranslate
        ? {
            label: 'Redactar en inglés',
            icon: <Languages size={12} />,
            cls: 'border border-teal-300 bg-teal-50 text-teal-900 dark:border-teal-700/80 dark:bg-teal-950/50 dark:text-teal-200',
          }
        : {
            label: 'Completar',
            icon: <PenLine size={12} />,
            cls: 'border border-sky-300 bg-sky-50 text-sky-900 dark:border-sky-700/80 dark:bg-sky-950/50 dark:text-sky-200',
          }

    const placeholderText = isSpeaking
      ? 'Write (or dictate) your answer in complete sentences in English...'
      : isTranslate
        ? 'Write your complete sentence(s) in natural English...'
        : 'Type the missing words or the complete sentence in English...'

    return (
      <div className="flex min-w-0 flex-col gap-2.5 rounded-md border border-slate-200 bg-white p-3 dark:border-slate-700 dark:bg-slate-900/60">
        <div className="flex flex-wrap items-center justify-between gap-2">
          <div className="flex flex-wrap items-center gap-1.5">
            <span className={`inline-flex items-center gap-1 rounded px-2 py-0.5 text-[11px] font-semibold ${badgeConfig.cls}`}>
              {badgeConfig.icon}
              {badgeConfig.label}
            </span>
            <span className="rounded border border-slate-300 bg-slate-100 px-1.5 py-0.5 font-mono text-[10px] font-semibold uppercase text-slate-700 dark:border-slate-600 dark:bg-slate-800 dark:text-slate-300">
              EN · {playbackRate}x
            </span>
          </div>

          <div className="flex flex-wrap items-center gap-1.5">
            <div
              className="inline-flex rounded border border-slate-300 bg-slate-50 p-0.5 dark:border-slate-600 dark:bg-slate-800"
              role="group"
              aria-label="Acento en inglés"
            >
              {(['us', 'gb'] as const).map((acc) => (
                <button
                  key={acc}
                  type="button"
                  aria-pressed={activeAccent === acc}
                  onClick={() => handleSelectAccent(acc)}
                  className={`rounded px-1.5 py-0.5 font-mono text-[10px] font-semibold uppercase transition ${
                    activeAccent === acc
                      ? 'bg-slate-900 text-white dark:bg-slate-100 dark:text-slate-900'
                      : 'text-slate-600 hover:bg-slate-200/70 dark:text-slate-300 dark:hover:bg-slate-700'
                  }`}
                >
                  {acc === 'us' ? 'US' : 'UK'}
                </button>
              ))}
            </div>

            <button
              type="button"
              onClick={() => void playEnglishPhrase()}
              className="inline-flex items-center gap-1 rounded border border-teal-300 bg-teal-50 px-2.5 py-1 text-[11px] font-semibold text-teal-900 hover:bg-teal-100 dark:border-teal-700 dark:bg-teal-950/50 dark:text-teal-200 dark:hover:bg-teal-900/60"
            >
              {loadingTts ? (
                <ProgressRing pct={ttsProgress.pct} size={12} />
              ) : playingTts ? (
                <Square size={11} />
              ) : (
                <Volume2 size={12} />
              )}
              {loadingTts
                ? `Audio ${ttsProgress.pct}%`
                : playingTts
                  ? 'Detener'
                  : hideQuestionInitially
                    ? 'Escuchar pregunta'
                    : supportLevel === 'guided'
                      ? 'Escuchar en inglés (0.8x)'
                      : 'Escuchar en inglés'}
            </button>

            {isSpeaking && supportLevel === 'exam' && (
              <button
                type="button"
                onClick={() => setTextRevealed((v) => !v)}
                className="inline-flex items-center gap-1 rounded border border-slate-300 bg-white px-2 py-1 text-[11px] font-medium text-slate-700 hover:bg-slate-100 dark:border-slate-600 dark:bg-slate-900 dark:text-slate-200 dark:hover:bg-slate-800"
              >
                {textRevealed ? <EyeOff size={12} /> : <Eye size={12} />}
                {textRevealed ? 'Ocultar texto' : 'Mostrar texto'}
              </button>
            )}

            {isSpeaking && micSupported && (
              <button
                type="button"
                disabled={transcribing}
                onClick={() => void toggleDictation()}
                className={`inline-flex items-center gap-1.5 rounded border px-2.5 py-1 text-[11px] font-semibold transition disabled:opacity-60 ${
                  dictating
                    ? 'border-rose-400 bg-rose-50 text-rose-800 hover:bg-rose-100 dark:border-rose-700 dark:bg-rose-950/60 dark:text-rose-200'
                    : transcribing
                      ? 'border-indigo-300 bg-indigo-50 text-indigo-800 dark:border-indigo-700 dark:bg-indigo-950/60 dark:text-indigo-200'
                      : 'border-slate-300 bg-white text-slate-700 hover:bg-slate-100 dark:border-slate-600 dark:bg-slate-900 dark:text-slate-200 dark:hover:bg-slate-800'
                }`}
              >
                {transcribing ? (
                  <ProgressRing pct={sttProgress.pct} size={12} />
                ) : dictating ? (
                  <MicOff size={12} />
                ) : (
                  <Mic size={12} />
                )}
                {transcribing
                  ? `Transcribiendo ${sttProgress.pct}%`
                  : dictating
                    ? `Detener (${recordingSeconds}s)`
                    : 'Dictar respuesta'}
              </button>
            )}
          </div>
        </div>

        {micNotice && (
          <p className="rounded border border-amber-200 bg-amber-50/70 px-2.5 py-1 text-[11px] text-amber-900 dark:border-amber-800/70 dark:bg-amber-950/35 dark:text-amber-200">
            {micNotice}
          </p>
        )}

        {hideQuestionInitially ? (
          <div className="flex flex-wrap items-center justify-between gap-2 rounded-md border border-dashed border-violet-300 bg-violet-50/50 px-3 py-2.5 text-xs text-violet-950 dark:border-violet-800 dark:bg-violet-950/30 dark:text-violet-200">
            <span>
              <strong>Pregunta {index + 1} (Modo Examen Real):</strong> escucha primero el audio en inglés a velocidad
              natural (1.0x) y responde sin leer el texto.
            </span>
          </div>
        ) : (
          <span className="break-words text-sm font-medium text-slate-900 dark:text-slate-100">
            {index + 1}. {cleanQuestion}
          </span>
        )}

        {isSpeaking && supportLevel !== 'exam' && questionEs && (
          <div className="flex flex-col gap-1">
            <button
              type="button"
              onClick={() => setShowTranslation((v) => !v)}
              aria-pressed={showTranslation}
              className="inline-flex w-fit items-center gap-1 rounded border border-slate-300 bg-white px-2 py-0.5 text-[11px] font-medium text-slate-600 hover:bg-slate-100 dark:border-slate-600 dark:bg-slate-900 dark:text-slate-300 dark:hover:bg-slate-800"
            >
              <Languages size={11} />
              {showTranslation ? 'Ocultar traducción' : 'Traducir enunciado'}
            </button>
            {showTranslation && (
              <span className="break-words rounded border border-slate-200 bg-slate-50 px-2.5 py-1.5 text-xs text-slate-700 dark:border-slate-700 dark:bg-slate-800/60 dark:text-slate-300">
                {questionEs}
              </span>
            )}
          </div>
        )}

        {supportLevel === 'guided' && (
          <div className="flex items-start gap-2 rounded border border-teal-200 bg-teal-50/60 px-2.5 py-1.5 text-xs text-teal-950 dark:border-teal-800/70 dark:bg-teal-950/30 dark:text-teal-200">
            <Lightbulb size={13} className="mt-0.5 shrink-0 text-teal-600 dark:text-teal-400" />
            <span className="break-words">{buildGuidedHint(challengeType, prompt.rubric_points, cleanQuestion)}</span>
          </div>
        )}

        <textarea
          value={value ?? ''}
          onChange={(e) => onChange(e.target.value)}
          rows={isSpeaking ? 4 : 3}
          aria-label={`Respuesta pregunta ${index + 1}`}
          className="w-full rounded-md border border-slate-300 bg-white p-2 text-sm focus:outline-none focus-visible:ring-2 focus-visible:ring-slate-500 dark:border-slate-600 dark:bg-slate-900"
          placeholder={placeholderText}
        />
      </div>
    )
  }

  if (challengeType === 'debug' || challengeType === 'implement') {
    const isDebug = challengeType === 'debug'
    const currentCode = value !== undefined ? value : starterCode
    const isModified = currentCode.trim() !== starterCode.trim()

    return (
      <div className="flex min-w-0 flex-col gap-2 rounded-md border border-slate-200 bg-white p-3 dark:border-slate-700 dark:bg-slate-900/60">
        <div className="flex flex-wrap items-center justify-between gap-2">
          <div className="flex flex-wrap items-center gap-1.5">
            <span
              className={`inline-flex items-center gap-1 rounded px-2 py-0.5 text-[11px] font-semibold ${
                isDebug
                  ? 'border border-amber-300 bg-amber-50 text-amber-900 dark:border-amber-700/80 dark:bg-amber-950/50 dark:text-amber-200'
                  : 'border border-indigo-300 bg-indigo-50 text-indigo-900 dark:border-indigo-700/80 dark:bg-indigo-950/50 dark:text-indigo-200'
              }`}
            >
              {isDebug ? <Bug size={12} /> : <Code2 size={12} />}
              {isDebug ? 'Corregir bug' : 'Implementar'}
            </span>
            <span className="rounded border border-slate-300 bg-slate-100 px-1.5 py-0.5 font-mono text-[10px] font-semibold uppercase text-slate-700 dark:border-slate-600 dark:bg-slate-800 dark:text-slate-300">
              {langLabel}
            </span>
            {starterCode && (
              <span
                className={`text-[11px] font-medium ${
                  isModified
                    ? 'text-emerald-600 dark:text-emerald-400'
                    : 'text-slate-500 dark:text-slate-400'
                }`}
              >
                {isModified ? 'Código editado' : 'Edita el código para responder'}
              </span>
            )}
          </div>

          {starterCode && (
            <button
              type="button"
              onClick={() => onChange(starterCode)}
              disabled={!isModified}
              className="inline-flex items-center gap-1 rounded border border-slate-300 bg-white px-2 py-1 text-[11px] font-medium text-slate-700 hover:bg-slate-100 disabled:opacity-40 dark:border-slate-600 dark:bg-slate-900 dark:text-slate-200 dark:hover:bg-slate-800"
            >
              <RotateCcw size={11} />
              Restaurar código inicial
            </button>
          )}
        </div>

        <span className="break-words text-sm font-medium">
          {index + 1}. <MathText text={cleanQuestion} inline />
        </span>

        <div className="overflow-hidden rounded-md border border-slate-300 text-xs dark:border-slate-700">
          <CodeMirror
            value={currentCode}
            height="210px"
            theme={cmTheme}
            extensions={extensions}
            onChange={(val) => onChange(val)}
            basicSetup={{
              lineNumbers: true,
              foldGutter: false,
              highlightActiveLine: true,
              autocompletion: true,
            }}
          />
        </div>
      </div>
    )
  }

  if (challengeType === 'trace') {
    return (
      <div className="flex min-w-0 flex-col gap-2 rounded-md border border-slate-200 bg-white p-3 dark:border-slate-700 dark:bg-slate-900/60">
        <div className="flex flex-wrap items-center gap-1.5">
          <span className="inline-flex items-center gap-1 rounded border border-sky-300 bg-sky-50 px-2 py-0.5 text-[11px] font-semibold text-sky-900 dark:border-sky-700/80 dark:bg-sky-950/50 dark:text-sky-200">
            <Terminal size={12} />
            Traza de código
          </span>
          <span className="rounded border border-slate-300 bg-slate-100 px-1.5 py-0.5 font-mono text-[10px] font-semibold uppercase text-slate-700 dark:border-slate-600 dark:bg-slate-800 dark:text-slate-300">
            {langLabel}
          </span>
        </div>

        <span className="break-words text-sm font-medium">
          {index + 1}. <MathText text={cleanQuestion} inline />
        </span>

        {starterCode && (
          <div className="overflow-hidden rounded-md border border-slate-300 text-xs dark:border-slate-700">
            <CodeMirror
              value={starterCode}
              editable={false}
              readOnly={true}
              theme={cmTheme}
              extensions={extensions}
              basicSetup={{
                lineNumbers: true,
                foldGutter: false,
                highlightActiveLine: false,
              }}
            />
          </div>
        )}

        <label className="flex min-w-0 flex-col gap-1">
          <span className="text-xs font-medium text-slate-600 dark:text-slate-300">
            Salida exacta y explicación paso a paso de la traza:
          </span>
          <textarea
            value={value ?? ''}
            onChange={(e) => onChange(e.target.value)}
            rows={4}
            className="w-full rounded-md border border-slate-300 bg-white p-2 text-sm focus:outline-none focus-visible:ring-2 focus-visible:ring-slate-500 dark:border-slate-600 dark:bg-slate-900"
            placeholder="Escribe qué imprime/retorna exactamente y explica la traza línea por línea..."
          />
        </label>
      </div>
    )
  }

  return (
    <label className="flex min-w-0 flex-col gap-1.5">
      <span className="break-words text-sm font-medium">
        {index + 1}. <MathText text={cleanQuestion} inline />
      </span>
      <textarea
        value={value ?? ''}
        onChange={(e) => onChange(e.target.value)}
        rows={4}
        className="w-full rounded-md border border-slate-300 bg-white p-2 text-sm focus:outline-none focus-visible:ring-2 focus-visible:ring-slate-500 dark:border-slate-600 dark:bg-slate-900"
        placeholder="Tu respuesta..."
      />
    </label>
  )
}
