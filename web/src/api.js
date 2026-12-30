// Thin client for the FastAPI backend. Paths are proxied to :8000 by Vite in dev,
// and same-origin when the built frontend is served by the backend in production.

async function req(path, opts) {
  const r = await fetch(path, opts)
  if (!r.ok) {
    let detail
    try { detail = (await r.json()).detail } catch { detail = r.statusText }
    // The backend answers with `detail` as a structured object (see server/errors.py).
    // `message` must stay a short human sentence, because plenty of call sites render
    // `e.message` straight into a banner — stringifying the whole object there would
    // dump raw JSON at the user. The full payload stays on `err.detail` for ErrorDialog.
    const message =
      typeof detail === 'string' ? detail
      : detail && typeof detail === 'object' && detail.title ? detail.title
      : r.statusText || `Request failed (${r.status})`
    const err = new Error(message)
    err.status = r.status
    err.detail = detail
    throw err
  }
  return r.status === 204 ? null : r.json()
}
const get = (p) => req(p)
// `signal` lets the phone's outbox give up on a request the connection has swallowed.
const post = (p, body, { signal } = {}) =>
  req(p, { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body || {}), signal })
const slimmed = (p, slim) => (slim ? `${p}${p.includes('?') ? '&' : '?'}slim=1` : p)
const put = (p, body) =>
  req(p, { method: 'PUT', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body || {}) })
const del = (p) => req(p, { method: 'DELETE' })

export const api = {
  status: () => get('/api/status'),
  initConfig: () => post('/api/init'),
  // write=true also asks for permission to CREATE documents, which the Doc export needs.
  // Kept opt-in: a cached read-only token is perfectly valid, so this is the only thing
  // that actually reaches the consent screen for the wider permission.
  googleLogin: (write = false) => post(`/api/google/login${write ? '?write=true' : ''}`),
  settings: () => get('/api/settings'),
  updateSettings: (body) => post('/api/settings', body),
  // Settings → This computer: starting with Windows, and staying awake while working.
  computer: () => get('/api/computer'),
  updateComputer: (body) => post('/api/computer', body),
  autoBackup: () => get('/api/auto-backup'),
  updateAutoBackup: (body) => post('/api/auto-backup', body),
  runAutoBackup: () => post('/api/auto-backup/run'),

  today: () => get('/api/today'),
  lookForNewChapters: () => post('/api/new-chapters/look'),
  takeNewChapters: (pid) => post(`/api/new-chapters/${pid}/take`),
  setupLook: (url) => post('/api/setup/look', { url }),
  setupNovel: (body) => post('/api/setup', body),
  saveMeikoPage: (body) => post('/api/meiko-pages', body),
  // Every novel with its links, chapter count, synopsis and picture (server/routes/novels.py).
  novels: () => get('/api/novels'),
  editNovel: (id, body) => put(`/api/novels/${id}`, body),
  novelPictureUrl: (id, stamp) => `/api/novels/${id}/picture?v=${stamp}`,
  setNovelPicture: (id, file) =>
    req(`/api/novels/${id}/picture`, { method: 'POST', headers: { 'Content-Type': file.type || 'application/octet-stream' }, body: file }),
  // Writes an English synopsis, from a Korean one or from the first chapters. Saves nothing.
  writeSynopsis: (id, text = '') => post(`/api/novels/${id}/synopsis`, { text }),
  connectMeikoPage: (body) => post('/api/meiko-pages/connect', body),
  setQueueOrder: (pids) => put('/api/queue/order', { pids }),
  batchPlan: (sids) => post('/api/posting/batch/plan', { sids }),
  startBatch: (sids) => post('/api/posting/batch', { sids }),
  cast: (pid) => get(`/api/projects/${pid}/cast`),

  listProjects: () => get('/api/projects'),
  createProject: (url, name) => post('/api/projects', { url, name }),
  createTextProject: (body) => post('/api/projects/text', body),
  createImagesProject: (name) => post('/api/projects/images', { name }),
  getProject: (pid) => get(`/api/projects/${pid}`),
  updateProject: (pid, body) => post(`/api/projects/${pid}`, body),
  deleteProject: (pid) => del(`/api/projects/${pid}`),

  // Scanned pages (photographed / screenshotted novels), kept in chapter boxes. A box
  // (`batch`) is a chapter: its photos, in order, become that chapter when it's built.
  // One image per request as a raw body, like importBundle — it keeps the backend
  // free of a multipart dependency and gives per-file progress and per-file failure.
  // An upload goes INTO a box by id, at its end; an empty id starts a new box at the
  // end of the novel, and an id the server doesn't know is refused (404) rather than
  // quietly becoming a chapter of its own. Every upload and box change answers with the
  // fresh list as `pages`, stamped with `rev`, so a slower answer can't undo a newer one.
  scans: () => get('/api/scans'),
  pages: (pid) => get(`/api/projects/${pid}/pages`),
  page: (pid, pageId) => get(`/api/projects/${pid}/pages/${pageId}`),
  pageImageUrl: (pid, pageId) => `/api/projects/${pid}/pages/${pageId}/image`,
  uploadPage: (pid, file, { batch = '', label = '', name = '', slim = false, signal } = {}) => {
    const q = new URLSearchParams({ batch, label, name: name || file.name || '' })
    if (slim) q.set('slim', '1')
    return req(`/api/projects/${pid}/pages?${q}`, {
      method: 'POST',
      headers: { 'Content-Type': file.type || 'application/octet-stream' },
      body: file,
      signal,
    })
  },
  // A scanner PDF: its pages go in, in order, at the end of box `batch` (or of a new box,
  // finished at once when `hands_free`). The answer lists the new pages as `added_ids`.
  uploadPdf: (pid, file, { batch = '', name = '', hands_free = false, origin = '', slim = false, signal } = {}) => {
    const q = new URLSearchParams({ batch, name: name || file.name || '' })
    if (hands_free) q.set('hands_free', '1')
    if (origin) q.set('origin', origin)
    if (slim) q.set('slim', '1')
    return req(`/api/projects/${pid}/pages/pdf?${q}`, {
      method: 'POST', headers: { 'Content-Type': 'application/pdf' }, body: file, signal,
    })
  },
  // Retake in place: the new photo becomes a new page where the old one was, and the old
  // page goes. The answer's `replaced` names it.
  replacePage: (pid, pageId, file, { name = '', slim = false, signal } = {}) => {
    const q = new URLSearchParams({ name: name || file.name || '' })
    if (slim) q.set('slim', '1')
    return req(`/api/projects/${pid}/pages/${pageId}/replace?${q}`, {
      method: 'POST',
      headers: { 'Content-Type': file.type || 'application/octet-stream' },
      body: file,
      signal,
    })
  },
  savePage: (pid, pageId, body) => post(`/api/projects/${pid}/pages/${pageId}`, body),
  // `before` is the photo to land in front of; null means the end of the box.
  movePages: (pid, { ids, batch, before = null }) =>
    post(`/api/projects/${pid}/pages/move`, { ids, batch, before }),
  // `after` places the new box (default: last); `ids` are moved into it, in that order,
  // in the same request — so "Split chapter here" can't leave an empty box behind.
  // Keys left undefined are dropped by JSON.stringify, and the server refuses unknown ones.
  // `origin` and `hands_free` come from the phone, a share or Telegram, never from here:
  // a hands-free box builds and translates by itself once its photos are all in.
  // `slim` leaves the whole rail out of the answer, for the phone on mobile data.
  createPageBatch: (pid, { label, after, ids, origin, hands_free } = {}, { slim = false, signal } = {}) =>
    post(slimmed(`/api/projects/${pid}/pages/batches`, slim), { label, after, ids, origin, hands_free }, { signal }),
  // Stop pauses what the phone sent; this lets it carry on by itself again.
  resumeHandsFree: (pid) => post(`/api/projects/${pid}/hands-free/resume`),
  // Where the chapters sent from the phone stand. `box` marks that one as on screen.
  phoneProgress: ({ pid = '', box = '' } = {}) => {
    const q = new URLSearchParams()
    if (pid) q.set('pid', pid)
    if (box) q.set('box', box)
    return get(`/api/phone/progress${q.toString() ? `?${q}` : ''}`)
  },
  // A hands-free chapter's photos are all in, so it may build. Safe to send twice.
  markCaptured: (pid, batchId, { expect_number } = {}, { slim = false, signal } = {}) =>
    post(slimmed(`/api/projects/${pid}/pages/batches/${batchId}/captured`, slim), { expect_number }, { signal }),
  // The full box order. Built chapters keep their places; the server refuses otherwise.
  reorderPageBatches: (pid, ids) => post(`/api/projects/${pid}/pages/batches/order`, { ids }),
  renamePageBatch: (pid, batchId, label) =>
    post(`/api/projects/${pid}/pages/batches/${batchId}`, { label }),
  // `expect_page_ids` is the photo list the confirm showed. A photo that arrived after
  // it makes the server refuse, so "Delete 8 photos?" can never delete 9.
  deletePageBatch: (pid, batchId, { expect_page_ids } = {}, { slim = false, signal } = {}) =>
    post(slimmed(`/api/projects/${pid}/pages/batches/${batchId}/delete`, slim), { expect_page_ids }, { signal }),
  deletePages: (pid, ids, { signal } = {}) => post(`/api/projects/${pid}/pages/delete`, { ids }, { signal }),
  // readPages / verifyPages QUEUE work on the novel's worker (like resolveChapter),
  // so they stream to the live console and honour Stop and the rate-limit resume.
  readPages: (pid, ids) => post(`/api/projects/${pid}/pages/ocr`, { ids: ids || [] }),
  verifyPages: (pid, ids) => post(`/api/projects/${pid}/pages/verify`, { ids: ids || [] }),
  stitchPages: (pid, body) => post(`/api/projects/${pid}/pages/stitch`, body || {}),
  // Each box becomes one chapter, in box order. `preview` answers with exactly what a
  // build would do — added, updated, waiting and why — and writes nothing.
  buildChapters: (pid, { include, append, force, preview } = {}) =>
    post(`/api/projects/${pid}/pages/build`, { include, append, force, preview }),

  // Move / back up novels between devices (portable .zip bundles).
  // `images` also packs a scanned novel's original photos — off by default, because
  // a photographed library runs to gigabytes and the text alone keeps it usable.
  bundleUrl: (pid, images = false) =>
    `/api/projects/${pid}/bundle${images ? '?images=true' : ''}`,
  backupAllUrl: (images = false) => `/api/backup${images ? '?images=true' : ''}`,
  importBundle: (file) =>
    req('/api/import', { method: 'POST', headers: { 'Content-Type': 'application/zip' }, body: file }),
  searchAll: (q) => get(`/api/search?q=${encodeURIComponent(q)}`),

  reviewInbox: () => get('/api/review'),

  // Upkeep: glossary approvals and consistency across every novel at once.
  allPendingTerms: () => get('/api/glossary/pending'),
  stats: () => get('/api/stats'),
  consistencySummary: (refresh = false) =>
    get('/api/consistency/summary' + (refresh ? '?refresh=true' : '')),
  reviewGlossaryBulk: (byProject) => post('/api/glossary/review-bulk', { by_project: byProject }),
  unifyBulk: (pids) => post('/api/consistency/unify-bulk', { pids: pids || [] }),

  chapters: (pid, refresh = false) =>
    get(`/api/projects/${pid}/chapters` + (refresh ? '?refresh=true' : '')),
  chapter: (pid, i) => get(`/api/projects/${pid}/chapters/${i}`),
  previousChapter: (pid, i) => get(`/api/projects/${pid}/chapters/${i}/previous`),
  saveChapter: (pid, i, translation) => put(`/api/projects/${pid}/chapters/${i}`, { translation }),
  scanChapter: (pid, i) => get(`/api/projects/${pid}/chapters/${i}/scan`),
  deepScanChapter: (pid, i) => post(`/api/projects/${pid}/chapters/${i}/scan/deep`),
  fixChapter: (pid, i, body) => post(`/api/projects/${pid}/chapters/${i}/fix`, body || {}),
  // resolve / fixPronouns QUEUE work on the novel's worker and return a job, rather
  // than blocking until it's done — that's what makes them visible in Activity.
  resolveChapter: (pid, i) => post(`/api/projects/${pid}/chapters/${i}/resolve`),
  fixPronouns: (pid, i) => post(`/api/projects/${pid}/chapters/${i}/fix-pronouns`),
  fixPronounsFlagged: (pid) => post(`/api/projects/${pid}/pronouns/fix-flagged`),
  dismissMeaning: (pid, i, issue) => post(`/api/projects/${pid}/chapters/${i}/meaning/dismiss`, issue || {}),
  acceptChapter: (pid, i) => post(`/api/projects/${pid}/chapters/${i}/accept`),
  searchChapters: (pid, q) => get(`/api/projects/${pid}/search?q=${encodeURIComponent(q)}`),
  exportUrl: (pid, format) => `/api/projects/${pid}/export?format=${format}`,
  // Writing a novel out to a Google Doc, one tab per chapter. The plan writes nothing and
  // reports how many documents it needs (English runs ~1.6x the characters of its Korean,
  // so a finished 100-chapter novel is already past Google's 1,020,000 cap) plus any
  // chapter that would not come back byte-identical. Creating one points NOTHING at it —
  // it is a readable copy, never a novel's source.
  planDocExport: (pid, content = 'translation') =>
    get(`/api/projects/${pid}/export/doc?content=${content}`),
  exportToDoc: (pid, content = 'translation') =>
    post(`/api/projects/${pid}/export/doc?content=${content}`),

  // Per-paragraph rewrites. Generating writes only to the variant history — nothing
  // reaches the chapter until applyParagraph — so these run inline rather than
  // queueing behind a translation.
  chapterVariants: (pid, i) => get(`/api/projects/${pid}/chapters/${i}/variants`),
  paragraphSource: (pid, i, body) => post(`/api/projects/${pid}/chapters/${i}/paragraph/source`, body),
  retranslateParagraph: (pid, i, body) => post(`/api/projects/${pid}/chapters/${i}/paragraph/retranslate`, body),
  rephraseParagraph: (pid, i, body) => post(`/api/projects/${pid}/chapters/${i}/paragraph/rephrase`, body),
  applyParagraph: (pid, i, body) => post(`/api/projects/${pid}/chapters/${i}/paragraph/apply`, body),
  discardParagraph: (pid, i, body) => post(`/api/projects/${pid}/chapters/${i}/paragraph/discard`, body),

  consistencyScan: (pid) => get(`/api/projects/${pid}/consistency`),
  consistencyReplace: (pid, body) => post(`/api/projects/${pid}/consistency/replace`, body),

  glossary: (pid) => get(`/api/projects/${pid}/glossary`),
  reviewGlossary: (pid, body) => post(`/api/projects/${pid}/glossary/review`, body),
  saveGlossaryTerm: (pid, body) => post(`/api/projects/${pid}/glossary/term`, body),
  deleteGlossaryTerm: (pid, body) => post(`/api/projects/${pid}/glossary/term/delete`, body),
  deleteGlossaryTerms: (pid, body) => post(`/api/projects/${pid}/glossary/term/delete-bulk`, body),
  learnGlossary: (pid) => post(`/api/projects/${pid}/glossary/learn`),
  detectPronouns: (pid) => post(`/api/projects/${pid}/glossary/detect-pronouns`),
  bulkAddGlossary: (pid, body) => post(`/api/projects/${pid}/glossary/bulk-add`, body),
  importGlossary: (pid, body) => post(`/api/projects/${pid}/glossary/import`, body),
  copyGlossary: (pid, body) => post(`/api/projects/${pid}/glossary/copy`, body),
  glossaryExportUrl: (pid, format) => `/api/projects/${pid}/glossary/export?format=${format}`,

  translate: (pid, body) => post(`/api/projects/${pid}/translate`, body),
  // stopCurrent also aborts the chapter in flight; without it only the backlog is
  // dropped and the running chapter finishes (the original behaviour).
  cancelQueue: (pid, stopCurrent = false) =>
    post(`/api/projects/${pid}/translate/cancel`, { stop_current: stopCurrent }),
  resumeNow: (pid) => post(`/api/projects/${pid}/translate/resume`),
  queueOverview: () => get('/api/queue'),
  // What is running, how far along, when it should be done, today's tally, free memory.
  // brief leaves out the failed-chapter list (only the Activity page lists it).
  activity: (brief = false) => get(`/api/activity${brief ? '?brief=true' : ''}`),
  activitySettings: (body) => put('/api/activity/settings', body),
  resumeLeftOver: (pid) => post(`/api/queue/left-over/${pid}/resume`),
  dismissLeftOver: (pid) => post(`/api/queue/left-over/${pid}/dismiss`),
  testPopup: () => post('/api/activity/test-popup'),
  pauseQueue: (pid) => post(`/api/projects/${pid}/translate/pause`),
  continueQueue: (pid) => post(`/api/projects/${pid}/translate/continue`),
  queueNext: (pid, index) => post(`/api/projects/${pid}/translate/next`, { index }),
  activeJob: (pid) => get(`/api/projects/${pid}/active-job`),
  streamUrl: (pid, jobId) => `/api/projects/${pid}/translate/${jobId}/stream`,

  // Series: several Google Docs that are really one novel. A doc caps out around 100
  // tabs, so a long novel arrives split, and the library would otherwise show the parts
  // as unrelated novels with separate glossaries.
  listSeries: () => get('/api/series'),
  suggestSeries: () => get('/api/series/suggest'),
  createSeries: (name, projectIds) => post('/api/series', { name, project_ids: projectIds }),
  updateSeries: (sid, body) => post(`/api/series/${sid}`, body),
  // Unlinks the series only — the member novels are never deleted.
  deleteSeries: (sid) => del(`/api/series/${sid}`),
  // The novels in no series, which is what can be added to one.
  unlinkedNovels: () => get('/api/series/unlinked'),
  // How a novel carries on once its document is full — and the only way an imported
  // novel, which has no document at all, ever gets a next chapter. The numbering has to
  // be re-resolved afterwards: the stored mapping predates the document being added.
  addSeriesMember: (sid, projectId) =>
    post(`/api/series/${sid}/members`, { project_id: projectId }),
  // refresh=true re-reads the documents; without it the stored numbering is served as-is,
  // because a resolved chapter number must never be silently recomputed.
  seriesMapping: (sid, refresh = false) =>
    get(`/api/series/${sid}/mapping${refresh ? '?refresh=true' : ''}`),
  confirmSeriesMapping: (sid, overrides) => put(`/api/series/${sid}/mapping`, { overrides }),
  // dry_run reports every disagreement with its evidence and writes nothing. This is the
  // one step that changes what FUTURE translations read, so it gets a look first.
  mergeSeriesGlossary: (sid, picks = {}, dryRun = true) =>
    post(`/api/series/${sid}/glossary/merge`, { picks, dry_run: dryRun }),

  // Set every series' publishing link from the site's own series export. Matching
  // reports only; applying writes just the URL and leaves pricing alone.
  matchPublishLinks: (csv) => post('/api/posting/targets/match', { csv }),
  applyPublishLinks: (assignments) => post('/api/posting/targets/apply', { assignments }),

  // What a posting run would do. Writes nothing and opens no browser — this is the gate
  // in front of the free/paid cutoff, which is painful to change once readers have been
  // through a chapter.
  siteHealth: () => get('/api/posting/health'),
  postingAvailable: () => get('/api/posting/available'),
  postingPlan: (sid, { targetId, start, end } = {}) => {
    const q = new URLSearchParams({ sid })
    if (targetId) q.set('target_id', targetId)
    if (start) q.set('start', String(start))
    if (end) q.set('end', String(end))
    return get(`/api/posting/plan?${q}`)
  },

  // Starting a run. The app cannot post — only the extension, inside the logged-in
  // browser, can — so pressing Start leaves a request in a file that an open meiko tab
  // picks up on its next poll. That indirection is also what makes a phone trigger work:
  // the run waits on disk rather than in the tab that asked for it.
  postingRun: (sid, targetId = 'default') =>
    get(`/api/posting/run?${new URLSearchParams({ sid, target_id: targetId })}`),
  startPostingRun: (sid, targetId, options) =>
    post('/api/posting/run', { sid, target_id: targetId, options }),
  cancelPostingRun: (sid, targetId = 'default') =>
    del(`/api/posting/run?${new URLSearchParams({ sid, target_id: targetId })}`),
  // Take a chapter back out of the posting ledger, so a stale record stops blocking it.
  // Does NOT touch the site: a chapter still published there stays blocked by the
  // snapshot, which is the safe direction.
  forgetPosted: (sid, targetId, title) =>
    del(`/api/posting/ledger?${new URLSearchParams({ sid, target_id: targetId, title })}`),
  resumePostingRun: (sid, targetId = 'default') =>
    post('/api/posting/run/resume', { sid, target_id: targetId }),

  // Novels already published but not in the library. The extension does the reading, so
  // all this needs is the candidate list it pushed.
  importCandidates: () => get('/api/import/candidates'),

  // Reaching this app from a phone, so a run can be started from anywhere. The access key
  // rides in a cookie once the phone has opened the link, so nothing here has to carry it.
  remote: () => get('/api/remote'),
  updateRemote: (body) => post('/api/remote', body),
  testRemoteNotification: () => post('/api/remote/test-notification'),

  // The Telegram bot: another way to send pages in. Its token is sent once and never
  // comes back; pairing, unpairing and removing it work only on the computer itself.
  telegram: () => get('/api/telegram'),
  updateTelegram: (body) => post('/api/telegram', body),
  pairTelegram: () => post('/api/telegram/pair'),
  unpairTelegram: () => post('/api/telegram/unpair'),
  forgetTelegram: () => post('/api/telegram/forget'),
  testTelegram: () => post('/api/telegram/test'),
}
