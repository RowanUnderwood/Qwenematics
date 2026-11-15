<script>
  import { api } from '../lib/api.js'
  import { app, pin, guard, toast, fileSrc, refOf, useVersion, load } from '../lib/state.svelte.js'

  let lb = $derived(app.lightbox)
  let zoom = $state(false)
  // A reference version: browse its siblings, use one, prune the rest, read its prompt.
  let ref = $derived(refOf(lb?.item))
  let versions = $derived(ref?.versions?.filter((v) => v.file_id) || [])
  let idx = $derived(versions.findIndex((v) => v.file_id === lb?.file_id))
  let ver = $derived(idx >= 0 ? versions[idx] : null)

  function close() { app.lightbox = null; zoom = false }
  function go(step) {
    if (!versions.length || idx < 0) return
    const v = versions[(idx + step + versions.length) % versions.length]
    app.lightbox = { ...lb, file_id: v.file_id, label: `${ref.name} v${v.n}`, item: { type: 'ref_version', id: v.id } }
    zoom = false
  }
  function key(e) {
    if (!lb) return
    if (e.key === 'Escape') close()
    else if (e.key === 'ArrowLeft' && versions.length > 1) { e.preventDefault(); go(-1) }
    else if (e.key === 'ArrowRight' && versions.length > 1) { e.preventDefault(); go(1) }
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

{#if lb}
  <!-- svelte-ignore a11y_click_events_have_key_events, a11y_no_static_element_interactions -->
  <div class="back" onclick={close}>
    <!-- svelte-ignore a11y_click_events_have_key_events, a11y_no_static_element_interactions -->
    <div class="box" onclick={(e) => e.stopPropagation()}>
      <div class="bar row">
        <strong class="grow">{lb.label}
          {#if ver}<span class="muted"> · {idx + 1} / {versions.length}{ver.id === ref.current_version ? ' · current' : ''}</span>{/if}</strong>
        {#if ver && ver.id !== ref.current_version}<button class="primary" onclick={use}>Use this</button>{/if}
        {#if ver && versions.length > 1}<button class="danger" onclick={keepOnly} title="Delete every other version of this image">Delete all but this…</button>{/if}
        {#if lb.item}<button onclick={() => { pin({ ...lb.item, file_id: lb.file_id, video: lb.video, label: lb.label }); close() }}>💬 Chat about this</button>{/if}
        <button onclick={reveal}>Show in Explorer</button>
        <button onclick={saveAs}>Save a copy…</button>
        <a href={fileSrc(lb.file_id)} download><button>Download</button></a>
        <button onclick={close}>✕</button>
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
          <img src={fileSrc(lb.file_id)} alt={lb.label} onclick={() => (zoom = !zoom)} title="Click to toggle 100% zoom" />
        {/if}
      </div>
      {#if ver && (ver.prompt || ver.critic)}
        <div class="info">
          <div class="row">
            <span class="muted grow">Krea prompt · v{ver.n}{ver.seed != null ? ` · seed ${ver.seed}` : ''}{ver.score != null ? ` · critic ${ver.score}/10` : ''}</span>
            {#if ver.prompt}<button class="small" onclick={copyPrompt}>Copy prompt</button>{/if}
          </div>
          {#if ver.prompt}<pre>{ver.prompt}</pre>{/if}
          {#if ver.critic?.issues?.length}<div class="muted">Critic: {ver.critic.issues.join('; ')}</div>{/if}
        </div>
      {/if}
    </div>
  </div>
{/if}

<style>
  .back { position: fixed; inset: 0; background: #000c; z-index: 50; display: grid; place-items: center; }
  .box { width: 94vw; height: 92vh; display: flex; flex-direction: column; background: var(--panel); border-radius: 10px;
    border: 1px solid var(--line); overflow: hidden; }
  .bar { padding: 8px 10px; border-bottom: 1px solid var(--line); flex-wrap: wrap; }
  .stage { flex: 1; min-height: 0; display: grid; place-items: center; overflow: hidden; background: #000; position: relative; }
  .stage.zoom { overflow: auto; place-items: start; }
  .stage img, .stage video { max-width: 100%; max-height: 100%; object-fit: contain; }
  .stage.zoom img { max-width: none; max-height: none; cursor: zoom-out; }
  .stage img { cursor: zoom-in; }
  .nav { position: absolute; top: 50%; transform: translateY(-50%); z-index: 2; font-size: 22px; padding: 14px 10px;
    background: #000a; border: 1px solid var(--line); color: #fff; }
  .nav.left { left: 8px; } .nav.right { right: 8px; }
  .info { max-height: 24vh; overflow: auto; padding: 8px 12px; border-top: 1px solid var(--line); font-size: 13px; }
  .info pre { white-space: pre-wrap; margin: 6px 0; font-family: inherit; }
</style>
