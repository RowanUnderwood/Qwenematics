// One shared reactive store for the whole UI (Svelte 5 runes).
import { api, connectEvents, fileUrl, thumbUrl } from './api.js'

export const app = $state({
  tab: 'chat',
  status: null,           // /api/status
  project: null,          // {name, path, mode: 'full' | 'image'}
  projects: [],
  refs: [],
  shots: [],
  bible: [],
  jobs: [],
  chat: [],
  streaming: '',          // assistant text arriving now
  thinking: '',
  toolLog: [],            // tool calls in the current turn
  busy: false,
  workflows: [],
  psettings: null,
  psettingsPath: null,    // the project psettings were read from
  exports: [],
  context: [],            // pinned items for the next chat message: {type, id, file_id, label, video}
  lightbox: null,         // {file_id, video, label, item}
  seedhunt: {},           // job_id -> {renders, pick, wait_s, until}
  toasts: [],
  shutdownSteps: null,
  impact: null,           // pending ref-version decision {ref_id, version_id, shots}
  comics: [],             // [{comic_id, title, pages: [{ref_id, name, file_id, text}]}]
  mister: { state: 'idle' },   // MiSTer session status (events 'mister')
  reimagine: { state: 'idle' },   // Reimagine session status (events 'reimagine')
  reader: null,           // comic being read: {comic_id, page}
  viewList: null,         // ref ids the lightbox's arrows step through (the Images tab's current list)
})

export const imageOnly = () => app.project?.mode === 'image'

export function toast(msg, kind = 'info') {
  const t = { id: Math.random(), msg, kind }
  app.toasts.push(t)
  setTimeout(() => { app.toasts = app.toasts.filter((x) => x.id !== t.id) }, kind === 'error' ? 8000 : 4000)
}

export async function guard(fn) {
  try { return await fn() } catch (e) { toast(e.message, 'error') }
}

const timers = {}
function soon(key, fn, ms = 250) {
  clearTimeout(timers[key])
  timers[key] = setTimeout(fn, ms)
}

// File ids restart per project, so URLs carry the project to keep browser caches apart.
const pq = () => `p=${encodeURIComponent(app.project?.path || '')}`
export const fileSrc = (id) => `${fileUrl(id)}?${pq()}`
export const thumbSrc = (id, size) => `${thumbUrl(id, size)}&${pq()}`
// Any project's files, open or not (Slideshow tab).
export const gallerySrc = (project, id, size = 0) =>
  `/api/gallery/file?project=${encodeURIComponent(project)}&id=${id}${size ? `&size=${size}` : ''}`

export const load = {
  async status(full = false) { app.status = await api.get('/api/status' + (full ? '?full=true' : '')); app.project = app.status.project },
  async projects() { app.projects = await api.get('/api/projects') },
  async refs() { if (app.project) app.refs = await api.get('/api/references') },
  // One image changed: fetch just it (a MiSTer session adds one every few seconds to a list of thousands).
  async ref(id) {
    if (!app.project) return
    const path = app.project.path
    let r = null
    try { r = await api.get(`/api/references/${id}`) } catch {}
    if (app.project?.path !== path) return
    const i = app.refs.findIndex((x) => x.ref_id === id)
    if (!r) { if (i >= 0) app.refs.splice(i, 1) }
    else if (i >= 0) app.refs[i] = r
    else app.refs.push(r)
  },
  async comics() { if (app.project) app.comics = imageOnly() ? await api.get('/api/comics') : [] },
  async mister() { if (app.project) app.mister = (await api.get('/api/mister')).status },
  async reimagine() { if (app.project) app.reimagine = (await api.get('/api/reimagine')).status },
  async shots() { if (app.project) app.shots = await api.get('/api/shots') },
  async bible() { if (app.project) app.bible = await api.get('/api/bible') },
  async jobs() { if (app.project) app.jobs = await api.get('/api/jobs') },
  async chat() { if (app.project) app.chat = await api.get('/api/chat') },
  async workflows() { app.workflows = await api.get('/api/workflows') },
  async psettings() {
    if (!app.project) return
    const path = app.project.path
    app.psettings = await api.get('/api/project/settings')
    app.psettingsPath = path
  },
  async exports() { if (app.project) app.exports = await api.get('/api/exports') },
  async all() {
    await load.status()
    await Promise.all([load.projects(), load.workflows()])
    if (app.project) {
      await Promise.all([load.refs(), load.shots(), load.bible(), load.jobs(), load.chat(), load.psettings(), load.exports(),
                         load.comics(), load.mister(), load.reimagine()])
    } else {
      app.refs = []; app.shots = []; app.bible = []; app.jobs = []; app.chat = []; app.comics = []; app.mister = { state: 'idle' }; app.reimagine = { state: 'idle' }
    }
  },
}

// Every bus event is {kind, ...payload}; chat deltas carry stream: "content" | "reasoning".
function wire(e) {
  switch (e.kind) {
    case 'chat_delta':
      app.busy = true
      if (e.stream === 'reasoning') app.thinking += e.text
      else app.streaming += e.text
      break
    case 'chat_reset':
      app.streaming = ''
      break
    case 'tool_call':
      app.busy = true
      app.toolLog.push({ name: e.name, args: e.args, result: null })
      break
    case 'tool_result': {
      const t = [...app.toolLog].reverse().find((x) => x.name === e.name && x.result === null)
      if (t) t.result = e.result
      break
    }
    case 'chat_message':
      if (e.role === 'assistant' || e.role === 'review') { app.busy = false; app.streaming = ''; app.thinking = ''; app.toolLog = [] }
      if (!app.chat.find((c) => c.id === e.id)) app.chat.push({ id: e.id, role: e.role, content: e.content, attachments: e.attachments || [], tool_calls: e.tool_calls || [] })
      break
    case 'chat_error':
      app.busy = false; app.streaming = ''; app.thinking = ''
      toast('Qwen: ' + e.error, 'error')
      break
    case 'job':
      soon('jobs', load.jobs)
      if (e.state !== 'running' || e.message) soon('shots', load.shots, 1000)   // live queued/rendering badges
      if (e.state === 'failed') toast(`Job ${e.id} failed: ${e.message}`, 'error')
      if (e.state === 'done') { soon('shots', load.shots); soon('exports', load.exports) }   // images arrive as 'reference' events
      break
    case 'seedhunt':
      app.seedhunt[e.job_id] = { ...e, until: Date.now() + (e.wait_s || 0) * 1000 }
      soon('shots', load.shots)
      break
    case 'reference': case 'ref_version': {
      const id = e.kind === 'ref_version' ? e.ref_id : e.id
      if (id == null) soon('refs', load.refs)
      else soon('ref' + id, () => load.ref(id))
      if (!imageOnly()) soon('shots', load.shots)
      soon('comics', load.comics, 400)
      break
    }
    case 'comic':
      soon('comics', load.comics); break
    case 'mister': case 'reimagine': {
      const { kind, ...st } = e
      app[kind] = st
      break
    }
    case 'ref_impact':
      app.impact = { ref_id: e.ref_id, version_id: e.version_id, shots: e.shots }
      soon('refs', load.refs); break
    case 'shot': case 'render':
      soon('shots', load.shots); break
    case 'bible':
      soon('bible', load.bible); break
    case 'project':
      load.all(); break
    case 'shutdown':
      app.shutdownSteps = e.steps; break
    case 'servers':
      load.status(); load.workflows(); break
    case 'export':
      soon('exports', load.exports); toast('Final cut written: ' + e.path); break
    case 'chat_summarized':
      soon('chat', load.chat); break
  }
}

export function start() {
  load.all()
  return connectEvents(wire)
}

export function pin(item) {
  if (!app.context.find((c) => c.type === item.type && c.id === item.id)) app.context.push(item)
  app.tab = 'chat'
}

// Make a reference version current. When shots use the reference, ask which of them switch.
export async function useVersion(ref, versionId) {
  if (ref.used_in_shots?.length) {
    const r = await guard(() => api.get(`/api/references/${ref.ref_id}/impact`))
    if (r) app.impact = { ref_id: ref.ref_id, version_id: versionId, shots: r.shots }
  } else if (await guard(() => api.post(`/api/references/${ref.ref_id}/current/${versionId}`))) await load.refs()
}

// The reference a lightbox item belongs to: {type: 'ref', id: ref_id} or {type: 'ref_version', id: version_id}.
export function refOf(item) {
  if (!item) return null
  if (item.type === 'ref') return app.refs.find((r) => r.ref_id === item.id) || null
  if (item.type === 'ref_version') return app.refs.find((r) => r.versions?.some((v) => v.id === item.id)) || null
  return null
}

// Viewer preferences shared by the slideshow, MiSTer and comic stages (kept in this browser).
const PREF_KEY = 'qw.stage'
function readPrefs() {
  try { return JSON.parse(localStorage.getItem(PREF_KEY) || '{}') } catch { return {} }
}
export const stagePrefs = $state({ transition: 'crossfade', duration: 900, interval: 6, kenburns: true, ...readPrefs() })
export function saveStagePrefs() {
  try { localStorage.setItem(PREF_KEY, JSON.stringify(stagePrefs)) } catch {}
}
// Text box spots on a comic page (harness/render/caption.py POSITIONS); auto = Qwen picks a free one.
export const TEXT_POSITIONS = ['top-left', 'top', 'top-right', 'left', 'center', 'right', 'bottom-left', 'bottom', 'bottom-right']
export const textPosLabel = (p) => p === 'auto' ? 'auto (Qwen places it)' : p === 'top' ? 'top centre' : p === 'bottom' ? 'bottom centre' : p === 'center' ? 'dead centre' : p

export const TRANSITIONS = [['crossfade', 'Crossfade'], ['zoom', 'Zoom in'], ['slide', 'Slide'],
  ['fade-black', 'Dip to black'], ['blur', 'Blur'], ['none', 'Cut'], ['random', 'Random']]

// The whole page goes fullscreen (so toasts still show); if the browser refuses, the stage just fills the window.
export async function enterFullscreen() {
  try { await document.documentElement.requestFullscreen() } catch {}
}
export function leaveFullscreen() {
  if (document.fullscreenElement) document.exitFullscreen().catch(() => {})
}

// A live session's viewer in its own window (#viewer=mister|reimagine), e.g. fullscreen on a second monitor.
// otherScreen places it on a monitor this window isn't on (Window Management API; Chromium asks first).
export const canPlaceOnOtherScreen = () => 'getScreenDetails' in window && window.screen?.isExtended
export async function openViewer(kind, otherScreen = false) {
  let feat = 'popup,width=960,height=600'
  if (otherScreen && canPlaceOnOtherScreen()) {
    try {
      const d = await window.getScreenDetails()
      const s = d.screens.find((x) => x !== d.currentScreen)
      if (s) feat = `popup,left=${s.availLeft},top=${s.availTop},width=${s.availWidth},height=${s.availHeight}`
    } catch {}
  }
  if (!window.open(`/#viewer=${kind}`, `qw-viewer-${kind}`, feat)) toast('The browser blocked the pop-up: allow pop-ups for this page', 'error')
}
