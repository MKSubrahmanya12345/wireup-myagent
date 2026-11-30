import { createRoot } from 'react-dom/client'
import './index.css'
import App from './App.tsx'
import { AppErrorBoundary } from './components/ui/app-error-boundary'
import { applyTheme, readTheme } from './lib/theme'
import { installCookieFetch } from './lib/api-base'

// Resolve light/dark before the first paint so the workspace never flashes.
applyTheme(readTheme())
installCookieFetch()

// No <StrictMode>: its development-only double mount runs every effect twice,
// which opens two runtime WebSockets per project and trips the backend's
// single-session lock ("Owned by another browser") while doubling fetches.
createRoot(document.getElementById('root')!).render(<AppErrorBoundary><App /></AppErrorBoundary>)
