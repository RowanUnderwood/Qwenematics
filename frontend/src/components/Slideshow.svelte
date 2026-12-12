<script>
  import { onMount } from 'svelte'
  import { api } from '../lib/api.js'
  import { app, guard, load, gallerySrc, stagePrefs, saveStagePrefs, TRANSITIONS, enterFullscreen, leaveFullscreen } from '../lib/state.svelte.js'
  import Stage from './Stage.svelte'

  const OPT_KEY = 'qw.slideshow'
  const saved = (() => { try { return JSON.parse(localStorage.getItem(OPT_KEY) || '{}') } catch { return {} } })()
  let opt = $state({ project: 'all', collection: '', versions: 'current', sources: false, order: 'date', labels: true, ...saved })
  let items = $state([])
  let idx = $state(0)
  let dir = $state(1)
  let playing = $state(true)
  let full = $state(false)
  let idle = $state(false)
  let loading = $state(false)
  let timer = null, idleTimer = null

  let collections = $state([])        // of the chosen project, kept while one collection is shown
  let cur = $derived(items.length ? items[((idx % items.length) + items.length) % items.length] : null)

  function persist() { try { localStorage.setItem(OPT_KEY, JSON.stringify(opt)) } catch {} }

  async function reload(keepPlace = false) {
    loading = true
    const q = new URLSearchParams({ project: opt.project, versions: opt.versions, sources: String(opt.sources) })
    if (opt.collection) q.set('collection', opt.collection)
    const r = await guard(() => api.get('/api/gallery?' + q))
    loading = false
    if (!r) return
    const at = cur && `${cur.project}|${cur.file_id}`
    let list = r
    if (opt.order === 'newest') list = [...r].reverse()
    if (opt.order === 'shuffle') { list = [...r]; for (let i = list.length - 1; i > 0; i--) { const j = Math.floor(Math.random() * (i + 1)); [list[i], list[j]] = [list[j], list[i]] } }
    items = list
    if (!opt.collection) collections = [...new Set(r.map((i) => i.collection).filter(Boolean))].sort()
    const keep = keepPlace && at ? items.findIndex((i) => `${i.project}|${i.file_id}` === at) : -1
    idx = keep >= 0 ? keep : 0
  }
  function changed() { persist(); reload() }

  function step(n) { dir = n < 0 ? -1 : 1; idx += n; restart() }
  function restart() {
    clearTimeout(timer)
    if (playing && items.length > 1) timer = setTimeout(() => { dir = 1; idx += 1; restart() }, Math.max(1, stagePrefs.interval) * 1000)
  }
  $effect(() => { playing; items.length; stagePrefs.interval; restart(); return () => clearTimeout(timer) })

  async function toggleFull() {
    if (full) { full = false; leaveFullscreen() } else { full = true; await enterFullscreen() }
  }
  function fsChange() { if (!document.fullscreenElement) full = false }
  function poke() {
    idle = false
    clearTimeout(idleTimer)
    idleTimer = setTimeout(() => (idle = true), 2500)
  }
  function key(e) {
    if (app.tab !== 'slideshow' || app.lightbox || app.reader) return
    if (/^(INPUT|TEXTAREA|SELECT)$/.test(e.target?.tagName)) return
    if (e.key === ' ') { e.preventDefault(); playing = !playing }
    else if (e.key === 'ArrowRight') { e.preventDefault(); step(1) }
    else if (e.key === 'ArrowLeft') { e.preventDefault(); step(-1) }
    else if (e.key === 'f' || e.key === 'F') { e.preventDefault(); toggleFull() }
    else if (e.key === 'i' || e.key === 'I') { opt.labels = !opt.labels; persist() }
    else if (e.key === 'Escape' && full) { full = false; leaveFullscreen() }
    poke()
  }
  onMount(() => {
    load.projects()
    reload()
    const t = setInterval(() => { if (playing) reload(true) }, 120000)     // new images (e.g. a MiSTer session) join in
    return () => { clearInterval(t); clearTimeout(timer); clearTimeout(idleTimer); if (full) leaveFullscreen() }
  })
</script>

<svelte:window onkeydown={key} />
<svelte:document onfullscreenchange={fsChange} />

<div class="wrap" class:full>
  {#if !full}
    <div class="bar row">
      <select bind:value={opt.project} onchange={() => { opt.collection = ''; changed() }} title="Which project">
        <option value="all">All projects</option>
        {#each app.projects as p}<option value={p.path}>{p.folder}</option>{/each}
      </select>
      <select bind:value={opt.collection} onchange={changed} title="Only one collection" disabled={!collections.length}>
        <option value="">All collections</option>
        {#each collections as c}<option value={c}>{c}</option>{/each}
      </select>
      <select bind:value={opt.versions} onchange={changed} title="Versions">
        <option value="current">Current versions</option><option value="all">Every version</option>
      </select>
      <select bind:value={opt.order} onchange={changed}>
        <option value="date">Oldest first</option><option value="newest">Newest first</option><option value="shuffle">Shuffle</option>
      </select>
      <label class="row muted" title="Show MiSTer screenshots next to the images made from them"><input type="checkbox" bind:checked={opt.sources} onchange={changed} /> screenshots</label>
      <span class="muted">|</span>
      <select bind:value={stagePrefs.transition} onchange={saveStagePrefs} title="Transition">
        {#each TRANSITIONS as [v, l]}<option value={v}>{l}</option>{/each}
      </select>
      <label class="row muted">every <input type="number" min="1" max="600" style="width:62px" bind:value={stagePrefs.interval} onchange={saveStagePrefs} /> s</label>
      <label class="row muted" title="Transition length"><input type="range" min="0" max="3000" step="100" bind:value={stagePrefs.duration} onchange={saveStagePrefs} /> {(stagePrefs.duration / 1000).toFixed(1)} s</label>
      <label class="row muted" title="Slow drift and zoom while a picture is shown"><input type="checkbox" bind:checked={stagePrefs.kenburns} onchange={saveStagePrefs} /> drift</label>
      <div class="grow"></div>
      <button class="small" onclick={() => reload(true)} title="Reload the list">↻</button>
      <span class="muted">{loading ? 'loading…' : `${items.length ? (((idx % items.length) + items.length) % items.length) + 1 : 0} / ${items.length}`}</span>
    </div>
  {/if}
  <!-- svelte-ignore a11y_no_static_element_interactions -->
  <div class="view" class:idle={full && idle} onmousemove={poke}>
    {#if cur}
      <Stage src={gallerySrc(cur.project, cur.file_id)} alt={cur.label} {dir} onclick={() => step(1)}>
        {#if opt.labels}
          <div class="label">{cur.label}<span class="muted"> · {cur.project_name}{cur.collection ? ` · ${cur.collection}` : ''}</span></div>
        {/if}
        <!-- svelte-ignore a11y_click_events_have_key_events, a11y_no_static_element_interactions -->
        <div class="ctl row" onclick={(e) => e.stopPropagation()}>
          <button onclick={() => step(-1)} title="Previous (←)">◀</button>
          <button onclick={() => (playing = !playing)} title="Play / pause (space)">{playing ? '❚❚' : '▶'}</button>
          <button onclick={() => step(1)} title="Next (→)">▶▶</button>
          <button onclick={toggleFull} title="Fullscreen (F)">⛶</button>
        </div>
      </Stage>
    {:else if !loading}
      <div class="empty muted">No images here yet.</div>
    {/if}
  </div>
</div>

<style>
  .wrap { flex: 1; min-height: 0; display: flex; flex-direction: column; }
  .wrap.full { position: fixed; inset: 0; z-index: 55; background: #000; }
  .bar { padding: 8px 12px; border-bottom: 1px solid var(--line); background: var(--panel); }
  .view { flex: 1; min-height: 0; position: relative; }
  .view.idle { cursor: none; }
  .view.idle .ctl, .view.idle .label { opacity: 0; }
  .label { position: absolute; left: 12px; bottom: 12px; background: #000a; padding: 4px 10px; border-radius: 6px;
    font-size: 13px; max-width: 70%; transition: opacity .4s; pointer-events: none; }
  .ctl { position: absolute; right: 12px; bottom: 12px; transition: opacity .4s; }
  .ctl button { background: #000a; }
  .empty { display: grid; place-items: center; height: 100%; }
</style>
