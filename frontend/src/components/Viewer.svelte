<script>
  // The pop-out viewer (#viewer=mister|reimagine): only the live session's newest image, filling the window.
  // Drag the window to any monitor and press F (or double-click) for fullscreen there.
  import { onMount } from 'svelte'
  import { api, connectEvents } from '../lib/api.js'
  import { app, load } from '../lib/state.svelte.js'
  import LiveView from './LiveView.svelte'

  let { kind } = $props()
  const NAMES = { mister: 'MiSTer', reimagine: 'Reimagine' }

  async function refresh() {
    await load.status()
    app.tab = kind
    app[kind] = app.project ? (await api.get(`/api/${kind}`)).status : { state: 'idle' }
  }
  onMount(() => {
    document.title = `Qwenematics viewer · ${NAMES[kind] || kind}`     // "Qwenematics": never offered as a capture source
    refresh()
    return connectEvents((e) => {
      if (e.kind === kind) { const { kind: _, ...st } = e; app[kind] = st }
      else if (e.kind === 'project') refresh()
    })
  })
</script>

<div class="viewer">
  <LiveView st={app[kind]} {kind} standalone sourceLabel={kind === 'mister' ? 'Screenshot' : 'Frame'}
    empty={app.project ? `Waiting for the ${NAMES[kind] || kind} session's first image…` : 'No project is open.'} />
</div>

<style>
  .viewer { position: fixed; inset: 0; background: #000; }
</style>
