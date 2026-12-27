import { useEffect, useMemo, useRef, useState } from 'react'
import CodeMirror from '@uiw/react-codemirror'
import { oneDark } from '@codemirror/theme-one-dark'
import {
  Check,
  ChevronDown,
  ChevronUp,
  Clapperboard,
  Code2,
  Copy,
  FastForward,
  Film,
  Gauge,
  Languages,
  Loader2,
  MessageSquare,
  Pause,
  Play,
  RefreshCw,
  Rewind,
  Send,
  Square,
  Swords,
  Volume2,
} from 'lucide-react'
import type { ExplanationStyle } from '../../api/curriculum'
import {
  fetchNodeTtsBlob,
  fetchNodeTtsTimingsData,
  fetchPhraseTtsBlob,
  getNodeStoryboard,
  streamNodeStoryboard,
  type NodeStoryboardResponse,
  type PackNode,
  type StoryboardStreamProgress,
  type TtsAccent,
  type TtsSentenceTiming,
  type TtsWordTiming,
} from '../../api/study'
import { useAppStore } from '../../store/useAppStore'
import { useStudyStore } from '../../store/useStudyStore'
import { InlineMath, MathBlock, MathText } from '../common/MathText'
import { ProgressBar, ProgressRing, useTimedProgress } from '../common/ProgressIndicator'
import { getLanguageExtension } from './CodeChallengeInput'
import CinemaReelModal from './CinemaReelModal'
import CodeScenePlayer, { STORYBOARD_VARIANT_META } from './CodeScenePlayer'
import {
  splitStoryParagraphSentences,
  useSpeech,
  type StorySentence,
  type StoryWord,
} from './useSpeech'

interface Props {
  courseId: string
  engineType?: string
  node: PackNode
  worldMetaphor: string | null
  onEvaluate: () => void
  onRegenerateStory: () => Promise<void>
  onAskTutor: (ctx: { prompt: string; banner: string; autoSend?: boolean }) => void
}

function formatTime(sec: number): string {
  if (!Number.isFinite(sec) || sec < 0) return '0:00'
  const m = Math.floor(sec / 60)
  const s = Math.floor(sec % 60)
  return `${m}:${s < 10 ? '0' : ''}${s}`
}

function buildSentenceWindows(
  sentences: { text: string }[],
  serverTimings: TtsSentenceTiming[],
  audioDuration: number,
): { start: number; end: number }[] {
  if (sentences.length === 0) return []

  if (serverTimings.length === sentences.length) {
    return serverTimings.map((t, idx) => {
      const nextStart = idx < serverTimings.length - 1 ? serverTimings[idx + 1].start : undefined
      const endVal =
        nextStart !== undefined ? Math.max(t.end, nextStart) : Math.max(t.end, audioDuration || t.end)
      return { start: t.start, end: endVal }
    })
  }

  const lastTimingEnd = serverTimings.length > 0 ? serverTimings[serverTimings.length - 1].end : 0
  const totalDuration = audioDuration > 0 ? audioDuration : lastTimingEnd
  if (totalDuration <= 0) {
    return sentences.map((_, i) => ({ start: i * 3, end: (i + 1) * 3 }))
  }

  const lengths = sentences.map((s) => Math.max(1, s.text.length))
  const totalChars = lengths.reduce((acc, n) => acc + n, 0)
  let accChars = 0

  return lengths.map((len, idx) => {
    const start = (accChars / totalChars) * totalDuration
    accChars += len
    const end = idx === lengths.length - 1 ? totalDuration : (accChars / totalChars) * totalDuration
    return {
      start: Math.round(start * 1000) / 1000,
      end: Math.round(end * 1000) / 1000,
    }
  })
}

function buildWordWindows(
  sentences: StorySentence[],
  flatWords: StoryWord[],
  sentenceWindows: { start: number; end: number }[],
  serverWords: TtsWordTiming[],
): { start: number; end: number; sentenceIndex: number }[] {
  if (flatWords.length === 0) return []

  if (serverWords.length === flatWords.length) {
    return flatWords.map((fw, idx) => {
      const sw = serverWords[idx]
      const nextStart = idx < serverWords.length - 1 ? serverWords[idx + 1].start : undefined
      const endVal = nextStart !== undefined ? Math.max(sw.end, nextStart) : sw.end
      return {
        start: sw.start,
        end: Math.max(sw.start + 0.04, endVal),
        sentenceIndex: fw.sentenceIndex,
      }
    })
  }

  if (serverWords.length > 0) {
    // Mapear cada palabra del DOM proporcionalmente sobre los eventos WordBoundary reales de edge-tts
    const totalServer = serverWords.length
    const totalDom = flatWords.length
    return flatWords.map((fw, idx) => {
      const mappedIdx = Math.min(
        totalServer - 1,
        Math.floor((idx / Math.max(1, totalDom)) * totalServer),
      )
      const nextMappedIdx = Math.min(
        totalServer - 1,
        Math.floor(((idx + 1) / Math.max(1, totalDom)) * totalServer),
      )
      const start = serverWords[mappedIdx].start
      const rawEnd =
        nextMappedIdx > mappedIdx
          ? serverWords[nextMappedIdx].start
          : serverWords[mappedIdx].end
      return {
        start,
        end: Math.max(start + 0.04, rawEnd),
        sentenceIndex: fw.sentenceIndex,
      }
    })
  }

  // Fallback proporcional por palabra dentro de cada ventana de oracion (excluyendo inlineMath con indice -1)
  const out: { start: number; end: number; sentenceIndex: number }[] = []
  sentences.forEach((sent, sIdx) => {
    const sWin = sentenceWindows[sIdx] ?? { start: sIdx * 3, end: (sIdx + 1) * 3 }
    const sWords = sent.words.filter((w) => w.globalWordIndex >= 0)
    if (sWords.length === 0) return
    const sDur = Math.max(0.15, sWin.end - sWin.start)
    const weights = sWords.map((w) => Math.max(1, w.text.length))
    const totalW = weights.reduce((a, b) => a + b, 0)
    let acc = 0
    sWords.forEach((w, wIdx) => {
      const wStart = sWin.start + (acc / totalW) * sDur
      acc += weights[wIdx]
      const wEnd = wIdx === sWords.length - 1 ? sWin.end : sWin.start + (acc / totalW) * sDur
      out.push({
        start: Math.round(wStart * 1000) / 1000,
        end: Math.round(Math.max(wStart + 0.04, wEnd) * 1000) / 1000,
        sentenceIndex: w.sentenceIndex,
      })
    })
  })
  return out
}

export default function StoryTab({
  courseId,
  engineType,
  node,
  worldMetaphor,
  onEvaluate,
  onRegenerateStory,
  onAskTutor,
}: Props) {
  const resolvedEngine = engineType || 'concept_tree'
  const isCodeLab = resolvedEngine === 'code_lab'
  const supportsCinemaReel =
    resolvedEngine === 'code_lab' ||
    resolvedEngine === 'concept_tree' ||
    resolvedEngine === 'math_lab'
  const explanationStyle = useStudyStore((s) => s.explanationStyle)
  const setExplanationStyle = useStudyStore((s) => s.setExplanationStyle)
  const speech = useSpeech(node.story_script)
  const audioRef = useRef<HTMLAudioElement | null>(null)
  const blobUrlRef = useRef<string | null>(null)
  const ttsAbortRef = useRef<AbortController | null>(null)
  const ttsRequestTokenRef = useRef(0)
  const storyboardAbortRef = useRef<AbortController | null>(null)
  const sentenceRefs = useRef<Record<number, HTMLSpanElement | null>>({})
  const wordRefs = useRef<Record<number, HTMLSpanElement | null>>({})
  const lastManualScrollRef = useRef<number>(0)

  const [mode, setMode] = useState<'neural' | 'fallback'>('neural')
  const [loadingAudio, setLoadingAudio] = useState(false)
  const [audioProgressPct, setAudioProgressPct] = useState(0)
  const [playing, setPlaying] = useState(false)
  const [rate, setRate] = useState(1.0)
  const [currentTime, setCurrentTime] = useState(0)
  const [duration, setDuration] = useState(0)
  const [serverTimings, setServerTimings] = useState<TtsSentenceTiming[]>([])
  const [serverWords, setServerWords] = useState<TtsWordTiming[]>([])
  const [regenerating, setRegenerating] = useState(false)
  const regenProgress = useTimedProgress(
    regenerating,
    [
      { atPct: 0, label: 'Analizando conceptos y enfoque seleccionado...' },
      { atPct: 35, label: 'Redactando nueva explicación clara...' },
      { atPct: 72, label: 'Ajustando ejemplos y términos clave...' },
    ],
    7500,
  )
  const [quickQuestion, setQuickQuestion] = useState('')
  const [englishAccent, setEnglishAccent] = useState<TtsAccent>(() => {
    try {
      const stored = window.localStorage.getItem('brotal_tts_accent')
      if (stored === 'us' || stored === 'gb') return stored
    } catch {
      // Ignore storage errors
    }
    return 'us'
  })

  const handleEnglishAccentChange = (nextAccent: TtsAccent) => {
    setEnglishAccent(nextAccent)
    try {
      window.localStorage.setItem('brotal_tts_accent', nextAccent)
    } catch {
      // Ignore storage errors
    }
  }

  const [cinemaOpen, setCinemaOpen] = useState(false)
  const [storyboard, setStoryboard] = useState<NodeStoryboardResponse | null>(null)
  const [playerOpen, setPlayerOpen] = useState(false)
  const [generatingStoryboard, setGeneratingStoryboard] = useState(false)
  const [storyboardProgress, setStoryboardProgress] = useState<StoryboardStreamProgress | null>(
    null,
  )
  const [storyboardError, setStoryboardError] = useState<string | null>(null)

  // Cerrar Modo Cine automáticamente al cambiar de nodo o curso
  useEffect(() => {
    setCinemaOpen(false)
  }, [courseId, node.id])

  const {
    blocks: storyBlocks,
    flat: flatSentences,
    flatWords,
  } = useMemo(() => splitStoryParagraphSentences(node.story_script), [node.story_script])

  const sentenceWindows = useMemo(
    () => buildSentenceWindows(flatSentences, serverTimings, duration),
    [flatSentences, serverTimings, duration],
  )

  const wordWindows = useMemo(
    () => buildWordWindows(flatSentences, flatWords, sentenceWindows, serverWords),
    [flatSentences, flatWords, sentenceWindows, serverWords],
  )

  // Loop de alta frecuencia (requestAnimationFrame) mientras el audio neural esta reproduciendose
  useEffect(() => {
    if (!playing || mode !== 'neural') return
    let rafId = 0
    const tick = () => {
      if (audioRef.current && !audioRef.current.paused) {
        setCurrentTime(audioRef.current.currentTime)
        rafId = window.requestAnimationFrame(tick)
      }
    }
    rafId = window.requestAnimationFrame(tick)
    return () => {
      if (rafId) window.cancelAnimationFrame(rafId)
    }
  }, [playing, mode])

  // Detectar scroll manual del usuario para no secuestrar el scroll durante auto-seguimiento
  useEffect(() => {
    const markManualScroll = () => {
      lastManualScrollRef.current = Date.now()
    }
    window.addEventListener('wheel', markManualScroll, { passive: true })
    window.addEventListener('touchmove', markManualScroll, { passive: true })
    return () => {
      window.removeEventListener('wheel', markManualScroll)
      window.removeEventListener('touchmove', markManualScroll)
    }
  }, [])

  const cancelPendingTts = () => {
    ttsRequestTokenRef.current += 1
    if (ttsAbortRef.current) {
      ttsAbortRef.current.abort()
      ttsAbortRef.current = null
    }
    setLoadingAudio(false)
    setAudioProgressPct(0)
  }

  // Avance compacto en % mientras edge-tts sintetiza el audio (sin ocupar barra extra)
  useEffect(() => {
    if (!loadingAudio) return
    const startedAt = Date.now()
    const expectedMs = Math.max(2400, Math.min(12000, flatWords.length * 24))
    setAudioProgressPct(6)
    const id = window.setInterval(() => {
      const elapsed = Date.now() - startedAt
      const pct = Math.min(94, Math.round(6 + 88 * (1 - Math.exp((-elapsed / expectedMs) * 2.1))))
      setAudioProgressPct(pct)
    }, 120)
    return () => window.clearInterval(id)
  }, [loadingAudio, flatWords.length])

  // Limpiar audio y cancelar descargas pendientes al cambiar de nodo o de story_script
  useEffect(() => {
    cancelPendingTts()
    if (audioRef.current) {
      audioRef.current.pause()
      audioRef.current = null
    }
    if (blobUrlRef.current) {
      URL.revokeObjectURL(blobUrlRef.current)
      blobUrlRef.current = null
    }
    setPlaying(false)
    setCurrentTime(0)
    setDuration(0)
    setServerTimings([])
    setServerWords([])
    setMode('neural')
    return () => {
      cancelPendingTts()
      if (audioRef.current) {
        audioRef.current.pause()
        audioRef.current = null
      }
      if (blobUrlRef.current) {
        URL.revokeObjectURL(blobUrlRef.current)
        blobUrlRef.current = null
      }
    }
  }, [courseId, node.id, node.story_script])

  const loadNeuralAudio = async (opts?: { seekToWordIdx?: number; seekToSentenceIdx?: number }) => {
    cancelPendingTts()
    const token = ttsRequestTokenRef.current
    const controller = new AbortController()
    ttsAbortRef.current = controller
    setLoadingAudio(true)
    try {
      const blob = await fetchNodeTtsBlob(courseId, node.id, controller.signal)
      if (token !== ttsRequestTokenRef.current || controller.signal.aborted) return
      setAudioProgressPct(97)
      const fetchedData = await fetchNodeTtsTimingsData(courseId, node.id, controller.signal)
      if (token !== ttsRequestTokenRef.current || controller.signal.aborted) return
      setAudioProgressPct(100)
      setServerTimings(fetchedData.sentences)
      setServerWords(fetchedData.words)

      if (blobUrlRef.current) {
        URL.revokeObjectURL(blobUrlRef.current)
      }
      const url = URL.createObjectURL(blob)
      blobUrlRef.current = url
      const audio = new Audio(url)
      audio.playbackRate = rate
      audio.addEventListener('timeupdate', () => setCurrentTime(audio.currentTime))
      audio.addEventListener('loadedmetadata', () => {
        const dur = audio.duration || 0
        setDuration(dur)
        const sWins = buildSentenceWindows(flatSentences, fetchedData.sentences, dur)
        const wWins = buildWordWindows(flatSentences, flatWords, sWins, fetchedData.words)
        if (opts?.seekToWordIdx !== undefined) {
          const target = wWins[opts.seekToWordIdx]?.start ?? 0
          audio.currentTime = target
          setCurrentTime(target)
        } else if (opts?.seekToSentenceIdx !== undefined) {
          const target = sWins[opts.seekToSentenceIdx]?.start ?? 0
          audio.currentTime = target
          setCurrentTime(target)
        }
      })
      audio.addEventListener('play', () => setPlaying(true))
      audio.addEventListener('pause', () => setPlaying(false))
      audio.addEventListener('ended', () => {
        setPlaying(false)
        setCurrentTime(0)
      })
      if (token !== ttsRequestTokenRef.current || controller.signal.aborted) {
        URL.revokeObjectURL(url)
        blobUrlRef.current = null
        return
      }
      audioRef.current = audio
      await audio.play()
    } catch {
      // Si fue cancelado por cambio de nodo, "Detener" u "Otra explicación", descartar sin activar fallback
      if (token !== ttsRequestTokenRef.current || controller.signal.aborted) return
      // Fallback offline a speechSynthesis del navegador
      setMode('fallback')
      speech.setRate(rate)
      if (opts?.seekToSentenceIdx !== undefined) {
        speech.playFromSentence(opts.seekToSentenceIdx)
      } else {
        speech.play()
      }
    } finally {
      if (token === ttsRequestTokenRef.current) {
        ttsAbortRef.current = null
        setLoadingAudio(false)
        setAudioProgressPct(0)
      }
    }
  }

  const togglePlay = async () => {
    if (mode === 'fallback') {
      if (speech.state === 'playing') speech.pause()
      else speech.play()
      return
    }

    if (audioRef.current) {
      if (playing) {
        audioRef.current.pause()
      } else {
        await audioRef.current.play()
      }
      return
    }

    await loadNeuralAudio()
  }

  const handleWordClick = async (globalWordIdx: number, sentenceIdx: number) => {
    if (mode === 'fallback') {
      speech.playFromSentence(sentenceIdx)
      return
    }

    if (audioRef.current) {
      const targetStart =
        wordWindows[globalWordIdx]?.start ?? sentenceWindows[sentenceIdx]?.start ?? 0
      audioRef.current.currentTime = targetStart
      setCurrentTime(targetStart)
      if (!playing) {
        await audioRef.current.play()
      }
      return
    }

    await loadNeuralAudio({ seekToWordIdx: globalWordIdx, seekToSentenceIdx: sentenceIdx })
  }

  const stopAudio = () => {
    cancelPendingTts()
    if (mode === 'fallback') {
      speech.stop()
      return
    }
    if (audioRef.current) {
      audioRef.current.pause()
      audioRef.current.currentTime = 0
      setCurrentTime(0)
      setPlaying(false)
    }
  }

  const seekBy = (delta: number) => {
    if (!audioRef.current) return
    const next = Math.max(0, Math.min(duration || Infinity, audioRef.current.currentTime + delta))
    audioRef.current.currentTime = next
    setCurrentTime(next)
  }

  const onSeekSlider = (val: number) => {
    if (!audioRef.current) return
    audioRef.current.currentTime = val
    setCurrentTime(val)
  }

  const changeRate = (nextRate: number) => {
    setRate(nextRate)
    speech.setRate(nextRate)
    if (audioRef.current) {
      audioRef.current.playbackRate = nextRate
    }
  }

  // Precarga silenciosa del storyboard guardado en SQLite (exclusivo para code_lab)
  useEffect(() => {
    storyboardAbortRef.current?.abort()
    storyboardAbortRef.current = null
    setGeneratingStoryboard(false)
    setStoryboardProgress(null)
    setStoryboardError(null)
    setStoryboard(null)
    setPlayerOpen(false)

    if (!isCodeLab) return

    const controller = new AbortController()
    getNodeStoryboard(courseId, node.id, controller.signal)
      .then((saved) => {
        if (controller.signal.aborted) return
        setStoryboard(saved)
        setPlayerOpen(false)
      })
      .catch(() => {
        if (controller.signal.aborted) return
        setStoryboard(null)
        setPlayerOpen(false)
      })

    return () => {
      controller.abort()
      storyboardAbortRef.current?.abort()
      storyboardAbortRef.current = null
    }
  }, [courseId, node.id, isCodeLab])

  const runStoryboardGeneration = async (force: boolean) => {
    if (!isCodeLab) return
    storyboardAbortRef.current?.abort()
    const ctrl = new AbortController()
    storyboardAbortRef.current = ctrl
    setPlayerOpen(true)
    setGeneratingStoryboard(true)
    setStoryboardError(null)
    setStoryboardProgress({
      stage: 'analyzing',
      pct: 8,
      label: 'Analizando explicación y eligiendo visualización...',
    })

    try {
      const generated = await streamNodeStoryboard(courseId, node.id, {
        force,
        onProgress: (p) => {
          if (!ctrl.signal.aborted) setStoryboardProgress(p)
        },
        signal: ctrl.signal,
      })
      if (ctrl.signal.aborted) return
      setStoryboard(generated)
      setStoryboardProgress({
        stage: 'done',
        pct: 100,
        label: 'Ejemplo paso a paso listo',
      })
    } catch (err) {
      if (ctrl.signal.aborted) return
      setStoryboardError(
        err instanceof Error ? err.message : 'No se pudo generar el ejemplo paso a paso.',
      )
    } finally {
      if (storyboardAbortRef.current === ctrl) {
        storyboardAbortRef.current = null
        setGeneratingStoryboard(false)
      }
    }
  }

  const handleRegenerate = async () => {
    stopAudio()
    storyboardAbortRef.current?.abort()
    storyboardAbortRef.current = null
    setGeneratingStoryboard(false)
    setStoryboardProgress(null)
    setStoryboardError(null)
    setStoryboard(null)
    setPlayerOpen(false)
    setRegenerating(true)
    try {
      await onRegenerateStory()
    } catch {
      // Si hay limite de cuota/presupuesto, el modal global informa al usuario sin perder la historia actual
    } finally {
      setRegenerating(false)
    }
  }

  const isPlaying = mode === 'fallback' ? speech.state === 'playing' : playing

  const activeWordIndex = useMemo(() => {
    if (mode === 'fallback') return null
    if (!playing && currentTime <= 0) return null
    if (wordWindows.length === 0) return null
    for (let i = 0; i < wordWindows.length; i++) {
      const w = wordWindows[i]
      if (currentTime >= w.start && currentTime < w.end) {
        return i
      }
    }
    if (currentTime >= wordWindows[wordWindows.length - 1].start) {
      return wordWindows.length - 1
    }
    return 0
  }, [currentTime, mode, playing, wordWindows])

  const activeSentenceIndex = useMemo(() => {
    if (mode === 'fallback') {
      return speech.activeSentenceIndex
    }
    if (activeWordIndex !== null && wordWindows[activeWordIndex]) {
      return wordWindows[activeWordIndex].sentenceIndex
    }
    if (!playing && currentTime <= 0) return null
    if (sentenceWindows.length === 0) return null
    for (let i = 0; i < sentenceWindows.length; i++) {
      const w = sentenceWindows[i]
      if (currentTime >= w.start && currentTime < w.end) {
        return i
      }
    }
    if (currentTime >= sentenceWindows[sentenceWindows.length - 1].start) {
      return sentenceWindows.length - 1
    }
    return 0
  }, [activeWordIndex, currentTime, mode, playing, sentenceWindows, speech.activeSentenceIndex, wordWindows])

  // Auto-scroll suave a la palabra/oracion activa sin secuestrar el scroll manual
  useEffect(() => {
    if (!isPlaying) return
    if (Date.now() - lastManualScrollRef.current < 2500) return
    const targetEl =
      (activeWordIndex !== null ? wordRefs.current[activeWordIndex] : null) ??
      (activeSentenceIndex !== null ? sentenceRefs.current[activeSentenceIndex] : null)
    if (targetEl && typeof targetEl.scrollIntoView === 'function') {
      targetEl.scrollIntoView({ behavior: 'smooth', block: 'nearest' })
    }
  }, [activeWordIndex, activeSentenceIndex, isPlaying])

  const regenerateControls = (
    <div className="flex flex-wrap items-center gap-1.5">
      <select
        aria-label="Estilo de explicación"
        value={explanationStyle}
        onChange={(e) => setExplanationStyle(e.target.value as ExplanationStyle)}
        className="rounded border border-slate-300 bg-white px-2 py-1 text-xs text-slate-700 dark:border-slate-600 dark:bg-slate-900 dark:text-slate-200"
      >
        <option value="narrative">Estilo: Narrativo</option>
        <option value="direct">Estilo: Directo</option>
        <option value="structured">Estilo: Estructurado</option>
      </select>
      <button
        type="button"
        disabled={regenerating}
        onClick={handleRegenerate}
        title="Genera otra explicación usando el estilo pedagógico seleccionado"
        className="inline-flex shrink-0 items-center gap-1.5 rounded border border-slate-300 bg-white px-2.5 py-1 text-xs font-medium hover:bg-slate-100 disabled:opacity-50 dark:border-slate-600 dark:bg-slate-900 dark:hover:bg-slate-800"
      >
        <RefreshCw size={13} />
        {regenerating ? 'Re-explicando...' : 'Otra explicación'}
      </button>
    </div>
  )

  return (
    <div className="flex min-w-0 max-w-full flex-col gap-4">
      {worldMetaphor && (
        <div className="flex flex-wrap items-center justify-between gap-2 rounded-md border border-slate-200 bg-slate-50 px-3 py-2 text-sm dark:border-slate-700 dark:bg-slate-800/60">
          <div className="min-w-0 flex-1">
            <span className="text-xs font-medium uppercase tracking-wide text-slate-500 dark:text-slate-400">
              Mundo
            </span>
            <div className="break-words font-medium">{worldMetaphor}</div>
          </div>
          {regenerateControls}
        </div>
      )}

      {!worldMetaphor && (
        <div className="flex flex-wrap items-center justify-between gap-2">
          <p className="min-w-0 flex-1 break-words text-sm text-slate-600 dark:text-slate-300">
            <MathText text={node.summary} inline />
          </p>
          {regenerateControls}
        </div>
      )}

      {worldMetaphor && (
        <p className="break-words text-sm text-slate-600 dark:text-slate-300">
          <MathText text={node.summary} inline />
        </p>
      )}

      {regenerating && (
        <ProgressBar
          pct={regenProgress.pct}
          label={regenProgress.label}
          elapsedSec={regenProgress.elapsedSec}
        />
      )}

      {supportsCinemaReel && (
        <div className="flex flex-wrap items-center justify-between gap-3 rounded-lg border border-indigo-200 bg-gradient-to-r from-indigo-50/90 via-white to-slate-50 px-3.5 py-2.5 dark:border-indigo-800/70 dark:from-indigo-950/50 dark:via-slate-900 dark:to-slate-900">
          <div className="flex min-w-0 items-center gap-2.5">
            <span className="inline-flex h-8 w-8 shrink-0 items-center justify-center rounded-lg bg-indigo-600 text-white shadow-xs dark:bg-indigo-500">
              <Film size={16} />
            </span>
            <div className="min-w-0">
              <div className="text-xs font-semibold text-slate-900 dark:text-slate-100">
                Explicación visual en 5 actos (~1 min)
              </div>
              <p className="truncate text-[11px] text-slate-600 dark:text-slate-400">
                Narración neural con escenas cinéticas y subtítulos palabra por palabra.
              </p>
            </div>
          </div>
          <button
            type="button"
            disabled={regenerating}
            onClick={() => {
              stopAudio()
              setCinemaOpen(true)
            }}
            className="inline-flex shrink-0 items-center gap-1.5 rounded-md bg-indigo-600 px-3.5 py-1.5 text-xs font-semibold text-white shadow-xs transition-colors hover:bg-indigo-500 disabled:opacity-50 dark:bg-indigo-500 dark:hover:bg-indigo-400"
          >
            <Film size={14} />
            Ver mini-video (Modo Cine)
          </button>
        </div>
      )}

      <div className="flex flex-col gap-2 rounded-md border border-slate-200 p-2.5 dark:border-slate-700">
        <div className="flex flex-wrap items-center gap-2">
          <Volume2 size={16} className="text-slate-500" />
          <button
            type="button"
            disabled={loadingAudio || regenerating}
            onClick={togglePlay}
            className="inline-flex items-center gap-1 rounded border border-slate-300 px-2.5 py-1 text-xs font-medium tabular-nums hover:bg-slate-100 disabled:opacity-60 dark:border-slate-600 dark:hover:bg-slate-800"
          >
            {loadingAudio ? (
              <Loader2 size={14} className="animate-spin" />
            ) : isPlaying ? (
              <Pause size={14} />
            ) : (
              <Play size={14} />
            )}
            {loadingAudio
              ? `Generando ${audioProgressPct}%`
              : isPlaying
                ? 'Pausar'
                : 'Escuchar'}
          </button>
          <button
            type="button"
            onClick={stopAudio}
            disabled={!isPlaying && currentTime === 0 && !loadingAudio}
            className="inline-flex items-center gap-1 rounded border border-slate-300 px-2 py-1 text-xs hover:bg-slate-100 disabled:opacity-40 dark:border-slate-600 dark:hover:bg-slate-800"
          >
            <Square size={14} /> Detener
          </button>
          {mode === 'neural' && (
            <>
              <button
                type="button"
                onClick={() => seekBy(-5)}
                disabled={!audioRef.current}
                title="Retroceder 5 segundos"
                className="inline-flex items-center gap-1 rounded border border-slate-300 px-2 py-1 text-xs hover:bg-slate-100 disabled:opacity-40 dark:border-slate-600 dark:hover:bg-slate-800"
              >
                <Rewind size={13} /> -5s
              </button>
              <button
                type="button"
                onClick={() => seekBy(5)}
                disabled={!audioRef.current}
                title="Adelantar 5 segundos"
                className="inline-flex items-center gap-1 rounded border border-slate-300 px-2 py-1 text-xs hover:bg-slate-100 disabled:opacity-40 dark:border-slate-600 dark:hover:bg-slate-800"
              >
                <FastForward size={13} /> +5s
              </button>
            </>
          )}
          <label className="ml-auto inline-flex items-center gap-1 text-xs text-slate-600 dark:text-slate-300">
            <Gauge size={14} />
            <select
              value={rate}
              onChange={(e) => changeRate(Number(e.target.value))}
              aria-label="Velocidad"
              className="rounded border border-slate-300 bg-transparent px-1 py-0.5 dark:border-slate-600"
            >
              {[1.0, 1.25, 1.5].map((r) => (
                <option key={r} value={r} className="text-slate-900">
                  {r}x
                </option>
              ))}
            </select>
          </label>
        </div>

        {mode === 'neural' && (
          <div className="flex items-center gap-2 text-xs text-slate-500">
            <span className="w-9 font-mono text-[11px]">{formatTime(currentTime)}</span>
            <input
              type="range"
              min={0}
              max={duration > 0 ? duration : 100}
              step={0.1}
              value={currentTime}
              disabled={!audioRef.current || duration === 0}
              onChange={(e) => onSeekSlider(Number(e.target.value))}
              aria-label="Barra de progreso de audio"
              className="h-1.5 flex-1 cursor-pointer accent-slate-900 dark:accent-slate-100"
            />
            <span className="w-9 text-right font-mono text-[11px]">{formatTime(duration)}</span>
          </div>
        )}

        <span className="text-[11px] text-slate-500 dark:text-slate-400">
          {mode === 'neural'
            ? 'Voz neural edge-tts en español · Haz clic en cualquier palabra para saltar a ese instante del audio.'
            : 'Fallback offline: síntesis de voz local del navegador · Haz clic en cualquier palabra u oración para escucharla.'}
        </span>
      </div>

      {isCodeLab && (
        <div className="flex min-w-0 flex-col gap-2">
          {!generatingStoryboard && (
            <div className="flex flex-wrap items-center gap-2">
              {storyboard === null ? (
                <button
                  type="button"
                  disabled={regenerating}
                  onClick={() => void runStoryboardGeneration(false)}
                  className="inline-flex items-center gap-1.5 rounded-md border border-slate-300 bg-white px-3 py-1.5 text-xs font-semibold text-slate-800 transition-colors hover:bg-slate-100 disabled:opacity-50 dark:border-slate-700 dark:bg-slate-900 dark:text-slate-100 dark:hover:bg-slate-800"
                >
                  <Clapperboard size={14} className="text-indigo-600 dark:text-indigo-400" />
                  Ejemplo paso a paso
                </button>
              ) : (
                <button
                  type="button"
                  onClick={() => setPlayerOpen((v) => !v)}
                  className="inline-flex items-center gap-1.5 rounded-md border border-slate-300 bg-white px-3 py-1.5 text-xs font-semibold text-slate-800 transition-colors hover:bg-slate-100 dark:border-slate-700 dark:bg-slate-900 dark:text-slate-100 dark:hover:bg-slate-800"
                >
                  <Clapperboard size={14} className="text-indigo-600 dark:text-indigo-400" />
                  <span>{playerOpen ? 'Ocultar ejemplo paso a paso' : 'Ejemplo paso a paso'}</span>
                  <span className="rounded bg-indigo-100 px-1.5 py-0.5 text-[10px] font-semibold text-indigo-800 dark:bg-indigo-950/80 dark:text-indigo-300">
                    {(STORYBOARD_VARIANT_META[storyboard.variant] ??
                      STORYBOARD_VARIANT_META.execution_trace
                    ).label}
                  </span>
                  {playerOpen ? <ChevronUp size={13} /> : <ChevronDown size={13} />}
                </button>
              )}
            </div>
          )}

          {(playerOpen || generatingStoryboard) && (
            <CodeScenePlayer
              courseId={courseId}
              nodeId={node.id}
              initialStoryboard={storyboard}
              generating={generatingStoryboard}
              progress={storyboardProgress}
              error={storyboardError}
              onRegenerate={() => void runStoryboardGeneration(true)}
              onClose={() => setPlayerOpen(false)}
            />
          )}
        </div>
      )}

      <article className="flex min-w-0 flex-col gap-3 break-words text-[15px] leading-relaxed">
        {storyBlocks.map((block, bIdx) => {
          if (block.type === 'code') {
            return (
              <StoryCodeBlock
                key={`code-${bIdx}`}
                courseId={courseId}
                language={block.language}
                code={block.code}
                englishAccent={englishAccent}
                onEnglishAccentChange={handleEnglishAccentChange}
              />
            )
          }

          if (block.type === 'table') {
            return (
              <StoryTableCard
                key={`table-${bIdx}`}
                headers={block.headers}
                rows={block.rows}
                accentTone={
                  resolvedEngine === 'language_studio'
                    ? 'teal'
                    : resolvedEngine === 'math_lab'
                      ? 'violet'
                      : 'indigo'
                }
              />
            )
          }

          if (block.type === 'math') {
            return <MathBlock key={`math-${bIdx}`} latex={block.latex} />
          }

          const pSentences = block.sentences
          return (
            <p key={`p-${block.paragraphIndex}-${bIdx}`} className="break-words">
              {pSentences.map((s, sIdx) => {
                const isActiveSentence = activeSentenceIndex === s.globalIndex
                return (
                  <span
                    key={s.globalIndex}
                    ref={(el) => {
                      sentenceRefs.current[s.globalIndex] = el
                    }}
                    className={`rounded-[2px] transition-colors ${
                      isActiveSentence ? 'bg-indigo-50/70 dark:bg-indigo-950/40' : ''
                    }`}
                  >
                    {(() => {
                      type WordRenderUnit =
                        | { kind: 'single'; word: StoryWord; endIdx: number }
                        | { kind: 'codeGroup'; groupId: number; words: StoryWord[]; endIdx: number }

                      const units: WordRenderUnit[] = []
                      let wi = 0
                      while (wi < s.words.length) {
                        const w = s.words[wi]
                        if (w.inlineCode && w.codeGroupId !== undefined) {
                          const gid = w.codeGroupId
                          const group: StoryWord[] = [w]
                          let wj = wi + 1
                          while (
                            wj < s.words.length &&
                            s.words[wj].inlineCode &&
                            s.words[wj].codeGroupId === gid
                          ) {
                            group.push(s.words[wj])
                            wj += 1
                          }
                          units.push({ kind: 'codeGroup', groupId: gid, words: group, endIdx: wj - 1 })
                          wi = wj
                        } else {
                          units.push({ kind: 'single', word: w, endIdx: wi })
                          wi += 1
                        }
                      }

                      return units.map((unit) => {
                        if (unit.kind === 'codeGroup') {
                          const groupHighlighted = unit.words.some((cw) => cw.highlighted)
                          return (
                            <span key={`cg-${s.globalIndex}-${unit.groupId}`}>
                              <code
                                className={`inline rounded border border-slate-200/90 bg-slate-100 px-1.5 py-0.5 font-mono text-[0.88em] text-slate-900 dark:border-slate-700/80 dark:bg-slate-800 dark:text-slate-100 ${
                                  groupHighlighted
                                    ? 'font-semibold ring-1 ring-amber-300/80 dark:ring-amber-700/70'
                                    : ''
                                }`}
                              >
                                {unit.words.map((cw, cIdx) => {
                                  const isActiveWord = activeWordIndex === cw.globalWordIndex
                                  return (
                                    <span key={cw.globalWordIndex}>
                                      <span
                                        ref={(el) => {
                                          wordRefs.current[cw.globalWordIndex] = el
                                        }}
                                        role="button"
                                        tabIndex={0}
                                        title="Clic para saltar a esta palabra en el audio"
                                        onClick={() =>
                                          void handleWordClick(cw.globalWordIndex, s.globalIndex)
                                        }
                                        onKeyDown={(e) => {
                                          if (e.key === 'Enter' || e.key === ' ') {
                                            e.preventDefault()
                                            void handleWordClick(cw.globalWordIndex, s.globalIndex)
                                          }
                                        }}
                                        className={`cursor-pointer rounded-[2px] transition-colors ${
                                          isActiveWord
                                            ? 'border-b-2 border-indigo-500 bg-indigo-200/90 text-slate-950 dark:border-indigo-400 dark:bg-indigo-800/80 dark:text-white'
                                            : 'hover:bg-slate-200/80 dark:hover:bg-slate-700/80'
                                        }`}
                                      >
                                        {cw.text}
                                      </span>
                                      {cIdx < unit.words.length - 1 ? ' ' : ''}
                                    </span>
                                  )
                                })}
                              </code>
                              {unit.endIdx < s.words.length - 1 ? ' ' : ''}
                            </span>
                          )
                        }

                        const w = unit.word
                        const wIdx = unit.endIdx
                        if (w.inlineMath) {
                          const firstSpokenWord = s.words.find((sw) => sw.globalWordIndex >= 0)
                          return (
                            <span key={`m-${s.globalIndex}-${w.wordInSentenceIndex}`}>
                              <span
                                role="button"
                                tabIndex={0}
                                title="Fórmula matemática (clic para saltar a esta oración en el audio)"
                                onClick={() =>
                                  void handleWordClick(
                                    firstSpokenWord ? firstSpokenWord.globalWordIndex : 0,
                                    s.globalIndex,
                                  )
                                }
                                onKeyDown={(e) => {
                                  if (e.key === 'Enter' || e.key === ' ') {
                                    e.preventDefault()
                                    void handleWordClick(
                                      firstSpokenWord ? firstSpokenWord.globalWordIndex : 0,
                                      s.globalIndex,
                                    )
                                  }
                                }}
                                className={`mx-0.5 inline-block cursor-pointer rounded px-1 py-0.5 align-baseline transition-colors hover:bg-violet-100/70 dark:hover:bg-violet-900/40 ${
                                  w.highlighted
                                    ? 'bg-amber-100/75 dark:bg-amber-900/35'
                                    : ''
                                }`}
                              >
                                <InlineMath latex={w.text} />
                              </span>
                              {wIdx < s.words.length - 1 ? ' ' : ''}
                            </span>
                          )
                        }

                        const isActiveWord = activeWordIndex === w.globalWordIndex
                        return (
                          <span key={w.globalWordIndex}>
                            <span
                              ref={(el) => {
                                wordRefs.current[w.globalWordIndex] = el
                              }}
                              role="button"
                              tabIndex={0}
                              title="Clic para saltar a esta palabra en el audio"
                              onClick={() => void handleWordClick(w.globalWordIndex, s.globalIndex)}
                              onKeyDown={(e) => {
                                if (e.key === 'Enter' || e.key === ' ') {
                                  e.preventDefault()
                                  void handleWordClick(w.globalWordIndex, s.globalIndex)
                                }
                              }}
                              className={`cursor-pointer rounded-[2px] transition-colors ${
                                w.inlineCode
                                  ? 'rounded bg-slate-100 px-1 font-mono text-[0.9em] dark:bg-slate-800'
                                  : ''
                              } ${
                                w.highlighted
                                  ? 'rounded-[2px] bg-amber-100/75 px-0.5 font-semibold text-slate-950 dark:bg-amber-900/35 dark:text-white'
                                  : ''
                              } ${
                                isActiveWord
                                  ? 'rounded-[2px] border-b-2 border-indigo-500 bg-indigo-100 dark:border-indigo-400 dark:bg-indigo-900/60'
                                  : 'hover:bg-slate-200/60 dark:hover:bg-slate-800/70'
                              }`}
                            >
                              {w.text}
                            </span>
                            {wIdx < s.words.length - 1 ? ' ' : ''}
                          </span>
                        )
                      })
                    })()}
                    {sIdx < pSentences.length - 1 ? ' ' : ''}
                  </span>
                )
              })}
            </p>
          )
        })}
      </article>

      <div className="flex flex-col gap-3 pt-1">
        <div className="flex flex-wrap items-center gap-2">
          <button
            type="button"
            onClick={onEvaluate}
            className="inline-flex items-center justify-center gap-2 rounded-md bg-slate-900 px-4 py-2 text-sm font-medium text-white hover:bg-slate-700 dark:bg-slate-100 dark:text-slate-900 dark:hover:bg-slate-300"
          >
            <Swords size={16} /> Evaluarme a ciegas
          </button>
        </div>

        <form
          onSubmit={(e) => {
            e.preventDefault()
            const q = quickQuestion.trim()
            if (!q) return
            setQuickQuestion('')
            onAskTutor({
              prompt: q,
              banner: `Consultando sobre la historia del nodo "${node.title}" (${node.block}).`,
              autoSend: true,
            })
          }}
          className="flex items-center gap-2 rounded-md border border-slate-200 bg-slate-50/70 p-2 dark:border-slate-700 dark:bg-slate-800/50"
        >
          <MessageSquare size={15} className="ml-1 shrink-0 text-slate-500 dark:text-slate-400" />
          <input
            type="text"
            value={quickQuestion}
            onChange={(e) => setQuickQuestion(e.target.value)}
            placeholder="¿Alguna duda sobre este tema? Pregúntale al tutor..."
            className="min-w-0 flex-1 rounded border border-slate-300 bg-white px-2.5 py-1.5 text-sm focus:outline-none focus-visible:ring-2 focus-visible:ring-indigo-500 dark:border-slate-600 dark:bg-slate-900"
          />
          <button
            type="submit"
            disabled={!quickQuestion.trim()}
            className="inline-flex shrink-0 items-center gap-1.5 rounded-md bg-indigo-600 px-3 py-1.5 text-xs font-semibold text-white hover:bg-indigo-500 disabled:opacity-40 dark:bg-indigo-500 dark:hover:bg-indigo-400"
          >
            <Send size={13} />
            Enviar
          </button>
        </form>
      </div>

      {supportsCinemaReel && (
        <CinemaReelModal
          courseId={courseId}
          nodeId={node.id}
          nodeTitle={node.title}
          open={cinemaOpen}
          onClose={() => setCinemaOpen(false)}
        />
      )}
    </div>
  )
}

function StoryCodeBlock({
  courseId,
  language,
  code,
  englishAccent,
  onEnglishAccentChange,
}: {
  courseId: string
  language: string
  code: string
  englishAccent: TtsAccent
  onEnglishAccentChange: (accent: TtsAccent) => void
}) {
  const theme = useAppStore((s) => s.theme)
  const [copied, setCopied] = useState(false)
  const [loadingVoice, setLoadingVoice] = useState(false)
  const [playingVoice, setPlayingVoice] = useState(false)
  const voiceProgress = useTimedProgress(
    loadingVoice,
    [{ atPct: 0, label: 'Generando audio...' }],
    3000,
  )
  const voiceAudioRef = useRef<HTMLAudioElement | null>(null)
  const voiceUrlRef = useRef<string | null>(null)
  const voiceAbortRef = useRef<AbortController | null>(null)

  const normLang = (language || '').trim().toLowerCase()
  const isEnglishExamples = normLang === 'en' || normLang === 'english' || normLang === 'en-us'
  const extensions = useMemo(() => getLanguageExtension(language), [language])
  const cmTheme = theme === 'dark' ? oneDark : 'light'
  const langLabel = (language || 'java').toUpperCase()

  const stopVoice = () => {
    voiceAbortRef.current?.abort()
    voiceAbortRef.current = null
    if (voiceAudioRef.current) {
      voiceAudioRef.current.pause()
      voiceAudioRef.current = null
    }
    if (voiceUrlRef.current) {
      URL.revokeObjectURL(voiceUrlRef.current)
      voiceUrlRef.current = null
    }
    setLoadingVoice(false)
    setPlayingVoice(false)
  }

  useEffect(() => () => stopVoice(), [code, englishAccent])

  const handlePlayEnglish = async () => {
    if (loadingVoice || playingVoice) {
      stopVoice()
      return
    }
    // Quitar traducciones entre parentesis y viñetas para pronunciar solo las frases en ingles
    const englishOnly = code
      .split('\n')
      .map((line) =>
        line
          .replace(/^[-*•]\s*/, '')
          .replace(/^(?:Affirmative|Negative|Question|Example\s*\d*|Afirmativa|Negativa|Pregunta)\s*:\s*/i, '')
          .replace(/\([^)]*\)/g, '')
          .trim(),
      )
      .filter(Boolean)
      .join('. ')
      .slice(0, 1150)

    if (!englishOnly) return
    setLoadingVoice(true)
    const ctrl = new AbortController()
    voiceAbortRef.current = ctrl
    try {
      const blob = await fetchPhraseTtsBlob(
        courseId,
        englishOnly,
        'en',
        englishAccent,
        ctrl.signal,
      )
      if (ctrl.signal.aborted) return
      const url = URL.createObjectURL(blob)
      voiceUrlRef.current = url
      const audio = new Audio(url)
      voiceAudioRef.current = audio
      audio.onended = () => setPlayingVoice(false)
      audio.onerror = () => setPlayingVoice(false)
      setLoadingVoice(false)
      setPlayingVoice(true)
      await audio.play()
    } catch {
      if (!ctrl.signal.aborted) {
        setLoadingVoice(false)
        setPlayingVoice(false)
      }
    }
  }

  const handleCopy = async () => {
    try {
      await navigator.clipboard.writeText(code)
      setCopied(true)
      window.setTimeout(() => setCopied(false), 1800)
    } catch {
      setCopied(false)
    }
  }

  if (isEnglishExamples) {
    const lines = code
      .split('\n')
      .map((l) => l.trim())
      .filter(Boolean)
    return (
      <div className="my-1 overflow-hidden rounded-md border border-sky-300/80 bg-sky-50/40 text-sm dark:border-sky-800/70 dark:bg-sky-950/25">
        <div className="flex flex-wrap items-center justify-between gap-2 border-b border-sky-200/80 bg-sky-100/60 px-3 py-1.5 dark:border-sky-800/60 dark:bg-sky-950/50">
          <span className="inline-flex items-center gap-1.5 text-[11px] font-semibold uppercase tracking-wide text-sky-900 dark:text-sky-200">
            <Languages size={13} className="text-sky-600 dark:text-sky-400" />
            Ejemplos en inglés
          </span>
          <div className="flex flex-wrap items-center gap-1.5">
            <div
              className="inline-flex rounded border border-sky-300 bg-white p-0.5 dark:border-sky-700 dark:bg-slate-900"
              role="group"
              aria-label="Acento en inglés"
            >
              {(['us', 'gb'] as const).map((acc) => (
                <button
                  key={acc}
                  type="button"
                  aria-pressed={englishAccent === acc}
                  onClick={() => onEnglishAccentChange(acc)}
                  className={`rounded px-1.5 py-0.5 font-mono text-[10px] font-semibold uppercase transition ${
                    englishAccent === acc
                      ? 'bg-sky-900 text-white dark:bg-sky-200 dark:text-slate-950'
                      : 'text-sky-800 hover:bg-sky-100 dark:text-sky-300 dark:hover:bg-sky-950'
                  }`}
                >
                  {acc === 'us' ? 'US' : 'UK'}
                </button>
              ))}
            </div>
            <button
              type="button"
              onClick={() => void handlePlayEnglish()}
              className="inline-flex items-center gap-1 rounded border border-sky-300 bg-white px-2 py-0.5 text-[11px] font-medium text-sky-900 hover:bg-sky-50 dark:border-sky-700 dark:bg-slate-900 dark:text-sky-200 dark:hover:bg-sky-950"
            >
              {loadingVoice ? (
                <ProgressRing pct={voiceProgress.pct} size={12} />
              ) : playingVoice ? (
                <Square size={11} />
              ) : (
                <Volume2 size={12} />
              )}
              {loadingVoice
                ? `Audio ${voiceProgress.pct}%`
                : playingVoice
                  ? 'Detener'
                  : 'Escuchar en inglés'}
            </button>
            <button
              type="button"
              onClick={() => void handleCopy()}
              className="inline-flex items-center gap-1 rounded border border-slate-300 bg-white px-2 py-0.5 text-[11px] font-medium text-slate-700 hover:bg-slate-100 dark:border-slate-600 dark:bg-slate-900 dark:text-slate-200 dark:hover:bg-slate-800"
            >
              {copied ? <Check size={12} className="text-emerald-500" /> : <Copy size={12} />}
              {copied ? 'Copiado' : 'Copiar'}
            </button>
          </div>
        </div>
        <ul className="flex flex-col gap-1.5 p-3 text-sm leading-relaxed text-slate-900 dark:text-slate-100">
          {lines.map((ln, idx) => (
            <li key={idx} className="break-words">
              {renderInlineCellText(ln.replace(/^[-*•]\s*/, ''))}
            </li>
          ))}
        </ul>
      </div>
    )
  }

  return (
    <div className="my-1 overflow-hidden rounded-md border border-slate-300 bg-slate-50 text-xs dark:border-slate-700 dark:bg-slate-900/80">
      <div className="flex items-center justify-between border-b border-slate-200 bg-slate-100/80 px-3 py-1.5 dark:border-slate-700 dark:bg-slate-800/80">
        <span className="inline-flex items-center gap-1.5 font-mono text-[11px] font-semibold uppercase text-slate-700 dark:text-slate-300">
          <Code2 size={13} className="text-indigo-600 dark:text-indigo-400" />
          Ejemplo · {langLabel}
        </span>
        <button
          type="button"
          onClick={() => void handleCopy()}
          className="inline-flex items-center gap-1 rounded border border-slate-300 bg-white px-2 py-0.5 text-[11px] font-medium text-slate-700 hover:bg-slate-100 dark:border-slate-600 dark:bg-slate-900 dark:text-slate-200 dark:hover:bg-slate-800"
        >
          {copied ? <Check size={12} className="text-emerald-500" /> : <Copy size={12} />}
          {copied ? 'Copiado' : 'Copiar'}
        </button>
      </div>
      <CodeMirror
        value={code}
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
  )
}

function renderInlineCellText(raw: string) {
  return <MathText text={raw} inline />
}

export function StoryTableCard({
  headers,
  rows,
  accentTone = 'teal',
}: {
  headers: string[]
  rows: string[][]
  accentTone?: 'teal' | 'indigo' | 'violet'
}) {
  const headerClasses =
    accentTone === 'teal'
      ? 'bg-teal-50/90 text-teal-950 dark:bg-teal-950/55 dark:text-teal-100'
      : accentTone === 'violet'
        ? 'bg-violet-50/90 text-violet-950 dark:bg-violet-950/55 dark:text-violet-100'
        : 'bg-indigo-50/90 text-indigo-950 dark:bg-indigo-950/55 dark:text-indigo-100'
  const borderClasses =
    accentTone === 'teal'
      ? 'border-teal-200/90 dark:border-teal-800/70'
      : accentTone === 'violet'
        ? 'border-violet-200/90 dark:border-violet-800/70'
        : 'border-indigo-200/90 dark:border-indigo-800/70'

  return (
    <div
      className={`my-1.5 overflow-x-auto rounded-lg border bg-white shadow-xs dark:bg-slate-900/75 ${borderClasses}`}
    >
      <table className="w-full min-w-[320px] border-collapse text-left text-xs sm:text-[13px]">
        <thead>
          <tr className={`border-b ${borderClasses} ${headerClasses}`}>
            {headers.map((h, idx) => (
              <th key={idx} className="px-3 py-2 font-semibold whitespace-nowrap">
                {renderInlineCellText(h)}
              </th>
            ))}
          </tr>
        </thead>
        <tbody className="divide-y divide-slate-200/80 dark:divide-slate-800">
          {rows.map((row, rIdx) => (
            <tr
              key={rIdx}
              className={
                rIdx % 2 === 1
                  ? 'bg-slate-50/70 dark:bg-slate-800/35'
                  : 'bg-white dark:bg-transparent'
              }
            >
              {headers.map((_, cIdx) => (
                <td
                  key={cIdx}
                  className={`px-3 py-2 align-top text-slate-800 dark:text-slate-200 ${
                    cIdx === 0 ? 'font-medium text-slate-950 dark:text-slate-100' : ''
                  }`}
                >
                  {renderInlineCellText(row[cIdx] ?? '')}
                </td>
              ))}
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  )
}
