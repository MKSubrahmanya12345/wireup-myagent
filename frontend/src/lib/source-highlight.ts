import * as Prism from 'prismjs'
import 'prismjs/components/prism-c'
import 'prismjs/components/prism-cpp'
import 'prismjs/components/prism-json'
import 'prismjs/components/prism-typescript'
import 'prismjs/components/prism-markdown'
import 'prismjs/components/prism-yaml'
import 'prismjs/components/prism-bash'

export type SourceLanguage =
  | 'cpp' | 'javascript' | 'typescript' | 'json' | 'markdown' | 'yaml' | 'css' | 'bash' | 'text'

const languagesByExtension: Record<string, SourceLanguage> = {
  ino: 'cpp', c: 'cpp', h: 'cpp', cc: 'cpp', cpp: 'cpp', hpp: 'cpp', hh: 'cpp',
  js: 'javascript', jsx: 'javascript', mjs: 'javascript', cjs: 'javascript',
  ts: 'typescript', tsx: 'typescript',
  json: 'json', jsonc: 'json',
  md: 'markdown', markdown: 'markdown',
  yaml: 'yaml', yml: 'yaml',
  css: 'css',
  sh: 'bash', bash: 'bash',
}

export function sourceLanguage(path: string): SourceLanguage {
  const name = path.split('/').pop() ?? ''
  const extension = name.includes('.') ? name.split('.').pop()?.toLowerCase() ?? '' : name.toLowerCase()
  return languagesByExtension[extension] ?? 'text'
}

const escapeHtml = (value: string) => value
  .replace(/&/g, '&amp;')
  .replace(/</g, '&lt;')
  .replace(/>/g, '&gt;')

/** Prism escapes the source itself; unknown languages use the same escaping. */
export function highlightSource(source: string, path: string): string {
  const language = sourceLanguage(path)
  const grammar = Prism.languages[language]
  return grammar && language !== 'text' ? Prism.highlight(source, grammar, language) : escapeHtml(source)
}

export function lineCount(source: string): number {
  if (!source) return 0
  return source.replace(/\n$/, '').split('\n').length
}
