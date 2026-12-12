<script>
  import { api } from '../lib/api.js'
  import { app, pin, guard, toast, fileSrc, refOf, useVersion, load, imageOnly, TEXT_POSITIONS, textPosLabel } from '../lib/state.svelte.js'

  const INFO_KEY = 'qw.lightbox.info'
  let lb = $derived(app.lightbox)
  let zoom = $state(false)
  let full = $state(false)
  let showInfo = $state(readInfo())
  // A reference version: browse its siblings, use one, prune the rest, read its prompt.
  let ref = $derived(refOf(lb?.item))
  let versions = $derived(ref?.versions?.filter((v) => v.file_id) || [])
  let idx = $derived(versions.findIndex((v) => v.file_id === lb?.file_id))
  let ver = $derived(idx >= 0 ? versions[idx] : null)
  // The Images tab's list (filtered and sorted): ↑/↓ step through it, ←/→ through versions.
  let list = $derived(app.viewList || [])
  let li = $derived(ref ? list.indexOf(ref.ref_id) : -1)
  let canList = $derived(li >= 0 && list.length > 1)
  let showSource = $state(false)       // a MiSTer image's screenshot instead of the image
  let src = $derived(showSource && ver?.source_file_id ? ver.source_file_id : lb?.file_id)
  let lettering = $state(null)         // {text, position, style}

  function readInfo() { try { return localStorage.getItem(INFO_KEY) !== '0' } catch { return true } }
  function toggleInfo() {
    showInfo = !showInfo
    try { localStorage.setItem(INFO_KEY, showInfo ? '1' : '0') } catch {}
  }

  // The whole page goes fullscreen (not just the viewer), so toasts and dialogs above it still show.
  // If the browser refuses, the viewer just fills the window.
  async function enterFull() {
    full = true
    try { await document.documentElement.requestFullscreen() } catch {}
  }
  function leaveFull() {
    full = false
    if (document.fullscreenElement) document.exitFullscreen().catch(() => {})
  }
  function toggleFull() { full ? leaveFull() : enterFull() }
  function fsChange() { full = !!document.fullscreenElement }
  // Something else closed the viewer (e.g. a project switch): don't leave the page fullscreen.
  $effect(() => { if (!lb && full) leaveFull() })

  function close() { leaveFull(); app.lightbox = null; zoom = false; lettering = null; showSource = false }
  function goImage(step) {
    if (!canList) return
    for (let k = 1; k < list.length; k++) {           // skip images still rendering
      const r = app.refs.find((x) => x.ref_id === list[(li + step * k + list.length * k) % list.length])
      if (r?.file_id) {
        app.lightbox = { file_id: r.file_id, label: r.name, item: { type: 'ref', id: r.ref_id } }
        zoom = false; lettering = null
        return
      }
    }
  }
  function startText() {
    const b = ver?.text_boxes?.[0]
    lettering = { text: b?.text || '', position: b?.position || 'auto', style: b?.style || 'caption' }
  }
  function pickPos(pos) {
    const b = (ver?.text_boxes || []).find((x) => x.position === pos)
    lettering = { position: pos, text: b?.text || '', style: b?.style || lettering.style }
  }
  async function letter() {
    if (lettering.position === 'auto' && !lettering.text.trim()) return toast('Type the words, or pick the box to remove', 'error')
    if (await guard(() => api.post(`/api/references/${ref.ref_id}/text`, lettering))) {
      lettering = null
      toast('Lettering… it becomes the current version in a moment')
    }
  }
  function go(step) {
    if (!versions.length || idx < 0) return
    const v = versions[(idx + step + versions.length) % versions.length]
    app.lightbox = { ...lb, file_id: v.file_id, label: `${ref.name} v${v.n}`, item: { type: 'ref_version', id: v.id } }
    zoom = false
  }
  function key(e) {
    if (!lb) return
    const typing = /^(INPUT|TEXTAREA|SELECT)$/.test(e.target?.tagName) || e.target?.isContentEditable
    if (e.key === 'Escape') full ? leaveFull() : close()
    else if (typing) return
    else if (e.key === 'ArrowLeft' && versions.length > 1) { e.preventDefault(); go(-1) }
    else if (e.key === 'ArrowRight' && versions.length > 1) { e.preventDefault(); go(1) }
    else if ((e.key === 'ArrowLeft' || e.key === 'ArrowUp' || e.key === 'PageUp') && canList) { e.preventDefault(); goImage(-1) }
    else if ((e.key === 'ArrowRight' || e.key === 'ArrowDown' || e.key === 'PageDown') && canList) { e.preventDefault(); goImage(1) }
    else if ((e.key === 's' || e.key === 'S') && ver?.source_file_id) { e.preventDefault(); showSource = !showSource }
    else if ((e.key === 'f' || e.key === 'F') && !typing && !e.ctrlKey && !e.metaKey && !e.altKey) { e.preventDefault(); toggleFull() }
  }
  async function reveal() { await guard(() => api.post(`/api/files/${lb.file_id}/reveal`)) }
  async function saveAs() {
    const dest = prompt('Copy to folder or full path:', 'C:\\Users\\Public\\Videos')
    if (!dest) return
    const r = await guard(() => api.post(`/api/files/${lb.file_id}/save_as`, { dest }))
    if (r) toast('Saved to ' + r.path)
  }
  async function use() { await useVersion(ref, ver.id); toast(`Using v${ver.n} of '${ref.name}'`) }
  async function keepOnly() {
    const plan = await guard(() => api.get(`/api/references/${ref.ref_id}/keep_only/${ver.id}`))
    if (!plan) return
    const others = versions.length - 1
    if (plan.blocked_by.length) {
      if (!confirm(`Other versions are used by shots:\n${plan.blocked_by.join('\n')}\n\nDelete them anyway? Those shots lose the picture (finished clips are kept but become stale).`)) return
    } else if (!confirm(`Keep only v${ver.n} of '${ref.name}' and delete the other ${others} version(s) (${plan.files.length} file(s), ${(plan.bytes / 1048576).toFixed(1)} MB)?\n\nThis cannot be undone.`)) return
    const r = await guard(() => api.post(`/api/references/${ref.ref_id}/keep_only/${ver.id}${plan.blocked_by.length ? '?cascade=true' : ''}`))
    if (r) { toast(`Kept v${ver.n}; removed ${others} other version(s)`); await load.refs() }
  }
  async function copyPrompt() {
    try { await navigator.clipboard.writeText(ver.prompt); toast('Prompt copied') } catch { toast('Could not copy', 'error') }
  }
</script>

<svelte:window onkeydown={key} />
<svelte:document onfullscreenchange={fsChange} />

{#if lb}
  <!-- svelte-ignore a11y_click_events_have_key_events, a11y_no_static_element_interactions -->
  <div class="back" class:full onclick={close}>
    <!-- svelte-ignore a11y_click_events_have_key_events, a11y_no_static_element_interactions -->
    <div class="box" onclick={(e) => e.stopPropagation()}>
      <div class="bar row">
        <strong class="grow label">{lb.label}
          {#if ver}<span class="muted"> · {idx + 1} / {versions.length}{ver.id === ref.current_version ? ' · current' : ''}</span>{/if}</strong>
        {#if ver && ver.id !== ref.current_version}<button class="primary" onclick={use} title="Use this version">{full ? '✓' : 'Use this'}</button>{/if}
        {#if ver && versions.length > 1}<button class="danger" onclick={keepOnly} title="Delete every other version of this image">{full ? '🗑' : 'Delete all but this…'}</button>{/if}
        {#if canList}
          <button onclick={() => goImage(-1)} title="Previous image (↑)">▲</button>
          <button onclick={() => goImage(1)} title="Next image (↓)">▼</button>
        {/if}
        {#if ver?.source_file_id}<button class:on={showSource} onclick={() => (showSource = !showSource)} title="MiSTer screenshot it was made from (S)">{full ? '🕹' : showSource ? 'Show image' : 'Screenshot'}</button>{/if}
        {#if ver && imageOnly() && !lb.video}<button onclick={() => (lettering ? (lettering = null) : startText())} title="Burn a caption or speech balloon onto the image">{full ? '✎' : 'Text…'}</button>{/if}
        {#if lb.item}<button onclick={() => { pin({ ...lb.item, file_id: lb.file_id, video: lb.video, label: lb.label }); close() }} title="Chat about this">{full ? '💬' : '💬 Chat about this'}</button>{/if}
        <button onclick={reveal} title="Show in Explorer">{full ? '📂' : 'Show in Explorer'}</button>
        <button onclick={saveAs} title="Save a copy…">{full ? '💾' : 'Save a copy…'}</button>
        <a href={fileSrc(lb.file_id)} download><button title="Download">{full ? '⬇' : 'Download'}</button></a>
        <button onclick={toggleFull} title={full ? 'Exit fullscreen (F)' : 'Fullscreen (F)'}>⛶</button>
        <button onclick={close} title="Close (Esc)">✕</button>
      </div>
      <div class="stage" class:zoom>
        {#if versions.length > 1}
          <button class="nav left" onclick={() => go(-1)} title="Previous version (←)">◀</button>
          <button class="nav right" onclick={() => go(1)} title="Next version (→)">▶</button>
        {/if}
        {#if lb.video}
          <!-- svelte-ignore a11y_media_has_caption -->
          <video src={fileSrc(lb.file_id)} controls autoplay loop></video>
        {:else}
          <!-- svelte-ignore a11y_click_events_have_key_events, a11y_no_noninteractive_element_interactions -->
          <img src={fileSrc(src)} alt={lb.label} onclick={() => (zoom = !zoom)} title="Click to toggle 100% zoom" />
        {/if}
      </div>
      {#if lettering}
        <div class="info row">
          <select value={lettering.position} onchange={(e) => pickPos(e.currentTarget.value)} title="Where the box goes (✎ = has text)">
            {#each ['auto', ...TEXT_POSITIONS] as p}<option value={p}>{textPosLabel(p)}{(ver?.text_boxes || []).some((b) => b.position === p) ? ' ✎' : ''}</option>{/each}
          </select>
          <select bind:value={lettering.style}><option value="caption">caption box</option><option value="speech">speech balloon</option></select>
          <input class="grow" bind:value={lettering.text} placeholder="Narration, or NAME: line. Empty removes this box."
                 onkeydown={(e) => { if (e.key === 'Enter') letter() }} />
          <button class="primary small" onclick={letter}>Letter it</button>
          <button class="small" onclick={() => (lettering = null)}>Cancel</button>
        </div>
      {/if}
      {#if !full && ver && (ver.prompt || ver.critic)}
        <div class="info" class:closed={!showInfo}>
          <div class="row">
            <button class="small" onclick={toggleInfo} title={showInfo ? 'Hide the prompt' : 'Show the prompt'}>{showInfo ? '▾' : '▸'}</button>
            <span class="muted grow">Krea prompt · v{ver.n}{ver.seed != null ? ` · seed ${ver.seed}` : ''}{ver.score != null ? ` · critic ${ver.score}/10` : ''}</span>
            {#if ver.prompt}<button class="small" onclick={copyPrompt}>Copy prompt</button>{/if}
          </div>
          {#if showInfo}
            {#if ver.prompt}<pre>{ver.prompt}</pre>{/if}
            {#if ver.critic?.issues?.length}<div class="muted">Critic: {ver.critic.issues.join('; ')}</div>{/if}
          {/if}
        </div>
      {/if}
    </div>
  </div>
{/if}

<style>
  .back { position: fixed; inset: 0; background: #000c; z-index: 50; display: grid; place-items: center; }
  .box { width: 94vw; height: 92vh; display: flex; flex-direction: column; background: var(--panel); border-radius: 10px;
    border: 1px solid var(--line); overflow: hidden; }
  .full .box { width: 100vw; height: 100vh; border: 0; border-radius: 0; }
  .bar { padding: 8px 10px; border-bottom: 1px solid var(--line); flex-wrap: wrap; }
  .full .bar { flex-wrap: nowrap; padding: 4px 8px; }
  .full .bar button { flex-shrink: 0; }
  .full .label { min-width: 0; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
  /* The picture fills the stage and is scaled down (never cropped) to fit; click toggles 100% zoom. */
  .stage { flex: 1; min-height: 0; overflow: hidden; background: #000; position: relative; }
  .stage img, .stage video { position: absolute; inset: 0; width: 100%; height: 100%; object-fit: contain; }
  .stage img { cursor: zoom-in; }
  .stage.zoom { overflow: auto; }
  .stage.zoom img { position: static; width: auto; height: auto; max-width: none; max-height: none; cursor: zoom-out; }
  .nav { position: absolute; top: 50%; transform: translateY(-50%); z-index: 2; font-size: 22px; padding: 14px 10px;
    background: #000a; border: 1px solid var(--line); color: #fff; }
  .nav.left { left: 8px; } .nav.right { right: 8px; }
  .info { max-height: 24vh; overflow: auto; padding: 8px 12px; border-top: 1px solid var(--line); font-size: 13px; }
  .info.closed { padding: 4px 12px; }
  .info pre { white-space: pre-wrap; margin: 6px 0; font-family: inherit; }
  .on { border-color: var(--accent); background: var(--accent2); }
</style>
