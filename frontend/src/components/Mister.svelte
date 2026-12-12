<script>
  import { onMount } from 'svelte'
  import { api } from '../lib/api.js'
  import { app, guard, toast, fileSrc, imageOnly, stagePrefs, saveStagePrefs, TRANSITIONS, enterFullscreen, leaveFullscreen } from '../lib/state.svelte.js'
  import Stage from './Stage.svelte'
  import Media from './Media.svelte'

  let info = $state(null)            // /api/mister: hosts, presets, prefs, configured
  let form = $state(null)
  let test = $state(null)            // last connection test result
  let testing = $state(false)
  let starting = $state(false)
  let showSource = $state(false)
  let full = $state(false)
  let idle = $state(false)
  let idleTimer = null

  let st = $derived(app.mister || { state: 'idle' })
  let live = $derived(st.state === 'running' || st.state === 'starting')
  let latest = $derived(st.latest)
  let shown = $derived(latest ? (showSource && latest.source_file_id ? latest.source_file_id : latest.file_id) : null)
  let recent = $derived(st.collection ? app.refs.filter((r) => r.collection === st.collection && r.file_id).slice(-14).reverse() : [])

  onMount(async () => {
    info = await guard(() => api.get('/api/mister'))
    if (info?.prefs) form = { ...info.prefs, host: info.prefs.host || info.hosts[0]?.name || '' }
    if (info?.status) app.mister = info.status
    return () => { clearTimeout(idleTimer); if (full) leaveFullscreen() }
  })

  async function save() { if (form && app.project) await guard(() => api.put('/api/mister', form)) }
  function preset(name) {
    form.preset = name
    form.instructions = info.presets[name]
    save()
  }
  async function runTest() {
    testing = true; test = null
    test = await guard(() => api.post('/api/mister/test', { host: form.host }))
    testing = false
  }
  async function start() {
    if (!form.instructions.trim()) return toast('Write some instructions for Qwen first', 'error')
    starting = true
    const r = await guard(() => api.post('/api/mister/start', form))
    starting = false
    if (r) app.mister = r
  }
  async function stop() {
    const r = await guard(() => api.post('/api/mister/stop'))
    if (r) app.mister = r
  }
  async function toggleFull() {
    if (full) { full = false; leaveFullscreen() } else { full = true; poke(); await enterFullscreen() }
  }
  function fsChange() { if (!document.fullscreenElement) full = false }
  function poke() { idle = false; clearTimeout(idleTimer); idleTimer = setTimeout(() => (idle = true), 2500) }
  function key(e) {
    if (app.tab !== 'mister' || app.lightbox || app.reader || /^(INPUT|TEXTAREA|SELECT)$/.test(e.target?.tagName)) return
    if (e.key === 'f' || e.key === 'F') { e.preventDefault(); toggleFull() }
    else if (e.key === 's' || e.key === 'S') { e.preventDefault(); showSource = !showSource }
    else if (e.key === 'Escape' && full) { full = false; leaveFullscreen() }
    poke()
  }
  const stepText = (s) => ({ capturing: 'capturing the screen…', describing: 'Qwen is describing it…', rendering: 'rendering…',
                             ready: 'connected', connecting: 'connecting…' }[s] || s)
</script>

<svelte:window onkeydown={key} />
<svelte:document onfullscreenchange={fsChange} />

{#if !imageOnly()}
  <div class="pad col" style="max-width:560px">
    <h2>MiSTer Inspired</h2>
    <p class="muted">MiSTer mode turns a live MiSTer screen into a stream of new Krea images. It adds them to an
      <strong>image-only</strong> project, so open one or create one (New project… → Image only).</p>
  </div>
{:else if info && form}
  <div class="split">
    <div class="side scroll col">
      <h2>MiSTer Inspired</h2>
      {#if !info.configured}
        <div class="badge bad">SSH config not found: {info.ssh_config || 'set mister.ssh_config in settings.yaml'}</div>
      {/if}
      <label class="f">MiSTer
        <div class="row">
          <select class="grow" bind:value={form.host} onchange={() => { test = null; save() }} disabled={live}>
            {#each info.hosts as h}<option value={h.name}>{h.label}{h.label !== h.name ? ` (${h.name})` : ''} · {h.aspect}</option>{/each}
          </select>
          <button onclick={runTest} disabled={testing || !form.host}>{testing ? 'Testing…' : 'Test'}</button>
        </div>
      </label>
      {#if test}
        <div class="badge {test.ok ? 'ok' : 'bad'}">{test.ok ? `Connected · running ${test.core}` : `Not ready: ${test.problems.join(', ')}`}</div>
      {/if}
      <label class="f">How Qwen should recreate each screen
        <div class="row">
          {#each Object.keys(info.presets) as p}
            <button class="small" class:on={form.preset === p} onclick={() => preset(p)}>{p[0].toUpperCase() + p.slice(1)}</button>
          {/each}
        </div>
        <textarea rows="7" bind:value={form.instructions} onchange={() => { form.preset = 'custom'; save() }}
          placeholder="e.g. Stay close to the screenshot, but as a 1970s airbrushed arcade cabinet painting"></textarea>
      </label>
      <span class="muted small">Changes apply to the next session. Krea can't see the screenshot: it gets only Qwen's description.</span>
      <div class="row">
        <label class="f" title="Renders at a time. More keeps several GPUs busy, but each image is of a slightly older screen.">At once
          <select bind:value={form.in_flight} onchange={save} disabled={live}>{#each [1, 2, 3, 4] as n}<option value={n}>{n}</option>{/each}</select></label>
        <label class="row muted" title="Skip a screen that hasn't changed (a paused game) and the MiSTer's own menu"><input type="checkbox" bind:checked={form.skip_unchanged} onchange={save} disabled={live} /> skip unchanged & menu</label>
        <label class="row muted" title="Capture the scaled HDMI output instead of the core's raw frame"><input type="checkbox" bind:checked={form.scaled} onchange={save} disabled={live} /> scaled</label>
      </div>
      <div class="row">
        {#if live}
          <button class="danger grow" onclick={stop}>■ Stop</button>
        {:else}
          <button class="primary grow" onclick={start} disabled={starting || !form.host || !info.configured}>{starting ? 'Starting…' : '▶ Start'}</button>
        {/if}
        <button onclick={toggleFull} disabled={!latest} title="Fullscreen (F)">⛶ Fullscreen</button>
      </div>
      <div class="status card col">
        <div class="row"><span class="badge {st.state === 'running' ? 'ok' : st.state === 'error' ? 'bad' : ''}">{st.state}</span>
          {#if live}<span class="muted">{stepText(st.step)}</span>{/if}</div>
        {#if st.collection}<div class="muted small">{st.collection}</div>{/if}
        {#if st.count != null && st.state !== 'idle'}
          <div class="muted small">{st.count} made · {st.rendering || 0} rendering · {st.skipped} unchanged skipped{st.failed ? ` · ${st.failed} failed` : ''}</div>
        {/if}
        {#if st.error}<div class="err small">{st.error}</div>{/if}
      </div>
      <h3>Viewer</h3>
      <div class="row">
        <select bind:value={stagePrefs.transition} onchange={saveStagePrefs}>{#each TRANSITIONS as [v, l]}<option value={v}>{l}</option>{/each}</select>
        <label class="row muted"><input type="range" min="0" max="3000" step="100" bind:value={stagePrefs.duration} onchange={saveStagePrefs} /> {(stagePrefs.duration / 1000).toFixed(1)} s</label>
        <label class="row muted"><input type="checkbox" bind:checked={stagePrefs.kenburns} onchange={saveStagePrefs} /> drift</label>
      </div>
      {#if recent.length}
        <h3>This session</h3>
        <div class="recent">
          {#each recent as r (r.ref_id)}<Media file_id={r.file_id} size={86} item={{ type: 'ref', id: r.ref_id }} label="" />{/each}
        </div>
      {/if}
    </div>
    <!-- svelte-ignore a11y_no_static_element_interactions -->
    <div class="view" class:full class:idle={full && idle} onmousemove={poke}>
      {#if shown}
        <Stage src={fileSrc(shown)} alt={latest.name} fit="contain">
          <div class="over row">
            <span class="cap">{showSource ? 'Screenshot' : latest.name}{latest.core ? ` · ${latest.core}` : ''}</span>
            <div class="grow"></div>
            {#if latest.source_file_id}<button class="small" onclick={() => (showSource = !showSource)} title="Screenshot / generated (S)">{showSource ? 'Show image' : 'Show screenshot'}</button>{/if}
            <button class="small" onclick={toggleFull} title="Fullscreen (F)">⛶</button>
          </div>
          {#if full && live && st.step !== 'ready'}<div class="busy"></div>{/if}
        </Stage>
      {:else}
        <div class="empty muted col">
          <span>{live ? stepText(st.step) : 'Start a session: the newest image appears here, and stays until the next one is ready.'}</span>
        </div>
      {/if}
    </div>
  </div>
{/if}

<style>
  .split { flex: 1; min-height: 0; display: flex; }
  .side { width: 340px; flex-shrink: 0; padding: 12px; border-right: 1px solid var(--line); background: var(--panel); }
  .side h3 { margin: 6px 0 0; }
  .view { flex: 1; min-width: 0; position: relative; background: #000; }
  .view.full { position: fixed; inset: 0; z-index: 55; }
  .view.idle { cursor: none; }
  .view.idle .over { opacity: 0; }
  .over { position: absolute; left: 0; right: 0; bottom: 0; padding: 8px 12px; background: linear-gradient(transparent, #000a);
    transition: opacity .4s; }
  .cap { font-size: 13px; text-shadow: 0 0 4px #000; }
  .busy { position: absolute; right: 14px; top: 14px; width: 10px; height: 10px; border-radius: 50%; background: var(--accent);
    animation: pulse 1.2s ease-in-out infinite; opacity: .6; }
  @keyframes pulse { 50% { opacity: .1 } }
  .empty { height: 100%; display: grid; place-items: center; text-align: center; padding: 20px; }
  .on { border-color: var(--accent); background: var(--accent2); }
  .small { font-size: 12px; }
  .err { color: var(--bad); word-break: break-word; }
  .recent { display: grid; grid-template-columns: repeat(3, 1fr); gap: 6px; }
</style>
