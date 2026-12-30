import { Suspense, useEffect, useState } from 'react'
import { Link, NavLink, Outlet } from 'react-router-dom'
import { api } from '../api'
import { statusLine, tabTitle, todayLine, useActivity } from '../activity'
import { Dot } from './ui'
import ThemeToggle from './ThemeToggle'
import CommandPalette from './CommandPalette'

// Persistent app shell: a left sidebar with the top-level destinations, and the
// routed page in the content area. The sidebar stays put as you move around, so
// nothing is buried in per-screen header buttons anymore.
const NAV = [
  { to: '/', end: true, icon: '📚', label: 'Library' },
  { to: '/today', icon: '☀️', label: 'Today' },
  { to: '/novels', icon: '🔗', label: 'Novel list' },
  { to: '/series', icon: '📖', label: 'Series' },
  { to: '/posting', icon: '📤', label: 'Posting' },
  { to: '/import', icon: '📥', label: 'Import' },
  { to: '/activity', icon: '⚡', label: 'Activity', badge: 'activity' },
  { to: '/review', icon: '🚩', label: 'Review' },
  { to: '/scans', icon: '📷', label: 'Scans' },
  { to: '/upkeep', icon: '🧹', label: 'Upkeep', badge: 'upkeep' },
  { to: '/archive', icon: '📦', label: 'Archive' },
  { to: '/guide', icon: '❓', label: 'Guide' },
  { to: '/settings', icon: '⚙', label: 'Settings' },
]

const linkClass = ({ isActive }) => `navlink ${isActive ? 'navlink-active' : ''}`

// The Stats page sits behind a small icon rather than in NAV: it is a personal look at the
// totals, not a place work happens, so it does not earn a row in the list.
function StatsLink({ className = '' }) {
  return (
    <NavLink
      to="/stats"
      title="Stats"
      aria-label="Stats"
      className={({ isActive }) => `inline-flex h-8 w-8 shrink-0 items-center justify-center rounded-btn text-base transition-colors hover:bg-[var(--b-muted-bg)] ${isActive ? 'bg-[var(--b-muted-bg)]' : ''} ${className}`}
    >
      <span aria-hidden>📊</span>
    </NavLink>
  )
}

// What is running, always in view at the foot of the sidebar: the chapter, the novel, how
// much is left and when it should be done. Opens the Activity page.
export function StatusLine({ act }) {
  const line = statusLine(act)
  const today = todayLine(act)
  if (!line && !today) return null
  const failed = act?.today?.failed > 0
  return (
    <Link to="/activity" className="block rounded-btn px-2 py-1.5 text-xs hover:bg-[var(--b-muted-bg)]" aria-label="What's running">
      {line && (
        <>
          <div className="flex items-center gap-1.5 font-medium text-ink">
            <span
              className={`inline-block h-2 w-2 shrink-0 rounded-full ${line.job.waiting || line.job.hold ? '' : 'animate-pulse'}`}
              style={{ background: line.job.waiting || line.job.hold ? 'var(--b-review-tx)' : 'var(--accent)' }}
              aria-hidden
            />
            <span className="truncate">{line.headline}</span>
          </div>
          <div className="mt-0.5 truncate text-muted">{line.detail}</div>
        </>
      )}
      {today && <div className={`mt-0.5 truncate ${failed ? 'text-danger' : 'text-hint'}`}>{today}</div>}
    </Link>
  )
}

export default function AppShell({ status, setStatus, onSetup }) {
  const [act] = useActivity({ brief: true, every: 5000 })
  useEffect(() => { document.title = tabTitle(act) }, [act])
  // How many glossary suggestions are waiting library-wide. Cheap (one small JSON read
  // per novel) and fetched once per mount, so the sidebar can show there's work to do
  // without the user having to go looking for it.
  const [upkeepCount, setUpkeepCount] = useState(0)
  useEffect(() => {
    let alive = true
    api.allPendingTerms()
      .then((d) => { if (alive) setUpkeepCount(d.total || 0) })
      .catch(() => { /* a badge is not worth surfacing an error for */ })
    return () => { alive = false }
  }, [])
  const queued = act?.queued || 0
  const badgeFor = (n) => (n.badge === 'upkeep' && upkeepCount > 0 ? upkeepCount
    : n.badge === 'activity' && queued > 0 ? queued : null)

  return (
    <div className="flex min-h-screen bg-page text-ink">
      {/* Desktop: vertical sidebar */}
      <aside
        className="sticky top-0 hidden h-screen w-60 shrink-0 flex-col border-r border-line px-3 py-5 md:flex"
        style={{ background: 'var(--surface)' }}
      >
        <div className="flex items-start justify-between gap-2 px-2 pb-5">
          <div className="min-w-0">
            <div className="font-reading text-lg font-medium leading-tight">Night Reader</div>
            <div className="text-xs text-hint">runs on your Claude plan</div>
          </div>
          <StatsLink className="-mr-1" />
        </div>
        <nav className="flex flex-col gap-1">
          {NAV.map((n) => (
            <NavLink key={n.to} to={n.to} end={n.end} className={linkClass}>
              <span className="navicon" aria-hidden>{n.icon}</span>
              <span>{n.label}</span>
              {badgeFor(n) != null && (
                <span className="pill pill-review ml-auto !px-1.5 !py-0 text-[11px]">{badgeFor(n)}</span>
              )}
            </NavLink>
          ))}
        </nav>
        <div className="mt-auto flex flex-col gap-3 px-2 pt-4">
          <StatusLine act={act} />
          <div className="flex items-center gap-3 text-xs text-muted">
            <span className="flex items-center gap-1.5"><Dot ok={status?.google_logged_in} /> Google</span>
            <span className="flex items-center gap-1.5"><Dot ok={status?.claude_logged_in} /> Claude</span>
          </div>
          <ThemeToggle />
        </div>
      </aside>

      {/* Mobile: top bar with the same destinations */}
      <div className="flex min-w-0 flex-1 flex-col">
        <header
          className="sticky top-0 z-30 flex items-center gap-1 border-b border-line px-3 py-2 md:hidden"
          style={{ background: 'var(--surface)' }}
        >
          <span className="mr-1 shrink-0 font-reading text-sm font-medium">Night Reader</span>
          <nav className="flex flex-1 items-center gap-1 overflow-x-auto">
            {NAV.map((n) => (
              <NavLink key={n.to} to={n.to} end={n.end} className={({ isActive }) => `navlink shrink-0 !py-1.5 ${isActive ? 'navlink-active' : ''}`} title={n.label}>
                <span className="navicon" aria-hidden>{n.icon}</span>
                <span className="text-xs">{n.label}</span>
                {n.badge === 'activity' && queued > 0 && (
                  <span className="pill pill-review !px-1 !py-0 text-[10px]">{queued}</span>
                )}
              </NavLink>
            ))}
          </nav>
          <StatsLink />
          <ThemeToggle className="shrink-0" />
        </header>
        <main className="min-w-0 flex-1">
          {/* Pages are fetched on demand, so this is where a route arrives. The boundary
              is INSIDE main on purpose: put it above the shell and every navigation
              would blank the sidebar and the header for the length of one fetch. */}
          <Suspense fallback={<div className="page text-hint">Loading…</div>}>
            <Outlet context={{ status, setStatus, onSetup }} />
          </Suspense>
        </main>
      </div>
      <CommandPalette />
    </div>
  )
}
