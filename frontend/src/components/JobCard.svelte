<script>
  // One job, compact: what it is, where it runs, how far along. Live via app.jobs.
  import { api } from '../lib/api.js'
  import { app, guard } from '../lib/state.svelte.js'

  let { id = null, job = null } = $props()
  let j = $derived(job || app.jobs.find((x) => x.id === id))
  const cls = { done: 'ok', failed: 'bad', running: 'warn', queued: '', cancelled: '' }
  const what = (j) => j.payload?.name || (j.payload?.shot_id ? `shot ${j.payload.shot_id}` : j.kind)
  const active = (j) => j.state === 'running' || j.state === 'queued'
</script>

{#if j}
  <div class="jc" class:active={active(j)}>
    <div class="row">
      <span class="badge {cls[j.state]}">{j.state}</span>
      <span class="grow name" title={j.payload?.change || ''}>#{j.id} {what(j)}{j.payload?.change === 'variation' ? ' (variation)' : j.payload?.change ? ' (change)' : ''}</span>
      {#if j.server}<span class="badge">{j.server}</span>{/if}
      {#if active(j)}<button class="small danger" onclick={() => guard(() => api.post(`/api/jobs/${j.id}/cancel`))} title="Cancel this job">✕</button>{/if}
    </div>
    {#if j.state === 'running'}<div class="progress"><div style="width:{Math.round((j.progress || 0) * 100)}%"></div></div>{/if}
    {#if j.message && j.state !== 'done'}<div class="muted msg">{j.message}</div>{/if}
  </div>
{/if}

<style>
  .jc { border: 1px solid var(--line); border-radius: 6px; padding: 4px 8px; font-size: 12px; background: var(--panel2); }
  .jc.active { border-color: var(--warn, #b80); }
  .name { overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
  .msg { white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
  .progress { margin-top: 3px; }
</style>
