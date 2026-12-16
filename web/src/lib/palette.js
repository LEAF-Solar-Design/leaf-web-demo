// Slice 10b/10c: the bar's act-scope palette and find-scope result rows, as
// pure DATA (composer.js's split: a .jsx component owns rendering only, this
// module owns the filtering so it is testable with `node --test`/vitest
// without a DOM).
//
// Bounded by construction (build-doctrine: bounds are release blockers, not
// follow-ups). One screenful of rows is the budget; the palette scrolls a
// short list, it does not paginate a long one.
export const MAX_ACTION_ROWS = 24
export const MAX_ARTIFACT_ROWS_PER_KIND = 8
export const MAX_SEARCH_GROUP_ROWS = 20

export const PALETTE_GROUP_LABELS = {
  action: 'Actions', tool: 'Tools', version: 'Versions', session: 'Sessions',
  'drawing-object': 'Drawing objects', project: 'Projects',
  drawing: 'Drawings', thread: 'Threads', build: 'Builds',
}

function includesFold(haystack, needle) {
  return String(haystack || '').toLowerCase().includes(needle)
}

function matches(query, ...fields) {
  const q = String(query || '').trim().toLowerCase()
  if (!q) return true
  return fields.some((f) => includesFold(f, q))
}

// Registry action rows (ribbon tools + the shortcut sheet's own row, slice
// 10b), already carrying the LIVE reason from the same builder the ribbon
// itself calls — this module invents no reason of its own. Prefix matches on
// the label rank first, like the "/" picker's own rankEntries.
export function actionRow(action) {
  return {
    kind: 'action',
    id: action.id,
    label: action.label,
    icon: action.icon || '',
    kbd: action.kbd || null,
    disabled: !!action.disabled,
    reason: action.reason || '',
    onSelect: action.onSelect,
  }
}

export function actionPaletteRows(actions, query) {
  const q = String(query || '').trim().toLowerCase()
  const pre = []
  const sub = []
  for (const a of actions || []) {
    if (!a || typeof a.id !== 'string') continue
    const label = String(a.label || '')
    if (!matches(query, label)) continue
    ;(label.toLowerCase().startsWith(q) ? pre : sub).push(a)
  }
  return [...pre, ...sub].slice(0, MAX_ACTION_ROWS).map(actionRow)
}

// The version-history artifact index (GET /api/drawings/{id}/versions,
// already fetched by the caller — this is pure filtering, no I/O).
export function versionArtifactRows(versionsPayload, query) {
  const rows = []
  for (const v of versionsPayload?.versions || []) {
    const note = v?.note || ''
    const tool = v?.tool || ''
    const label = `v${v?.v}`
    if (!matches(query, label, note, tool)) continue
    rows.push({
      kind: 'version',
      id: `version:${v?.v}`,
      label,
      description: [tool, note].filter(Boolean).join(' · '),
    })
    if (rows.length >= MAX_ARTIFACT_ROWS_PER_KIND) break
  }
  return rows
}

// The operator-session artifact index (GET /api/operator/sessions). An empty
// payload for a non-operator caller yields zero rows; other failures reject
// in api.js so the palette can offer a retry.
export function sessionArtifactRows(sessionsPayload, query) {
  const rows = []
  for (const s of sessionsPayload?.sessions || []) {
    const label = s?.session_id || ''
    if (!label) continue
    if (!matches(query, label, s?.profile, s?.environment, s?.status)) continue
    rows.push({
      kind: 'session',
      id: `session:${label}`,
      label,
      description: [s?.profile, s?.environment, s?.status].filter(Boolean).join(' · '),
    })
    if (rows.length >= MAX_ARTIFACT_ROWS_PER_KIND) break
  }
  return rows
}

// The tools/capabilities artifact index — reuses the SAME `tools` list the
// "/" picker already holds (PromptBox's own prop), no second fetch.
export function toolArtifactRows(tools, query) {
  const rows = []
  for (const t of tools || []) {
    const name = t?.name || t?.id || ''
    if (!name) continue
    const desc = t?.description || ''
    if (!matches(query, name, desc)) continue
    const kind = t.kind || 'tool'
    rows.push({ kind, id: `${kind}:${name}`, label: name, description: desc,
      ...(kind === 'command' ? { entry: t } : {}) })
    if (rows.length >= MAX_ARTIFACT_ROWS_PER_KIND) break
  }
  return rows
}

// The find-scope's rows: the server's own /api/search result list (slice
// 10c), reshaped to the same {kind, id, label, description} the act-scope
// artifact rows use, so ONE row renderer serves both resolvers.
export function findResultRows(searchPayload) {
  const rows = []
  for (const r of searchPayload?.results || []) {
    if (!r || typeof r.id !== 'string' || typeof r.label !== 'string') continue
    rows.push({ kind: r.kind || 'result', id: r.id, label: r.label, description: r.description || '' })
  }
  return rows
}

export function drawingObjectRows(index, query, limit = MAX_ARTIFACT_ROWS_PER_KIND) {
  if (!String(query || '').trim()) return []
  const rows = []
  for (const record of index?.records || []) {
    if (!matches(query, record.id, record.name, record.path, ...(record.aliases || []))) continue
    rows.push({ kind: 'drawing-object', id: record.id, label: record.name, description: record.path || '' })
    if (rows.length >= limit) break
  }
  return rows
}

export function projectArtifactRows(projects, query, limit = MAX_ARTIFACT_ROWS_PER_KIND) {
  if (!String(query || '').trim()) return []
  const rows = []
  for (const project of projects || []) {
    const id = project?.project_id || project?.id
    if (!id || !project?.name || !matches(query, id, project.name)) continue
    rows.push({ kind: 'project', id: `project:${id}`, label: project.name, description: '' })
    if (rows.length >= limit) break
  }
  return rows
}

function clampSearchLimit(limit) {
  const numeric = Number(limit)
  if (!Number.isFinite(numeric) || numeric <= 0) return MAX_SEARCH_GROUP_ROWS
  return Math.max(1, Math.min(Math.floor(numeric), MAX_SEARCH_GROUP_ROWS))
}

export function formatGroupCount(shown, total) {
  const safeShown = Math.max(0, Number(shown) || 0)
  const safeTotal = Math.max(safeShown, Number(total) || 0)
  return safeTotal > safeShown ? `${safeShown} of ${safeTotal}` : `${safeTotal}`
}

export function boundSearchGroup(kind, matchedRows, limit = MAX_SEARCH_GROUP_ROWS, label = PALETTE_GROUP_LABELS[kind] || kind) {
  const list = Array.isArray(matchedRows) ? matchedRows : []
  const cap = clampSearchLimit(limit)
  const rows = list.slice(0, cap)
  const total = list.length
  const shown = rows.length
  const truncated = total > shown
  return {
    kind,
    label,
    rows,
    shown,
    total,
    truncated,
    countLabel: formatGroupCount(shown, total),
  }
}

function firstUserMessageOf(thread) {
  if (!thread || typeof thread !== 'object') return ''
  for (const candidate of [thread.first_user_message, thread.firstUserMessage]) {
    if (typeof candidate === 'string' && candidate.trim()) return candidate.trim()
  }
  if (Array.isArray(thread.messages)) {
    for (const msg of thread.messages) {
      if (msg?.role !== 'user') continue
      const text = typeof msg.text === 'string' ? msg.text : (typeof msg.content === 'string' ? msg.content : '')
      if (text.trim()) return text.trim()
    }
  }
  return ''
}

function threadScopeSummary(scope) {
  if (!scope || typeof scope !== 'object') return ''
  const kind = typeof scope.kind === 'string' ? scope.kind : ''
  const handle = typeof scope.handle === 'string' ? scope.handle : ''
  if (kind === 'project') return 'Project'
  if (kind === 'entity' && handle) return `Element ${handle}`
  if (kind === 'drawing' && handle) return `Drawing ${handle}`
  return ''
}

// Search provider: conversation threads, matched by title or first user message.
// Reads already-loaded sessions or the existing GET /api/sessions payload.
export function threadSearchRows(threadsOrPayload, query, { limit = MAX_SEARCH_GROUP_ROWS, onOpen = null } = {}) {
  const source = Array.isArray(threadsOrPayload)
    ? threadsOrPayload
    : (Array.isArray(threadsOrPayload?.sessions) ? threadsOrPayload.sessions : [])
  const seen = new Set()
  const matched = []
  for (const thread of source) {
    if (!thread || typeof thread !== 'object') continue
    const threadId = typeof thread.id === 'string' && thread.id
      ? thread.id
      : (typeof thread.session_id === 'string' && thread.session_id ? thread.session_id : '')
    if (!threadId || seen.has(threadId)) continue
    seen.add(threadId)
    const title = typeof thread.title === 'string' ? thread.title.trim() : ''
    const firstUserMessage = firstUserMessageOf(thread)
    if (!matches(query, title, firstUserMessage)) continue
    const label = title || firstUserMessage || 'Untitled'
    const scopeText = threadScopeSummary(thread.scope)
    const preview = firstUserMessage && firstUserMessage !== label ? firstUserMessage : ''
    matched.push({
      kind: 'thread',
      id: `thread:${threadId}`,
      threadId,
      label,
      description: [scopeText, preview].filter(Boolean).join(' · '),
      thread,
      ...(typeof onOpen === 'function' ? { onSelect: () => onOpen(thread) } : {}),
    })
  }
  return boundSearchGroup('thread', matched, limit)
}

// Search provider: builds, matched by tool name or status from existing build
// queue records (and/or broker job records).
export function buildSearchRows(buildsOrPayload, query, { limit = MAX_SEARCH_GROUP_ROWS, onOpen = null } = {}) {
  const source = Array.isArray(buildsOrPayload)
    ? buildsOrPayload
    : (Array.isArray(buildsOrPayload?.builds) ? buildsOrPayload.builds : [])
  const seen = new Set()
  const matched = []
  for (const record of source) {
    if (!record || typeof record !== 'object') continue
    const buildId = typeof record.id === 'string' && record.id
      ? record.id
      : (typeof record.job_id === 'string' && record.job_id ? record.job_id : '')
    if (!buildId || seen.has(buildId)) continue
    seen.add(buildId)
    const toolName = String(record.tool || record.tool_name || record.title || '').trim()
    const statusWord = String(
      record.status?.word || (typeof record.status === 'string' ? record.status : '') || record.state || '',
    ).trim()
    const stateWord = String(record.state || '').trim()
    const detail = String(record.status?.detail || '').trim()
    if (!toolName && !statusWord) continue
    if (!matches(query, toolName, statusWord, stateWord)) continue
    matched.push({
      kind: 'build',
      id: `build:${buildId}`,
      buildId,
      label: toolName || buildId,
      description: [statusWord || stateWord, detail].filter(Boolean).join(' · '),
      build: record,
      ...(typeof onOpen === 'function' ? { onSelect: () => onOpen(record) } : {}),
    })
  }
  return boundSearchGroup('build', matched, limit)
}

export function projectSearchRows(projects, query, { limit = MAX_SEARCH_GROUP_ROWS, onOpen = null } = {}) {
  const seen = new Set()
  const matched = []
  for (const project of projects || []) {
    if (!project || typeof project !== 'object') continue
    const id = project.project_id || project.id
    if (!id || !project.name || seen.has(id)) continue
    seen.add(id)
    if (!matches(query, id, project.name)) continue
    matched.push({
      kind: 'project',
      id: `project:${id}`,
      projectId: id,
      label: project.name,
      description: '',
      project,
      ...(typeof onOpen === 'function' ? { onSelect: () => onOpen(project) } : {}),
    })
  }
  return boundSearchGroup('project', matched, limit)
}

export function drawingSearchRows(input, query, { limit = MAX_SEARCH_GROUP_ROWS, onOpenDrawing = null, onOpenDrawingObject = null } = {}) {
  const drawings = Array.isArray(input)
    ? input
    : (Array.isArray(input?.drawings) ? input.drawings : [])
  const index = input && !Array.isArray(input)
    ? (Array.isArray(input.records) ? input : input.drawingObjectsIndex)
    : null
  const seen = new Set()
  const matched = []
  for (const drawing of drawings) {
    if (!drawing || typeof drawing !== 'object') continue
    const id = drawing.version_id || drawing.drawing_id || drawing.id
    const name = String(drawing.name || drawing.filename || drawing.drawing_id || '').trim()
    const version = drawing.seq != null ? `v${drawing.seq}` : ''
    if (!id || !name) continue
    const key = `drawing:${id}`
    if (seen.has(key)) continue
    seen.add(key)
    if (!matches(query, id, name, version, drawing.drawing_id)) continue
    matched.push({
      kind: 'drawing',
      id: key,
      drawingId: drawing.drawing_id || id,
      label: name,
      description: version,
      drawing,
      ...(typeof onOpenDrawing === 'function' ? { onSelect: () => onOpenDrawing(drawing) } : {}),
    })
  }
  for (const record of index?.records || []) {
    if (!record || typeof record !== 'object' || !record.id) continue
    const key = `drawing-object:${record.id}`
    if (seen.has(key)) continue
    seen.add(key)
    if (!matches(query, record.id, record.name, record.path, ...(record.aliases || []))) continue
    matched.push({
      kind: 'drawing',
      id: key,
      objectId: record.id,
      label: record.name || record.id,
      description: record.path || '',
      record,
      ...(typeof onOpenDrawingObject === 'function' ? { onSelect: () => onOpenDrawingObject(record) } : {}),
    })
  }
  return boundSearchGroup('drawing', matched, limit)
}

export function createPaletteSearchAdapter(providers = [], { limit = MAX_SEARCH_GROUP_ROWS } = {}) {
  const defaultCap = clampSearchLimit(limit)
  const list = Array.isArray(providers) ? providers.filter((p) => p && typeof p.search === 'function') : []
  return {
    providers: list,
    search(query, { limit: queryLimit = defaultCap } = {}) {
      const cap = clampSearchLimit(queryLimit)
      const allGroups = list.map((provider) => {
        const result = provider.search(query, cap)
        if (result && Array.isArray(result.rows)) {
          const rows = result.rows.slice(0, cap)
          const total = Math.max(rows.length, Number(result.total) || rows.length)
          const shown = rows.length
          return {
            kind: result.kind || provider.kind || 'result',
            label: result.label || provider.label || PALETTE_GROUP_LABELS[result.kind || provider.kind] || 'Results',
            rows,
            shown,
            total,
            truncated: total > shown,
            countLabel: formatGroupCount(shown, total),
          }
        }
        return boundSearchGroup(provider.kind || 'result', Array.isArray(result) ? result : [], cap, provider.label)
      })
      const groups = allGroups.filter((group) => group.rows.length > 0)
      const flatRows = groups.flatMap((group) => group.rows)
      const totalMatches = allGroups.reduce((sum, group) => sum + group.total, 0)
      const shownMatches = flatRows.length
      return { groups, allGroups, flatRows, totalMatches, shownMatches }
    },
  }
}

export function searchWorkspace({
  query = '',
  projects = [],
  drawings = [],
  drawingObjectsIndex = null,
  threads = [],
  builds = [],
  onOpenProject = null,
  onOpenDrawing = null,
  onOpenDrawingObject = null,
  onOpenThread = null,
  onOpenBuild = null,
  limit = MAX_SEARCH_GROUP_ROWS,
} = {}) {
  const adapter = createPaletteSearchAdapter([
    {
      kind: 'project',
      label: PALETTE_GROUP_LABELS.project,
      search: (q, cap) => projectSearchRows(projects, q, { limit: cap, onOpen: onOpenProject }),
    },
    {
      kind: 'drawing',
      label: PALETTE_GROUP_LABELS.drawing,
      search: (q, cap) => drawingSearchRows(
        { drawings, drawingObjectsIndex },
        q,
        { limit: cap, onOpenDrawing, onOpenDrawingObject },
      ),
    },
    {
      kind: 'thread',
      label: PALETTE_GROUP_LABELS.thread,
      search: (q, cap) => threadSearchRows(threads, q, { limit: cap, onOpen: onOpenThread }),
    },
    {
      kind: 'build',
      label: PALETTE_GROUP_LABELS.build,
      search: (q, cap) => buildSearchRows(builds, q, { limit: cap, onOpen: onOpenBuild }),
    },
  ], { limit })
  return adapter.search(query, { limit })
}
