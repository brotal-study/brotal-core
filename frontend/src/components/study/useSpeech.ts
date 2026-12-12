import { useCallback, useEffect, useMemo, useRef, useState } from 'react'
import { normalizeLatexDelimiters, preprocessMathMarkdown } from '../common/MathText'

export interface StoryWord {
  globalWordIndex: number
  sentenceIndex: number
  wordInSentenceIndex: number
  text: string
  inlineCode?: boolean
  codeGroupId?: number
  inlineMath?: boolean
  highlighted?: boolean
}

export interface StorySentence {
  globalIndex: number
  paragraphIndex: number
  text: string
  words: StoryWord[]
}

export interface StoryTable {
  headers: string[]
  rows: string[][]
}

export type StoryBlock =
  | {
      type: 'paragraph'
      paragraphIndex: number
      sentences: StorySentence[]
    }
  | {
      type: 'code'
      language: string
      code: string
    }
  | {
      type: 'table'
      headers: string[]
      rows: string[][]
    }
  | {
      type: 'math'
      latex: string
    }

const TABLE_SEP_RE = /^\s*\|?\s*:?-{2,}:?\s*(?:\|\s*:?-{2,}:?\s*)+\|?\s*$/

function parseTableRowCells(line: string): string[] {
  const trimmed = line.trim().replace(/^\|/, '').replace(/\|$/, '')
  return trimmed.split('|').map((c) => c.trim())
}

/** Extrae todas las tablas Markdown (incluso si el LLM las encerró en ```en / ```markdown). */
export function extractMarkdownTables(rawText: string): StoryTable[] {
  const unwrapped = rawText.replace(
    /```(?:en|english|markdown|md|text|txt)?[ \t]*\n([\s\S]*?)```/gi,
    '\n$1\n',
  )
  const withoutCodeFences = unwrapped.replace(/```[\s\S]*?```/g, '\n')
  const lines = withoutCodeFences.split('\n')
  const tables: StoryTable[] = []
  let i = 0
  while (i < lines.length) {
    if (i + 1 < lines.length && lines[i].includes('|') && TABLE_SEP_RE.test(lines[i + 1])) {
      const headers = parseTableRowCells(lines[i])
      i += 2
      const rows: string[][] = []
      while (i < lines.length && lines[i].includes('|') && lines[i].trim().length > 0) {
        const cells = parseTableRowCells(lines[i])
        if (cells.some((c) => c.length > 0)) {
          rows.push(cells)
        }
        i += 1
      }
      if (headers.length >= 2 && rows.length >= 1) {
        tables.push({ headers, rows })
      }
      continue
    }
    i += 1
  }
  return tables
}

function cleanSentenceDisplayText(sText: string): string {
  const currencySafe = preprocessMathMarkdown(sText)
  return currencySafe
    .replace(/(?<!\\)\$(?:\\.|[^$\\\n])+?(?<!\\)\$/g, ' ')
    .replace(/\\\$/g, '$')
    .replace(/\*\*([^*\n]+)\*\*/g, '$1')
    .replace(/\*\*/g, '')
    .replace(/`([^`\n]+)`/g, '$1')
    .replace(/`/g, '')
    .replace(/[ \t]+/g, ' ')
    .replace(/\s+([,.;:!?])/g, '$1')
    .trim()
}

function splitSentencesRespectingMath(paragraph: string): string[] {
  const safe = preprocessMathMarkdown(paragraph)
  const placeholders: string[] = []
  const masked = safe.replace(/(?<!\\)\$(?:\\.|[^$\\\n])+?(?<!\\)\$/g, (match) => {
    const idx = placeholders.length
    placeholders.push(match)
    return `__BROTAL_MATH_${idx}__`
  })
  const parts = masked
    .split(/(?<=[.!?])\s+/)
    .map((s) => s.trim())
    .filter(Boolean)
  const list = parts.length > 0 ? parts : [masked.trim()]
  return list
    .map((part) => part.replace(/__BROTAL_MATH_(\d+)__/g, (_m, idxStr: string) => placeholders[Number(idxStr)] ?? ''))
    .filter(Boolean)
}

function splitInlineMathSegments(segment: string): { kind: 'text' | 'math'; value: string }[] {
  const normalized = normalizeLatexDelimiters(segment)
  const out: { kind: 'text' | 'math'; value: string }[] = []
  let i = 0
  const n = normalized.length
  let buf = ''

  const flushText = () => {
    if (buf) {
      out.push({ kind: 'text', value: buf })
      buf = ''
    }
  }

  while (i < n) {
    if (normalized[i] === '\\' && i + 1 < n && normalized[i + 1] === '$') {
      buf += '\\$'
      i += 2
      continue
    }
    if (normalized[i] === '$' && normalized[i + 1] !== '$') {
      let end = -1
      let j = i + 1
      while (j < n) {
        if (normalized[j] === '\\' && j + 1 < n) {
          j += 2
          continue
        }
        if (normalized[j] === '\n') break
        if (normalized[j] === '$' && normalized[j + 1] !== '$') {
          end = j
          break
        }
        j += 1
      }
      if (end !== -1) {
        const latex = normalized.slice(i + 1, end).trim()
        if (latex.length > 0) {
          flushText()
          out.push({ kind: 'math', value: latex })
          i = end + 1
          continue
        }
      }
    }
    buf += normalized[i]
    i += 1
  }
  flushText()
  return out
}

function tokenizeSentenceWords(
  sText: string,
  sIdx: number,
  startGlobalWordIndex: number,
  flatWords: StoryWord[],
): { words: StoryWord[]; nextGlobalWordIndex: number } {
  const words: StoryWord[] = []
  let globalWordIndex = startGlobalWordIndex
  let wordInSentenceIndex = 0
  let nextCodeGroupId = 1
  const currencySafe = preprocessMathMarkdown(sText)

  // Separar segmentos con **negrita**, `codigo` y formulas atomicas $...$ sin mostrar marcadores crudos
  const boldSegments = currencySafe.split(/(\*\*[^*\n]+\*\*)/g).filter(Boolean)
  for (const bSeg of boldSegments) {
    const isBoldOuter = bSeg.length >= 4 && bSeg.startsWith('**') && bSeg.endsWith('**')
    const innerBold = isBoldOuter ? bSeg.slice(2, -2) : bSeg.replace(/\*\*/g, '')

    const codeSegments = innerBold.split(/(`[^`\n]+`)/g).filter(Boolean)
    for (const cSeg of codeSegments) {
      const isCode = cSeg.length >= 2 && cSeg.startsWith('`') && cSeg.endsWith('`')
      if (isCode) {
        const rawInner = cSeg.slice(1, -1)
        const hasInnerBold = rawInner.includes('**')
        const cleanSeg = rawInner.replace(/\*\*/g, '').replace(/`/g, '').replace(/\\\$/g, '$').trim()
        const tokens = cleanSeg.split(/\s+/).filter(Boolean)
        const codeGroupId = nextCodeGroupId++
        for (const wText of tokens) {
          const wItem: StoryWord = {
            globalWordIndex,
            sentenceIndex: sIdx,
            wordInSentenceIndex,
            text: wText,
            inlineCode: true,
            codeGroupId,
            highlighted: isBoldOuter || hasInnerBold,
          }
          globalWordIndex += 1
          wordInSentenceIndex += 1
          flatWords.push(wItem)
          words.push(wItem)
        }
        continue
      }

      const mathSegments = splitInlineMathSegments(cSeg)
      for (const mSeg of mathSegments) {
        if (mSeg.kind === 'math') {
          // Token atomico inline KaTeX: no se parte en palabras ni consume slot de flatWords (sincronia 1:1 con TTS)
          const mathItem: StoryWord = {
            globalWordIndex: -1,
            sentenceIndex: sIdx,
            wordInSentenceIndex,
            text: mSeg.value,
            inlineMath: true,
            highlighted: isBoldOuter,
          }
          wordInSentenceIndex += 1
          words.push(mathItem)
          continue
        }

        const hasInnerBold = mSeg.value.includes('**')
        const cleanSeg = mSeg.value.replace(/\*\*/g, '').replace(/`/g, '').replace(/\\\$/g, '$').trim()
        const tokens = cleanSeg.split(/\s+/).filter(Boolean)
        for (const wText of tokens) {
          const wItem: StoryWord = {
            globalWordIndex,
            sentenceIndex: sIdx,
            wordInSentenceIndex,
            text: wText,
            inlineCode: false,
            highlighted: isBoldOuter || hasInnerBold,
          }
          globalWordIndex += 1
          wordInSentenceIndex += 1
          flatWords.push(wItem)
          words.push(wItem)
        }
      }
    }
  }

  return { words, nextGlobalWordIndex: globalWordIndex }
}

export function splitStoryParagraphSentences(rawText: string): {
  blocks: StoryBlock[]
  paragraphs: StorySentence[][]
  flat: StorySentence[]
  flatWords: StoryWord[]
} {
  const blocks: StoryBlock[] = []
  const paragraphs: StorySentence[][] = []
  const flat: StorySentence[] = []
  const flatWords: StoryWord[] = []
  let globalIndex = 0
  let globalWordIndex = 0
  let paragraphCounter = 0

  const addPlainParagraphs = (chunk: string) => {
    const rawParagraphs = chunk
      .split(/\n{2,}/)
      .map((p) => p.trim())
      .filter(Boolean)

    for (const p of rawParagraphs) {
      const paragraphIndex = paragraphCounter++
      const sentenceTexts = splitSentencesRespectingMath(p)
      const pSentences: StorySentence[] = sentenceTexts.map((sText) => {
        const sIdx = globalIndex
        const { words, nextGlobalWordIndex } = tokenizeSentenceWords(
          sText,
          sIdx,
          globalWordIndex,
          flatWords,
        )
        globalWordIndex = nextGlobalWordIndex
        const item: StorySentence = {
          globalIndex: sIdx,
          paragraphIndex,
          text: cleanSentenceDisplayText(sText),
          words,
        }
        globalIndex += 1
        flat.push(item)
        return item
      })
      paragraphs.push(pSentences)
      blocks.push({
        type: 'paragraph',
        paragraphIndex,
        sentences: pSentences,
      })
    }
  }

  const addProseWithoutDisplayMath = (proseChunk: string) => {
    const lines = proseChunk.split('\n')
    let buf: string[] = []
    let i = 0
    while (i < lines.length) {
      if (i + 1 < lines.length && lines[i].includes('|') && TABLE_SEP_RE.test(lines[i + 1])) {
        if (buf.length > 0) {
          addPlainParagraphs(buf.join('\n'))
          buf = []
        }
        const headers = parseTableRowCells(lines[i])
        i += 2
        const rows: string[][] = []
        while (i < lines.length && lines[i].includes('|') && lines[i].trim().length > 0) {
          const cells = parseTableRowCells(lines[i])
          if (cells.some((c) => c.length > 0)) {
            rows.push(cells)
          }
          i += 1
        }
        if (headers.length >= 2 && rows.length >= 1) {
          blocks.push({ type: 'table', headers, rows })
        }
        continue
      }
      buf.push(lines[i])
      i += 1
    }
    if (buf.length > 0) {
      addPlainParagraphs(buf.join('\n'))
    }
  }

  const addProseChunk = (proseChunk: string) => {
    const normalizedChunk = normalizeLatexDelimiters(proseChunk)
    const displayMathRe = /\$\$([\s\S]*?)\$\$/g
    let lastMathIdx = 0
    let mMatch: RegExpExecArray | null
    while ((mMatch = displayMathRe.exec(normalizedChunk)) !== null) {
      if (mMatch.index > lastMathIdx) {
        addProseWithoutDisplayMath(normalizedChunk.slice(lastMathIdx, mMatch.index))
      }
      const latex = (mMatch[1] || '').trim()
      if (latex.length > 0) {
        blocks.push({ type: 'math', latex })
      }
      lastMathIdx = mMatch.index + mMatch[0].length
    }
    if (lastMathIdx < normalizedChunk.length) {
      addProseWithoutDisplayMath(normalizedChunk.slice(lastMathIdx))
    }
  }

  const fenceRegex = /```([a-zA-Z0-9_+-]*)[ \t]*\n?([\s\S]*?)```/g
  let lastIdx = 0
  let match: RegExpExecArray | null
  while ((match = fenceRegex.exec(rawText)) !== null) {
    if (match.index > lastIdx) {
      addProseChunk(rawText.slice(lastIdx, match.index))
    }
    const rawLang = (match[1] || '').trim().toLowerCase()
    const language = rawLang || 'java'
    const code = (match[2] || '').replace(/^\n+|\n+$/g, '')
    if (code.trim().length > 0) {
      const canUnwrapTable =
        rawLang === '' ||
        rawLang === 'en' ||
        rawLang === 'english' ||
        rawLang === 'markdown' ||
        rawLang === 'md' ||
        rawLang === 'text' ||
        rawLang === 'txt'
      if (canUnwrapTable && code.includes('|') && code.split('\n').some((l) => TABLE_SEP_RE.test(l))) {
        const fLines = code.split('\n')
        let restBuf: string[] = []
        let fi = 0
        while (fi < fLines.length) {
          if (
            fi + 1 < fLines.length &&
            fLines[fi].includes('|') &&
            TABLE_SEP_RE.test(fLines[fi + 1])
          ) {
            const restText = restBuf.join('\n').trim()
            if (restText) {
              blocks.push({ type: 'code', language, code: restText })
              restBuf = []
            }
            const headers = parseTableRowCells(fLines[fi])
            fi += 2
            const rows: string[][] = []
            while (fi < fLines.length && fLines[fi].includes('|') && fLines[fi].trim().length > 0) {
              const cells = parseTableRowCells(fLines[fi])
              if (cells.some((c) => c.length > 0)) rows.push(cells)
              fi += 1
            }
            if (headers.length >= 2 && rows.length >= 1) {
              blocks.push({ type: 'table', headers, rows })
            }
            continue
          }
          restBuf.push(fLines[fi])
          fi += 1
        }
        const tailRest = restBuf.join('\n').trim()
        if (tailRest) {
          blocks.push({ type: 'code', language, code: tailRest })
        }
      } else {
        blocks.push({
          type: 'code',
          language,
          code,
        })
      }
    }
    lastIdx = match.index + match[0].length
  }

  if (lastIdx < rawText.length) {
    const tail = rawText.slice(lastIdx).replace(/```[\s\S]*$/, '')
    addProseChunk(tail)
  }

  return { blocks, paragraphs, flat, flatWords }
}

// Fallback offline con window.speechSynthesis + seguimiento de oracion activa y salto por clic.
export function useSpeech(text: string) {
  const supported = typeof window !== 'undefined' && 'speechSynthesis' in window
  const [state, setState] = useState<'idle' | 'playing' | 'paused'>('idle')
  const [rate, setRate] = useState(1)
  const [activeSentenceIndex, setActiveSentenceIndex] = useState<number | null>(null)
  const rateRef = useRef(rate)
  const run = useRef(0) // invalida cadenas de frases anteriores
  rateRef.current = rate

  const sentences = useMemo(
    () => splitStoryParagraphSentences(text).flat.map((s) => s.text),
    [text],
  )

  const stop = useCallback(() => {
    run.current++
    if (supported) window.speechSynthesis.cancel()
    setState('idle')
    setActiveSentenceIndex(null)
  }, [supported])

  const speakFrom = useCallback(
    (startIndex: number) => {
      if (!supported) return
      const synth = window.speechSynthesis
      synth.cancel()
      const id = ++run.current
      const list = sentences.length > 0 ? sentences : [text]
      const voice = synth.getVoices().find((v) => v.lang.toLowerCase().startsWith('es'))

      const speak = (i: number) => {
        if (id !== run.current) return
        if (i >= list.length) {
          setState('idle')
          setActiveSentenceIndex(null)
          return
        }
        setActiveSentenceIndex(i)
        const u = new SpeechSynthesisUtterance(list[i])
        u.lang = voice?.lang ?? 'es-ES'
        if (voice) u.voice = voice
        u.rate = rateRef.current
        u.onboundary = () => {
          if (id === run.current) setActiveSentenceIndex(i)
        }
        u.onend = () => speak(i + 1)
        u.onerror = () => {
          if (id === run.current) {
            setState('idle')
            setActiveSentenceIndex(null)
          }
        }
        synth.speak(u)
      }

      setState('playing')
      speak(Math.max(0, Math.min(startIndex, list.length - 1)))
    },
    [sentences, supported, text],
  )

  const play = useCallback(() => {
    if (!supported) return
    const synth = window.speechSynthesis
    if (state === 'paused') {
      synth.resume()
      setState('playing')
      return
    }
    speakFrom(0)
  }, [speakFrom, state, supported])

  const playFromSentence = useCallback(
    (index: number) => {
      speakFrom(index)
    },
    [speakFrom],
  )

  const pause = useCallback(() => {
    if (!supported) return
    window.speechSynthesis.pause()
    setState('paused')
  }, [supported])

  // Detener al cambiar de texto o desmontar.
  useEffect(() => stop, [text, stop])

  return {
    supported,
    state,
    rate,
    setRate,
    activeSentenceIndex,
    play,
    playFromSentence,
    pause,
    stop,
  }
}
