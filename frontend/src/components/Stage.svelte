<script>
  // Shows one picture at a time. A new `src` is loaded and decoded off-screen first, so the
  // previous picture stays up until the next is ready, then a transition swaps them.
  import { stagePrefs } from '../lib/state.svelte.js'

  let { src = null, alt = '', dir = 1, transition = null, duration = null, kenburns = null, fit = 'contain',
        onclick = null, children } = $props()
  const KINDS = ['crossfade', 'zoom', 'slide', 'fade-black', 'blur']
  let layers = $state([])          // [{id, src, anim, dir, leaving}]
  let seq = 0
  let want = null
  let t = $derived(transition ?? stagePrefs.transition)
  let d = $derived(duration ?? stagePrefs.duration)
  let kb = $derived(kenburns ?? stagePrefs.kenburns)

  $effect(() => { if (src) show(src, dir) })

  async function show(s, direction) {
    want = s
    const top = layers[layers.length - 1]
    if (top && top.src === s && !top.leaving) return
    const img = new Image()
    img.src = s
    try { await img.decode() } catch {}
    if (want !== s) return            // a newer picture arrived while this one loaded
    const kind = t === 'random' ? KINDS[Math.floor(Math.random() * KINDS.length)] : t
    const id = ++seq
    const first = !layers.length
    const old = layers.filter((l) => !l.leaving).slice(-1).map((l) => ({ ...l, leaving: true, anim: kind }))
    layers = [...old, { id, src: s, anim: first ? 'crossfade' : kind, dir: direction, leaving: false }]
    setTimeout(() => { layers = layers.filter((l) => l.id >= id) }, d + 80)
  }
</script>

<!-- svelte-ignore a11y_click_events_have_key_events, a11y_no_static_element_interactions -->
<div class="stage" style="--d:{d}ms" onclick={onclick}>
  {#each layers as l (l.id)}
    <div class="layer {l.anim}" class:leaving={l.leaving} class:back={l.dir < 0}>
      <img src={l.src} {alt} class:kb style="object-fit:{fit}; --d2:{d}ms" draggable="false" />
    </div>
  {/each}
  {@render children?.()}
</div>

<style>
  .stage { position: relative; width: 100%; height: 100%; overflow: hidden; background: #000; }
  .layer { position: absolute; inset: 0; width: 100%; height: 100%; animation-duration: var(--d);
    animation-fill-mode: both; animation-timing-function: ease-in-out; will-change: opacity, transform; }
  /* entering */
  .layer:not(.leaving).crossfade { animation-name: fadeIn; }
  .layer:not(.leaving).zoom { animation-name: zoomIn; }
  .layer:not(.leaving).slide { animation-name: slideIn; }
  .layer:not(.leaving).slide.back { animation-name: slideInBack; }
  .layer:not(.leaving).fade-black { animation-name: blackIn; }
  .layer:not(.leaving).blur { animation-name: blurIn; }
  /* leaving (under the new one) */
  .leaving.slide { animation-name: slideOut; }
  .leaving.slide.back { animation-name: slideOutBack; }
  .leaving.fade-black { animation-name: blackOut; }
  .leaving.zoom { animation-name: zoomOut; }
  .layer img { width: 100%; height: 100%; display: block; }
  /* slow drift while a picture is up (Ken Burns) */
  .layer img.kb { animation: drift 24s ease-in-out infinite alternate; }
  @keyframes fadeIn { from { opacity: 0 } to { opacity: 1 } }
  @keyframes zoomIn { from { opacity: 0; transform: scale(1.12) } to { opacity: 1; transform: scale(1) } }
  @keyframes zoomOut { from { opacity: 1; transform: scale(1) } to { opacity: 0; transform: scale(.94) } }
  @keyframes slideIn { from { transform: translateX(100%) } to { transform: translateX(0) } }
  @keyframes slideInBack { from { transform: translateX(-100%) } to { transform: translateX(0) } }
  @keyframes slideOut { from { transform: translateX(0) } to { transform: translateX(-100%) } }
  @keyframes slideOutBack { from { transform: translateX(0) } to { transform: translateX(100%) } }
  @keyframes blackIn { 0%, 50% { opacity: 0 } 100% { opacity: 1 } }
  @keyframes blackOut { 0% { opacity: 1 } 50%, 100% { opacity: 0 } }
  @keyframes blurIn { from { opacity: 0; filter: blur(24px) } to { opacity: 1; filter: blur(0) } }
  @keyframes drift { from { transform: scale(1) translate(0, 0) } to { transform: scale(1.06) translate(-1%, -1%) } }
</style>
