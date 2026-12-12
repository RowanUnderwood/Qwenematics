# Qwenematics

Qwen + cinematics. 
A local GUI where Qwen 3.8 (Ninfer) works as a designer and collaborator. It drives two ComfyUI workflows: **Krea 2** for reference images and **MiniMax H3 SeedHunter** for clips of up to 15 s with audio. It plans the story, makes and reuses reference images, writes the model prompts from the bundled guides, checks its own results, and assembles the final video.

## Running it

1. `Qwenematics.lnk` (or `start_qwenematics.bat`) starts the GUI server and opens http://127.0.0.1:8765.
2. In **Settings**, launch whatever is down:
   - **image**: `launchers\comfy_image_3090.bat`, ComfyUI on the RTX 3090, port 8190 (Krea 2)
   - **video**: `launchers\comfy_video_5090.bat`, ComfyUI on the RTX 5090, port 8189 (MiniMax H3)
   - **llm**: `H:\Ninfer Qwen\launch-ninfer-4090.bat`, Ninfer on the RTX 4090, port 1235. The 4090 must be free; LM Studio holds it when loaded.
     Or use a llama.cpp server on another PC: in **Settings → Qwen (LLM)** pick *Remote*, enter its IP:port (default `192.168.2.74:8080`) and model (`qwen36-genesis-hermes`), press **Test** (it checks that the model is listed and that vision really works), then **Use**. On the remote, clips go to Qwen as 8 timestamped stills, because that server rejects native video.
3. Create a project and talk to Qwen in **Chat**, for example: *"Create a 15 second video of X, creating all the reference images you think necessary first."*

Ports and GPUs live in `settings.yaml`. The launchers set `CUDA_DEVICE_ORDER=PCI_BUS_ID` (0 = 5090, 1 = 4090, 2 = 3090). Do **not** add `--use-sage-attention` for the 3090: Krea 2 renders black images there.

### GPU sharing for images
While no video is rendering, reference images also use the 5090. Krea takes about 11 s per image there, against about 33 s on the 3090 (`tools/bench_gpu_split.py`, results in `projects/_bench/results.md`).
- **Video comes first.** A shot render waits only for the image already on the 5090, which is then emptied for MiniMax.
- **Switching back to MiniMax costs about 26 s,** so in a full project a single image stays on the 3090 unless Krea is already loaded on the 5090. Image-only projects never switch back, so even a single image uses the 5090.
- **The 3090 joins in from about 4 images,** when the images left would keep the 5090 busy for longer than the 3090 takes to render one. Shorter batches wait for the 5090.
- **Several reference jobs run at once** (`image_jobs_in_flight`, default 3), so Qwen writes and critiques while the GPUs render. Chat replies can wait behind one or two of those Qwen calls.
- **Settings tab, "GPU sharing for images"** switches this off or tunes it. Changes made there are kept in `projects/.harness_state.json` and override the defaults in `settings.yaml` → `gpu_sharing`.

## Running on the RTX Spark laptop (offline, one GPU)

On the RTX Spark laptop, Qwenematics picks the `spark` profile in `settings.yaml` automatically, because nvidia-smi reports "RTX Spark". Everything then runs locally and needs no network:
- **ComfyUI:** Comfy Desktop's installed ComfyUI, started headless by `launchers\comfy_spark.bat` on port 8188 (Settings → Launch). It uses Comfy Desktop's models and input/output folders. If the Comfy Desktop app is already open on 8188, Qwenematics uses that instead.
- **Qwen:** `C:\Projects\Basalt\Launch-Basalt.bat` (Basalt, port 8080, Qwen4 35B-A3B Unbound NVFP4; `Stop-Basalt.bat` stops it). Keep the display on while it works: Basalt stalls on Windows on Arm when the screen turns off. The older llama.cpp setup, `C:\Projects\Qwen 35b a3b\Launch-Qwen.bat`, uses the same port, so run only one. Qwenematics asks that server for its model name, so changing models needs no settings edit. If the server offers several, pick one from the dropdown in Settings → Qwen (LLM). Clips go to Qwen as timestamped stills.
- **One GPU:** Krea and MiniMax take turns, and each is unloaded before the other loads so both fit beside Qwen in the 98 GB of shared memory. A shot waiting for the GPU goes before images that haven't started. GPU sharing and power caps don't apply.
- **Krea** uses the same `krea2_turbo_fp8` model as the desktop. To try the Blackwell-native NVFP4 model for speed, uncomment the `KREA 2TurboNS_v10-nvfp4` line under the profile's `param_overrides`, or pick it per project in Settings → krea2 parameters → unet.
- **Laptop-only graph changes** (`graph_patches` in the profile): the Krea LoRA stack runs on rgthree's identical `Lora Loader Stack (rgthree)`, because yaser-nodes can't import here. Veda sparse attention is bypassed, because it needs Triton, which has no Windows-on-ARM build. MiniMax uses plain attention, which is slower but gives the same kind of output.
- **ffmpeg** is the native ARM64 build from winget (`BtbN.FFmpeg.GPL.9.0`). ComfyUI and Qwenematics both need it on PATH, so restart them after installing it.
- **Switching profile:** Settings → Machine, or set `QWENEMATICS_PROFILE=desktop|spark`. It takes effect after a restart.
- **Missing pieces:** `python -m harness.cli check` lists the nodes and models each workflow still needs on this machine.

## Image-only projects

Tick **Image only** when creating a project if you just want pictures. It has **Chat**, **Images**, **Jobs** and **Settings**; the other tabs are greyed out, and Qwen designs finished images instead of planning shots.

- **Frames:** each kind has a default frame, and you or Qwen can pick another per image: 1:1, 2:3, 3:2, 3:4, 4:3, 9:16, 16:9 or 21:9.
- **Style:** lock a style at the top of the Images tab.
- **Revisions:** these keep the image's frame and seed. Krea only takes text, so a revision is still a redraw and details can shift.
- **Checking changes:** the critic checks that a requested change actually shows, and retries if it doesn't. If it still doesn't after the last attempt, the chat says so.
- **Named characters:** Qwen often doesn't know what a character from a game or film really looks like, and Krea doesn't either. Describe the look you want.
- **Variations:** these re-render the current prompt with new seeds. Each one arrives as a new version; press **use** on the one you want. **Clean up unused files** in Settings removes the versions you didn't pick.
- **Consistency:** there is no story bible, so Qwen's prompt writer gets a short list of your existing images and reuses their wording for recurring subjects.
- **Services:** only the image server and Qwen are needed. The video server is optional, but images render about three times faster on its GPU when it's running.
- **Upgrading:** **Upgrade to full project** in Settings adds shots, the timeline, the bible and video. It can't be undone.

### Comics

In an image-only project, ask Qwen for a comic, or use **+ New comic** at the top of the Images tab.

- **Pages:** a comic is an ordered list of images, one per page. Drag images onto a comic, or select several and press **+ add**. Click a comic to read it: ←/→ or PgUp/PgDn turn pages, **F** goes fullscreen, and **Edit pages** reorders (drag) or removes them.
- **Text:** **Text…** (on a card or in the viewer) burns a narration box or speech balloon onto the image, at the top or bottom, as a new version. The clean render is kept, so editing or emptying a box redraws from it. Krea misspells long text, so Qwen keeps words out of the pictures and letters them this way.
- **No reference images:** Krea can't use one image to make another, so Qwen describes recurring characters in the same words on every page instead of making character sheets.
- **Font:** Comic Sans Bold, else Arial. Drop a `.ttf` into `assets/fonts/` to use your own.
- **Export:** **Export ▾** in the comic reader saves the comic as one file. **PDF** keeps every page at full size and opens on any phone or computer. **MP4 video** is a slideshow that posts on any social site: pick a 4:5 feed, 9:16 story/reel, 1:1 or page-size frame, and the seconds per page. Pages that don't fill the frame sit on a blurred copy of themselves. Both can start with a title page. Files are made under `cache/exports/` and downloaded by the browser.

### MiSTer Inspired mode

The **MiSTer** tab turns a live MiSTer screen into a stream of new images in an image-only project. Each round takes a screenshot over SSH, Qwen describes it as a Krea prompt following your instructions (presets: Faithful, Reimagine, Restyle), and Krea renders it. The newest image stays on screen until the next one is ready, with the transition you pick. **F** = fullscreen, **S** = show the screenshot.

- **Setup:** `settings.yaml` → `mister.ssh_config` points at the shared MiSTer SSH config (see `MISTER_SSH_ACCESS.md` in the WipEout project). Hosts come from that config; `mister.hosts` adds labels and each screen's aspect (the TATE cabinet is 3:4). **Test** is read-only.
- **On the MiSTer:** it writes only `/tmp/qwen_mister_shot.py` and deletes only the screenshots it took. The SSH options in the config (strict host keys, batch mode) are used as they are.
- **Speed:** one render per screenshot, with no critic. **At once** sets how many renders run in parallel. A new screenshot is taken only when a render slot frees up, so images stay close to what's on screen. Screens that haven't changed, and the MiSTer menu, are skipped.
- **Storage:** each session is a collection in the Images tab, and each image keeps its screenshot (deleted with the image). These images don't post chat lines or auto-reviews; the chat gets one summary when the session stops.

- **Pop-out viewer:** **⧉ Pop out viewer** opens the viewer in its own window; drag it to any monitor and press **F**.

### Reimagine

The **Reimagine** tab does the same with any program's window: a video player (VLC, mpv, MPC-HC), a browser playing YouTube, a game. Watch the video with its sound in one window and the reimagined frames in the other, side by side, or each fullscreen on its own monitor (**⧉ Pop out viewer**, then **F**; **⧉ Other monitor** places it for you in Chrome or Edge).

- **Source:** pick the window from the list of running programs (↻ refreshes it). Windows titled "Qwenematics" aren't offered, so the viewer can't reimagine itself. A minimized window can't be captured; one hidden behind others usually can.
- **Crop:** **Capture preview**, then drag a box around the video to leave out the player's menus and controls. **Trim black bars** cuts letterboxing off each frame.
- **Continuity:** Qwen sees the last frame's description, so recurring people and places keep one look.
- **Lag:** each image lands some 15–40 s after its frame (Qwen's description and one Krea render). **At once** gives more images, not less lag.
- **Black frames:** protected (DRM) video, such as Netflix in a browser, captures as black. A few players draw video in an overlay that capture can't see, so switch their video output (VLC: Tools → Preferences → Video → Output). The session skips short black stretches and stops with a message after about 30 s of them.
- Like MiSTer mode, it needs an image-only project, and only one live session (MiSTer or Reimagine) runs at a time.

### Slideshow

The **Slideshow** tab shows images from every project, one project or one collection, even with no project open: transitions, interval, drift, shuffle, and optionally MiSTer screenshots. Space = pause, ←/→ = step, **F** = fullscreen, **I** = labels.

## How a clip gets made

```
you ──chat──▶ Director (Qwen, tools) ── bible / shots / references (SQLite per project)
                 │ create_reference                │ render_shot
                 ▼                                 ▼
        Krea writer (Krea2 guide)          H3 writer (base + full-reference guides)
                 │                                 │
        Krea 2 on :8190 ──▶ critic ─┐     stage 1: N seeds at low res ──▶ critic picks
                 (auto-iterate)     │     (you can override in chat)  ──▶ stage 2 upscale ──▶ critic
                 ▼                  │                                 ▼
        reference version ◀─────────┘                        final clip ──▶ timeline ──▶ final cut (ffmpeg)
```

- **Reuse first:** Qwen must search existing references before creating one. The tool refuses otherwise.
- **Versions, not overwrites:** editing a reference adds a version. Shots point at a specific version. When a reference that shots use gets a new version, a dialog asks which shots switch. Switched shots are marked *stale* until re-rendered.
- **Context:** each director call gets a freshly built compact project state instead of the whole history. Older turns are text only, media is attached only for the current turn, and history is summarised at 60% of the context window. Writers and the critic are fresh, short calls.
- **Files:** everything lives in `projects/<name>/`. The harness deletes what it leaves in ComfyUI's `input/` and `output/` after each render. "Delete project" removes the folder and any recorded ComfyUI-side files. "Clean up" removes unpicked previews, spent latents and unused versions.

## Layout

| Path | What |
|---|---|
| `harness/comfy/ui_to_api.py` | Editor-workflow → API converter (subgraphs, bypass/mute, Anything Everywhere, Pixaroma state). Fallback for when ComfyUI's own API export fails. |
| `harness/comfy/manifest.py` | Workflow registry: semantic params → node inputs, modes, picture slots, stage hand-off |
| `harness/comfy/runner.py` / `client.py` | Upload → queue → progress → download → clean up ComfyUI's folders |
| `harness/core.py` | Domain logic and jobs (reference renders, seed hunt, final cut) |
| `harness/llm/` | Ninfer client, director agent + tools, writer/critic roles, media proxies |
| `harness/db/` | Project folder, SQLite models, dependency / staleness / delete planning |
| `harness/server.py` + `frontend/` | FastAPI + Svelte UI |
| `prompts/` | System prompts for the director, writers and critic, plus pose/style/H3 knowledge |
| `workflows/<id>/<version>/` | `source_ui.json` + generated API graph(s) + `manifest.yaml` |
| `tools/build_*.py` | Regenerate a workflow's API graphs from its editor JSON |

## Adding or upgrading a workflow

1. Save the new editor workflow as `workflows/<id>/<new_version>/source_ui.json`.
2. Copy the previous version's build script, adjust node ids if they changed, and run it. Or use `python -m harness.cli convert source_ui.json out.api.json` for a plain conversion.
3. Copy the previous `manifest.yaml`, then fix any node ids or titles that moved.
4. Click ↻ in the GUI (or run `python -m harness.cli check`). Versions with missing nodes, models or LoRAs show their problems and are skipped.
5. Set the preferred version in `settings.yaml`. Older versions stay usable for re-rendering old shots.

## Command line

```
python -m harness.cli status | check | snapshot [server]
python -m harness.cli smoke-image "prompt" --kind character
python -m harness.cli smoke-video "prompt" --mode t2va --seeds 2 --seconds 5
python -m pytest
```
