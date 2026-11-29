import { memo, useState } from 'react'
import type { ReactNode } from 'react'
import { Check, Copy } from 'lucide-react'

/**
 * Tiny, dependency-free Markdown renderer for agent replies.
 * Builds React nodes directly (never injects HTML), tolerates half-streamed
 * input (an unclosed ``` fence renders as a live code block), and covers what
 * the agent actually writes: headings, paragraphs, lists, quotes, rules,
 * fenced code, GFM tables, `code`, **bold**, *italic*, ~~strike~~ and links.
 */

type Block =
  | { type: 'code'; lang: string; code: string; closed: boolean }
  | { type: 'heading'; level: number; text: string }
  | { type: 'list'; ordered: boolean; start: number; items: string[] }
  | { type: 'quote'; text: string }
  | { type: 'table'; head: string[]; align: Array<'left' | 'center' | 'right' | undefined>; rows: string[][] }
  | { type: 'hr' }
  | { type: 'para'; text: string }

const FENCE = /^\s*(`{3,}|~{3,})\s*([\w+#.-]*)/
const HEADING = /^\s{0,3}(#{1,6})\s+(.*?)\s*#*\s*$/
const LIST_ITEM = /^(\s*)([-*+]|\d{1,3}[.)])\s+(.*)$/
const QUOTE = /^\s{0,3}>\s?(.*)$/
const RULE = /^\s{0,3}([-*_])(?:\s*\1){2,}\s*$/
const TABLE_DIVIDER = /^\s*\|?\s*:?-{2,}:?\s*(\|\s*:?-{2,}:?\s*)*\|?\s*$/

function splitRow(line: string): string[] {
  let row = line.trim()
  if (row.startsWith('|')) row = row.slice(1)
  if (row.endsWith('|') && !row.endsWith('\\|')) row = row.slice(0, -1)
  return row.split(/(?<!\\)\|/).map(cell => cell.trim().replace(/\\\|/g, '|'))
}

function startsBlock(line: string, next: string | undefined): boolean {
  return FENCE.test(line) || HEADING.test(line) || LIST_ITEM.test(line) || QUOTE.test(line)
    || RULE.test(line) || (line.includes('|') && next !== undefined && TABLE_DIVIDER.test(next))
}

export function parseBlocks(source: string): Block[] {
  const lines = source.replace(/\r\n?/g, '\n').split('\n')
  const blocks: Block[] = []
  let i = 0
  while (i < lines.length) {
    const line = lines[i]
    if (!line.trim()) { i += 1; continue }

    const fence = FENCE.exec(line)
    if (fence) {
      const marker = fence[1]
      const body: string[] = []
      let closed = false
      i += 1
      while (i < lines.length) {
        if (lines[i].trim().startsWith(marker[0].repeat(marker.length)) && !lines[i].trim().slice(marker.length).trim()) {
          closed = true
          i += 1
          break
        }
        body.push(lines[i])
        i += 1
      }
      blocks.push({ type: 'code', lang: fence[2] ?? '', code: body.join('\n'), closed })
      continue
    }

    const heading = HEADING.exec(line)
    if (heading) {
      blocks.push({ type: 'heading', level: heading[1].length, text: heading[2] })
      i += 1
      continue
    }

    if (RULE.test(line)) { blocks.push({ type: 'hr' }); i += 1; continue }

    if (line.includes('|') && i + 1 < lines.length && TABLE_DIVIDER.test(lines[i + 1])) {
      const head = splitRow(line)
      const align = splitRow(lines[i + 1]).map(cell => {
        const left = cell.startsWith(':')
        const right = cell.endsWith(':')
        return left && right ? 'center' : right ? 'right' : left ? 'left' : undefined
      })
      const rows: string[][] = []
      i += 2
      while (i < lines.length && lines[i].trim() && lines[i].includes('|')) {
        rows.push(splitRow(lines[i]))
        i += 1
      }
      blocks.push({ type: 'table', head, align, rows })
      continue
    }

    const item = LIST_ITEM.exec(line)
    if (item) {
      const ordered = /\d/.test(item[2])
      const start = ordered ? Number.parseInt(item[2], 10) || 1 : 1
      const items: string[] = [item[3]]
      i += 1
      while (i < lines.length) {
        const current = lines[i]
        const nextItem = LIST_ITEM.exec(current)
        if (nextItem && /\d/.test(nextItem[2]) === ordered) { items.push(nextItem[3]); i += 1; continue }
        if (nextItem) { items[items.length - 1] += `\n${nextItem[2]} ${nextItem[3]}`; i += 1; continue }
        if (current.trim() && /^\s{2,}/.test(current)) { items[items.length - 1] += `\n${current.trim()}`; i += 1; continue }
        break
      }
      blocks.push({ type: 'list', ordered, start, items })
      continue
    }

    if (QUOTE.test(line)) {
      const body: string[] = []
      while (i < lines.length) {
        const quote = QUOTE.exec(lines[i])
        if (!quote) break
        body.push(quote[1])
        i += 1
      }
      blocks.push({ type: 'quote', text: body.join('\n') })
      continue
    }

    const body: string[] = [line]
    i += 1
    while (i < lines.length && lines[i].trim() && !startsBlock(lines[i], lines[i + 1])) {
      body.push(lines[i])
      i += 1
    }
    blocks.push({ type: 'para', text: body.join('\n') })
  }
  return blocks
}

const INLINE = /(`+)([^`]|[^`][\s\S]*?[^`])\1(?!`)|\*\*([^*\n]+?)\*\*|__([^_\n]+?)__|~~([^~\n]+?)~~|\[([^\]\n]+)\]\(([^)\s]+)\)|(?<![\w*])\*(?!\s)([^*\n]+?)(?<!\s)\*(?![\w*])|(https?:\/\/[^\s<>()]+[^\s<>().,;:!?'"])/g

function safeHref(href: string): string | null {
  return /^(https?:|mailto:)/i.test(href) ? href : null
}

export function renderInline(text: string, keyPrefix = 'i'): ReactNode[] {
  const nodes: ReactNode[] = []
  let last = 0
  let index = 0
  // Fresh instance per call: renderInline recurses, so a shared /g regex would lose its place.
  const pattern = new RegExp(INLINE.source, 'g')
  let match: RegExpExecArray | null
  while ((match = pattern.exec(text)) !== null) {
    if (match.index > last) nodes.push(text.slice(last, match.index))
    const key = `${keyPrefix}-${index++}`
    if (match[2] !== undefined) nodes.push(<code key={key}>{match[2].trim() || match[2]}</code>)
    else if (match[3] !== undefined) nodes.push(<strong key={key}>{renderInline(match[3], key)}</strong>)
    else if (match[4] !== undefined) nodes.push(<strong key={key}>{renderInline(match[4], key)}</strong>)
    else if (match[5] !== undefined) nodes.push(<del key={key}>{renderInline(match[5], key)}</del>)
    else if (match[6] !== undefined) {
      const href = safeHref(match[7])
      nodes.push(href
        ? <a key={key} href={href} target="_blank" rel="noreferrer noopener">{renderInline(match[6], key)}</a>
        : <span key={key}>{match[6]}</span>)
    } else if (match[8] !== undefined) nodes.push(<em key={key}>{renderInline(match[8], key)}</em>)
    else if (match[9] !== undefined) {
      nodes.push(<a key={key} href={match[9]} target="_blank" rel="noreferrer noopener">{match[9]}</a>)
    }
    last = pattern.lastIndex
  }
  if (last < text.length) nodes.push(text.slice(last))
  return nodes
}

function withBreaks(text: string, keyPrefix: string): ReactNode[] {
  const out: ReactNode[] = []
  text.split('\n').forEach((line, index) => {
    if (index > 0) out.push(<br key={`${keyPrefix}-br-${index}`} />)
    out.push(...renderInline(line, `${keyPrefix}-${index}`))
  })
  return out
}

export function CodeBlock({ code, lang, live }: { code: string; lang?: string; live?: boolean }) {
  const [copied, setCopied] = useState(false)
  const copy = () => {
    void navigator.clipboard?.writeText(code).then(() => {
      setCopied(true)
      window.setTimeout(() => setCopied(false), 1400)
    }).catch(() => {})
  }
  return (
    <figure className="hw-ad-code" data-live={live || undefined}>
      <figcaption>
        <span>{lang || 'code'}</span>
        <button type="button" onClick={copy} aria-label={copied ? 'Copied' : 'Copy code'} title={copied ? 'Copied' : 'Copy code'}>
          {copied ? <Check size={12} /> : <Copy size={12} />}
          <span>{copied ? 'Copied' : 'Copy'}</span>
        </button>
      </figcaption>
      <pre><code>{code}</code></pre>
    </figure>
  )
}

function renderBlock(block: Block, index: number, streaming: boolean, isLast: boolean): ReactNode {
  const key = `b${index}`
  switch (block.type) {
    case 'code':
      return <CodeBlock key={key} code={block.code} lang={block.lang} live={streaming && isLast && !block.closed} />
    case 'heading': {
      const level = Math.min(block.level + 2, 6)
      const Tag = `h${level}` as 'h3' | 'h4' | 'h5' | 'h6'
      return <Tag key={key}>{renderInline(block.text, key)}</Tag>
    }
    case 'hr':
      return <hr key={key} />
    case 'quote':
      return <blockquote key={key}>{withBreaks(block.text, key)}</blockquote>
    case 'list': {
      const items = block.items.map((item, itemIndex) => <li key={`${key}-${itemIndex}`}>{withBreaks(item, `${key}-${itemIndex}`)}</li>)
      return block.ordered
        ? <ol key={key} start={block.start}>{items}</ol>
        : <ul key={key}>{items}</ul>
    }
    case 'table':
      return (
        <div key={key} className="hw-ad-table">
          <table>
            <thead>
              <tr>{block.head.map((cell, cellIndex) => <th key={cellIndex} style={{ textAlign: block.align[cellIndex] }}>{renderInline(cell, `${key}-h${cellIndex}`)}</th>)}</tr>
            </thead>
            <tbody>
              {block.rows.map((row, rowIndex) => (
                <tr key={rowIndex}>
                  {block.head.map((_, cellIndex) => (
                    <td key={cellIndex} style={{ textAlign: block.align[cellIndex] }}>{renderInline(row[cellIndex] ?? '', `${key}-${rowIndex}-${cellIndex}`)}</td>
                  ))}
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )
    default:
      return <p key={key}>{withBreaks(block.text, key)}</p>
  }
}

export const Markdown = memo(function Markdown({ text, streaming = false }: { text: string; streaming?: boolean }) {
  const blocks = parseBlocks(text)
  return (
    <div className="hw-ad-md">
      {blocks.map((block, index) => renderBlock(block, index, streaming, index === blocks.length - 1))}
    </div>
  )
})
