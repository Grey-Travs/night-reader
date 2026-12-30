// Two decisions kept apart from the page, so they can be tested without one.

/**
 * Which part of a new novel's page a box on the site's form is for, from its label or
 * placeholder: 'title', 'synopsis', or null for anything else (which is left alone).
 */
function nrFormField(text) {
  const t = String(text || '').toLowerCase()
  if (/chapter|search|author|artist|url|link|tag|email|coin|price|alternat/.test(t)) return null
  if (/description|synopsis|summary|about/.test(t)) return 'synopsis'
  if (/title|name/.test(t)) return 'title'
  return null
}

/**
 * The prices to change: what the app says is priced wrong, matched to the site's own record
 * of that chapter. `find` looks a title up. One already right, or not found, is left out.
 */
function nrPriceFixes(audit, find) {
  const fixes = []
  for (const a of audit || []) {
    if (!Number.isInteger(a.should_be) || a.should_be < 0) continue
    const record = find(a.title)
    if (!record) continue
    const paid = record.paid === true || Number(record.paid) === 1
    const now = paid ? Number(record.coins) || 0 : 0
    if (now !== a.should_be) fixes.push({ title: a.title, record, now, to: a.should_be })
  }
  return fixes
}

if (typeof module !== 'undefined' && module.exports) {
  module.exports = { nrFormField, nrPriceFixes }
}
