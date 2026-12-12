<script>
  // Reimagine: frames of another program's window (a video player, a YouTube tab) -> Qwen -> Krea,
  // shown one at a time beside the playing video, or fullscreen in a pop-out viewer on another monitor.
  import { onMount, onDestroy } from 'svelte'
  import { api } from '../lib/api.js'
  import { app, guard, toast, imageOnly, stagePrefs, saveStagePrefs, TRANSITIONS, openViewer, canPlaceOnOtherScreen } from '../lib/state.svelte.js'
  import LiveView from './LiveView.svelte'
  import Media from './Media.svelte'

  let info = $state(null)            // /api/reimagine: windows, presets, prefs, selected, status
  let windows = $state([])
  let form = $state(null)
  let hwnd = $state(null)
  let preview = $state(null)         // object URL of the last whole-window capture
  let previewBlack = $state(false)
  let grabbing = $state(false)
  let starting = $state(false)
  let drag = $state(null)            // crop being drawn: {x0, y0, x, y} fractions
  let box = $state(null)             // the preview image element
  let view = $state(null)

  let st = $derived(app.reimagine || { state: 'idle' })
  let live = $derived(st.state === 'running' || st.state === 'starting')
  let latest = $derived(st.latest)
  let win = $derived(windows.find((w) => w.hwnd === hwnd))
  let recent = $derived(st.collection ? app.refs.filter((r) => r.collection === st.collection && r.file_id).slice(-14).reverse() : [])
  let crop = $derived(drag ? norm(drag) : form?.crop)

  onMount(async () => {
    info = await guard(() => api.get('/api/reimagine'))
    if (!info) return
    windows = info.windows
    if (info.prefs) form = { ...info.prefs }
    if (info.status) app.reimagine = info.status
    hwnd = live ? st.window?.hwnd : info.selected
    if (hwnd) grab()
  })
  onDestroy(() => preview && URL.revokeObjectURL(preview))

  async function refresh() {
    const w = await guard(() => api.get('/api/reimagine/windows'))
    if (w) windows = w
    if (hwnd && !windows.find((x) => x.hwnd === hwnd)) hwnd = null
  }
  async function save(extra = {}) {
    if (!form || !app.project) return
    await guard(() => api.put('/api/reimagine', { ...form, hwnd, clear_crop: !form.crop, ...extra }))
  }
  async function pick() {
    form.crop = null                 // a crop belongs to one window's layout
    preview = null
    await save()
    if (hwnd) grab()
  }
  function preset(name) {
    form.preset = name
    form.instructions = info.presets[name]
    save()
  }
  async function grab() {
    if (!hwnd) return
    grabbing = true
    try {
      const r = await fetch(`/api/reimagine/preview?hwnd=${hwnd}&t=${Date.now()}`)
      if (!r.ok) throw new Error((await r.json().catch(() => null))?.error || r.statusText)
      if (preview) URL.revokeObjectURL(preview)
      previewBlack = r.headers.get('X-Black') === '1'
      preview = URL.createObjectURL(await r.blob())
    } catch (e) { toast(e.message, 'error'); preview = null }
    grabbing = false
  }

  // Crop: drag a box over the preview around the video (leaves out the player's menus and controls).
  const clamp = (v) => Math.min(1, Math.max(0, v))
  function at(e) {
    const r = box.getBoundingClientRect()
    return [clamp((e.clientX - r.left) / r.width), clamp((e.clientY - r.top) / r.height)]
  }
  function norm(d) {
    return { x: Math.min(d.x0, d.x), y: Math.min(d.y0, d.y), w: Math.abs(d.x - d.x0), h: Math.abs(d.y - d.y0) }
  }
  function down(e) {
    if (live) return
    const [x, y] = at(e)
    drag = { x0: x, y0: y, x, y }
    e.currentTarget.setPointerCapture(e.pointerId)
  }
  function move(e) { if (drag) [drag.x, drag.y] = at(e) }
  function up() {
    if (!drag) return
    const c = norm(drag)
    drag = null
    if (c.w > 0.05 && c.h > 0.05) { form.crop = c; save() }
  }
  function clearCrop() { form.crop = null; save() }

  async function start() {
    if (!hwnd) return toast('Pick a window first', 'error')
    if (!form.instructions.trim()) return toast('Write some instructions for Qwen first', 'error')
    starting = true
    const r = await guard(() => api.post('/api/reimagine/start', { ...form, hwnd, clear_crop: !form.crop }))
    starting = false
    if (r) app.reimagine = r
  }
  async function stop() {
    const r = await guard(() => api.post('/api/reimagine/stop'))
    if (r) app.reimagine = r
  }
  const stepText = (s) => ({ capturing: 'capturing the window…', describing: 'Qwen is describing the frame…', rendering: 'rendering…',
                             ready: 'watching', connecting: 'starting…' }[s] || s)
  const winLabel = (w) => `${w.title.length > 60 ? w.title.slice(0, 58) + '…' : w.title} · ${w.exe || '?'}${w.minimized ? ' (minimized)' : ` · ${w.width}×${w.height}`}`
</script>

{#if !imageOnly()}
  <div class="pad col" style="max-width:560px">
    <h2>Reimagine</h2>
    <p class="muted">Reimagine turns a video playing in another program into a stream of new Krea images. It adds them to an
      <strong>image-only</strong> project, so open one or create one (New project… → Image only).</p>
  </div>
{:else if info && !info.available}
  <div class="pad col" style="max-width:560px"><h2>Reimagine</h2><p class="muted">Window capture needs Windows.</p></div>
{:else if info && form}
  <div class="split">
    <div class="side scroll col">
      <h2>Reimagine</h2>
      <label class="f">Source window
        <div class="row">
          <select class="grow" bind:value={hwnd} onchange={pick} disabled={live}>
            <option value={null}>— pick a running program —</option>
            {#each windows as w (w.hwnd)}<option value={w.hwnd} disabled={w.minimized}>{winLabel(w)}</option>{/each}
          </select>
          <button onclick={refresh} disabled={live} title="Refresh the list of windows">↻</button>
        </div>
      </label>
      {#if hwnd}
        <div class="row">
          <button class="small" onclick={grab} disabled={grabbing}>{grabbing ? 'Capturing…' : 'Capture preview'}</button>
          {#if form.crop}<button class="small" onclick={clearCrop} disabled={live}>Clear crop</button>{/if}
          <span class="muted small grow">{form.crop ? 'Only the boxed area is used.' : 'Drag a box around the video.'}</span>
        </div>
        {#if preview}
          <!-- svelte-ignore a11y_no_static_element_interactions -->
          <div class="prev" bind:this={box} onpointerdown={down} onpointermove={move} onpointerup={up}>
            <img src={preview} alt="window preview" draggable="false" />
            {#if crop}<div class="crop" style="left:{crop.x * 100}%;top:{crop.y * 100}%;width:{crop.w * 100}%;height:{crop.h * 100}%"></div>{/if}
          </div>
          {#if previewBlack}<div class="badge bad">The capture is black: protected (DRM) video can't be captured, and some players need a different video output setting.</div>{/if}
        {/if}
      {/if}
      <label class="f">How Qwen should reimagine each frame
        <div class="row wrap">
          {#each Object.keys(info.presets) as p}
            <button class="small" class:on={form.preset === p} onclick={() => preset(p)}>{p[0].toUpperCase() + p.slice(1)}</button>
          {/each}
        </div>
        <textarea rows="6" bind:value={form.instructions} onchange={() => { form.preset = 'custom'; save() }}
          placeholder="e.g. Keep the scene, as a 1980s Saturday-morning cartoon"></textarea>
      </label>
      <span class="muted small">Krea never sees the frame, only Qwen's description, which also carries the last frame's people forward. Each image lands some 15–40 s after its frame.</span>
      <div class="row wrap">
        <label class="f" title="Renders at a time. More keeps several GPUs busy, so more images, but each is of a slightly older frame.">At once
          <select bind:value={form.in_flight} onchange={() => save()} disabled={live}>{#each [1, 2, 3, 4] as n}<option value={n}>{n}</option>{/each}</select></label>
        <label class="row muted" title="Skip a frame that hasn't changed (paused video)"><input type="checkbox" bind:checked={form.skip_unchanged} onchange={() => save()} disabled={live} /> skip unchanged</label>
        <label class="row muted" title="Cut black letterbox bars off each frame"><input type="checkbox" bind:checked={form.trim} onchange={() => save()} disabled={live} /> trim black bars</label>
      </div>
      <div class="row">
        {#if live}
          <button class="danger grow" onclick={stop}>■ Stop</button>
        {:else}
          <button class="primary grow" onclick={start} disabled={starting || !hwnd || win?.minimized}>{starting ? 'Starting…' : '▶ Start'}</button>
        {/if}
        <button onclick={() => view?.toggleFull()} disabled={!latest} title="Fullscreen (F)">⛶</button>
      </div>
      <div class="row">
        <button class="grow" onclick={() => openViewer('reimagine')} title="The viewer in its own window: put it beside the player or drag it to another monitor, then press F">⧉ Pop out viewer</button>
        {#if canPlaceOnOtherScreen()}<button onclick={() => openViewer('reimagine', true)} title="Open the viewer on your other monitor">⧉ Other monitor</button>{/if}
      </div>
      <div class="status card col">
        <div class="row"><span class="badge {st.state === 'running' ? 'ok' : st.state === 'error' ? 'bad' : ''}">{st.state}</span>
          {#if live}<span class="muted">{stepText(st.step)}</span>{/if}</div>
        {#if st.window && st.state !== 'idle'}<div class="muted small">{st.window.title}</div>{/if}
        {#if st.collection}<div class="muted small">{st.collection}</div>{/if}
        {#if st.count != null && st.state !== 'idle'}
          <div class="muted small">{st.count} made · {st.rendering || 0} rendering · {st.skipped} skipped{st.failed ? ` · ${st.failed} failed` : ''}</div>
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
    <LiveView bind:this={view} st={st} kind="reimagine" {stepText} sourceLabel="Frame"
      empty="Pick a window that's playing a video and start: the newest image appears here, and stays until the next one is ready. Pop the viewer out to put it beside the player or on another monitor." />
  </div>
{/if}

<style>
  .split { flex: 1; min-height: 0; display: flex; }
  .side { width: 360px; flex-shrink: 0; padding: 12px; border-right: 1px solid var(--line); background: var(--panel); }
  .side h3 { margin: 6px 0 0; }
  .on { border-color: var(--accent); background: var(--accent2); }
  .small { font-size: 12px; }
  .wrap { flex-wrap: wrap; }
  .err { color: var(--bad); word-break: break-word; }
  .recent { display: grid; grid-template-columns: repeat(3, 1fr); gap: 6px; }
  .prev { position: relative; line-height: 0; cursor: crosshair; user-select: none; touch-action: none; border: 1px solid var(--line); }
  .prev img { width: 100%; height: auto; }
  .prev { overflow: hidden; }
  .crop { position: absolute; border: 2px solid var(--accent); box-shadow: 0 0 0 9999px #0008; pointer-events: none; }
</style>
