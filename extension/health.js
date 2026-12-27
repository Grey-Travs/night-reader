// Has meiko changed in a way posting depends on?
//
// Posting relies on two things the site can alter without telling anyone: the chapter
// table on a series page (read as a duplicate guard) and the records its API answers with
// (written back when a chapter is saved). In October 2026 one added column blanked every
// chapter name, and the first anyone knew was a run that stopped. This decides, from one
// read-only look, whether both still have the shape the code expects.
//
// Pure on purpose: content.js does the looking, tests/test_site_health.py runs this in Node.

/* eslint-disable no-unused-vars */

// What content.js reads off a chapter record without a fallback.
const NR_RECORD_FIELDS = ['id', 'uid', 'series_uid', 'displayName', 'state', 'type', 'paid', 'coins']

/**
 * @param look.layoutError  what the table reader said when it could not read the table
 * @param look.rows         titles read off the table ([] when no table is on screen)
 * @param look.records      the API's raw rows, or null when it was not read
 * @param look.readError    why the API could not be read
 * @param look.signedOut    whether that was only an expired session
 * @returns {{status: 'ok'|'changed'|'signed-out'|'unknown', problems: string[]}}
 */
function nrSiteHealth(look) {
  const problems = []
  if (look.layoutError) problems.push("The chapter table has a new layout, so chapter names can't be read from it.")

  const records = Array.isArray(look.records) ? look.records : null
  if (records && records.length) {
    const missing = NR_RECORD_FIELDS.filter((f) => !records.some((r) => r && typeof r === 'object' && f in r))
    if (missing.length) {
      problems.push(`meiko's chapter details no longer include: ${missing.join(', ')}.`)
    } else if (!look.layoutError && look.rows && look.rows.length) {
      // Both were read, and not one name is in both: the table is being read from the
      // wrong column, which looks perfectly healthy from either side alone.
      const known = new Set(records.map((r) => nrTitleKey(r.displayName)))
      if (!look.rows.some((t) => known.has(nrTitleKey(t)))) {
        problems.push("The names in the chapter table don't match meiko's own list, so a column may have moved.")
      }
    }
  } else if (look.records && !records) {
    problems.push("meiko's chapter list came back in a different form.")
  } else if (/HTTP (404|405|410)\b/.test(look.readError || '')) {
    problems.push('The address posting uses for chapters is no longer there.')
  }

  if (problems.length) return { status: 'changed', problems }
  if (look.signedOut) return { status: 'signed-out', problems }
  // Nothing readable proves nothing: a slow page, or a novel with no chapters yet.
  return { status: records && records.length ? 'ok' : 'unknown', problems }
}
