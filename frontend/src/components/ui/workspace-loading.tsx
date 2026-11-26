import { Cpu } from 'lucide-react'
import './workspace-loading.css'

export function WorkspaceLoading({ label = 'Loading workspace' }: { label?: string }) {
  return (
    <div className="workspace-loading" role="status" aria-live="polite" aria-label={label}>
      <div className="flex flex-col items-center gap-3 text-[#c9cdd2]">
        <div className="grid size-12 animate-pulse place-items-center rounded-xl border border-[#33353b] bg-[#151619] text-[#9cc4ef]">
          <Cpu size={22} />
        </div>
        <span className="font-mono text-xs uppercase tracking-wider text-[#8f929a]">{label}…</span>
      </div>
    </div>
  )
}
