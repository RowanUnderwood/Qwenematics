"""Machine profiles (settings.yaml `profiles`) and single-GPU behaviour. Offline."""
import asyncio
from pathlib import Path

import pytest
import yaml

from harness import config
from harness.comfy.manifest import Registry
from harness.comfy.runner import Runner
from harness.config import ROOT, build_settings, choose_profile, merge_profile
from harness.jobs.gpu_pool import KREA, MINIMAX, GpuPool

BASE = yaml.safe_load((ROOT / "settings.yaml").read_text(encoding="utf-8"))


@pytest.fixture
def no_env(monkeypatch, tmp_path):
    monkeypatch.delenv(config.PROFILE_ENV, raising=False)
    base = {**BASE, "projects_root": str(tmp_path)}
    return base, tmp_path


def test_auto_detect_picks_spark(no_env):
    base, _ = no_env
    s = build_settings(base, ROOT / "settings.yaml", gpu_names=lambda: ("NVIDIA RTX Spark N1X",))
    assert (s.profile, s.profile_source) == ("spark", "auto")
    assert set(s.servers) == {"image", "video"}                  # server map replaced: no 3090/5090/4090
    assert s.single_gpu
    assert s.llm["base_url"] == "http://127.0.0.1:8080" and s.llm["launcher"].endswith("Launch-Basalt.bat")
    assert s.llm["model"] == "auto"                              # the name comes from the server
    assert s.llm["thinking_control"] == "template_effort"
    assert s.llm["media_mode"] == "frames"
    assert s.comfy_input_dir == Path("C:/Users/rowan/AppData/Local/Comfy-Desktop/ComfyUI-Shared/input")
    assert s.comfy_temp_dir == s.comfy_dir / "temp"
    assert s.raw["power"]["mode"] == "off" and s.raw["power"]["caps"]   # merged, not replaced
    assert s.gpu_sharing["image_on_video_gpu"] == "off"
    assert "detect_gpu" not in s.raw


def test_desktop_gpus_get_no_profile(no_env):
    base, _ = no_env
    s = build_settings(base, ROOT / "settings.yaml", gpu_names=lambda: ("NVIDIA GeForce RTX 5090", "NVIDIA GeForce RTX 4090"))
    assert s.profile is None and s.profile_source == "none"
    assert "gpu4090" in s.servers and not s.single_gpu
    assert s.comfy_input_dir == s.comfy_dir / "input"


def test_env_beats_state_beats_auto(no_env, monkeypatch):
    base, root = no_env
    spark = lambda: ("RTX Spark",)
    config.save_state(root, profile="desktop")
    assert choose_profile(base, spark) == (None, "state")
    monkeypatch.setenv(config.PROFILE_ENV, "spark")
    assert choose_profile(base, lambda: ()) == ("spark", "env")
    monkeypatch.setenv(config.PROFILE_ENV, "nope")
    with pytest.raises(ValueError):
        choose_profile(base, spark)


def test_stale_state_profile_falls_back_to_auto(no_env):
    base, root = no_env
    config.save_state(root, profile="gone")
    assert choose_profile(base, lambda: ("RTX Spark",)) == ("spark", "auto")


def test_merge_replaces_servers_only():
    out = merge_profile({"comfy": {"comfy_dir": "a", "servers": {"x": {"url": 1}, "y": {}}}, "k": {"a": 1, "b": 2}},
                        {"comfy": {"servers": {"z": {}}}, "k": {"b": 3}})
    assert out == {"comfy": {"comfy_dir": "a", "servers": {"z": {}}}, "k": {"a": 1, "b": 3}}


def test_save_writes_base_not_profile(no_env, tmp_path):
    base, _ = no_env
    p = tmp_path / "s.yaml"
    s = build_settings(base, p, gpu_names=lambda: ("RTX Spark",))
    s.save()
    assert "gpu4090" in yaml.safe_load(p.read_text(encoding="utf-8"))["comfy"]["servers"]


def test_runner_uses_configured_dirs(tmp_path):
    r = Runner(Registry(ROOT / "workflows"), {}, {}, tmp_path / "comfy",
               input_dir=tmp_path / "in", output_dir=tmp_path / "out")
    assert (r.input_dir, r.output_dir, r.temp_dir) == (tmp_path / "in", tmp_path / "out", tmp_path / "comfy" / "temp")
    r2 = Runner(Registry(ROOT / "workflows"), {}, {}, tmp_path / "comfy")
    assert r2.input_dir == tmp_path / "comfy" / "input"


def _object_info_with_unets(wv, unets):
    """Enough object_info for the krea graph to validate, with the given UNET choices."""
    oi = {}
    for graph in wv.graphs.values():
        for node in graph.values():
            oi.setdefault(node["class_type"], {"input": {"required": {}, "optional": {}}})
    oi["UNETLoader"] = {"input": {"required": {"unet_name": [list(unets)]}}}
    return oi


def test_param_override_satisfies_check():
    reg = Registry(ROOT / "workflows")
    wv = reg.get("krea2")
    oi = _object_info_with_unets(wv, ["KREA 2TurboNS_v10-nvfp4.safetensors"])
    assert any("krea2_turbo_fp8" in p for p in wv.problems_on(oi))
    assert wv.problems_on(oi, {"unet": "KREA 2TurboNS_v10-nvfp4.safetensors"}) == []
    assert any("override" in p for p in wv.problems_on(oi, {"unet": "missing.safetensors"}))
    reg.check_all({"image": oi}, {"image": {"krea2": {"unet": "KREA 2TurboNS_v10-nvfp4.safetensors"}}})
    assert reg.get("krea2", "v1").usable


# ------------------------------------------------------------ graph patches (per server)
def _tiny():
    api = {"1": {"class_type": "UNETLoader", "inputs": {"unet_name": "m"}},
           "2": {"class_type": "VedaSparseAttention", "inputs": {"model": ["1", 0], "predictor": "p"}},
           "3": {"class_type": "LoraLoaderStack", "inputs": {"model": ["2", 0], "lora_01": "None"}},
           "4": {"class_type": "KSampler", "inputs": {"model": ["3", 0]}}}
    oi = {"UNETLoader": {"input": {"required": {"unet_name": [["m"]]}}, "output": ["MODEL"]},
          "VedaSparseAttention": {"input": {"required": {"model": ["MODEL"], "predictor": [["p"]]}}, "output": ["MODEL"]},
          "Lora Loader Stack (rgthree)": {"input": {"required": {"model": ["MODEL"], "lora_01": [["None"]]}}, "output": ["MODEL"]},
          "KSampler": {"input": {"required": {"model": ["MODEL"]}}, "output": ["LATENT"]}}
    return api, oi


def test_patches_swap_class_and_bypass():
    from harness.comfy.manifest import apply_patches
    from harness.comfy import graph_ops
    api, oi = _tiny()
    apply_patches(api, {"swap_class": {"LoraLoaderStack": "Lora Loader Stack (rgthree)"},
                        "bypass_class": ["VedaSparseAttention"]}, oi)
    assert "2" not in api                                    # Veda gone, the model flows straight through
    assert api["3"]["class_type"] == "Lora Loader Stack (rgthree)" and api["3"]["inputs"]["model"] == ["1", 0]
    assert graph_ops.validate(api, oi) == []


def test_spark_patches_make_both_workflows_checkable(no_env):
    """The real graphs: with spark's patches, no LoraLoaderStack or VedaSparseAttention is left."""
    s = build_settings(no_env[0], ROOT / "settings.yaml", gpu_names=lambda: ("RTX Spark",))
    reg = Registry(ROOT / "workflows")
    for wf, gone in (("krea2", "LoraLoaderStack"), ("minimax_h3", "VedaSparseAttention")):
        patches = s.servers["video"]["graph_patches"][wf]
        wv = reg.get(wf)
        oi = {}
        for graph in wv.graphs.values():
            for node in graph.values():
                oi.setdefault(node["class_type"], {"input": {"required": {}}, "output": ["MODEL"] * 4})
        oi["Lora Loader Stack (rgthree)"] = {"input": {"required": {}}, "output": ["MODEL", "CLIP"]}
        oi.pop(gone)                                         # not installed (or unusable) on that server
        assert not any(gone in p for p in wv.problems_on(oi, None, patches))
        assert any(gone in p for p in wv.problems_on(oi))
        for gname in wv.graphs:
            api = wv.build(gname, wv.resolve_params({}), object_info=oi, patches=patches)
            assert all(n["class_type"] != gone for n in api.values())


# ------------------------------------------------------------ single-GPU pool
def _single_pool(log):
    async def free(name):
        log.append(("free", name))
    return GpuPool(free=free, can_borrow=lambda: False, backlog=lambda: 0, single=True,
                   extra=["gpu4090"], video_extra=["gpu4090"])


def test_single_pool_runs_images_on_the_one_gpu_and_swaps_models():
    async def go():
        log = []
        pool = _single_pool(log)
        assert pool.X == [] and pool.I == pool.V == "video"
        async with pool.image_slot() as sv:
            assert sv == "video" and pool.loaded["video"] == KREA
        async with pool.image_slot() as sv:         # Krea already loaded: no second free
            pass
        async with pool.video_slot():
            assert pool.loaded["video"] == MINIMAX
        async with pool.image_slot():
            pass
        return log
    assert asyncio.run(go()) == [("free", "video"), ("free", "video"), ("free", "video")]


def test_single_pool_never_overlaps_and_video_goes_first():
    async def go():
        log, order = [], []
        pool = _single_pool(log)
        running = []

        async def image(i):
            async with pool.image_slot():
                running.append(i); assert len(running) == 1
                order.append(f"img{i}")
                await asyncio.sleep(0.01)
                running.remove(i)

        async def video():
            await asyncio.sleep(0.005)             # arrives while image 0 renders, images 1-3 waiting
            async with pool.video_slot():
                running.append("v"); assert len(running) == 1
                order.append("video")
                await asyncio.sleep(0.01)
                running.remove("v")

        await asyncio.gather(*(image(i) for i in range(4)), video())
        return order
    order = asyncio.run(go())
    assert order[:2] == ["img0", "video"]           # the waiting images don't jump ahead of the shot
    assert sorted(order) == sorted(["img0", "img1", "img2", "img3", "video"])


def test_single_pool_runs_images_a_waiting_shot_needs_before_queued_video():
    """A shot waiting for reference 6 used to time out while other shots kept the GPU."""
    async def go():
        pool, order = _single_pool([]), []

        async def video(i):
            async with pool.video_slot():
                order.append(f"video{i}")
                await asyncio.sleep(0.01)

        async def image(key):
            await asyncio.sleep(0.002)               # arrives while video0 renders, video1 waiting
            async with pool.image_slot(key=key):
                order.append(f"img{key}")

        pool.need("shot3", {6})
        await asyncio.gather(video(0), video(1), image(5), image(6))
        pool.need("shot3", set())
        assert pool._needed == {} and pool._keys == {}
        return order
    assert asyncio.run(go()) == ["video0", "img6", "video1", "img5"]
