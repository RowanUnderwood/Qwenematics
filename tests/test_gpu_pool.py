import asyncio

import pytest

from harness.jobs.gpu_pool import KREA, MINIMAX, GpuPool


def make(backlog=1, borrow=True, loaded_video=None, min_backlog=2, queued=0):
    frees = []
    st = {"backlog": backlog, "borrow": borrow}

    async def free(name):
        frees.append(name)

    pool = GpuPool(free=free, can_borrow=lambda: st["borrow"], backlog=lambda: st["backlog"],
                   min_backlog=lambda: min_backlog, queued=lambda: queued, est={"image": 33.0, "video": 11.0})
    pool.loaded["video"] = loaded_video
    return pool, frees, st


async def take(pool, out, hold: asyncio.Event):
    async with pool.image_slot() as server:
        out.append(server)
        await hold.wait()


def run(coro):
    return asyncio.run(coro)


def test_single_image_stays_on_image_gpu_unless_krea_is_warm_there():
    async def go():
        pool, frees, _ = make(backlog=1)
        async with pool.image_slot() as s:
            assert s == "image"
        pool, frees, _ = make(backlog=1, loaded_video=KREA)
        async with pool.image_slot() as s:
            assert s == "video"
        assert frees == []                       # already Krea: nothing to empty
    run(go())


def test_single_image_borrows_when_threshold_is_one():
    async def go():
        pool, frees, _ = make(backlog=1, min_backlog=1)
        async with pool.image_slot() as s:
            assert s == "video"
        assert frees == ["video"] and pool.loaded["video"] == KREA
    run(go())


def test_cold_load_does_not_skew_the_estimate():
    async def go():
        pool, _, _ = make(backlog=1, min_backlog=1)
        async with pool.image_slot() as s:
            await asyncio.sleep(0.02)
        assert s == "video" and pool.est["video"] == 11.0       # cold: not averaged in
        async with pool.image_slot():
            await asyncio.sleep(0.02)
        assert pool.est["video"] < 11.0                         # warm: averaged in
    run(go())


def test_small_batch_stays_on_fast_gpu():
    async def go():
        pool, _, _ = make(backlog=3, min_backlog=1)
        hold = asyncio.Event()
        out: list[str] = []
        tasks = [asyncio.create_task(take(pool, out, hold)) for _ in range(3)]
        await asyncio.sleep(0.05)
        assert out == ["video"]                  # 11 s left + 2 x 11 s isn't more than 33 s
        hold.set()
        await asyncio.gather(*tasks)
        assert out == ["video"] * 3
    run(go())


def test_long_batch_uses_both_gpus_even_with_few_jobs_in_flight():
    async def go():
        pool, _, _ = make(backlog=8, min_backlog=1, queued=6)
        hold = asyncio.Event()
        out: list[str] = []
        tasks = [asyncio.create_task(take(pool, out, hold)) for _ in range(2)]
        await asyncio.sleep(0.05)
        assert sorted(out) == ["image", "video"]
        hold.set()
        await asyncio.gather(*tasks)
    run(go())


def test_jobs_past_their_render_dont_send_the_last_image_to_the_slow_gpu():
    async def go():
        pool, _, _ = make(backlog=6, min_backlog=1)     # 4 of them are in the critic
        hold = asyncio.Event()
        out: list[str] = []
        tasks = [asyncio.create_task(take(pool, out, hold)) for _ in range(2)]
        await asyncio.sleep(0.05)
        assert out == ["video"]
        hold.set()
        await asyncio.gather(*tasks)
        assert out == ["video", "video"]
    run(go())


def test_borrow_off_or_unavailable():
    async def go():
        pool, _, _ = make(backlog=5, borrow=False, loaded_video=KREA)
        async with pool.image_slot() as s:
            assert s == "image"
    run(go())


def test_batch_prefers_fast_gpu_and_overflows_to_slow_one():
    async def go():
        pool, frees, _ = make(backlog=4)
        hold = asyncio.Event()
        out: list[str] = []
        tasks = [asyncio.create_task(take(pool, out, hold)) for _ in range(4)]
        await asyncio.sleep(0.05)
        # first goes to the 5090 (emptied of MiniMax once); waiters 2 and 3 are better off
        # queueing for it (11/22 s + remaining < 33 s), the 4th takes the 3090
        assert sorted(out) == ["image", "video"]
        assert frees == ["video"] and pool.loaded["video"] == KREA
        hold.set()
        await asyncio.gather(*tasks)
        assert out.count("video") == 3 and out.count("image") == 1
    run(go())


def test_video_first_waits_for_running_image_then_empties_krea():
    async def go():
        pool, frees, _ = make(backlog=3, loaded_video=KREA)
        hold = asyncio.Event()
        out: list[str] = []
        t1 = asyncio.create_task(take(pool, out, hold))
        await asyncio.sleep(0.01)
        assert out == ["video"]
        got_video = asyncio.Event()

        async def shot():
            async with pool.video_slot():
                got_video.set()
                # while the video holds the 5090, new images go to the 3090
                async with pool.image_slot() as s:
                    assert s == "image"
        t2 = asyncio.create_task(shot())
        await asyncio.sleep(0.02)
        assert not got_video.is_set()            # waits for the image already on the 5090
        assert not pool.borrowable()             # but no new borrow starts meanwhile
        hold.set()
        await asyncio.gather(t1, t2)
        assert got_video.is_set()
        assert frees == ["video"] and pool.loaded["video"] == MINIMAX
    run(go())


def test_cancelled_waiter_is_dropped():
    async def go():
        pool, _, _ = make(backlog=1)
        hold = asyncio.Event()
        out: list[str] = []
        t1 = asyncio.create_task(take(pool, out, hold))
        await asyncio.sleep(0.01)
        t2 = asyncio.create_task(take(pool, out, hold))
        await asyncio.sleep(0.01)
        t2.cancel()
        with pytest.raises(asyncio.CancelledError):
            await t2
        assert pool.status()["waiting_images"] == 0
        hold.set()
        await t1
        assert pool.busy == {"image": False, "video": False}
    run(go())


# ------------------------------------------------------------------ a third (extra) GPU
def make3(backlog=6, min_backlog=1, queued=0, power=True, usable=True):
    st = {"power": power, "requests": 0, "usable": usable}

    async def free(name):
        pass

    def request():
        st["requests"] += 1

    pool = GpuPool(free=free, can_borrow=lambda: True, backlog=lambda: backlog, min_backlog=lambda: min_backlog,
                   queued=lambda: queued, est={"image": 33.0, "video": 11.0, "gpu4090": 15.0},
                   extra=["gpu4090"], usable=lambda n: st["usable"], power_ok=lambda: st["power"],
                   request_power=request)
    return pool, st


def test_single_image_goes_to_the_5090_with_a_third_gpu():
    async def go():
        pool, _ = make3(backlog=1)
        async with pool.image_slot() as s:
            assert s == "video"
    run(go())


def test_batch_fills_gpus_by_speed():
    async def go():
        pool, _ = make3(backlog=9, queued=6)
        hold = asyncio.Event()
        out: list[str] = []
        tasks = [asyncio.create_task(take(pool, out, hold)) for _ in range(3)]
        await asyncio.sleep(0.05)
        assert sorted(out) == ["gpu4090", "image", "video"]
        hold.set()
        await asyncio.gather(*tasks)
    run(go())


def test_short_batch_skips_the_slow_gpu():
    async def go():
        pool, _ = make3(backlog=3)
        hold = asyncio.Event()
        out: list[str] = []
        tasks = [asyncio.create_task(take(pool, out, hold)) for _ in range(3)]
        await asyncio.sleep(0.05)
        assert sorted(out) == ["gpu4090", "video"]     # the third would finish sooner on a fast GPU
        hold.set()
        await asyncio.gather(*tasks)
        assert "image" not in out
    run(go())


def test_third_gpu_waits_for_power_caps():
    async def go():
        pool, st = make3(backlog=9, queued=6, power=False)
        hold = asyncio.Event()
        out: list[str] = []
        tasks = [asyncio.create_task(take(pool, out, hold)) for _ in range(3)]
        await asyncio.sleep(0.05)
        assert len(out) == 2 and st["requests"] >= 1    # two run; the third asked for caps
        st["power"] = True
        pool.power_changed()
        await asyncio.sleep(0.02)
        assert sorted(out) == ["gpu4090", "image", "video"]
        hold.set()
        await asyncio.gather(*tasks)
    run(go())


def test_unusable_extra_is_skipped_and_video_waits_for_power():
    async def go():
        pool, st = make3(backlog=9, queued=6, usable=False)
        hold = asyncio.Event()
        out: list[str] = []
        tasks = [asyncio.create_task(take(pool, out, hold)) for _ in range(2)]
        await asyncio.sleep(0.05)
        assert "gpu4090" not in out
        hold.set()
        await asyncio.gather(*tasks)
        # images on the 3090 and the 4090, then a shot: the 5090 would be a third busy GPU
        pool2, st2 = make3(backlog=9, queued=6, power=False)
        pool2.busy.update({"image": True, "gpu4090": True})
        got = asyncio.Event()

        async def shot():
            async with pool2.video_slot():
                got.set()
        t = asyncio.create_task(shot())
        await asyncio.sleep(0.03)
        assert not got.is_set() and st2["requests"] >= 1
        st2["power"] = True
        pool2.power_changed()
        await asyncio.wait_for(t, 1)
        assert got.is_set()
    run(go())


def test_extra_video_slot_takes_a_free_4090_and_empties_krea():
    async def go():
        frees = []

        async def free(name):
            frees.append(name)
        pool = GpuPool(free=free, can_borrow=lambda: True, backlog=lambda: 0, extra=["gpu4090"],
                       video_extra=["gpu4090"], est={"gpu4090": 18.0})
        pool.loaded["gpu4090"] = KREA
        async with pool.extra_video_slot() as x:
            assert x == "gpu4090" and pool.busy["gpu4090"] and pool.loaded["gpu4090"] == MINIMAX
        assert frees == ["gpu4090"] and not pool.busy["gpu4090"]
        async with pool.extra_video_slot(want=False) as x:              # one seed: no second GPU
            assert x is None
        pool.busy["gpu4090"] = True
        async with pool.extra_video_slot() as x:                        # busy: never waits
            assert x is None
        pool.busy["gpu4090"] = False
        async with pool.image_slot() as s:                              # Krea after MiniMax: emptied first
            pass
        assert frees[-1] == s if s == "gpu4090" else True
    run(go())


def test_extra_video_slot_respects_power():
    async def go():
        async def free(name):
            pass
        asked = []
        pool = GpuPool(free=free, can_borrow=lambda: True, backlog=lambda: 0, extra=["gpu4090"],
                       video_extra=["gpu4090"], power_ok=lambda: False, request_power=lambda: asked.append(1))
        pool.busy.update({"image": True, "video": True})                 # the 4090 would be the third
        async with pool.extra_video_slot() as x:
            assert x is None and asked
    run(go())


def test_video_slot_is_first_come_first_served():
    async def go():
        pool, _, _ = make()
        order, gate = [], asyncio.Event()

        async def shot(name, hold=None):
            async with pool.video_slot():
                order.append(name)
                if hold:
                    await hold.wait()
                await asyncio.sleep(0)
        first = asyncio.create_task(shot("a", gate))
        await asyncio.sleep(0.01)
        rest = [asyncio.create_task(shot(n)) for n in "bcd"]
        await asyncio.sleep(0.01)
        gate.set()
        await asyncio.gather(first, *rest)
        assert order == list("abcd")
        assert pool._video_line == [] and pool.video_demand == 0
    run(go())


def test_cancelled_video_waiter_leaves_the_line():
    async def go():
        pool, _, _ = make()
        gate = asyncio.Event()

        async def hold():
            async with pool.video_slot():
                await gate.wait()

        async def quick():
            async with pool.video_slot():
                pass
        a = asyncio.create_task(hold())
        await asyncio.sleep(0.01)
        b, c = asyncio.create_task(quick()), asyncio.create_task(quick())
        await asyncio.sleep(0.01)
        b.cancel()
        gate.set()
        await asyncio.wait_for(asyncio.gather(a, c), 1)    # c is not stuck behind the cancelled b
        assert pool._video_line == []
    run(go())


def test_video_reserve_blocks_borrowing_between_renders():
    async def go():
        pool, _, _ = make(backlog=5, loaded_video=MINIMAX)
        assert pool.borrowable()
        async with pool.video_reserve():
            assert not pool.borrowable()              # a shot job is writing: the 5090 stays MiniMax
            async with pool.image_slot() as s:
                assert s == "image"
        assert pool.borrowable() and pool.video_jobs == 0
    run(go())
