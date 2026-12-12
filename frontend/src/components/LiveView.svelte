<script>
  // The newest image of a live session (MiSTer or Reimagine). It stays up until the next one is ready.
  // Used in the tabs and, standalone, in the pop-out viewer window (#viewer=<kind>).
  import { onMount } from 'svelte'
  import { app, fileSrc, enterFullscreen, leaveFullscreen } from '../lib/state.svelte.js'
  import Stage from './Stage.svelte'

  let { st, kind, standalone = false, empty = '', stepText = (s) => s, sourceLabel = 'Screenshot' } = $props()
  let showSource = $state(false)
  let full = $state(false)
  let idle = $state(false)
  let idleTimer = null

  let live = $derived(st?.state === 'running' || st?.state === 'starting')
  let latest = $derived(st?.latest)
  let shown = $derived(latest ? (showSource && latest.source_file_id ? latest.source_file_id : latest.file_id) : null)
  let active = $derived(standalone || (app.tab === kind && !app.lightbox && !app.reader))

  onMount(() => { poke(); return () => { clearTimeout(idleTimer); if (full) leaveFullscreen() } })

  export async function toggleFull() {
    if (full || document.fullscreenElement) { full = false; leaveFullscreen() } else { full = true; poke(); await enterFullscreen() }
  }
  function fsChange() { if (!document.fullscreenElement) full = false }
  function poke() { idle = false; clearTimeout(idleTimer); idleTimer = setTimeout(() => (idle = true), 2500) }
  function key(e) {
    if (!active || /^(INPUT|TEXTAREA|SELECT)$/.test(e.target?.tagName)) return
    if (e.key === 'f' || e.key === 'F') { e.preventDefault(); toggleFull() }
    else if (e.key === 's' || e.key === 'S') { e.preventDefault(); showSource = !showSource }
    else if (e.key === 'Escape' && full) { full = false; leaveFullscreen() }
    poke()
  }
</script>

<svelte:window onkeydown={key} />
<svelte:document onfullscreenchange={fsChange} />

<!-- svelte-ignore a11y_no_static_element_interactions -->
<div class="view" class:full={full || standalone} class:idle={(full || standalone) && idle} onmousemove={poke}
     ondblclick={standalone ? toggleFull : null}>
  {#if shown}
    <Stage src={fileSrc(shown)} alt={latest.name} fit="contain">
      <div class="over row">
        <span class="cap">{showSource ? sourceLabel : latest.name}{latest.label ? ` · ${latest.label}` : ''}</span>
        <div class="grow"></div>
        {#if latest.source_file_id}<button class="small" onclick={() => (showSource = !showSource)} title="Capture / generated (S)">{showSource ? 'Show image' : `Show ${sourceLabel.toLowerCase()}`}</button>{/if}
        <button class="small" onclick={toggleFull} title="Fullscreen (F{standalone ? ' or double-click' : ''})">⛶</button>
      </div>
      {#if (full || standalone) && live && st.step !== 'ready'}<div class="busy"></div>{/if}
    </Stage>
  {:else}
    <div class="empty muted col">
      <span>{live ? stepText(st.step) : empty}</span>
      {#if standalone}<span class="small">F or double-click: fullscreen on this monitor</span>{/if}
    </div>
  {/if}
</div>

<style>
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
  .empty { height: 100%; display: grid; place-items: center; align-content: center; text-align: center; padding: 20px; gap: 8px; }
  .small { font-size: 12px; }
</style>
