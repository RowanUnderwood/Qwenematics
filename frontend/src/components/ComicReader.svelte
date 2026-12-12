<script>
  // Reads a comic page by page: large view or fullscreen, arrow keys to turn pages.
  // Edit mode reorders (drag) and removes pages.
  import { api, download } from '../lib/api.js'
  import { app, guard, toast, fileSrc, thumbSrc, enterFullscreen, leaveFullscreen } from '../lib/state.svelte.js'
  import Stage from './Stage.svelte'

  let rd = $derived(app.reader)
  let comic = $derived(rd ? app.comics.find((c) => c.comic_id === rd.comic_id) : null)
  let pages = $derived(comic?.pages.filter((p) => p.file_id) || [])
  let page = $derived(rd && pages.length ? Math.min(Math.max(rd.page, 0), pages.length - 1) : 0)
  let dir = $state(1)
  let full = $state(false)
  let editing = $state(false)
  let dragFrom = $state(null)
  let exp = $state(null)            // export panel: { size, hold_s, title_page }
  let exporting = $state('')

  $effect(() => { if (rd && !comic) close() })      // the comic was deleted
  $effect(() => { if (!rd && full) { full = false; leaveFullscreen() } })

  function close() { app.reader = null; editing = false }
  function go(n) {
    if (!pages.length) return
    const next = Math.min(Math.max(page + n, 0), pages.length - 1)
    if (next === page) return
    dir = next > page ? 1 : -1
    app.reader = { ...rd, page: next }
  }
  function goTo(i) { dir = i >= page ? 1 : -1; app.reader = { ...rd, page: i } }
  async function toggleFull() {
    if (full) { full = false; leaveFullscreen() } else { full = true; await enterFullscreen() }
  }
  function fsChange() { if (!document.fullscreenElement) full = false }
  function key(e) {
    if (!rd || /^(INPUT|TEXTAREA|SELECT)$/.test(e.target?.tagName)) return
    const k = e.key
    if (k === 'ArrowRight' || k === 'PageDown' || k === ' ') { e.preventDefault(); go(1) }
    else if (k === 'ArrowLeft' || k === 'PageUp') { e.preventDefault(); go(-1) }
    else if (k === 'Home') { e.preventDefault(); goTo(0) }
    else if (k === 'End') { e.preventDefault(); goTo(pages.length - 1) }
    else if (k === 'f' || k === 'F') { e.preventDefault(); toggleFull() }
    else if (k === 'Escape') { e.preventDefault(); full ? (full = false, leaveFullscreen()) : close() }
  }

  async function remove(p) {
    await guard(() => api.del(`/api/comics/${comic.comic_id}/pages/${p.ref_id}`))
  }
  async function drop(i) {
    if (dragFrom == null || dragFrom === i) return
    const ids = comic.pages.map((p) => p.ref_id)
    const [moved] = ids.splice(dragFrom, 1)
    ids.splice(i, 0, moved)
    dragFrom = null
    await guard(() => api.put(`/api/comics/${comic.comic_id}/order`, { ref_ids: ids }))
  }
  async function runExport(format) {
    exporting = format
    const name = await guard(() => download(`/api/comics/${comic.comic_id}/export`, { format, ...exp }))
    exporting = ''
    if (name) { toast(`Saved ${name}`); exp = null }
  }
  async function rename() {
    const t = prompt('Comic title:', comic.title)
    if (t) await guard(() => api.put(`/api/comics/${comic.comic_id}`, { title: t }))
  }
  async function del() {
    if (!confirm(`Delete the comic '${comic.title}'? Its images stay in the project.`)) return
    if (await guard(() => api.del(`/api/comics/${comic.comic_id}`))) close()
  }
</script>

<svelte:window onkeydown={key} />
<svelte:document onfullscreenchange={fsChange} />

{#if rd && comic}
  <!-- svelte-ignore a11y_click_events_have_key_events, a11y_no_static_element_interactions -->
  <div class="back" class:full onclick={close}>
    <!-- svelte-ignore a11y_click_events_have_key_events, a11y_no_static_element_interactions -->
    <div class="box" onclick={(e) => e.stopPropagation()}>
      <div class="bar row">
        <strong class="grow">{comic.title} <span class="muted">· page {pages.length ? page + 1 : 0} / {pages.length}</span></strong>
        {#if !full}
          <button onclick={() => (editing = !editing)}>{editing ? 'Done' : 'Edit pages'}</button>
          <button onclick={() => (exp = exp ? null : { size: 'feed', hold_s: 4, title_page: true })} disabled={!pages.length}
            title="Save the comic as one file to share">Export ▾</button>
          <button onclick={rename}>Rename…</button>
          <button class="danger" onclick={del}>Delete comic…</button>
        {/if}
        <button onclick={toggleFull} title="Fullscreen (F)">⛶</button>
        <button onclick={close} title="Close (Esc)">✕</button>
      </div>
      {#if exp && !full}
        <div class="export row">
          <button class="primary" onclick={() => runExport('pdf')} disabled={!!exporting}
            title="Every page at full size; opens on any phone or computer">{exporting === 'pdf' ? 'Making PDF…' : 'PDF'}</button>
          <button class="primary" onclick={() => runExport('mp4')} disabled={!!exporting}
            title="A slideshow video that posts on any social site">{exporting === 'mp4' ? 'Making video…' : 'MP4 video'}</button>
          <label class="row muted">video frame
            <select bind:value={exp.size}>
              <option value="feed">4:5 feed (1080×1350)</option><option value="story">9:16 story/reel (1080×1920)</option>
              <option value="square">1:1 square (1080×1080)</option><option value="source">page size</option>
            </select></label>
          <label class="row muted">seconds per page <input type="number" min="1" max="20" step="0.5" bind:value={exp.hold_s} style="width:60px" /></label>
          <label class="row muted"><input type="checkbox" bind:checked={exp.title_page} /> title page</label>
        </div>
      {/if}
      {#if editing}
        <div class="pages scroll">
          {#each comic.pages as p, i (p.ref_id)}
            <div class="pg" draggable="true" ondragstart={() => (dragFrom = i)} ondragover={(e) => e.preventDefault()}
                 ondrop={() => drop(i)} class:dragging={dragFrom === i}>
              {#if p.file_id}<img src={thumbSrc(p.file_id, 320)} alt={p.name} draggable="false" />{:else}<div class="none muted">rendering…</div>{/if}
              <div class="row"><span class="muted grow">{i + 1}. {p.name}</span><button class="small danger" onclick={() => remove(p)} title="Remove this page (the image stays)">✕</button></div>
            </div>
          {:else}<p class="muted">No pages yet. Add images from the Images tab, or ask Qwen.</p>{/each}
          <p class="muted">Drag pages to reorder them.</p>
        </div>
      {:else if pages.length}
        <div class="read">
          <Stage src={fileSrc(pages[page].file_id)} alt={pages[page].name} {dir} transition="slide" duration={450} kenburns={false} />
          <button class="nav left" onclick={() => go(-1)} disabled={page === 0} title="Previous page (←)">◀</button>
          <button class="nav right" onclick={() => go(1)} disabled={page === pages.length - 1} title="Next page (→)">▶</button>
        </div>
        {#if !full}
          <div class="strip row">
            {#each pages as p, i (p.ref_id)}
              <button class="thumb" class:on={i === page} onclick={() => goTo(i)} title={p.name}><img src={thumbSrc(p.file_id, 160)} alt="" /></button>
            {/each}
          </div>
        {/if}
      {:else}
        <div class="read empty muted">No finished pages yet.</div>
      {/if}
    </div>
  </div>
{/if}

<style>
  .back { position: fixed; inset: 0; background: #000c; z-index: 50; display: grid; place-items: center; }
  .box { width: 94vw; height: 94vh; display: flex; flex-direction: column; background: var(--panel); border-radius: 10px;
    border: 1px solid var(--line); overflow: hidden; }
  .full .box { width: 100vw; height: 100vh; border: 0; border-radius: 0; }
  .bar { padding: 8px 10px; border-bottom: 1px solid var(--line); }
  .export { padding: 6px 10px; border-bottom: 1px solid var(--line); background: var(--panel2); flex-wrap: wrap; }
  .full .bar { padding: 4px 8px; }
  .read { flex: 1; min-height: 0; position: relative; background: #000; }
  .read.empty { display: grid; place-items: center; }
  .nav { position: absolute; top: 50%; transform: translateY(-50%); font-size: 22px; padding: 14px 10px; background: #000a;
    border: 1px solid var(--line); color: #fff; z-index: 2; }
  .nav:disabled { opacity: .2; }
  .nav.left { left: 8px; } .nav.right { right: 8px; }
  .strip { padding: 6px 10px; border-top: 1px solid var(--line); flex-wrap: nowrap; overflow-x: auto; }
  .thumb { padding: 0; border: 2px solid transparent; background: #000; line-height: 0; flex-shrink: 0; }
  .thumb.on { border-color: var(--accent); }
  .thumb img { height: 64px; width: auto; }
  .pages { flex: 1; display: grid; grid-template-columns: repeat(auto-fill, minmax(170px, 1fr)); gap: 12px; padding: 12px; align-content: start; }
  .pg { background: var(--panel2); border: 1px solid var(--line); border-radius: 6px; padding: 6px; cursor: grab; display: flex; flex-direction: column; gap: 4px; }
  .pg.dragging { opacity: .4; }
  .pg img { width: 100%; height: 200px; object-fit: contain; background: #000; }
  .none { height: 200px; display: grid; place-items: center; }
</style>
