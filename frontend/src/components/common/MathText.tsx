import { Fragment, useMemo, type ReactNode } from 'react'
import katex from 'katex'

const CURRENCY_START_RE = /^\$(\d[\d.,]*)(?=$|\s|[,.;:)\]])/
const MATH_OP_OR_CMD_RE = /(?:\\[a-zA-Z]+|[=+\-*/^_<>|{}()])/
const PROSE_WORDS_RE = /\b[a-zA-ZáéíóúÁÉÍÓÚñÑ]{3,}\s+[a-zA-ZáéíóúÁÉÍÓÚñÑ]{2,}\b/
const PROTECTED_SEGMENT_RE = /(```[\s\S]*?```|\$\$[\s\S]*?\$\$|`[^`\n]+`)/g
const LATEX_DISPLAY_DELIM_RE = /(?<!\\)\\\[([\s\S]+?)(?<!\\)\\\]/g
const LATEX_INLINE_DELIM_RE = /(?<!\\)\\\(([^\n]+?)(?<!\\)\\\)/g

/**
 * Convierte delimitadores LaTeX `\[...\]` -> `$$...$$` y `\(...\)` -> `$...$`
 * exclusivamente fuera de bloques ```...```, bloques `$$...$$` y spans `` `...` ``.
 */
export function normalizeLatexDelimiters(raw: string): string {
  if (!raw || (!raw.includes('\\(') && !raw.includes('\\['))) return raw
  const parts = raw.split(PROTECTED_SEGMENT_RE)
  return parts
    .map((part, idx) => {
      if (idx % 2 === 1) return part
      const withDisplay = part.replace(LATEX_DISPLAY_DELIM_RE, (full, rawInner: string) => {
        const trimmed = rawInner.trim()
        if (!trimmed) return full
        return rawInner.includes('\n') ? `$$\n${trimmed}\n$$` : `$$${trimmed}$$`
      })
      return withDisplay.replace(LATEX_INLINE_DELIM_RE, (full, inner: string) => {
        const trimmed = inner.trim()
        if (!trimmed) return full
        return `$${trimmed}$`
      })
    })
    .join('')
}

function escapeCurrencyInLine(line: string): string {
  let out = ''
  const n = line.length
  let i = 0

  while (i < n) {
    const ch = line[i]
    if (ch === '\\' && i + 1 < n) {
      out += line.slice(i, i + 2)
      i += 2
      continue
    }

    if (ch !== '$') {
      out += ch
      i += 1
      continue
    }

    if (i + 1 < n && line[i + 1] === '$') {
      out += '$$'
      i += 2
      continue
    }

    let closeIdx = -1
    let j = i + 1
    while (j < n) {
      if (line[j] === '\\' && j + 1 < n) {
        j += 2
        continue
      }
      if (line[j] === '$') {
        if (j + 1 < n && line[j + 1] === '$') {
          j += 2
          continue
        }
        closeIdx = j
        break
      }
      j += 1
    }

    const tail = line.slice(i)
    const isCurrencyHead = CURRENCY_START_RE.test(tail)

    if (isCurrencyHead) {
      if (closeIdx !== -1) {
        const inner = line.slice(i + 1, closeIdx)
        const nextAfterClose = closeIdx + 1 < n ? line[closeIdx + 1] : ''
        const innerNoText = inner.replace(/\\text\{[^}]*\}/g, '')
        const looksLikeRealMath =
          inner.trim().length > 0 &&
          !inner.endsWith(' ') &&
          !inner.endsWith('\t') &&
          !/^\d$/.test(nextAfterClose) &&
          MATH_OP_OR_CMD_RE.test(innerNoText) &&
          !PROSE_WORDS_RE.test(innerNoText)

        if (looksLikeRealMath) {
          out += line.slice(i, closeIdx + 1)
          i = closeIdx + 1
          continue
        }
      }
      out += '\\$'
      i += 1
      continue
    }

    if (closeIdx !== -1) {
      const inner = line.slice(i + 1, closeIdx)
      const nextAfterClose = closeIdx + 1 < n ? line[closeIdx + 1] : ''
      if (
        inner.trim().length > 0 &&
        !inner.startsWith(' ') &&
        !inner.startsWith('\t') &&
        !inner.endsWith(' ') &&
        !inner.endsWith('\t') &&
        !/^\d$/.test(nextAfterClose)
      ) {
        out += line.slice(i, closeIdx + 1)
        i = closeIdx + 1
        continue
      }
    }

    out += ch
    i += 1
  }

  return out
}

/**
 * Normaliza delimitadores `\(...\)` / `\[...\]` y aplica guarda anti-moneda obligatoria:
 * escapa montos monetarios (`$100.000`, `$50`, `$12.500`) como `\$` fuera de `$$...$$` y codigo,
 * preservando formulas `$...$` validas.
 */
export function preprocessMathMarkdown(raw: string): string {
  if (!raw) return raw
  const normalized = normalizeLatexDelimiters(raw)
  if (!normalized.includes('$')) return normalized
  const parts = normalized.split(PROTECTED_SEGMENT_RE)
  return parts
    .map((part, idx) => {
      if (idx % 2 === 1) return part
      return part.split('\n').map(escapeCurrencyInLine).join('\n')
    })
    .join('')
}

/** Extrae bloques de formulas `$$...$$` (y `\[...\]`) de un texto (ignorando bloques de codigo cercados). */
export function extractMathBlocks(raw: string): string[] {
  if (!raw) return []
  const normalized = normalizeLatexDelimiters(raw)
  if (!normalized.includes('$$')) return []
  const withoutCode = normalized.replace(/```[\s\S]*?```/g, '\n')
  const blocks: string[] = []
  const seen = new Set<string>()
  const regex = /\$\$([\s\S]*?)\$\$/g
  let match: RegExpExecArray | null
  while ((match = regex.exec(withoutCode)) !== null) {
    const expr = match[1].trim()
    if (!expr) continue
    const key = expr.replace(/\s+/g, ' ')
    if (seen.has(key)) continue
    seen.add(key)
    blocks.push(expr)
    if (blocks.length >= 12) break
  }
  return blocks
}

export function renderKatexToHtml(latex: string, displayMode = false): string {
  try {
    return katex.renderToString(latex, {
      displayMode,
      throwOnError: false,
      strict: 'ignore',
      trust: false,
    })
  } catch {
    return ''
  }
}

export function InlineMath({ latex, className = '' }: { latex: string; className?: string }) {
  const html = useMemo(() => renderKatexToHtml(latex, false), [latex])
  if (!html) {
    return <span className={`font-mono text-[0.92em] ${className}`}>{latex}</span>
  }
  return (
    <span
      className={`inline-block max-w-full align-baseline ${className}`}
      dangerouslySetInnerHTML={{ __html: html }}
    />
  )
}

export function MathBlock({ latex, className = '' }: { latex: string; className?: string }) {
  const html = useMemo(() => renderKatexToHtml(latex, true), [latex])
  if (!html) {
    return (
      <pre className={`overflow-x-auto rounded-md border border-slate-200 bg-slate-50 p-3 font-mono text-xs text-slate-800 dark:border-slate-700 dark:bg-slate-900/70 dark:text-slate-200 ${className}`}>
        {latex}
      </pre>
    )
  }
  return (
    <div
      className={`my-1.5 overflow-x-auto rounded-md border border-violet-200/80 bg-violet-50/40 px-3 py-2.5 text-slate-900 dark:border-violet-800/60 dark:bg-violet-950/25 dark:text-slate-100 ${className}`}
      dangerouslySetInnerHTML={{ __html: html }}
    />
  )
}

function renderInlineRichSegment(rawSegment: string, keyPrefix: string): ReactNode[] {
  const nodes: ReactNode[] = []
  let i = 0
  const n = rawSegment.length
  let plainBuf = ''
  let tokIdx = 0

  const flushPlain = () => {
    if (!plainBuf) return
    const unescaped = plainBuf.replace(/\\\$/g, '$')
    nodes.push(<Fragment key={`${keyPrefix}-t-${tokIdx++}`}>{unescaped}</Fragment>)
    plainBuf = ''
  }

  while (i < n) {
    // Escaped dollar \$
    if (rawSegment[i] === '\\' && i + 1 < n && rawSegment[i + 1] === '$') {
      plainBuf += '$'
      i += 2
      continue
    }

    // Inline code `...`
    if (rawSegment[i] === '`') {
      const endCode = rawSegment.indexOf('`', i + 1)
      if (endCode !== -1 && !rawSegment.slice(i + 1, endCode).includes('\n')) {
        flushPlain()
        const codeContent = rawSegment.slice(i + 1, endCode)
        nodes.push(
          <code
            key={`${keyPrefix}-c-${tokIdx++}`}
            className="rounded bg-slate-100 px-1 py-0.5 font-mono text-[0.88em] text-slate-900 dark:bg-slate-800 dark:text-slate-100"
          >
            {codeContent}
          </code>,
        )
        i = endCode + 1
        continue
      }
    }

    // Inline math $...$
    if (rawSegment[i] === '$' && rawSegment[i + 1] !== '$') {
      let endMath = -1
      let j = i + 1
      while (j < n) {
        if (rawSegment[j] === '\\' && j + 1 < n) {
          j += 2
          continue
        }
        if (rawSegment[j] === '\n') break
        if (rawSegment[j] === '$' && rawSegment[j + 1] !== '$') {
          endMath = j
          break
        }
        j += 1
      }
      if (endMath !== -1) {
        const expr = rawSegment.slice(i + 1, endMath).trim()
        if (expr.length > 0) {
          flushPlain()
          nodes.push(<InlineMath key={`${keyPrefix}-m-${tokIdx++}`} latex={expr} />)
          i = endMath + 1
          continue
        }
      }
    }

    // Bold **...**
    if (rawSegment[i] === '*' && rawSegment[i + 1] === '*') {
      const endBold = rawSegment.indexOf('**', i + 2)
      if (endBold !== -1 && !rawSegment.slice(i + 2, endBold).includes('\n')) {
        const inner = rawSegment.slice(i + 2, endBold)
        if (inner.length > 0) {
          flushPlain()
          nodes.push(
            <strong key={`${keyPrefix}-b-${tokIdx++}`} className="font-semibold text-slate-950 dark:text-white">
              {renderInlineRichSegment(inner, `${keyPrefix}-bi-${tokIdx}`)}
            </strong>,
          )
          i = endBold + 2
          continue
        }
      }
    }

    plainBuf += rawSegment[i]
    i += 1
  }

  flushPlain()
  return nodes
}

export interface MathTextProps {
  text: string
  className?: string
  inline?: boolean
  /** Si el texto no usa `$` pero contiene comandos LaTeX crudos (ej. preview del editor), renderizar directo. */
  renderBareLatex?: boolean
}

export function MathText({
  text,
  className = '',
  inline = false,
  renderBareLatex = false,
}: MathTextProps) {
  const prepared = useMemo(() => preprocessMathMarkdown(text || ''), [text])

  if (!prepared) return null

  // En modo preview del alumno: si escribio LaTeX puro sin delimitadores $...$, renderizar directo
  if (
    renderBareLatex &&
    !prepared.includes('$') &&
    (/\\[a-zA-Z]+/.test(prepared) || /[\^_]/.test(prepared)) &&
    !PROSE_WORDS_RE.test(prepared.replace(/\\text\{[^}]*\}/g, ''))
  ) {
    return inline ? (
      <InlineMath latex={prepared.trim()} className={className} />
    ) : (
      <MathBlock latex={prepared.trim()} className={className} />
    )
  }

  const blockParts = prepared.split(/(\$\$[\s\S]*?\$\$)/g)

  if (inline) {
    return (
      <span className={className}>
        {blockParts.map((part, idx) => {
          if (part.startsWith('$$') && part.endsWith('$$') && part.length > 4) {
            const expr = part.slice(2, -2).trim()
            return <InlineMath key={`im-${idx}`} latex={expr} />
          }
          return <Fragment key={`is-${idx}`}>{renderInlineRichSegment(part, `in-${idx}`)}</Fragment>
        })}
      </span>
    )
  }

  return (
    <span className={`min-w-0 break-words ${className}`}>
      {blockParts.map((part, idx) => {
        if (part.startsWith('$$') && part.endsWith('$$') && part.length > 4) {
          const expr = part.slice(2, -2).trim()
          return <MathBlock key={`bm-${idx}`} latex={expr} />
        }
        return <Fragment key={`bs-${idx}`}>{renderInlineRichSegment(part, `bl-${idx}`)}</Fragment>
      })}
    </span>
  )
}

export default MathText
