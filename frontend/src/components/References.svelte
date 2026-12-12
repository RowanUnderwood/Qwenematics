<script>
  import { api } from '../lib/api.js'
  import { app, guard, toast, pin, load, imageOnly, useVersion, thumbSrc, TEXT_POSITIONS, textPosLabel } from '../lib/state.svelte.js'
  import Media from './Media.svelte'
  import StylePicker from './StylePicker.svelte'
  import Comics from './Comics.svelte'

  const KINDS = ['character', 'character_closeup', 'location', 'establishing', 'prop', 'first_frame', 'concept']
  const PAGE = 60                    // cards rendered per group before "show more"
  const VIEW_KEY = 'qw.refs.view'
  const blank = (img) => ({ name: '', kind: img ? 'concept' : 'character', description: '', enhance: true, aspect: '' })
  let imgMode = $derived(imageOnly())
  let kinds = $derived(imgMode ? KINDS.filter((k) => k !== 'first_frame') : KINDS)
  let aspects = $derived(app.workflows.find((w) => w.id === 'krea2')?.params.aspect_ratio?.choices || [])
  let filter = $state('')
  let creating = $state(false)
  let varCount = $state(3)
  let form = $state(blank(false))
  let open = $state(null)            // ref_id whose details are expanded
  let editing = $state(null)         // new-version editor: {ref_id, prompt, enhance}
  let lettering = $state(null)       // text editor: {ref_id, text, position, style}
  let upload = $state({ name: '', kind: 'character', file: null })
  const savedView = (() => { try { return JSON.parse(localStorage.getItem(VIEW_KEY) || '{}') } catch { return {} } })()
  let view = $state({ sort: 'newest', size: 196, group: '', ...savedView })   // group '' = default for the mode
  let limits = $state({})            // group -> cards shown
  let collapsed = $state({})         // group -> bool (unset: MiSTer sessions start collapsed)
  let selecting = $state(false)
  let selected = $state([])
  $effect(() => {                    // a project of the other mode was opened on this tab
    const img = imgMode
    form = blank(img)
    upload = { name: '', kind: img ? 'concept' : 'character', file: null }
    selected = []; limits = {}; collapsed = {}
  })
  function saveView() { try { localStorage.setItem(VIEW_KEY, JSON.stringify(view)) } catch {} }

  let groupBy = $derived(view.group || (imgMode ? 'collection' : 'kind'))
  let sorted = $derived.by(() => {
    const f = filter.toLowerCase()
    const list = app.refs.filter((r) => !f || `${r.name} ${r.caption} ${r.tags.join(' ')} ${r.collection}`.toLowerCase().includes(f))
    if (view.sort === 'name') list.sort((a, b) => a.name.localeCompare(b.name))
    else if (view.sort === 'oldest') list.sort((a, b) => a.ref_id - b.ref_id)
    else list.sort((a, b) => b.ref_id - a.ref_id)
    return list
  })
  let groups = $derived.by(() => {
    const g = new Map()
    for (const r of sorted) {
      const key = groupBy === 'collection' ? (r.collection || '') : r.kind
      if (!g.has(key)) g.set(key, [])
      g.get(key).push(r)
    }
    // Unsorted images first, then collections newest first (their order in the sorted list).
    return [...g.entries()].sort((a, b) => (a[0] === '' ? -1 : b[0] === '' ? 1 : 0))
  })
  // The lightbox's ↑/↓ step through what this tab shows, in this order.
  $effect(() => { app.viewList = sorted.map((r) => r.ref_id) })

  const isCollapsed = (key, n) => collapsed[key] ?? ((key.startsWith('MiSTer') || key.startsWith('Reimagine'))
    && key !== app.mister?.collection && key !== app.reimagine?.collection && n > 12)
  const label = (key) => groupBy === 'collection' ? (key || (imgMode ? 'Images' : 'Unsorted')) : key
  function more(node, key) {         // load the next page as the end of a group scrolls into view
    const io = new IntersectionObserver((es) => { if (es.some((e) => e.isIntersecting)) limits[key] = (limits[key] || PAGE) + PAGE },
                                        { rootMargin: '400px' })
    io.observe(node)
    return { destroy: () => io.disconnect() }
  }

  const shotTitle = (id) => app.shots.find((s) => s.id === id)?.title || `shot ${id}`
  const cur = (r) => r.versions.find((v) => v.id === r.current_version)

  // ---------------------------------------------------------------- selection
  const isSel = (r) => selected.includes(r.ref_id)
  function toggle(r) { selected = isSel(r) ? selected.filter((x) => x !== r.ref_id) : [...selected, r.ref_id] }
  function selectGroup(refs) {
    const ids = refs.map((r) => r.ref_id)
    selected = ids.every((id) => selected.includes(id)) ? selected.filter((x) => !ids.includes(x)) : [...new Set([...selected, ...ids])]
  }
  function dragStart(e, r) {
    const ids = isSel(r) ? selected : [r.ref_id]
    e.dataTransfer.setData('text/x-ref-ids', ids.join(','))
    e.dataTransfer.effectAllowed = 'copy'
  }
  async function deleteSelected() {
    const plan = await guard(() => api.post('/api/references/bulk/delete_plan', { ref_ids: selected, cascade: true }))
    if (!plan) return
    const mb = (plan.bytes / 1048576).toFixed(1)
    const warn = plan.blocked_by.length ? `\n\nUsed by shots: ${plan.blocked_by.slice(0, 6).join('; ')}${plan.blocked_by.length > 6 ? '…' : ''}\nThose shots lose these pictures.` : ''
    if (!confirm(`Delete ${selected.length} image(s) with all their versions (${plan.files.length} file(s), ${mb} MB)?${warn}\n\nThis cannot be undone.`)) return
    const r = await guard(() => api.post('/api/references/bulk/delete', { ref_ids: selected, cascade: true }))
    if (r) { toast(`Deleted ${selected.length} image(s)`); selected = []; await load.refs() }
  }
  async function moveSelected() {
    const name = prompt(`Move ${selected.length} image(s) to collection (empty = no collection):`, '')
    if (name === null) return
    if (await guard(() => api.post('/api/references/bulk/collection', { ref_ids: selected, collection: name }))) await load.refs()
  }

  // ---------------------------------------------------------------- single image actions
  async function create() {
    if (!form.name || !form.description) return
    await guard(() => api.post('/api/references', form))
    form = blank(imgMode); creating = false
    toast('Queued on the image GPU')
  }
  function startRevise(r) {
    const v = cur(r)
    editing = { ref_id: r.ref_id, prompt: v?.prompt || r.description || '', enhance: false }
  }
  async function revise(r) {
    if (!editing.prompt.trim()) return toast('The prompt is empty', 'error')
    const ok = await guard(() => api.post(`/api/references/${r.ref_id}/revise`, { prompt: editing.prompt, enhance: editing.enhance }))
    if (!ok) return
    editing = null
    toast(r.used_in_shots.length ? 'New version queued - when it is ready you choose which shots switch to it' : 'New version queued')
  }
  function startText(r) {
    const boxes = cur(r)?.text_boxes || []
    const b = boxes[0]
    lettering = { ref_id: r.ref_id, text: b?.text || '', position: b?.position || 'auto', style: b?.style || 'caption', boxes }
  }
  function pickPosition(pos) {
    const b = lettering.boxes.find((x) => x.position === pos)
    lettering = { ...lettering, position: pos, text: b?.text || '', style: b?.style || lettering.style }
  }
  async function letter() {
    if (lettering.position === 'auto' && !lettering.text.trim()) return toast('Type the words, or pick the box to remove', 'error')
    const ok = await guard(() => api.post(`/api/references/${lettering.ref_id}/text`, lettering))
    if (ok) { lettering = null; toast('Lettering… (a new version; the clean image is kept)') }
  }
  const setCurrent = (r, v) => useVersion(r, v.id)
  async function variations(r) {
    const ok = await guard(() => api.post(`/api/references/${r.ref_id}/variations`, { count: varCount }))
    if (ok) toast(`${ok.job_ids.length} variation(s) queued. Each arrives as a new version; press "use" on the one you want.`)
  }
  async function delRef(r) {
    const plan = await guard(() => api.get(`/api/references/${r.ref_id}/delete_plan?cascade=true`))
    if (!plan) return
    const warn = plan.blocked_by.length ? `\n\nIt is used by: ${plan.blocked_by.join('; ')}.\nThose shots lose this picture (their finished clips are kept but become stale).` : ''
    if (!confirm(`Delete '${r.name}' and ${plan.files.length} file(s)?${warn}`)) return
    await guard(() => api.del(`/api/references/${r.ref_id}?cascade=true`))
  }
  async function delVersion(r, v) {
    if (!confirm(`Delete version ${v.n} of '${r.name}'?`)) return
    await guard(() => api.del(`/api/ref_versions/${v.id}?cascade=true`))
  }
  async function doUpload() {
    if (!upload.file || !upload.name) return
    const fd = new FormData()
    fd.append('file', upload.file); fd.append('name', upload.name); fd.append('kind', upload.kind)
    await guard(() => api.form('/api/references/upload', fd))
    upload = { name: '', kind: imgMode ? 'concept' : 'character', file: null }
  }
</script>

<div class="scroll pad">
  {#if imgMode}
    <div style="margin-bottom:10px"><StylePicker /></div>
    <Comics {selected} onadded={(id) => { toast(`Added ${selected.length} page(s)`); selected = [] }} />
  {/if}
  <div class="row">
    <input placeholder="Filter…" bind:value={filter} />
    <button class="primary" onclick={() => (creating = !creating)}>+ Design {imgMode ? 'an image' : 'a reference'}</button>
    <span class="muted">or upload your own:</span>
    <input type="file" accept="image/*" onchange={(e) => (upload.file = e.target.files[0])} />
    <input placeholder="name" bind:value={upload.name} style="width:140px" />
    <select bind:value={upload.kind}>{#each kinds as k}<option>{k}</option>{/each}</select>
    <button onclick={doUpload} disabled={!upload.file || !upload.name}>Upload</button>
  </div>
  <div class="row tools">
    <select bind:value={view.group} onchange={saveView} title="Group by">
      <option value="">Group: {imgMode ? 'collection' : 'kind'}</option>
      <option value={imgMode ? 'kind' : 'collection'}>Group: {imgMode ? 'kind' : 'collection'}</option>
    </select>
    <select bind:value={view.sort} onchange={saveView}>
      <option value="newest">Newest first</option><option value="oldest">Oldest first</option><option value="name">By name</option>
    </select>
    <label class="row muted" title="Card size"><input type="range" min="110" max="320" step="10" bind:value={view.size} onchange={saveView} /></label>
    <button class:on={selecting} onclick={() => { selecting = !selecting; if (!selecting) selected = [] }}>{selecting ? 'Done selecting' : 'Select…'}</button>
    {#if selected.length}
      <span class="badge">{selected.length} selected</span>
      <button class="small" onclick={moveSelected}>Move to collection…</button>
      <button class="small danger" onclick={deleteSelected}>Delete…</button>
      <button class="small" onclick={() => (selected = [])}>Clear</button>
      {#if imgMode}<span class="muted small">Add to a comic with the buttons above.</span>{/if}
    {/if}
    <div class="grow"></div>
    <span class="muted small">{sorted.length} image(s)</span>
  </div>

  {#if creating}
    <div class="card col" style="margin-top:10px;max-width:700px">
      <div class="row"><input class="grow" placeholder={imgMode ? 'Name, e.g. Harbour poster' : 'Name, e.g. Mara - full body'} bind:value={form.name} />
        <select bind:value={form.kind}>{#each kinds as k}<option>{k}</option>{/each}</select>
        {#if imgMode}
          <select bind:value={form.aspect} title="Frame; the default comes from the kind">
            <option value="">default frame</option>
            {#each aspects as a}<option>{a}</option>{/each}
          </select>
        {/if}</div>
      <textarea rows={form.enhance ? 3 : 8} bind:value={form.description}
        placeholder={form.enhance ? (imgMode ? 'What it must show. Qwen writes the Krea prompt from this.' : 'What it must show. Qwen writes the Krea prompt from this and the story bible.')
                                  : 'Exact Krea prompt (sent as-is; a locked project style still replaces its Style: line)'}></textarea>
      <div class="row"><button class="primary" onclick={create}>Render</button><button onclick={() => (creating = false)}>Cancel</button>
        <label class="row muted" title="Off: your text goes to Krea verbatim and Qwen doesn't revise it after the critic">
          <input type="checkbox" bind:checked={form.enhance} /> Enhance prompt with Qwen</label></div>
    </div>
  {/if}

  {#each groups as [key, refs] (key)}
    {@const shut = isCollapsed(key, refs.length)}
    {@const lim = limits[key] || PAGE}
    <div class="ghead row">
      <button class="small fold" onclick={() => (collapsed[key] = !shut)} title={shut ? 'Show' : 'Hide'}>{shut ? '▸' : '▾'}</button>
      <h3>{label(key)} ({refs.length})</h3>
      {#if (key === app.mister?.collection && app.mister?.state === 'running') || (key === app.reimagine?.collection && app.reimagine?.state === 'running')}<span class="badge ok">live</span>{/if}
      {#if selecting}<button class="small" onclick={() => selectGroup(refs)}>select all</button>{/if}
    </div>
    {#if shut}
      <!-- svelte-ignore a11y_click_events_have_key_events, a11y_no_static_element_interactions -->
      <div class="peek row" onclick={() => (collapsed[key] = false)} title="Show all {refs.length}">
        {#each refs.slice(0, 12) as r (r.ref_id)}{#if r.file_id}<img src={thumbSrc(r.file_id, 160)} alt="" loading="lazy" />{/if}{/each}
        {#if refs.length > 12}<span class="muted">+{refs.length - 12}</span>{/if}
      </div>
    {:else}
      <div class="grid" style="grid-template-columns: repeat(auto-fill, minmax({view.size + 24}px, 1fr))">
        {#each refs.slice(0, lim) as r (r.ref_id)}
          {@const v = cur(r)}
          <div class="card col" class:sel={isSel(r)} draggable={imgMode} ondragstart={(e) => dragStart(e, r)} role="listitem">
            {#if selecting}<input type="checkbox" class="tick" checked={isSel(r)} onchange={() => toggle(r)} title="Select" />{/if}
            <Media file_id={v?.file_id} size={view.size} label="" item={{ type: 'ref', id: r.ref_id }}
                   onclick={selecting ? () => toggle(r) : null}
                   badge={v ? `v${v.n}${v.score != null ? ` · ${v.score}/10` : ''}${v.text_boxes?.length ? ' · ✎' : ''}` : ''} />
            <div class="row"><strong class="grow name" title={r.name}>{r.name}</strong>
              <button class="small" onclick={() => (open = open === r.ref_id ? null : r.ref_id)}>{open === r.ref_id ? 'less' : 'more'}</button></div>
            {#if view.size >= 160}<div class="muted cap">{r.caption || r.description}</div>{/if}
            {#if r.used_in_shots.length}
              <div class="row">{#each r.used_in_shots as sid}<span class="badge">{shotTitle(sid)}</span>{/each}</div>
            {/if}
            {#if open === r.ref_id}
              <div class="col">
                {#if editing?.ref_id === r.ref_id}
                  <div class="col">
                    <span class="muted small">Krea prompt for the new version{v?.n ? ` (from v${v.n})` : ''}</span>
                    <textarea rows="10" bind:value={editing.prompt}></textarea>
                    <div class="row">
                      <button class="primary small" onclick={() => revise(r)}>Render new version</button>
                      <button class="small" onclick={() => (editing = null)}>Cancel</button>
                      <label class="row muted" title="Off: this exact text goes to Krea. On: Qwen polishes it, keeping your edits.">
                        <input type="checkbox" bind:checked={editing.enhance} /> Enhance prompt with Qwen</label>
                    </div>
                  </div>
                {/if}
                {#if lettering?.ref_id === r.ref_id}
                  <div class="col">
                    <div class="row">
                      <select value={lettering.position} onchange={(e) => pickPosition(e.currentTarget.value)} title="Where the box goes (✎ = has text)">
                        {#each ['auto', ...TEXT_POSITIONS] as p}<option value={p}>{textPosLabel(p)}{lettering.boxes.some((b) => b.position === p) ? ' ✎' : ''}</option>{/each}
                      </select>
                      <select bind:value={lettering.style}><option value="caption">caption box</option><option value="speech">speech balloon</option></select>
                    </div>
                    <textarea rows="3" bind:value={lettering.text} placeholder="Narration, or NAME: line. Empty removes this box."></textarea>
                    <div class="row"><button class="primary small" onclick={letter}>Letter it</button><button class="small" onclick={() => (lettering = null)}>Cancel</button></div>
                  </div>
                {/if}
                <div class="row">
                  {#if editing?.ref_id !== r.ref_id}<button class="primary small" onclick={() => startRevise(r)}>New version…</button>{/if}
                  {#if imgMode && v}<button class="small" onclick={() => startText(r)} title="Burn a caption or speech balloon onto the image">Text…</button>{/if}
                  {#if imgMode && v?.prompt}
                    <button class="small" onclick={() => variations(r)} title="Render this prompt again with new seeds">Variations</button>
                    <select bind:value={varCount} title="How many variations">{#each [1, 2, 3, 4, 6, 8] as n}<option value={n}>{n}</option>{/each}</select>
                  {/if}
                  <button class="small" onclick={() => pin({ type: 'ref', id: r.ref_id, file_id: v?.file_id, label: r.name })}>💬 Chat about it</button>
                  <button class="small danger" onclick={() => delRef(r)}>Delete…</button>
                </div>
                <div class="row versions">
                  {#each r.versions as ver}
                    <div class="col">
                      <Media file_id={ver.file_id} size={70} item={{ type: 'ref_version', id: ver.id }} badge={'v' + ver.n}
                             selected={ver.id === r.current_version} label={`${r.name} v${ver.n}`} />
                      {#if ver.id !== r.current_version}
                        <button class="small" onclick={() => setCurrent(r, ver)}>use</button>
                        <button class="small danger" onclick={() => delVersion(r, ver)}>✕</button>
                      {/if}
                    </div>
                  {/each}
                </div>
                {#if v?.prompt}<details><summary class="muted">Krea prompt (v{v.n}, seed {v.seed})</summary><pre>{v.prompt}</pre></details>{/if}
                {#if v?.critic?.issues?.length}<div class="muted">Critic: {v.critic.issues.join('; ')}</div>{/if}
              </div>
            {/if}
          </div>
        {/each}
      </div>
      {#if refs.length > lim}
        <div class="row more" use:more={key}>
          <button onclick={() => (limits[key] = lim + PAGE)}>Show more ({refs.length - lim} left)</button>
        </div>
      {/if}
    {/if}
  {:else}
    <p class="muted" style="margin-top:20px">{filter ? 'Nothing matches the filter.' : `No ${imgMode ? '' : 'reference '}images yet. Ask Qwen in the chat, or design one here.`}</p>
  {/each}
</div>

<style>
  .tools { margin-top: 8px; }
  .ghead { margin-top: 10px; gap: 6px; }
  .ghead h3 { margin: 6px 0; }
  .fold { padding: 0 6px; }
  .peek { flex-wrap: nowrap; overflow: hidden; gap: 4px; cursor: pointer; padding: 4px; border: 1px dashed var(--line); border-radius: 6px; }
  .peek img { height: 64px; width: auto; border-radius: 3px; }
  .cap { font-size: 12px; max-height: 54px; overflow: hidden; }
  .name { overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
  .versions { align-items: flex-start; }
  .card { position: relative; }
  .card.sel { outline: 2px solid var(--accent); }
  .tick { position: absolute; left: 14px; top: 14px; z-index: 2; width: 18px; height: 18px; }
  .on { border-color: var(--accent); background: var(--accent2); }
  .more { justify-content: center; margin: 10px 0; }
  .small { font-size: 12px; }
</style>
