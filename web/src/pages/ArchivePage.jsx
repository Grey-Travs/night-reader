import { useEffect, useState } from 'react'
import { Link, useNavigate } from 'react-router-dom'
import { api } from '../api'
import NovelCard from '../components/NovelCard'
import { SkeletonCards } from '../components/ui'
import { useToast } from '../toast'
import { useConfirm } from '../confirm'
import { STATUS_LABEL } from '../status'

const byName = (a, b) => (a || '').localeCompare(b || '', undefined, { numeric: true, sensitivity: 'base' })

/**
 * Novels gathered by series, so a story's parts sit together: one group per series (or
 * per novel in none), named after the series, its parts in order ("…", "… 2", "… 3").
 */
export function groupBySeries(projects) {
  const groups = new Map()
  for (const p of projects) {
    const key = p.series_id || p.id
    if (!groups.has(key)) groups.set(key, { key, name: p.series_name || p.name, novels: [] })
    groups.get(key).novels.push(p)
  }
  return [...groups.values()]
    .map((g) => ({ ...g, novels: [...g.novels].sort((a, b) => byName(a.name, b.name)) }))
    .sort((a, b) => byName(a.name, b.name))
}

// Novels the user has tucked away. They still translate, read and export like any other
// novel — archiving just keeps the main library shelf uncluttered. Finished stories get
// an area of their own, so what is done and what is waiting on new chapters don't mix.
export default function ArchivePage() {
  const navigate = useNavigate()
  const toast = useToast()
  const confirm = useConfirm()
  const open = (id, chapter) => navigate(chapter != null ? `/novel/${id}/chapter/${chapter}` : `/novel/${id}`)

  const [projects, setProjects] = useState([])
  const [loading, setLoading] = useState(true)
  const [error, setError] = useState(null)
  const [nameFilter, setNameFilter] = useState('')

  async function load() {
    setLoading(true)
    try {
      setProjects((await api.listProjects()).projects)
    } catch (e) {
      setError(String(e.message || e))
    } finally {
      setLoading(false)
    }
  }
  useEffect(() => { load() }, [])

  async function toggleArchive(p) {
    try {
      await api.updateProject(p.id, { archived: !p.archived })
      toast(p.archived ? 'Restored to library' : 'Moved to archive')
      await load()
    } catch (e) { setError(String(e.message || e)) }
  }

  // A series member's status is the series' (see LibraryPage), so this reloads: marking
  // part 2 completed moves every part of that story between the areas at once.
  async function setStatus(p, status) {
    try {
      await api.updateProject(p.id, { status })
      toast(`“${p.status_from === 'series' ? p.series_name : p.name}” is now ${STATUS_LABEL[status].toLowerCase()}`)
      await load()
    } catch (e) { setError(String(e.message || e)) }
  }

  async function remove(pid, name) {
    const ok = await confirm({
      title: `Remove “${name}”?`,
      body: 'This deletes its translations and glossary on this computer. Your source document is untouched.',
      confirmLabel: 'Remove', danger: true,
    })
    if (!ok) return
    try {
      await api.deleteProject(pid)
      toast('Removed from library')
      load()
    } catch (e) { setError(String(e.message || e)) }
  }

  const archived = projects.filter((p) => p.archived)
  const nf = nameFilter.trim().toLowerCase()
  const shown = nf ? archived.filter((p) => `${p.name || ''} ${p.series_name || ''}`.toLowerCase().includes(nf)) : archived
  const completed = groupBySeries(shown.filter((p) => p.status === 'completed'))
  const rest = shown.filter((p) => p.status !== 'completed')
  const card = (p) => (
    <NovelCard key={p.id} p={p} archived onOpen={open} onToggleArchive={toggleArchive} onRemove={remove} onSetStatus={setStatus} />
  )

  return (
    <div className="page">
      <div className="mb-6">
        <h1 className="font-reading text-2xl font-medium">Archive</h1>
        <p className="text-sm text-hint">Novels you've tucked away. They still translate and read normally — open one any time, or restore it to the library.</p>
      </div>
      {error && <div className="mb-4 rounded-btn px-3 py-2 text-sm pill-review">{error}</div>}
      {loading ? (
        <SkeletonCards count={3} />
      ) : archived.length === 0 ? (
        <div className="rounded-card border border-dashed border-line-strong p-10 text-center text-muted">
          Nothing archived yet. On the <Link to="/" className="text-accent-text hover:underline">library</Link>, use a novel's “📦 Archive” button to move finished novels here.
        </div>
      ) : (
        <>
          {archived.length > 1 && (
            <div className="mb-3 flex flex-wrap items-center justify-between gap-2">
              <h2 className="text-sm font-medium text-muted">{archived.length} archived novel{archived.length === 1 ? '' : 's'}</h2>
              <input
                value={nameFilter}
                onChange={(e) => setNameFilter(e.target.value)}
                placeholder="Search the archive…"
                aria-label="Search archived novels by name"
                className="input !py-1 text-xs"
              />
            </div>
          )}
          {shown.length === 0 ? (
            <div className="rounded-card border border-dashed border-line-strong p-10 text-center text-muted">
              No archived novels match “{nameFilter}”.
            </div>
          ) : (
            <div className="space-y-8">
              {completed.length > 0 && (
                <details open className="group" aria-label="Completed">
                  <summary className="mb-1 cursor-pointer list-none font-reading text-lg font-medium">
                    <span className="mr-1 inline-block text-xs text-hint transition-transform group-open:rotate-90" aria-hidden>▶</span>
                    Completed series ({completed.length})
                  </summary>
                  <p className="mb-4 text-xs text-hint">
                    Their last chapter is in. The app marks a novel completed when a chapter's heading says so (완결), and you can change it from a card's ⋯ menu.
                  </p>
                  <div className="space-y-6">
                    {completed.map((g) => (
                      <section key={g.key} aria-label={g.name}>
                        <h3 className="mb-2 flex flex-wrap items-baseline gap-x-2 text-sm font-medium">
                          <span>{g.name}</span>
                          <span className="text-xs font-normal text-hint">
                            {g.novels.length > 1 ? `${g.novels.length} parts · ` : ''}
                            {g.novels.reduce((n, p) => n + (p.chapter_count || 0), 0)} chapters
                          </span>
                        </h3>
                        <div className="grid gap-4 sm:grid-cols-2 xl:grid-cols-3">{g.novels.map(card)}</div>
                      </section>
                    ))}
                  </div>
                </details>
              )}
              {rest.length > 0 && (
                <details open className="group" aria-label="Not finished">
                  <summary className="mb-4 cursor-pointer list-none font-reading text-lg font-medium">
                    <span className="mr-1 inline-block text-xs text-hint transition-transform group-open:rotate-90" aria-hidden>▶</span>
                    Not finished ({rest.length} novel{rest.length === 1 ? '' : 's'})
                  </summary>
                  <div className="grid gap-4 sm:grid-cols-2 xl:grid-cols-3">{rest.map(card)}</div>
                </details>
              )}
            </div>
          )}
        </>
      )}
    </div>
  )
}
