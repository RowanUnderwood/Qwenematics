<script>
  // The comics strip at the top of the Images tab: one card per comic, click to read.
  import { api } from '../lib/api.js'
  import { app, guard, thumbSrc } from '../lib/state.svelte.js'

  let { selected = [], onadded = null } = $props()

  async function create() {
    const title = prompt('Comic title:', 'New comic')
    if (!title) return
    const r = await guard(() => api.post('/api/comics', { title }))
    if (r && selected.length) await add(r.comic_id)
  }
  async function add(comic_id) {
    if (!selected.length) return
    const ok = await guard(() => api.post(`/api/comics/${comic_id}/pages`, { ref_ids: selected }))
    if (ok) onadded?.(comic_id)
  }
  function read(c) { app.reader = { comic_id: c.comic_id, page: 0 } }
  // Drop an image card (dragged from the grid) onto a comic to add it as the last page.
  async function drop(e, c) {
    e.preventDefault()
    const ids = (e.dataTransfer.getData('text/x-ref-ids') || '').split(',').map(Number).filter(Boolean)
    if (ids.length) await guard(() => api.post(`/api/comics/${c.comic_id}/pages`, { ref_ids: ids }))
  }
</script>

<div class="comics row">
  <span class="muted lbl">Comics</span>
  {#each app.comics as c (c.comic_id)}
    {@const cover = c.pages.find((p) => p.file_id)}
    <div class="comic" ondragover={(e) => e.preventDefault()} ondrop={(e) => drop(e, c)} role="group">
      <button class="cover" onclick={() => read(c)} title="Read '{c.title}' (arrow keys turn pages)">
        {#if cover}<img src={thumbSrc(cover.file_id, 240)} alt="" />{:else}<span class="muted">empty</span>{/if}
        <span class="n">{c.pages.length} p.</span>
      </button>
      <div class="t" title={c.title}>{c.title}</div>
      {#if selected.length}<button class="small" onclick={() => add(c.comic_id)}>+ add {selected.length}</button>{/if}
    </div>
  {/each}
  <button class="small" onclick={create} title="Start a new comic{selected.length ? ' with the selected images' : ''}">+ New comic{selected.length ? ` from ${selected.length}` : ''}</button>
  {#if app.comics.length}<span class="muted hint">Drag images onto a comic to add pages.</span>{/if}
</div>

<style>
  .comics { align-items: flex-start; padding: 8px 10px; background: var(--panel); border: 1px solid var(--line); border-radius: 8px; margin-bottom: 10px; }
  .lbl { font-size: 12px; text-transform: uppercase; letter-spacing: .04em; align-self: center; }
  .comic { display: flex; flex-direction: column; gap: 3px; width: 96px; align-items: stretch; }
  .cover { position: relative; padding: 0; height: 128px; background: #000; overflow: hidden; display: grid; place-items: center;
    border-radius: 4px; box-shadow: 3px 3px 0 var(--line); }
  .cover img { width: 100%; height: 100%; object-fit: cover; }
  .n { position: absolute; right: 3px; bottom: 3px; background: #000b; font-size: 11px; padding: 0 4px; border-radius: 3px; }
  .t { font-size: 12px; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
  .hint { font-size: 12px; align-self: center; }
</style>
