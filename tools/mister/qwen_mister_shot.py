#!/usr/bin/env python3
"""Qwenematics screenshot helper. Runs ON the MiSTer (32-bit ARM, stock Python 3 stdlib only).

Uploaded to /tmp/qwen_mister_shot.py by the harness. Main_MiSTer saves a PNG under
/media/fat/screenshots/<CORE>/ when Left Win + PrintScreen is pressed; this script presses
it on a temporary /dev/uinput keyboard (Shift added for the scaled HDMI capture).

  python3 qwen_mister_shot.py --serve
    stdin lines:  "shot" | "shot scaled" | "shot keep" | "quit"
    stdout lines: "READY" once, then per shot "OK\t<path>\t<core>\t<base64 png>" or "ERR\t<message>"

The keyboard is created once (Main_MiSTer needs ~1.5 s to notice a new input device), so a
shot costs well under a second. It only deletes the screenshot it just made, and only
unless "keep" is given. On EOF (the SSH session ended) the device is destroyed.
"""
import base64
import fcntl
import glob
import os
import struct
import sys
import time

UI_SET_EVBIT = 0x40045564
UI_SET_KEYBIT = 0x40045565
UI_DEV_SETUP = 0x405C5503
UI_DEV_CREATE = 0x5501
UI_DEV_DESTROY = 0x5502
EV_SYN, EV_KEY = 0, 1
KEY_SYSRQ, KEY_LEFTMETA, KEY_LEFTSHIFT = 99, 125, 42
SHOTS = "/media/fat/screenshots"


def _latest_png():
    files = glob.glob(SHOTS + "/*/*.png")
    return max(files, key=os.path.getmtime) if files else None


def _core():
    try:
        with open("/tmp/CORENAME") as f:
            return f.read().strip() or "?"
    except OSError:
        return "?"


class VirtualKeyboard:
    def __init__(self):
        self.fd = os.open("/dev/uinput", os.O_WRONLY | os.O_NONBLOCK)
        fcntl.ioctl(self.fd, UI_SET_EVBIT, EV_KEY)
        for key in (KEY_SYSRQ, KEY_LEFTMETA, KEY_LEFTSHIFT):
            fcntl.ioctl(self.fd, UI_SET_KEYBIT, key)
        setup = struct.pack("HHHH80sI", 3, 0x1D6B, 0x0104, 1, b"qwenematics-shot-kbd", 0)
        fcntl.ioctl(self.fd, UI_DEV_SETUP, setup)
        fcntl.ioctl(self.fd, UI_DEV_CREATE)
        time.sleep(1.5)

    def _emit(self, ev_type, code, value):
        os.write(self.fd, struct.pack("llHHi", 0, 0, ev_type, code, value))

    def key(self, code, value):
        self._emit(EV_KEY, code, value)
        self._emit(EV_SYN, 0, 0)

    def screenshot(self, scaled=False, timeout=4.0):
        before = _latest_png()
        before_mtime = os.path.getmtime(before) if before else 0.0
        mods = [KEY_LEFTSHIFT, KEY_LEFTMETA] if scaled else [KEY_LEFTMETA]
        for k in mods:
            self.key(k, 1)
            time.sleep(0.04)
        self.key(KEY_SYSRQ, 1)
        time.sleep(0.10)
        self.key(KEY_SYSRQ, 0)
        time.sleep(0.04)
        for k in reversed(mods):
            self.key(k, 0)
        deadline = time.time() + timeout
        while time.time() < deadline:
            time.sleep(0.1)
            newest = _latest_png()
            if newest and (newest != before or os.path.getmtime(newest) > before_mtime):
                size = -1
                while time.time() < deadline:          # wait until Main_MiSTer has finished writing it
                    time.sleep(0.1)
                    now = os.path.getsize(newest)
                    if now == size and now > 0:
                        return newest
                    size = now
                return newest
        raise TimeoutError("no new screenshot appeared under " + SHOTS)

    def close(self):
        time.sleep(0.2)
        fcntl.ioctl(self.fd, UI_DEV_DESTROY)
        os.close(self.fd)


def serve():
    kbd = VirtualKeyboard()
    out = sys.stdout
    out.write("READY\n")
    out.flush()
    try:
        for line in sys.stdin:
            words = line.split()
            if not words:
                continue
            if words[0] == "quit":
                break
            if words[0] != "shot":
                out.write("ERR\tunknown command\n")
                out.flush()
                continue
            try:
                path = kbd.screenshot(scaled="scaled" in words)
                with open(path, "rb") as f:
                    data = f.read()
                if "keep" not in words:
                    os.remove(path)        # only the file this shot created
                out.write("OK\t%s\t%s\t%s\n" % (path, _core(), base64.b64encode(data).decode("ascii")))
            except Exception as e:     # report and keep serving
                out.write("ERR\t%s: %s\n" % (type(e).__name__, str(e).replace("\n", " ")))
            out.flush()
    finally:
        kbd.close()


if __name__ == "__main__":
    if "--serve" in sys.argv:
        serve()
    else:
        k = VirtualKeyboard()
        try:
            print(k.screenshot(scaled="--scaled" in sys.argv))
        finally:
            k.close()
