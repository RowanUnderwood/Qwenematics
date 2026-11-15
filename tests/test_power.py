"""GPU power budget and the helper handshake, with nvidia-smi and schtasks faked. Offline."""
import asyncio
import json

from harness import power


def test_query_and_roles_match_by_name(monkeypatch):
    out = ("1, NVIDIA GeForce RTX 4090, 450.00, 450.00, 10.00, 479.00, 10.9\n"
           "0, NVIDIA GeForce RTX 5090, 575.00, 575.00, 400.00, 600.00, [N/A]\n"
           "2, NVIDIA GeForce RTX 3090, 280.00, 350.00, 100.00, 385.00, 12.8")
    monkeypatch.setattr(power, "_run", lambda args, timeout=15: (0, out))
    roles = power.resolve_roles()
    assert roles["5090"]["index"] == 0 and roles["4090"]["index"] == 1 and roles["3090"]["index"] == 2
    assert power.clamp("5090", 300) == 400 and power.clamp("4090", 900) == 479
    assert power.is_capped()                                   # the 3090 sits below stock


def test_dispatch_waits_for_its_own_nonce(monkeypatch, tmp_path):
    monkeypatch.setattr(power, "EXCHANGE_DIR", tmp_path)
    monkeypatch.setattr(power, "PLAN_FILE", tmp_path / "plan.json")
    monkeypatch.setattr(power, "RESULT_FILE", tmp_path / "result.json")
    monkeypatch.setattr(power, "helper_installed", lambda: True)

    def run(args, timeout=15):
        if args[:2] == ["schtasks", "/run"]:
            plan = json.loads((tmp_path / "plan.json").read_text())
            (tmp_path / "result.json").write_text(json.dumps({"nonce": "stale", "ok": True}))
            (tmp_path / "result.json").write_text("\ufeff" + json.dumps(            # a BOM, as PowerShell might
                {"nonce": plan["nonce"], "ok": True, "entries": [{"name": "RTX 5090", "applied": 450}]}), encoding="utf-8")
        return 0, ""
    monkeypatch.setattr(power, "_run", run)
    ok, msg = power._dispatch("apply", [{"index": 0, "watts": 450}], wait_s=2)
    assert ok and "450 W" in msg


def test_budget_caps_before_the_third_and_restores_later():
    calls, marks = [], []

    async def go():
        b = power.PowerBudget(lambda: {"restore_after_s": 0.05},
                              apply=lambda caps: (calls.append(("apply", caps)) or (True, "ok")),
                              restore_fn=lambda: (calls.append(("restore",)) or (True, "ok")),
                              installed=lambda: True, mark=marks.append, marked=lambda: bool(marks and marks[-1]))
        assert await b.allow_third() and b.capped
        assert await b.allow_third() and len(calls) == 1           # already capped: no second call
        b.busy_changed(3)
        await asyncio.sleep(0.1)
        assert b.capped                                             # still three busy
        b.busy_changed(2)
        await asyncio.sleep(0.15)
        assert not b.capped and calls[-1] == ("restore",) and marks == [True, False]
        await b.allow_third()                                        # a new third GPU cancels a pending restore
        b.busy_changed(2)
        assert await b.allow_third()
        await asyncio.sleep(0.15)
        assert b.capped
    asyncio.run(go())


def test_budget_refuses_without_the_helper_and_off_allows():
    async def go():
        b = power.PowerBudget(lambda: {}, apply=lambda c: (True, ""), installed=lambda: False)
        assert not await b.allow_third() and "not installed" in b.message
        b2 = power.PowerBudget(lambda: {"mode": "off"}, installed=lambda: False)
        assert await b2.allow_third()
        failing = power.PowerBudget(lambda: {}, apply=lambda c: (False, "rejected"), installed=lambda: True)
        assert not await failing.allow_third() and not failing.capped
    asyncio.run(go())


def test_only_our_own_caps_are_restored():
    restored = []

    async def go():
        theirs = power.PowerBudget(lambda: {}, restore_fn=lambda: (restored.append(1) or (True, "")), marked=lambda: False)
        await theirs.startup(); await theirs.shutdown()
        assert restored == []                                       # caps from another app stay
        ours = power.PowerBudget(lambda: {}, restore_fn=lambda: (restored.append(1) or (True, "")), marked=lambda: True)
        await ours.startup()
        assert restored == [1]
    asyncio.run(go())


def test_a_third_gpu_starting_while_capped_cancels_the_restore():
    restores = []

    async def go():
        b = power.PowerBudget(lambda: {"restore_after_s": 0.05}, apply=lambda c: (True, ""),
                              restore_fn=lambda: (restores.append(1) or (True, "")), installed=lambda: True)
        assert await b.allow_third()
        b.busy_changed(3)
        b.busy_changed(2)                  # a gap between images: restore scheduled
        b.busy_changed(3)                  # a third starts on the still-capped GPUs (no allow_third call)
        await asyncio.sleep(0.15)
        assert b.capped and restores == []
        b.n_busy = 3                       # even a timer that already fired re-checks the count
        b._restore_task = asyncio.get_running_loop().create_task(b._restore_later())
        await asyncio.sleep(0.1)
        assert b.capped and restores == []
    asyncio.run(go())
