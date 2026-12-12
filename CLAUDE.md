# Qwenematics

A FastAPI + Svelte GUI in which Qwen 3.8 (served by Ninfer) directs two ComfyUI workflows:
- Krea 2 makes reference images.
- MiniMax H3 SeedHunter turns them into clips of up to 15 s with audio.

Projects hold a story bible, shots, references and renders, and end in one final cut. `README.md` covers usage, the folder layout and adding workflows. `notes.txt` is the user's original spec. This file covers what you need when changing the code.

## Machine and services (Windows 11, three GPUs)

All launchers set `CUDA_DEVICE_ORDER=PCI_BUS_ID`, so device 0 = 5090, 1 = 4090, 2 = 3090 (matching nvidia-smi).

| Service | Port | GPU | Started by |
|---|---|---|---|
| Qwenematics (this app) | 8765 | - | `start_qwenematics.bat` / `Qwenematics.lnk` (or `.venv\Scripts\python -m harness.server`) |
| ComfyUI image (Krea) | 8190 | 3090 | `launchers/comfy_image_3090.bat` |
| ComfyUI video (MiniMax) | 8189 | 5090 | `launchers/comfy_video_5090.bat` |
| Ninfer (Qwen) | 1235 | 4090 | `H:/Ninfer Qwen/launch-ninfer-4090.bat`; stop with `stop-ninfer-4090.bat` |
| ComfyUI extra (Krea) | 8191 | 4090 | `launchers/comfy_4090.bat`; only while Qwen is Remote (Ninfer needs the 4090). No sage |
| Remote Qwen (optional) | 192.168.2.74:8080 | other PC | llama.cpp, `qwen36-genesis-hermes`; picked in Settings → Qwen (LLM) |
| Stability Matrix ComfyUI | 8188 | 5090 | The user's own. **Never stop it or write to it.** |

- **No `--use-sage-attention` on the 3090 instance.** It renders black Krea images there; it's fine on the 5090.
- **Both harness ComfyUI instances share one ComfyUI install** (`settings.yaml` → `comfy_dir`), with separate user directories.
- **Settings tab:** the GUI can launch every service from there.
- **The ⏻ Shut down button** (`POST /api/shutdown`) stops jobs cleanly, can optionally close the ComfyUI windows and Ninfer, and frees the port.

### Machine profiles (the RTX Spark laptop)
- **`settings.yaml` → `profiles`** are deep-merged over the base settings by `config.build_settings`. A profile's `comfy.servers` *replaces* the server map. Selection order: env `QWENEMATICS_PROFILE` > state file `profile` (Settings → Machine) > `detect_gpu` substring of an nvidia-smi name > none. `desktop`/`none` = base. Changing it needs a restart (clients and the pool are built once). `Settings.save()` writes the base, never the merge.
- **`spark` profile:** everything on one RTX Spark N1X (98 GB unified memory, Windows on ARM64). ComfyUI is Comfy Desktop's install, run headless by `launchers/comfy_spark.bat` on :8188. Its input/output are in `ComfyUI-Shared`, hence `comfy.input_dir`/`output_dir`. Qwen is the local Basalt server from `C:\Projects\Basalt\Launch-Basalt.bat` / `Stop-Basalt.bat` on :8080 (Qwen4 35B-A3B Unbound NVFP4, vision, 128K; settings in `basalt_config.json` there, where `resident-budget-gib: 1` stops it pinning 9 GB of duplicate experts in host RAM). The fallback is llama.cpp, `C:\Projects\Qwen 35b a3b\Launch-Qwen.bat`, on the same port (a menu picks the GGUF; Q8_0 + BF16 mmproj, 128K). The profile has `model: auto`: the client takes the name from `/v1/models` before each call (the state file's `llm.local_model`, picked in Settings, if offered; else the one in use; else the first). Its template takes `reasoning_effort` off/low/high/xhigh, hence `thinking_control: template_effort` (sends both kwargs; `reasoning_effort` alone errors, because llama.cpp already sets `enable_thinking`). Windows sees only ~30 GB of system RAM next to the 98 GB GPU pool. On llama.cpp, Qwen4's 14.3 GiB `per_layer_token_embd` table goes to pinned host RAM by default, and slot switches then died with "CUDA error: out of memory". So its launcher passes `--override-tensor per_layer_token_embd\.weight=CUDA0` and caps the host-side prompt cache (`--cache-ram 2048 --ctx-checkpoints 8`). `comfy_spark.bat` passes `--reserve-vram 6`. The ffmpeg there rejects `media.video_proxy`'s drawtext font path, so keep `media_mode: frames`. On the laptop, :8188 is ours; the Stability Matrix rule above is about the desktop.
- **Single GPU (`single_gpu`, or image/video at one URL):** both server names stay (manifests use them) but point at one ComfyUI. `GpuPool(single=True)` runs every image on the video slot, so `loaded`/`free()` empties Krea before MiniMax and the other way round. No image starts while a shot waits, except images a waiting shot needs (`pool.need`, keyed by reference id), which go first in every mode. No extra servers; power is `off`.
- **`param_overrides` count in checks:** `problems_on(oi, overrides, patches)` validates a server's overrides in place of the defaults they replace. The laptop uses the desktop's `krea2_turbo_fp8`; an NVFP4 alternative is a commented line in the profile.
- **`graph_patches` (per server, per workflow):** `swap_class` (a drop-in node class) and `bypass_class` (bypass every node of a class), applied by `manifest.apply_patches` in `build()` and in the checks. The Spark uses them to swap yaser's `LoraLoaderStack` for rgthree's identical node (yaser needs `accelerate`) and to bypass `VedaSparseAttention` (it needs Triton; there's no Windows-ARM64 build). `graph_ops.bypass_node` works even when the bypassed class isn't installed: output slot k passes through the k-th linked input.
- **Tests pin `QWENEMATICS_PROFILE=desktop`** (`tests/conftest.py`), so they behave the same on the laptop.
- **`procs.listener` matches remote port 0, not `-State Listen`:** the laptop's Windows build reports listeners as FinWait1 or blank.

## Commands

```
.venv\Scripts\python -m pytest                      # offline tests, no GPU/servers needed
cd frontend && npm run build                        # the UI is served from frontend/dist; rebuild after any .svelte/.js change
.venv\Scripts\python -m harness.cli check           # validate workflow versions against the running ComfyUI
.venv\Scripts\python -m harness.cli smoke-image "prompt" --kind character
.venv\Scripts\python -m harness.cli smoke-video "prompt" --mode t2va --seeds 2 --seconds 5
python tools/build_minimax_v251.py                  # regenerate API graphs from source_ui.json
```

**Restarting the server to load backend changes:**
1. Check `/api/jobs` for running jobs first, and don't kill renders the user started.
2. `POST /api/shutdown` with `{"comfy":false,"llm":false}`.
3. Start it again with `.venv\Scripts\python -m harness.server`. Logs go to `projects/_server.log` and `_server.err.log` when started hidden.

Starting a second copy is safe: it detects the running one via `/api/ping` and exits.

Prompt files and `prompts/knowledge/*` are cached (`lru_cache`), so editing them also needs a restart.

## Architecture in one breath

`server.py` (routes, websocket `/ws`) → `core.Harness` (domain logic, jobs) → `comfy/` (manifest registry, runner, client) + `llm/` (Ninfer client, `agent.Director` tool loop, `roles` for the writers, critic and captioner, `tools` for the director's tool schemas and handlers) + `db/` (one SQLite DB per project, `deps` for staleness, impact and delete plans).

- **Job queue:** lanes `image` and `video` (several jobs at once: `image_jobs_in_flight`, `shot_jobs_in_flight`) and `local` (one). Each job runs as its own task, so cancelling also stops a job that is only waiting.
- **Events:** `events.bus` → websocket → `frontend/src/lib/state.svelte.js` `wire()`.

## Conventions and gotchas

- **Workflows are data.** Each `workflows/<id>/<version>/` holds `manifest.yaml` plus generated `*.api.json`.
  - Code addresses semantic params and modes from the manifest, never raw node ids.
  - Never edit a released version in place. Add a new version folder; old renders record `workflow@version` and must stay re-renderable.
  - The MiniMax editor JSON can't be exported from the browser. `comfy/ui_to_api.py` converts it, and the `tools/build_*.py` scripts patch the result.
- **MiniMax rules:**
  - Clip length must be 17n+5 frames at 24 fps (15 s = 362 frames).
  - At most 9 pictures, referenced in prompts as `<Picture k>` in slot order. `core._repack` puts first and last frames first.
  - Stage 1 saves the video and audio latents separately (they're NestedTensors). `LoadLatent` only lists `.latent` files at the top level of ComfyUI's `input/`.
- **ComfyUI's folders are shared.** Every file the harness makes ComfyUI write gets copied into the project and deleted from ComfyUI.
  - `VHS_VideoCombine` writes three files (`x.mp4`, `x-audio.mp4`, `x.png`) but reports one. `runner._comfy_paths` handles this.
  - Only ever delete files the harness created.
- **Projects:** `projects/<name>/project.db` plus `media/`. Track every file in `FileRec`.
  - Deletes go through `db/deps.py` plans; they delete rows first, then files.
  - Reference versions are immutable: edits make a new version, and shots go stale (via `input_hash`) instead of changing.
- **File ids restart at 1 in every project.** Frontend media URLs go through `fileSrc` / `thumbSrc` in `state.svelte.js`, which add the project. Use those, never `/api/files/<id>` directly.
- **Event bus:** `bus.publish(event, **data)` rejects a `kind` key, because the websocket message uses `kind` for the event name. Use `job_kind=`, `stream=` and so on.
- **LLM backend:** `Settings.llm` is the *active* profile: `settings.yaml` `llm`, or its `remote` block overlaid when the state file's `llm.backend` is remote (no launcher/stopper; `media_mode: frames`, because that llama.cpp rejects `video_url`). `Harness.set_llm` swaps the client; `PUT /api/llm` refuses while Qwen or image/video jobs are busy. Send clips through `media.clip_parts`, never `video_part` directly.
- **Ninfer calls:**
  - `reasoning_effort` is none, low, medium or xhigh. Each role's effort comes from `llm.efforts` (`role_effort`).
  - The remote llama.cpp ignores `reasoning_effort`; its profile has `thinking_control: enable_thinking`, so the client sends `chat_template_kwargs.enable_thinking` (any effort but none = on). `tools/bench_efforts.py` checks each role still works with thinking off.
  - Reasoning tokens count against `max_tokens`, so keep generous limits on writer and critic calls or outputs get cut off.
  - Video goes as a `video_url` data URI of a small proxy (`llm/media.py`).
- **Krea styles:**
  - `prompts/knowledge/krea_styles.json` holds 288 tested paragraphs from the Krea 2 Style Library.
  - A project can lock one (`krea_style` project setting, picked in the Bible tab). `styles.enforce_style` then rewrites every Krea prompt's `Style:` line.
  - Sample images are cached in `cache/krea_styles/`.
- **Image-only projects:**
  - The mode is its own `Meta(key="mode", value="image")` row, read with `Harness.image_only()`; no row means a full project. Keep it out of the `settings` blob, which saves and resets replace whole. The UI reads it as `app.project.mode` (`imageOnly()`).
  - `upsert_shot`, `assign_ref`, `render_shot` and `final_cut` refuse in this mode, so a new way into video must go through them or call `_require_video`.
  - Qwen gets `tools_for(True, ...)` and `prompts/{director,krea_writer,critic}_image.md`. `TOOLS` and the original prompts are the full-project versions, so a new image tool must be added to both lists on purpose.
  - The Krea writer gets `image_digest()` instead of the bible. `_ref_job` keeps a revision's frame and seed; those branches apply only in this mode.
  - The upgrade (`POST /api/project/upgrade`) is one way, because a full project may then hold shots.
- **Change requests on images:**
  - `_ref_job` passes `change` to `roles.critique`. A result with `change_visible: false` is capped at `MISSING_CHANGE_SCORE`, so the job retries instead of passing on the original description.
  - An accepted change is appended to `Reference.description` as "Later change (overrides the above)", so later writers and critics don't undo it.
  - **Auto-review** (project setting `auto_review`, default on): `Harness._finished` queues each finished render, and `Director._review_when_quiet` posts one comment per batch (role `review`, **no tools**, so a review can't start renders). A user message drops pending reviews.
- **Comics and text (image-only):**
  - `Comic`/`ComicPage` point at references, so a page shows its current version. Deleting a reference drops its pages (not a blocker); deleting a comic never deletes images.
  - `add_text` (local lane, `render/caption.py`) makes a new version with `params.text_boxes`, `clean_file_id` (a copy of the clean render owned by that version) and `base_source`. It always draws from the clean copy, one box per position on a 3x3 grid (`caption.POSITIONS`; "top"/"bottom" are the row centres, as older versions stored them). Boxes shrink to their words. Sending a box's words again (ignoring case and punctuation) moves it: the old box is dropped, and `auto` then avoids its old spot. It waits while the reference has a render under way (a revision too).
  - A revision of a lettered image is lettered again in the same `ref_image` job (`_carry_text`), from the boxes current when it lands: each box keeps its spot unless it no longer fits there, then it's placed like `auto`. Variations aren't lettered (they don't become current).
  - Position `auto` (the default) is resolved in `_text_job`: `free_positions` (no overlap with existing boxes), then `roles.place_text` (Qwen sees the panel with the existing boxes drawn), bounded by `PLACE_TEXT_TIMEOUT_S`; `caption.quietest` (least edge detail) is the fallback, so lettering never fails because Qwen is down.
  - The tools `add_text` and `comic` are in `_image_tools` and `IMAGE_TOOL_NAMES` only.
- **MiSTer mode (`harness/mister.py`, `mister_mode.py`, `tools/mister/qwen_mister_shot.py`):**
  - The system OpenSSH with `mister.ssh_config`: never add options that weaken it (no `StrictHostKeyChecking=no`). The helper runs a `--serve` loop over one SSH session and returns PNGs inline as base64, deleting only the file each shot made.
  - `MisterSession` captures only when one of `in_flight` slots is free. Each image is a `mister_image` job that calls `_ref_job(quiet=True, given_caption=…, source_file_id=…, source="mister")`: no chat event, no `_finished`, no caption call. The screenshot `FileRec` becomes owned by the version.
  - Prefs live in their own `Meta(key="mister")` row. `close_project` stops the session. `Director.project_state` leaves MiSTer images out of the IMAGES list.
- **Comic export (`render/comic_export.py`):** `Harness.comic_export` → PDF (Pillow) or MP4 (ffmpeg `xfade`, pages on a blurred fill). Written to `cache/exports/`, never a `FileRec`; `POST /api/comics/{id}/export` returns it as an attachment (`api.download` in the UI).
- **Live sessions (`live_mode.LiveSession`):** the capture → describe → render loop shared by `MisterSession` and `reimagine_mode.ReimagineSession`; subclasses supply `capture`, `describe`, `display`, `aspect_of`, `skip_reason`. One live session at a time (`Harness._no_live_session`). Their images are tagged with `SOURCE` and kept out of the director's state via `agent.STREAM_SOURCES`/`STREAM_JOB_KINDS`; add a new mode there too.
- **Reimagine (`winshot.py`):** Win32 via ctypes (works on ARM64): `PrintWindow(PW_RENDERFULLCONTENT)` of the client area, a screen `BitBlt` fallback only when the window is on top, then crop (fractions) and `trim_bars`. `list_windows` leaves out our own process and "Qwenematics" titles (feedback loop), so keep the app's and the pop-out viewer's titles containing it. Routes accept only an hwnd the list offers. Prefs (`Meta(key="reimagine")`) remember `{exe, title}`, never the hwnd. The previous caption goes to `roles.describe_frame` for continuity; `BLACK_LIMIT` black frames end a session with the DRM message.
- **Pop-out viewer:** `main.js` mounts `Viewer.svelte` for `#viewer=mister|reimagine`; `LiveView.svelte` is the shared stage for the tabs and the pop-out.
- **Schema changes:** `Project.open` runs `add_missing_columns`, so a new column needs a scalar default (or must be nullable). New tables come from `create_all`.
- **Images list at scale:** `GET /api/references` uses three queries in total, and the UI reloads one image (`GET /api/references/{id}`) per `reference` event, a full reload only for `id=None`. Keep it that way: a MiSTer session adds an image every ~10 s.
- **Gallery (`harness/gallery.py`):** reads other projects with read-only sqlite3 (no ORM, because older DBs lack columns). Paths must resolve to a direct child of `projects_root`. Frontend URLs go through `gallerySrc`.
- **GPU pool (`harness/jobs/gpu_pool.py`):**
  - Krea renders go through `pool.image_slot()`, which yields the server name for `runner.render(server=...)`. The 5090 is borrowed while video is idle: from `min_backlog` jobs in a full project, from one in an image-only project (`Harness._borrow_threshold`). The 3090 joins in once the backlog would keep the 5090 busy for longer than one 3090 render.
  - Shot jobs are pipelined: `_shot_job` holds `pool.video_slot()` (first come, first served; Krea is emptied out first) only around `_render_previews`, so the next shot writes its prompt and the last one is judged while the 5090 renders. `pool.video_reserve()` spans the whole job so Krea can't borrow the 5090 between renders.
  - A job's `on_cancel` hook (ComfyUI interrupt) must exist only while it holds the GPU, or cancelling it interrupts another shot's render.
  - `_final_cut_job` waits for shot jobs queued before it; the lane order no longer guarantees that.
  - Never call `runner.render` for Krea outside the pool, or both models can land on the 5090 (21 + 28.5 GB > 32 GB).
  - Extra servers (`role: extra`, e.g. `gpu4090`) take Krea images by the earliest-finish rule (`_dispatch_n`); `Harness._extra_usable` gates them (up, Krea checks pass, `requires_llm` holds). Video stays on the 5090.
  - **Power:** a third busy GPU (image or video) needs `power_ok()`. `harness/power.py` `PowerBudget` caps all cards through the SYSTEM task `QwenematicsGpuPower` first, and restores stock 20 s after fewer than three are busy. Without the helper, at most two GPUs render. Only caps this app set (state file `power_capped`) are ever restored; other apps on this machine use the same GPUs.
  - Use `wv.problems_on(oi)` to check a workflow against another server; `check_against_server` overwrites `wv.problems`.
  - The image lane runs `image_jobs_in_flight` jobs at once, so job code must be safe to run concurrently.
- **Director context:**
  - `Director.project_state()` regenerates the compact state each turn.
  - Old chat media is never resent.
  - Chat rows with role `event` cost no context.
  - The last `HISTORY_TOOL_TURNS` tool-using turns keep their tool calls in shortened form, and older turns are plain text. Don't drop these or add a text summary of them: from text alone, Qwen writes "it's rendering" without calling a tool (replayed on the navi3 project: 9 of 24 calls with text history, 0 of 12 with real calls).
  - `_false_claim` sends such a reply back once. If Qwen repeats it, the reply gets a note saying no render started.
  - Keep new director-facing text short.
- **Frontend:** Svelte 5 runes. One shared store `app` in `state.svelte.js`. Wrap API calls in `guard()`.
- **Python:** 3.13 venv in `.venv`. Match the surrounding style: compact, type-hinted, comments only where the reason isn't obvious.
- **Generated or local, not source:** `projects/`, `cache/`, `frontend/dist/`. The top-level `*.json` workflows are the user's originals (copies are in `source_workflows/`), so don't modify them.

## Testing live

A real end-to-end test needs all three services up.
- Use a throwaway project, then delete it through `DELETE /api/project` and reopen the project the user had open (`/api/status` shows it).
- Never test in or modify the user's own projects.
- Rough timings (tools/bench_4090.py, capped 450/350/280 W): a Krea image takes ~33 s on the 3090, ~11 s on the 5090, ~18 s on the 4090. A 15 s MiniMax stage-1 preview takes ~60 s on the 5090 and ~71 s on the 4090 (int4 text encoder, 23 GB peak).
