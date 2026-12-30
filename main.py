import asyncio
import fcntl
import glob
import json
import math
import os
import pwd
import re
import select
import shutil
import socket
import ssl
import struct
import subprocess
import threading
import time
import urllib.request
import wave
import zipfile
import decky

SETTINGS_DIR = os.path.join(decky.DECKY_PLUGIN_SETTINGS_DIR)
PLUGIN_DIR = os.path.join(decky.DECKY_PLUGIN_DIR)
SETTINGS_FILE = os.path.join(SETTINGS_DIR, "settings.json")
FW_CACHE_FILE = os.path.join(SETTINGS_DIR, "fw_cache.json")
UPDATE_CACHE_FILE = os.path.join(SETTINGS_DIR, "update_cache.json")
CHIME_WAV_FILE = os.path.join(SETTINGS_DIR, "chime.wav")
VDS_SOCK = "/run/vdsd.sock"
GITHUB_REPO = "Snk-B/decky-vds-control"
PLUGIN_VERSION = "1.10.1"

_HID_POWER_CACHE = {"ts": 0.0, "data": {}}
_HID_POWER_TTL = 10.0

_SSL_CONTEXT = None


def _get_ssl_context():
    """Return an SSLContext using system CA bundle (fixes PyInstaller Decky v4 cert lookup)."""
    global _SSL_CONTEXT
    if _SSL_CONTEXT is not None:
        return _SSL_CONTEXT
    for ca_path in (
        "/etc/ssl/certs/ca-certificates.crt",
        "/etc/pki/tls/certs/ca-bundle.crt",
        "/etc/ssl/cert.pem",
    ):
        if os.path.isfile(ca_path):
            try:
                _SSL_CONTEXT = ssl.create_default_context(cafile=ca_path)
                return _SSL_CONTEXT
            except Exception:
                pass
    _SSL_CONTEXT = ssl.create_default_context()
    return _SSL_CONTEXT

_SETTINGS_LOCK = threading.Lock()
_LED_ANIM_LOCK = threading.Lock()
_TRIGGER_TEST_LOCK = threading.Lock()
_UPDATE_LOCK = threading.Lock()
_HW_INFO_CACHE = {"key": None, "data": {}}
_FW_LAST_FAIL_TS = 0.0
_UPDATE_LAST_FAIL_TS = 0.0
_LAST_SELF_KYTY_MTIME = 0.0
_FAST_HEADER_CACHE = []

DEFAULT_SETTINGS = {
    "show_in_header": True,
    "show_percentage": True,
    "low_battery_notify": True,
    "new_controller_notify": True,
    "low_battery_led_flash": True,
    "color_theme": "traffic",          # "steam" | "traffic"
    "yellow_threshold": 50,
    "red_threshold": 20,
    "header_position": "before_bell",  # "before_bell" | "before_net" | "before_clock"
    "lightbar_color": "cyan",          # "cyan" | "ps5_blue" | "white" | "green" | "purple" | "red" | "off" | "steam_custom"
    "lightbar_brightness": 100,        # 0..100 (%) synced with Steam
    "lightbar_rgb": "0 210 185",       # "R G B" synced with Steam / preset
    "auto_switch_headphone": True,     # Auto-route audio to DualSense P2 when headset plugged in
    "sync_kyty_speaker": True,         # Sync DualSense speaker volume with KytyPS5-Native (if installed)
    "sync_kyty_lightbar": True,        # Sync DualSense lightbar brightness with KytyPS5-Native (if installed)
    "speaker_boost": False,            # Allow speaker volume/pre-gain above Sony PS5 spec
    "speaker_pre_gain": 2,             # 0..7 -> +0..+21 dB (+3 dB steps; Sony hid-playstation/Kyty exact = 2 / +6 dB)
    "headphone_boost": False,          # Allow P2 headphone PipeWire volume above Sony 100% (0 dB) spec
    "headphone_hw_gain": 127,          # 0..127 (USB rep[5]; Sony exact kInitialSetStateData = 0x7F / 127)
    "mic_boost": False,                # Allow microphone volume/HW gain above Sony PS5 spec
    "mic_hw_gain": 8,                  # 0..64 (USB rep[7]; Sony exact kOutputMicVolumeDefault = 0x08 / 8)
    "check_plugin_updates": True,      # Notify & allow 1-click self-update from GitHub Releases
}


def _resolve_desktop_user():
    """Dynamically resolve the logged-in desktop user & UID (Steam Deck, CachyOS, Bazzite, etc.)."""
    for candidate in (os.environ.get("DECKY_USER"), getattr(decky, "DECKY_USER", None)):
        if candidate and candidate != "root":
            try:
                pw = pwd.getpwnam(candidate)
                if pw.pw_uid >= 1000:
                    return pw.pw_name, pw.pw_uid
            except KeyError:
                pass

    # Scan /run/user/<uid> for active PipeWire/PulseAudio session
    best = None
    for d in sorted(glob.glob("/run/user/*")):
        base = os.path.basename(d)
        if not base.isdigit():
            continue
        uid = int(base)
        if uid < 1000:
            continue
        try:
            pw = pwd.getpwuid(uid)
        except KeyError:
            continue
        if os.path.exists(os.path.join(d, "pipewire-0")) or os.path.isdir(os.path.join(d, "pulse")):
            return pw.pw_name, uid
        if best is None:
            best = (pw.pw_name, uid)
    if best:
        return best
    return None, os.getuid()


def _get_user_audio_env(uid=None):
    env = os.environ.copy()
    if uid is None:
        _, uid = _resolve_desktop_user()
    runtime_dir = f"/run/user/{uid}"
    if os.path.isdir(runtime_dir):
        env["XDG_RUNTIME_DIR"] = runtime_dir
        env["PULSE_RUNTIME_PATH"] = os.path.join(runtime_dir, "pulse")
    elif "XDG_RUNTIME_DIR" not in env:
        env["XDG_RUNTIME_DIR"] = f"/run/user/{os.getuid()}"
    return env


def _run_as_audio_user(cmd, input_bytes=None, timeout=3):
    user, uid = _resolve_desktop_user()
    env = _get_user_audio_env(uid)
    if os.getuid() == 0 and user and shutil.which("runuser"):
        full_cmd = ["runuser", "-u", user, "--"] + cmd
        return subprocess.run(
            full_cmd,
            input=input_bytes,
            capture_output=True,
            timeout=timeout,
            env=env,
        )
    return subprocess.run(
        cmd,
        input=input_bytes,
        capture_output=True,
        timeout=timeout,
        env=env,
    )


def _vds_request(payload_dict, timeout=2.0):
    """Send a JSON-lines command directly to /run/vdsd.sock and return parsed JSON lines."""
    if not os.path.exists(VDS_SOCK):
        return None
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    s.settimeout(timeout)
    try:
        s.connect(VDS_SOCK)
        s.sendall((json.dumps(payload_dict) + "\n").encode("utf-8"))
        chunks = []
        while True:
            try:
                data = s.recv(8192)
                if not data:
                    break
                chunks.append(data)
                if data.endswith(b"\n"):
                    # Most vdsd commands return quickly; wait briefly for multi-line lists
                    s.settimeout(0.08)
            except socket.timeout:
                break
        raw = b"".join(chunks).decode("utf-8", errors="replace")
        out = []
        for line in raw.splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                out.append(json.loads(line))
            except Exception:
                pass
        return out
    except Exception as e:
        decky.logger.warning(f"VDS Control: socket error ({payload_dict.get('command')}): {e}")
        return None
    finally:
        try:
            s.close()
        except Exception:
            pass


def _read_text(path):
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as f:
            return f.read().strip()
    except OSError:
        return ""


def _mac_variants(mac):
    m = str(mac or "").strip().lower()
    if not m:
        return ()
    parts = m.split(":")
    if len(parts) == 6:
        try:
            alt_first = f"{(int(parts[0], 16) ^ 2):02x}"
            return (m, ":".join([alt_first] + parts[1:]))
        except ValueError:
            pass
    return (m,)


def _lookup_by_mac(mapping, mac):
    if not mapping:
        return None
    for key in _mac_variants(mac):
        if key in mapping:
            return mapping[key]
    return None


def _parse_dualsense_hid_power(status0, status1=None, raw_b32=None):
    """Decode DualSense input report status[0] following Linux hid-playstation.c."""
    s0 = int(status0) & 0xFF
    level_nibble = s0 & 0x0F
    state_nibble = (s0 >> 4) & 0x0F
    pct = min(level_nibble * 10 + 5, 100)

    if state_nibble == 0x0:
        power_state = "discharging"
        battery = pct
        charging = False
    elif state_nibble == 0x1:
        power_state = "charging"
        battery = pct
        charging = True
    elif state_nibble == 0x2:
        power_state = "full"
        battery = 100
        charging = True
    elif state_nibble == 0xA:
        power_state = "voltage_or_temp_fault"
        battery = None
        charging = False
    elif state_nibble == 0xB:
        power_state = "temp_error"
        battery = None
        charging = False
    elif state_nibble == 0xF:
        power_state = "charging_error"
        battery = None
        charging = False
    else:
        power_state = "unknown"
        battery = None
        charging = False

    s1 = (int(status1) & 0xFF) if status1 is not None else None
    hid_diag = f"0x{s0:02x} / 0x{s1:02x}" if s1 is not None else f"0x{s0:02x}"
    return {
        "battery": battery,
        "charging": charging,
        "power_state": power_state,
        "level_raw": level_nibble,
        "status0": s0,
        "status1": s1,
        "raw_b32": (int(raw_b32) & 0xFF) if raw_b32 is not None else None,
        "hid_diag": hid_diag,
    }


def _read_dualsense_hid_power(force=False):
    """Non-blocking read of DualSense HID input report 0x01 (USB) or 0x31 (BT) for exact power state."""
    now = time.monotonic()
    if not force and _HID_POWER_CACHE["data"] and (now - _HID_POWER_CACHE["ts"]) < _HID_POWER_TTL:
        return _HID_POWER_CACHE["data"]

    candidates = []
    for h in sorted(glob.glob("/sys/class/hidraw/hidraw*")):
        uevent = _read_text(os.path.join(h, "device", "uevent"))
        upper = uevent.upper()
        if "054C" not in upper or ("0CE6" not in upper and "0DF2" not in upper):
            continue
        uniq = ""
        for line in uevent.splitlines():
            if line.startswith("HID_UNIQ="):
                uniq = line.split("=", 1)[1].strip().lower()
                break
        real = os.path.realpath(os.path.join(h, "device"))
        is_usb = ("vhci_hcd" in real) or ("/usb" in real)
        candidates.append((0 if is_usb else 1, os.path.basename(h), uniq))

    candidates.sort()
    found = {}
    seen_macs = set()
    unique_pads = 0

    for _, name, uniq in candidates:
        if uniq and uniq in seen_macs:
            continue
        dev = "/dev/" + name
        parsed = None
        try:
            fd = os.open(dev, os.O_RDONLY | os.O_NONBLOCK)
            try:
                deadline = time.monotonic() + 0.04
                for _ in range(3):
                    rem = deadline - time.monotonic()
                    if rem <= 0:
                        break
                    r, _, _ = select.select([fd], [], [], min(0.03, rem))
                    if not r:
                        break
                    data = os.read(fd, 128)
                    if not data:
                        break
                    if data[0] == 0x01 and len(data) >= 56:
                        parsed = _parse_dualsense_hid_power(data[53], data[54], data[32])
                        break
                    if data[0] == 0x31 and len(data) >= 57:
                        parsed = _parse_dualsense_hid_power(data[54], data[55], data[33])
                        break
            finally:
                os.close(fd)
        except OSError:
            continue

        if parsed is None:
            continue
        unique_pads += 1
        if uniq:
            for key in _mac_variants(uniq):
                found[key] = parsed
                seen_macs.add(key)
        if "_default" not in found:
            found["_default"] = parsed

    if unique_pads > 1:
        found.pop("_default", None)

    _HID_POWER_CACHE["ts"] = time.monotonic()
    _HID_POWER_CACHE["data"] = found
    return found


def _read_sysfs_batteries():
    found = {}
    for d in sorted(glob.glob("/sys/class/power_supply/ps-controller-battery-*")):
        mac = os.path.basename(d).replace("ps-controller-battery-", "").lower()
        cap_raw = _read_text(os.path.join(d, "capacity"))
        status = _read_text(os.path.join(d, "status"))
        cap = int(cap_raw) if cap_raw.isdigit() else None
        st = status.strip().lower()
        if st == "discharging":
            power_state = "discharging"
            charging = False
            battery = cap if (cap is not None and cap > 0) else None
        elif st == "charging":
            power_state = "charging"
            charging = True
            battery = cap if (cap is not None and cap > 0) else None
        elif st == "full":
            power_state = "full"
            charging = True
            battery = 100
        elif st == "not charging":
            power_state = "charge_paused"
            charging = False
            battery = cap if (cap is not None and cap > 0) else None
        else:
            power_state = "unknown"
            charging = False
            battery = cap if (cap is not None and cap > 0) else None
        found[mac] = {
            "battery": battery,
            "charging": charging,
            "status": status,
            "power_state": power_state,
        }
    return found


def _resolve_controller_power(mac, vds_item, sysfs, hid_power, single_pad=False):
    """Resolve DualSense power state with priority: HID Report 0x01/0x31 > vdsd > hardened sysfs."""
    hid = _lookup_by_mac(hid_power, mac)
    if hid is None and single_pad and hid_power:
        hid = hid_power.get("_default")
    if hid is not None:
        return {
            "battery": hid["battery"],
            "charging": hid["charging"],
            "power_state": hid["power_state"],
            "hid_diag": hid["hid_diag"],
        }

    sf = _lookup_by_mac(sysfs, mac)
    if vds_item is not None:
        bat_raw = str(vds_item.get("battery", "")).strip()
        if bat_raw.isdigit() and int(bat_raw) > 0:
            bat = int(bat_raw)
            chg = bool(vds_item.get("charging", False))
            if chg and bat >= 100 and sf and sf.get("power_state") == "full":
                ps = "full"
            elif chg:
                ps = "charging"
            else:
                ps = "discharging"
            return {
                "battery": bat,
                "charging": chg,
                "power_state": ps,
                "hid_diag": "",
            }

    if sf is not None:
        return {
            "battery": sf["battery"],
            "charging": sf["charging"],
            "power_state": sf["power_state"],
            "hid_diag": "",
        }

    return {
        "battery": None,
        "charging": False,
        "power_state": "unknown",
        "hid_diag": "",
    }


def _get_dualsense_sink_info():
    try:
        proc = _run_as_audio_user(["/usr/bin/pactl", "list", "sinks"], timeout=2)
        if proc.returncode != 0:
            return None
        out = proc.stdout.decode("utf-8", errors="replace")
        blocks = out.split("Sink #")
        for blk in blocks[1:]:
            if "DualSense" not in blk:
                continue
            m_name = re.search(r"Name:\s*(\S+)", blk)
            if not m_name:
                continue
            sink_name = m_name.group(1)
            m_serial = re.search(r'object\.serial\s*=\s*"(\d+)"', blk)
            sink_serial = m_serial.group(1) if m_serial else ""
            m_fl = re.search(r"front-left:\s*\d+\s*/\s*(\d+)%", blk)
            m_rl = re.search(r"rear-left:\s*\d+\s*/\s*(\d+)%", blk)
            speaker_vol = int(m_fl.group(1)) if m_fl else 100
            haptics_vol = int(m_rl.group(1)) if m_rl else 90
            # Check default sink & mic source status
            def_proc = _run_as_audio_user(["/usr/bin/pactl", "get-default-sink"], timeout=2)
            default_sink = def_proc.stdout.decode("utf-8", errors="replace").strip() if def_proc.returncode == 0 else ""
            mic_source = ""
            mic_muted = False
            mic_vol = 100
            src_proc = _run_as_audio_user(["/usr/bin/pactl", "list", "sources"], timeout=2)
            if src_proc.returncode == 0:
                for sblk in src_proc.stdout.decode("utf-8", errors="replace").split("Source #")[1:]:
                    if "DualSense" in sblk and ".monitor" not in sblk:
                        ms = re.search(r"Name:\s*(\S+)", sblk)
                        mm = re.search(r"Mute:\s*(yes|no)", sblk)
                        mv = re.search(r"Volume:[^\n]*?/\s*(\d+)%", sblk)
                        if ms:
                            mic_source = ms.group(1)
                            mic_muted = (mm.group(1) == "yes") if mm else False
                            mic_vol = int(mv.group(1)) if mv else 100
                            break
            return {
                "sink": sink_name,
                "serial": sink_serial,
                "speaker_vol": speaker_vol,
                "haptics_vol": haptics_vol,
                "headphone_default": (default_sink == sink_name),
                "mic_source": mic_source,
                "mic_enabled": (not mic_muted),
                "mic_vol": mic_vol,
            }
    except Exception as e:
        decky.logger.warning(f"VDS Control: pactl read error: {e}")
    return None


def _generate_chime_pcm_4ch():
    """Generate a pleasant PS5-style bell chime (135ms, 48kHz, s16le, 4ch: front L/R only, rear haptics = 0)."""
    rate = 48000
    dur = 0.135
    n = int(rate * dur)
    buf = bytearray(n * 8)  # 4 channels * 2 bytes
    pack_into = struct.pack_into
    for i in range(n):
        t = i / rate
        # Fast attack (4ms), smooth exponential decay
        env = min(1.0, t / 0.004) * math.exp(-t * 24.0)
        # Soft harmonic bell: A5 (880Hz) + E6 (1318.5Hz)
        sample = env * (0.65 * math.sin(2.0 * math.pi * 880.0 * t) + 0.35 * math.sin(2.0 * math.pi * 1318.5 * t))
        val = max(-32767, min(32767, int(sample * 15000)))
        pack_into("<hhhh", buf, i * 8, val, val, 0, 0)
    return bytes(buf)


_CHIME_PCM_CACHE = None


def _enable_dualsense_internal_speaker():
    """Send USB HID output report 0x02 to route audio to DualSense internal speaker (headset-safe)."""
    if os.path.exists(VDS_SOCK):
        items = _vds_request({"command": "list"}, timeout=0.6)
        if items and any(it.get("connected") and it.get("headset") for it in items):
            return
    dev = _find_dualsense_usb_hidraw()
    if not dev:
        return
    try:
        fd = os.open(dev, os.O_WRONLY)
        try:
            rep = bytearray(48)
            rep[0] = 0x02
            # DualSense USB Output Report 0x02 (offsets match Linux hid-playstation / KytyPS5-Native):
            # rep[1] (valid_flag0): 0x20 = speaker_volume valid, 0x80 = audio_flags valid
            # rep[2] (valid_flag1): 0x80 = audio_flags2 (preamp) valid
            rep[1] = 0x20 | 0x80
            rep[2] = 0x80
            rep[6] = 0x64  # speaker volume (0..0x64)
            rep[8] = 0x30  # audio_flags: right channel to internal speaker, headphones muted
            cfg = _read_settings_snapshot()
            max_pre = 7 if cfg.get("speaker_boost", False) else 2
            sp_pre = max(0, min(max_pre, int(cfg.get("speaker_pre_gain", 2))))
            rep[38] = sp_pre  # audio_flags2: speaker preamp (+0..+21 dB; default +6 dB)
            os.write(fd, bytes(rep))
        finally:
            os.close(fd)
    except OSError:
        pass


def _apply_dualsense_hw_gains_sync(speaker_pre_gain=None, headphone_hw_gain=None, mic_hw_gain=None):
    """Apply real DualSense DSP hardware audio gains via USB Output Report 0x02 without touching routing."""
    cfg = _read_settings_snapshot()
    max_pre = 7 if cfg.get("speaker_boost", False) else 2
    max_hp = 127
    max_mic = 64 if cfg.get("mic_boost", False) else 8

    sp_pre = max(0, min(max_pre, int(cfg.get("speaker_pre_gain", 2) if speaker_pre_gain is None else speaker_pre_gain)))
    hp_hw = max(0, min(max_hp, int(cfg.get("headphone_hw_gain", 127) if headphone_hw_gain is None else headphone_hw_gain)))
    mic_hw = max(0, min(max_mic, int(cfg.get("mic_hw_gain", 8) if mic_hw_gain is None else mic_hw_gain)))

    dev = _find_dualsense_usb_hidraw()
    if not dev:
        return {"ok": False, "error": "DualSense USB hidraw nao encontrado"}
    try:
        fd = os.open(dev, os.O_WRONLY)
        try:
            rep = bytearray(48)
            rep[0] = 0x02
            # CRITICAL: only set 0x10 (headphone vol) + 0x40 (mic vol) on valid_flag0,
            # and 0x80 (audio_control2 / speaker_comp_pre_gain) on valid_flag1.
            # Do NOT set 0x20 (speaker_vol) or 0x80 (audio_control) here so vds-mango
            # never overrides automatic P2 headphone / internal speaker output routing!
            rep[1] = 0x10 | 0x40
            rep[2] = 0x80
            rep[5] = hp_hw
            rep[7] = mic_hw
            rep[38] = sp_pre
            os.write(fd, bytes(rep))
        finally:
            os.close(fd)
        return {
            "ok": True,
            "speaker_pre_gain": sp_pre,
            "headphone_hw_gain": hp_hw,
            "mic_hw_gain": mic_hw,
        }
    except OSError as e:
        return {"ok": False, "error": str(e)}


def _play_speaker_chime_sync(sink_name=None, sink_serial=""):
    global _CHIME_PCM_CACHE
    serial = sink_serial or ""
    if not sink_name or not serial:
        info = _get_dualsense_sink_info()
        if not info:
            return False
        sink_name = info["sink"]
        serial = info.get("serial", "")
    if not serial:
        return False
    if _CHIME_PCM_CACHE is None:
        _CHIME_PCM_CACHE = _generate_chime_pcm_4ch()
    wav_path = CHIME_WAV_FILE
    try:
        if not os.path.exists(wav_path):
            os.makedirs(SETTINGS_DIR, exist_ok=True)
            tmp_wav = wav_path + ".tmp"
            with wave.open(tmp_wav, "wb") as wf:
                wf.setnchannels(4)
                wf.setsampwidth(2)
                wf.setframerate(48000)
                wf.writeframes(_CHIME_PCM_CACHE)
            os.chmod(tmp_wav, 0o644)
            os.replace(tmp_wav, wav_path)
        _enable_dualsense_internal_speaker()
        proc = _run_as_audio_user(
            [
                "/usr/bin/pw-play",
                "--target", serial,
                "-P", "node.dont-reconnect=true",
                wav_path,
            ],
            timeout=2,
        )
        return proc.returncode == 0
    except Exception as e:
        decky.logger.warning(f"VDS Control: chime error: {e}")
        return False


def _find_dualsense_led_paths():
    """Find DualSense RGB indicator sysfs LED directories (prefer vhci_hcd USB virtual)."""
    usb_leds = []
    bt_leds = []
    for d in sorted(glob.glob("/sys/class/leds/*:rgb:indicator")):
        real = os.path.realpath(d)
        if "054C:0CE6" not in real.upper() and "054C:0DF2" not in real.upper():
            continue
        if "vhci_hcd" in real or "/usb" in real:
            usb_leds.append(d)
        else:
            bt_leds.append(d)
    return usb_leds if usb_leds else bt_leds


def _set_led_rgb(led_dir, r, g, b, brightness=255):
    try:
        with open(os.path.join(led_dir, "multi_intensity"), "w", encoding="utf-8") as f:
            f.write(f"{int(r)} {int(g)} {int(b)}")
        with open(os.path.join(led_dir, "brightness"), "w", encoding="utf-8") as f:
            f.write(str(int(brightness)))
    except OSError:
        pass


LIGHTBAR_PRESETS = {
    "cyan": ("0 210 185", 100),
    "ps5_blue": ("0 60 255", 100),
    "white": ("200 220 255", 100),
    "green": ("0 220 80", 100),
    "purple": ("150 30 255", 100),
    "red": ("255 20 20", 100),
    "off": ("0 0 0", 0),
}


def _detect_dualsense_hw_info():
    """Read DualSense hardware revision (BDM-010..050) and model from HID feature report 0x20 (cached by hidraw topology)."""
    hidraws = sorted(glob.glob("/sys/class/hidraw/hidraw*"))
    topo_key = tuple(
        (os.path.basename(p), _read_text(os.path.join(p, "device", "uevent")))
        for p in hidraws
    )
    if _HW_INFO_CACHE["key"] == topo_key:
        return _HW_INFO_CACHE["data"]

    rev_map = {
        0x03: "BDM-010",
        0x04: "BDM-020",
        0x05: "BDM-030",
        0x06: "BDM-040",
        0x11: "BDM-050",
    }
    info = {}
    HIDIOCGFEATURE_64 = (3 << 30) | (64 << 16) | (ord("H") << 8) | 0x07
    for name, uevent in topo_key:
        upper = uevent.upper()
        if "054C" not in upper:
            continue
        is_edge = "0DF2" in upper
        is_ds = "0CE6" in upper
        if not (is_ds or is_edge):
            continue
        uniq = ""
        for line in uevent.splitlines():
            if line.startswith("HID_UNIQ="):
                uniq = line.split("=", 1)[1].strip().lower()
                break
        model = "DualSense Edge" if is_edge else "DualSense"
        hw_rev = ""
        dev = "/dev/" + name
        try:
            fd = os.open(dev, os.O_RDWR | os.O_NONBLOCK)
            try:
                buf = bytearray(64)
                buf[0] = 0x20
                fcntl.ioctl(fd, HIDIOCGFEATURE_64, buf)
                hw_ver = struct.unpack_from("<I", buf, 24)[0]
                rev_byte = (hw_ver >> 8) & 0xFF
                hw_rev = rev_map.get(rev_byte, "")
            finally:
                os.close(fd)
        except OSError:
            pass
        entry = {"model": model, "hw_rev": hw_rev}
        if uniq:
            info[uniq] = entry
            parts = uniq.split(":")
            if len(parts) == 6:
                try:
                    alt_first = f"{(int(parts[0], 16) ^ 2):02x}"
                    info[":".join([alt_first] + parts[1:])] = entry
                except ValueError:
                    pass
        if "_default" not in info:
            info["_default"] = entry
    _HW_INFO_CACHE["key"] = topo_key
    _HW_INFO_CACHE["data"] = info
    return info


def _sanitize_rgb_str(rgb_str):
    parts = str(rgb_str or "0 210 185").strip().split()
    if len(parts) != 3:
        return "0 210 185"
    vals = []
    for p in parts:
        try:
            vals.append(str(max(0, min(255, int(round(float(p)))))))
        except ValueError:
            return "0 210 185"
    return " ".join(vals)


def _apply_lightbar_raw_sync(rgb_str="0 210 185", brightness_pct=100, sync_kyty=False):
    pct = max(0, min(100, int(round(brightness_pct))))
    br = str(int(round(pct * 255 / 100)))
    rgb = _sanitize_rgb_str(rgb_str) if pct > 0 else "0 0 0"
    leds = _find_dualsense_led_paths()
    for d in leds:
        try:
            with open(os.path.join(d, "multi_intensity"), "w", encoding="utf-8") as f:
                f.write(rgb)
            with open(os.path.join(d, "brightness"), "w", encoding="utf-8") as f:
                f.write(br)
        except OSError:
            pass
    kyty_res = None
    if sync_kyty and pct > 0:
        installed, _ = _get_kyty_profile_path()
        if installed:
            kyty_res = _set_kyty_light_brightness_sync(max(10, pct))
    return {"ok": True, "rgb": rgb, "brightness": pct, "kyty": kyty_res}


def _apply_lightbar_preset_sync(preset_name="cyan", brightness_pct=None, sync_kyty=False):
    saved = _get_saved_lightbar_state()
    if preset_name == "off":
        return _apply_lightbar_raw_sync("0 0 0", 0, sync_kyty=False)
    if preset_name == "steam_custom":
        rgb = saved["rgb"]
    else:
        rgb, _ = LIGHTBAR_PRESETS.get(preset_name, LIGHTBAR_PRESETS["cyan"])
    pct = saved["brightness"] if brightness_pct is None else brightness_pct
    return _apply_lightbar_raw_sync(rgb, pct, sync_kyty=sync_kyty)


def _get_saved_lightbar_state():
    try:
        if os.path.exists(SETTINGS_FILE):
            with open(SETTINGS_FILE, "r", encoding="utf-8") as f:
                data = json.load(f)
            return {
                "preset": str(data.get("lightbar_color", "cyan")),
                "brightness": max(0, min(100, int(data.get("lightbar_brightness", 100)))),
                "rgb": str(data.get("lightbar_rgb", "0 210 185")),
            }
    except Exception:
        pass
    return {"preset": "cyan", "brightness": 100, "rgb": "0 210 185"}


def _restore_leds(saved):
    st = _get_saved_lightbar_state()
    if saved and st["preset"] != "off":
        restored_any = False
        for d, old_rgb, old_br in saved:
            br_str = str(old_br or "").strip()
            rgb_str = str(old_rgb or "").strip()
            if br_str.isdigit() and int(br_str) > 0 and rgb_str:
                clean_rgb = _sanitize_rgb_str(rgb_str)
                # Ignore "0 0 0" (common when KytyPS5-Native drives the LED via SDL hidraw)
                if not any(int(x) > 0 for x in clean_rgb.split()):
                    continue
                try:
                    with open(os.path.join(d, "multi_intensity"), "w", encoding="utf-8") as f:
                        f.write(clean_rgb)
                    with open(os.path.join(d, "brightness"), "w", encoding="utf-8") as f:
                        f.write(br_str)
                    restored_any = True
                except OSError:
                    pass
        if restored_any:
            return
    if st["preset"] == "off":
        _apply_lightbar_raw_sync("0 0 0", 0, sync_kyty=False)
    elif st["preset"] == "steam_custom":
        _apply_lightbar_raw_sync(st["rgb"], st["brightness"], sync_kyty=False)
    else:
        rgb, _ = LIGHTBAR_PRESETS.get(st["preset"], LIGHTBAR_PRESETS["cyan"])
        _apply_lightbar_raw_sync(rgb, st["brightness"], sync_kyty=False)

def _test_lightbar_sync():
    """Smooth breathing glow through PS5 colors (30 FPS fade-in / fade-out)."""
    if not _LED_ANIM_LOCK.acquire(blocking=False):
        return {"ok": True, "busy": True}
    try:
        leds = _find_dualsense_led_paths()
        if not leds:
            return {"ok": False, "error": "Lightbar LED not found"}
        saved = [(d, _read_text(os.path.join(d, "multi_intensity")), _read_text(os.path.join(d, "brightness"))) for d in leds]
        try:
            colors = [(0, 120, 255), (0, 230, 100), (255, 190, 0), (255, 30, 30)]
            steps = 20
            for r, g, b in colors:
                for i in range(steps + 1):
                    phase = (1.0 - math.cos(2.0 * math.pi * (i / steps))) / 2.0
                    br = int(round(phase * 255))
                    for d in leds:
                        _set_led_rgb(d, r, g, b, br)
                    time.sleep(0.032)
        finally:
            _restore_leds(saved)
        return {"ok": True}
    finally:
        _LED_ANIM_LOCK.release()


def _flash_low_battery_led_sync():
    """Smooth red breathing glow (3 slow fade-in / fade-out pulses) for low battery alert."""
    if not _LED_ANIM_LOCK.acquire(blocking=False):
        return {"ok": True, "busy": True}
    try:
        leds = _find_dualsense_led_paths()
        if not leds:
            return {"ok": False}
        saved = [(d, _read_text(os.path.join(d, "multi_intensity")), _read_text(os.path.join(d, "brightness"))) for d in leds]
        try:
            steps = 28
            for _ in range(3):
                for i in range(steps + 1):
                    phase = (1.0 - math.cos(2.0 * math.pi * (i / steps))) / 2.0
                    br = int(round(phase * 255))
                    for d in leds:
                        _set_led_rgb(d, 255, 10, 10, br)
                    time.sleep(0.035)
        finally:
            _restore_leds(saved)
        return {"ok": True}
    finally:
        _LED_ANIM_LOCK.release()


def _set_mic_enabled_sync(enabled):
    info = _get_dualsense_sink_info()
    if not info or not info.get("mic_source"):
        return {"ok": False, "error": "Microfone do DualSense nao encontrado"}
    mute_val = "0" if enabled else "1"
    r = _run_as_audio_user(["/usr/bin/pactl", "set-source-mute", info["mic_source"], mute_val], timeout=2)
    return {"ok": r.returncode == 0, "mic_enabled": bool(enabled)}


def _set_mic_volume_sync(mic_vol):
    cfg = _read_settings_snapshot()
    max_mv = 150 if cfg.get("mic_boost", False) else 100
    mv = max(0, min(max_mv, int(mic_vol)))
    info = _get_dualsense_sink_info()
    if not info or not info.get("mic_source"):
        return {"ok": False, "error": "Microfone do DualSense nao encontrado"}
    r = _run_as_audio_user(["/usr/bin/pactl", "set-source-volume", info["mic_source"], f"{mv}%"], timeout=2)
    return {"ok": r.returncode == 0, "mic_vol": mv}


def _move_streams_to_sink(target_sink, to_dualsense=False):
    """Move active PipeWire sink-inputs to target_sink (keeping 4ch DualSense HD-Haptics streams on controller)."""
    proc = _run_as_audio_user(["/usr/bin/pactl", "list", "short", "sink-inputs"], timeout=2)
    if proc.returncode != 0:
        return
    for line in proc.stdout.decode("utf-8", errors="replace").splitlines():
        parts = line.split("\t")
        if len(parts) < 2 or not parts[0].isdigit():
            continue
        # Never move 4ch DualSense HD-Haptics/speaker stream to TV/HDMI
        if not to_dualsense and "4ch" in line:
            continue
        _run_as_audio_user(["/usr/bin/pactl", "move-sink-input", parts[0], target_sink], timeout=2)


def _set_headphone_default_sync(enabled):
    info = _get_dualsense_sink_info()
    if enabled:
        if not info:
            return {"ok": False, "error": "DualSense sink nao encontrado"}
        r = _run_as_audio_user(["/usr/bin/pactl", "set-default-sink", info["sink"]], timeout=2)
        if r.returncode == 0:
            _move_streams_to_sink(info["sink"], to_dualsense=True)
        return {"ok": r.returncode == 0, "headphone_default": True}
    # Switch back to non-DualSense (prefer HDMI/ALSA over auto_null)
    proc = _run_as_audio_user(["/usr/bin/pactl", "list", "short", "sinks"], timeout=2)
    if proc.returncode == 0:
        fallback = None
        for line in proc.stdout.decode("utf-8", errors="replace").splitlines():
            parts = line.split("\t")
            if len(parts) < 2 or "DualSense" in parts[1]:
                continue
            name = parts[1]
            if "auto_null" not in name and ("hdmi" in name.lower() or "alsa_output" in name.lower()):
                r = _run_as_audio_user(["/usr/bin/pactl", "set-default-sink", name], timeout=2)
                if r.returncode == 0:
                    _move_streams_to_sink(name, to_dualsense=False)
                return {"ok": r.returncode == 0, "headphone_default": False}
            if fallback is None and "auto_null" not in name:
                fallback = name
        if fallback:
            r = _run_as_audio_user(["/usr/bin/pactl", "set-default-sink", fallback], timeout=2)
            if r.returncode == 0:
                _move_streams_to_sink(fallback, to_dualsense=False)
            return {"ok": r.returncode == 0, "headphone_default": False}
    return {"ok": False, "error": "Saida HDMI nao encontrada"}


def _find_dualsense_usb_hidraw():
    for h in sorted(glob.glob("/sys/class/hidraw/hidraw*")):
        uev = _read_text(os.path.join(h, "device", "uevent")).upper()
        if "0003:0000054C:00000CE6" in uev or "0003:0000054C:00000DF2" in uev:
            return "/dev/" + os.path.basename(h)
    return None


def _test_adaptive_triggers_sync():
    if not _TRIGGER_TEST_LOCK.acquire(blocking=False):
        return {"ok": True, "busy": True}
    try:
        dev = _find_dualsense_usb_hidraw()
        if not dev:
            return {"ok": False, "error": "DualSense USB hidraw nao encontrado"}
        try:
            fd = os.open(dev, os.O_WRONLY)
            try:
                # USB Output Report 0x02 (48 bytes): Weapon/click resistance on R2 & L2
                rep = bytearray(48)
                rep[0] = 0x02
                rep[1] = 0x0C  # valid_flag0: R2 (0x04) + L2 (0x08)
                # R2 trigger effect (offset 11): Weapon mode (0x02), start=0x22, end=0x66, force=0xFF
                rep[11] = 0x02
                rep[12] = 0x22
                rep[13] = 0x66
                rep[14] = 0xFF
                # L2 trigger effect (offset 22): Weapon mode (0x02)
                rep[22] = 0x02
                rep[23] = 0x22
                rep[24] = 0x66
                rep[25] = 0xFF
                os.write(fd, bytes(rep))
                time.sleep(3.5)
                # Reset triggers to Off (0x05)
                off_rep = bytearray(48)
                off_rep[0] = 0x02
                off_rep[1] = 0x0C
                off_rep[11] = 0x05
                off_rep[22] = 0x05
                os.write(fd, bytes(off_rep))
            finally:
                os.close(fd)
            return {"ok": True}
        except Exception as e:
            decky.logger.warning(f"VDS Control: trigger test error: {e}")
            return {"ok": False, "error": str(e)}
    finally:
        _TRIGGER_TEST_LOCK.release()


def _get_desktop_user_home():
    user, uid = _resolve_desktop_user()
    if user:
        try:
            pw = pwd.getpwnam(user)
            return pw.pw_dir, pw.pw_uid, pw.pw_gid
        except KeyError:
            pass
    return os.path.expanduser("~"), os.getuid(), os.getgid()


def _get_kyty_profile_path():
    """Return (installed, profile_path) for KytyPS5-Native DualSense profile."""
    home, _, _ = _get_desktop_user_home()
    cfg_dir = os.path.join(home, ".config", "KytyPS5-Native")
    installed = (
        os.path.isdir(cfg_dir)
        or os.path.exists("/usr/bin/kytyps5-run")
        or os.path.exists("/usr/lib/kytyps5-native")
    )
    return installed, os.path.join(cfg_dir, "controllers", "dualsense")


def _get_kyty_profile_mtime():
    """Lightweight stat-only check of KytyPS5-Native controllers/dualsense mtime (zero file I/O)."""
    installed, profile_path = _get_kyty_profile_path()
    if not installed:
        return False, 0.0
    try:
        return True, os.path.getmtime(profile_path) if os.path.exists(profile_path) else 0.0
    except OSError:
        return True, 0.0


def _is_kyty_game_running():
    """Pure-Python /proc scan checking if kyty_emulator is currently running."""
    for entry in glob.glob("/proc/[0-9]*/comm"):
        try:
            with open(entry, "r", encoding="utf-8", errors="ignore") as f:
                if f.read().strip() == "kyty_emulator":
                    return True
        except OSError:
            continue
    return False


def _get_kyty_speaker_info_sync():
    """Detect KytyPS5-Native and read DualSense speaker_volume (0-200) and light_brightness (10-100)."""
    installed, profile_path = _get_kyty_profile_path()
    if not installed:
        return {
            "installed": False,
            "speaker_vol": 100,
            "light_brightness": 100,
            "has_light_brightness": False,
            "mtime": 0.0,
        }

    global_vol = None
    title_vol = None
    global_light = None
    title_light = None
    mtime = 0.0
    try:
        if os.path.exists(profile_path):
            mtime = os.path.getmtime(profile_path)
            with open(profile_path, "r", encoding="utf-8", errors="replace") as f:
                for line in f:
                    s = line.strip()
                    if not s or s.startswith("#"):
                        continue
                    m = re.match(r"^(?:([A-Za-z0-9_-]+)\.)?speaker_volume\s*=\s*(\d+)$", s)
                    if m:
                        v = max(0, min(200, int(m.group(2))))
                        if m.group(1) is None:
                            global_vol = v
                        elif title_vol is None:
                            title_vol = v
                        continue
                    ml = re.match(r"^(?:([A-Za-z0-9_-]+)\.)?light_brightness\s*=\s*(\d+)$", s)
                    if ml:
                        lv = max(10, min(100, int(ml.group(2))))
                        if ml.group(1) is None:
                            global_light = lv
                        elif title_light is None:
                            title_light = lv
    except Exception as e:
        decky.logger.warning(f"VDS Control: kyty profile read error: {e}")

    vol = global_vol if global_vol is not None else (title_vol if title_vol is not None else 100)
    has_light = (global_light is not None) or (title_light is not None)
    light_br = global_light if global_light is not None else (title_light if title_light is not None else 100)
    return {
        "installed": True,
        "speaker_vol": vol,
        "light_brightness": light_br,
        "has_light_brightness": has_light,
        "mtime": mtime,
    }


def _set_kyty_profile_key_sync(key_name, val, min_v, max_v):
    """Atomically update global and per-title <key_name> entries in KytyPS5-Native controllers/dualsense."""
    global _LAST_SELF_KYTY_MTIME
    home, uid, gid = _get_desktop_user_home()
    ctrl_dir = os.path.join(home, ".config", "KytyPS5-Native", "controllers")
    profile_path = os.path.join(ctrl_dir, "dualsense")
    v = max(min_v, min(max_v, int(round(val))))
    pat = re.compile(rf"^(?:[A-Za-z0-9_-]+\.)?{re.escape(key_name)}\s*=")
    try:
        os.makedirs(ctrl_dir, exist_ok=True)
        lines = []
        if os.path.exists(profile_path):
            with open(profile_path, "r", encoding="utf-8", errors="replace") as f:
                lines = f.read().splitlines()
        updated = False
        new_lines = []
        for line in lines:
            s = line.strip()
            if s and not s.startswith("#") and pat.match(s):
                key = s.split("=", 1)[0].strip()
                new_lines.append(f"{key}={v}")
                updated = True
            else:
                new_lines.append(line)
        if not updated:
            if not new_lines:
                new_lines.append("# KytyPS5-Native controller profile for DualSense controllers")
            new_lines.append(f"{key_name}={v}")

        tmp_path = profile_path + ".tmp"
        with open(tmp_path, "w", encoding="utf-8") as f:
            f.write("\n".join(new_lines) + "\n")
        if os.getuid() == 0 and uid >= 1000:
            try:
                os.chown(ctrl_dir, uid, gid)
                os.chown(tmp_path, uid, gid)
            except OSError:
                pass
        os.replace(tmp_path, profile_path)
        new_mtime = os.path.getmtime(profile_path)
        _LAST_SELF_KYTY_MTIME = new_mtime
        return {"ok": True, key_name: v, "mtime": new_mtime}
    except Exception as e:
        decky.logger.warning(f"VDS Control: kyty profile write error ({key_name}): {e}")
        return {"ok": False, "error": str(e)}


def _set_kyty_speaker_vol_sync(vol):
    """Update speaker_volume (0-200) in KytyPS5-Native controllers/dualsense atomically."""
    return _set_kyty_profile_key_sync("speaker_volume", vol, 0, 200)


def _set_kyty_light_brightness_sync(pct):
    """Update light_brightness (10-100) in KytyPS5-Native controllers/dualsense atomically."""
    return _set_kyty_profile_key_sync("light_brightness", max(10, min(100, int(round(pct)))), 10, 100)


def _update_saved_lightbar_brightness_sync(pct):
    """Persist lightbar_brightness into settings.json atomically under _SETTINGS_LOCK."""
    v = max(0, min(100, int(round(pct))))
    with _SETTINGS_LOCK:
        os.makedirs(SETTINGS_DIR, exist_ok=True)
        merged = dict(DEFAULT_SETTINGS)
        if os.path.exists(SETTINGS_FILE):
            try:
                with open(SETTINGS_FILE, "r", encoding="utf-8") as f:
                    existing = json.load(f)
                for k in DEFAULT_SETTINGS:
                    if k in existing:
                        merged[k] = existing[k]
            except Exception:
                pass
        merged["lightbar_brightness"] = v
        if v > 0 and merged.get("lightbar_color") == "off":
            merged["lightbar_color"] = "cyan"
        tmp_path = SETTINGS_FILE + ".tmp"
        with open(tmp_path, "w", encoding="utf-8") as f:
            json.dump(merged, f, indent=2)
        os.replace(tmp_path, SETTINGS_FILE)
        return merged


def _map_speaker_to_kyty(sp):
    """Keep Kyty at nominal 100% (0 dB) within Sony's 0-100% range; apply extra boost only above 100%."""
    return 100 if sp <= 100 else min(200, 100 + (sp - 100) * 2)


def _map_kyty_to_speaker(kv, boost_enabled):
    if kv <= 100:
        return max(0, min(100, int(kv)))
    if boost_enabled:
        return min(150, 100 + int(round((kv - 100) / 2)))
    return 100


def _set_dualsense_volumes_sync(speaker_vol, haptics_vol, play_chime=False, sync_kyty=False):
    info = _get_dualsense_sink_info()
    if not info:
        return {"ok": False, "error": "DualSense audio sink not found"}
    headset_active = False
    if os.path.exists(VDS_SOCK):
        items = _vds_request({"command": "list"}, timeout=0.6)
        if items and any(it.get("connected") and it.get("headset") for it in items):
            headset_active = True
    cfg = _read_settings_snapshot()
    boost_flag = "headphone_boost" if headset_active else "speaker_boost"
    max_sp = 150 if cfg.get(boost_flag, False) else 100
    sp = max(0, min(max_sp, int(speaker_vol)))
    hp = max(0, min(100, int(haptics_vol)))
    try:
        _run_as_audio_user(["/usr/bin/pactl", "set-sink-mute", info["sink"], "0"], timeout=2)
        res = _run_as_audio_user(
            [
                "/usr/bin/pactl",
                "set-sink-volume",
                info["sink"],
                f"{sp}%",
                f"{sp}%",
                f"{hp}%",
                f"{hp}%",
            ],
            timeout=2,
        )
        kyty_res = None
        if sync_kyty and not headset_active:
            kyty_info = _get_kyty_speaker_info_sync()
            if kyty_info.get("installed"):
                kyty_vol = _map_speaker_to_kyty(sp)
                kyty_res = _set_kyty_speaker_vol_sync(kyty_vol)
        if res.returncode == 0 and play_chime and not headset_active and sp > 0:
            _play_speaker_chime_sync(info["sink"], info.get("serial", ""))
        return {"ok": res.returncode == 0, "speaker_vol": sp, "haptics_vol": hp, "headset": headset_active, "kyty": kyty_res}
    except Exception as e:
        return {"ok": False, "error": str(e)}


def _get_latest_sony_fw_sync():
    global _FW_LAST_FAIL_TS
    now = time.time()
    try:
        if os.path.exists(FW_CACHE_FILE):
            with open(FW_CACHE_FILE, "r", encoding="utf-8") as f:
                cache = json.load(f)
            if now - cache.get("ts", 0) < 86400 and cache.get("latest_fw"):
                return cache["latest_fw"]
    except Exception:
        pass

    # Back off for 1 hour if offline / Sony endpoint unreachable
    if _FW_LAST_FAIL_TS and (now - _FW_LAST_FAIL_TS) < 3600:
        return ""

    latest = ""
    try:
        req = urllib.request.Request(
            "https://fwupdater.dl.playstation.net/fwupdater/info/ds/fwinfo.xml",
            headers={"User-Agent": "VDS-Control-Decky/1.4.0"},
        )
        with urllib.request.urlopen(req, timeout=3, context=_get_ssl_context()) as resp:
            xml_txt = resp.read().decode("utf-8", errors="replace")
        m = re.search(r'version="[^"]*?(\d{4})"', xml_txt)
        if m:
            latest = m.group(1)
            os.makedirs(SETTINGS_DIR, exist_ok=True)
            tmp_fw = FW_CACHE_FILE + ".tmp"
            with open(tmp_fw, "w", encoding="utf-8") as f:
                json.dump({"ts": now, "latest_fw": latest}, f)
            os.replace(tmp_fw, FW_CACHE_FILE)
    except Exception:
        _FW_LAST_FAIL_TS = now
    return latest


def _parse_ver_tuple(v):
    nums = re.findall(r"\d+", str(v or ""))
    return tuple(int(n) for n in nums[:4]) if nums else (0,)


def _is_pacman_managed():
    if not shutil.which("pacman"):
        return False
    try:
        r = subprocess.run(["pacman", "-Q", "decky-vds-control"], capture_output=True, timeout=2)
        return r.returncode == 0
    except Exception:
        return False


def _check_plugin_update_sync(force=False):
    """Check GitHub latest release for VDS Control (cached 6h, 1h backoff on offline)."""
    global _UPDATE_LAST_FAIL_TS
    now = time.time()
    if not force:
        try:
            if os.path.exists(UPDATE_CACHE_FILE):
                with open(UPDATE_CACHE_FILE, "r", encoding="utf-8") as f:
                    cache = json.load(f)
                if now - cache.get("ts", 0) < 21600 and cache.get("latest"):
                    latest = str(cache["latest"])
                    return {
                        "current": PLUGIN_VERSION,
                        "latest": latest,
                        "available": _parse_ver_tuple(latest) > _parse_ver_tuple(PLUGIN_VERSION),
                        "download_url": str(cache.get("download_url", "")),
                        "pacman_managed": _is_pacman_managed(),
                    }
        except Exception:
            pass
        if _UPDATE_LAST_FAIL_TS and (now - _UPDATE_LAST_FAIL_TS) < 3600:
            return {"current": PLUGIN_VERSION, "latest": PLUGIN_VERSION, "available": False, "download_url": "", "pacman_managed": _is_pacman_managed()}

    try:
        req = urllib.request.Request(
            f"https://api.github.com/repos/{GITHUB_REPO}/releases/latest",
            headers={
                "User-Agent": f"VDS-Control-Decky/{PLUGIN_VERSION}",
                "Accept": "application/vnd.github+json",
            },
        )
        with urllib.request.urlopen(req, timeout=4, context=_get_ssl_context()) as resp:
            rel = json.loads(resp.read().decode("utf-8", errors="replace"))
        tag = str(rel.get("tag_name", "")).strip()
        latest = tag.lstrip("vV")
        dl_url = ""
        for asset in rel.get("assets", []):
            name = str(asset.get("name", ""))
            url = str(asset.get("browser_download_url", ""))
            if name == "VDS-Control.zip" or (name.startswith("VDS-Control-") and name.endswith(".zip")):
                dl_url = url
                if name == "VDS-Control.zip":
                    break
        if latest:
            os.makedirs(SETTINGS_DIR, exist_ok=True)
            tmp_f = UPDATE_CACHE_FILE + ".tmp"
            with open(tmp_f, "w", encoding="utf-8") as f:
                json.dump({"ts": now, "latest": latest, "download_url": dl_url}, f)
            os.replace(tmp_f, UPDATE_CACHE_FILE)
            return {
                "current": PLUGIN_VERSION,
                "latest": latest,
                "available": _parse_ver_tuple(latest) > _parse_ver_tuple(PLUGIN_VERSION),
                "download_url": dl_url,
                "pacman_managed": _is_pacman_managed(),
            }
    except Exception as e:
        _UPDATE_LAST_FAIL_TS = now
        decky.logger.warning(f"VDS Control: update check failed: {e}")

    return {"current": PLUGIN_VERSION, "latest": PLUGIN_VERSION, "available": False, "download_url": "", "pacman_managed": _is_pacman_managed()}


def _install_plugin_update_sync():
    """Download latest official VDS-Control ZIP from GitHub Releases, verify, apply, and restart plugin_loader."""
    if not _UPDATE_LOCK.acquire(blocking=False):
        return {"ok": False, "error": "Atualizacao ja em andamento"}
    try:
        info = _check_plugin_update_sync(force=True)
        if not info.get("available"):
            return {"ok": False, "error": f"Voce ja esta na versao mais recente (v{PLUGIN_VERSION})"}
        dl_url = info.get("download_url") or f"https://github.com/{GITHUB_REPO}/releases/latest/download/VDS-Control.zip"
        allowed_prefix = f"https://github.com/{GITHUB_REPO}/releases/"
        if not dl_url.startswith(allowed_prefix):
            return {"ok": False, "error": "URL de download nao autorizada"}

        os.makedirs(SETTINGS_DIR, exist_ok=True)
        zip_tmp = os.path.join(SETTINGS_DIR, "update.zip.tmp")
        extract_dir = os.path.join(SETTINGS_DIR, "update_extract_tmp")
        if os.path.exists(extract_dir):
            shutil.rmtree(extract_dir, ignore_errors=True)

        req = urllib.request.Request(dl_url, headers={"User-Agent": f"VDS-Control-Decky/{PLUGIN_VERSION}"})
        with urllib.request.urlopen(req, timeout=20, context=_get_ssl_context()) as resp:
            with open(zip_tmp, "wb") as f:
                shutil.copyfileobj(resp, f)

        with zipfile.ZipFile(zip_tmp, "r") as zf:
            # Guard against zip-slip path traversal
            for member in zf.namelist():
                norm = os.path.normpath(member)
                if norm.startswith("..") or os.path.isabs(norm):
                    raise ValueError("Invalid path inside update archive")
            zf.extractall(extract_dir)

        src_root = os.path.join(extract_dir, "VDS-Control")
        if not os.path.isdir(src_root):
            src_root = extract_dir

        for req_file in ("main.py", "plugin.json", "package.json", os.path.join("dist", "index.js")):
            if not os.path.isfile(os.path.join(src_root, req_file)):
                raise ValueError(f"Arquivo obrigatorio ausente no pacote: {req_file}")

        # Validate Python syntax before touching installed plugin
        chk = subprocess.run(["python3", "-m", "py_compile", os.path.join(src_root, "main.py")], capture_output=True, text=True, timeout=10)
        if chk.returncode != 0:
            raise ValueError(f"Falha de sintaxe no pacote baixado: {chk.stderr}")

        # Copy updated files atomically over PLUGIN_DIR
        os.makedirs(os.path.join(PLUGIN_DIR, "dist"), exist_ok=True)
        for rel in ("main.py", "plugin.json", "package.json", "README.md", "LICENSE", os.path.join("dist", "index.js")):
            s = os.path.join(src_root, rel)
            d = os.path.join(PLUGIN_DIR, rel)
            if os.path.isfile(s):
                tmp_d = d + ".new"
                shutil.copy2(s, tmp_d)
                os.replace(tmp_d, d)

        shutil.rmtree(extract_dir, ignore_errors=True)
        try:
            os.remove(zip_tmp)
        except OSError:
            pass

        # Restart plugin_loader.service slightly delayed so RPC response reaches UI cleanly
        subprocess.Popen(["sh", "-c", "sleep 1.2 && systemctl restart plugin_loader.service"], start_new_session=True)
        return {"ok": True, "version": info["latest"]}
    except Exception as e:
        decky.logger.error(f"VDS Control: self-update error: {e}")
        return {"ok": False, "error": str(e)}
    finally:
        _UPDATE_LOCK.release()


def _query_state_sync():
    vds_installed = bool(shutil.which("vdsd") or os.path.exists("/usr/bin/vdsd"))
    vds_running = os.path.exists(VDS_SOCK)

    controllers = []
    unregistered = []
    seen_macs = set()
    sysfs = _read_sysfs_batteries()
    hid_power = _read_dualsense_hid_power(force=True)
    audio = _get_dualsense_sink_info()
    latest_fw = _get_latest_sony_fw_sync()
    hw_info = _detect_dualsense_hw_info()

    if vds_running:
        items = _vds_request({"command": "list"}) or []
        connected_items = [it for it in items if it.get("connected")]
        single_vds = len(connected_items) == 1
        for item in connected_items:
            mac = str(item.get("address", "")).lower()
            pwr = _resolve_controller_power(mac, item, sysfs, hid_power, single_pad=single_vds)
            fw = str(item.get("firmware", "")).strip()
            fw_update = False
            if fw.isdigit() and latest_fw.isdigit():
                fw_update = int(latest_fw) > int(fw)
            hw = hw_info.get(mac) or hw_info.get("_default") or {}
            controllers.append({
                "address": mac,
                "name": hw.get("model") or "DualSense",
                "hw_rev": hw.get("hw_rev", ""),
                "path": item.get("path", ""),
                "battery": pwr["battery"],
                "charging": pwr["charging"],
                "power_state": pwr["power_state"],
                "hid_diag": pwr["hid_diag"],
                "firmware": fw,
                "latest_firmware": latest_fw,
                "firmware_update": fw_update,
                "mic_muted": bool(item.get("mic_muted", False)),
                "headset": bool(item.get("headset", False)),
                "haptics_strength": int(item["haptics_strength"]) if str(item.get("haptics_strength", "")).isdigit() else 80,
                "rumble_strength": int(item["rumble_strength"]) if str(item.get("rumble_strength", "")).isdigit() else 100,
                "audio_buffer": int(item["audio_buffer"]) if str(item.get("audio_buffer", "")).isdigit() else 64,
                "pad_click": str(item.get("pad_click", "strong") or "strong"),
                "source": "vds",
            })
            for key in _mac_variants(mac):
                seen_macs.add(key)

        targets = _vds_request({"command": "list-targets"}) or []
        for t in targets:
            if not t.get("registered") and t.get("online") and "dualsense" in str(t.get("name", "")).lower():
                unregistered.append({
                    "address": str(t.get("address", "")).lower(),
                    "name": str(t.get("name", "DualSense")),
                })

    remaining_sysfs = [mac for mac in sysfs if mac not in seen_macs]
    single_sysfs = len(remaining_sysfs) == 1 and not controllers
    for mac in remaining_sysfs:
        pwr = _resolve_controller_power(mac, None, sysfs, hid_power, single_pad=single_sysfs)
        hw = hw_info.get(mac) or hw_info.get("_default") or {}
        controllers.append({
            "address": mac,
            "name": hw.get("model") or "DualSense",
            "hw_rev": hw.get("hw_rev", ""),
            "path": "",
            "battery": pwr["battery"],
            "charging": pwr["charging"],
            "power_state": pwr["power_state"],
            "hid_diag": pwr["hid_diag"],
            "firmware": "",
            "latest_firmware": latest_fw,
            "firmware_update": False,
            "mic_muted": False,
            "headset": False,
            "haptics_strength": 80,
            "rumble_strength": 100,
            "audio_buffer": 64,
            "pad_click": "strong",
            "source": "sysfs",
        })
        for key in _mac_variants(mac):
            seen_macs.add(key)

    return {
        "vds_installed": vds_installed,
        "vds_running": vds_running,
        "controllers": controllers,
        "unregistered": unregistered,
        "audio": audio,
        "kyty": _get_kyty_speaker_info_sync(),
        "update": _check_plugin_update_sync(force=False),
    }


def _update_vds_controller_sync(address, haptics_strength, rumble_strength, audio_buffer, pad_click):
    if not re.fullmatch(r"[0-9a-f]{2}(:[0-9a-f]{2}){5}", str(address).lower()):
        return {"ok": False, "error": "Invalid MAC"}
    payload = {
        "command": "attach",
        "address": address.lower(),
        "ports": [],
        "profile": "",
        "haptics_strength": str(max(0, min(100, int(haptics_strength)))),
        "rumble_strength": str(max(0, min(100, int(rumble_strength)))),
        "audio_buffer": str(max(16, min(256, int(audio_buffer)))),
        "pad_click": str(pad_click or "strong"),
    }
    resp = _vds_request(payload)
    if resp and len(resp) > 0 and resp[0].get("OK"):
        return {"ok": True}
    return {"ok": False, "error": (resp[0].get("error") if resp else "vdsd unreachable")}


def _buzz_sync(address):
    if not re.fullmatch(r"[0-9a-f]{2}(:[0-9a-f]{2}){5}", str(address).lower()):
        return {"ok": False, "error": "Invalid MAC"}
    resp = _vds_request({"command": "buzz", "address": address.lower()})
    if resp and len(resp) > 0 and resp[0].get("OK"):
        return {"ok": True}
    return {"ok": False, "error": (resp[0].get("error") if resp else "vdsd unreachable")}


def _attach_sync(address):
    if not re.fullmatch(r"[0-9a-f]{2}(:[0-9a-f]{2}){5}", str(address).lower()):
        return {"ok": False, "error": "Invalid MAC"}
    resp = _vds_request({"command": "attach", "address": address.lower(), "ports": [], "profile": ""})
    if resp and len(resp) > 0 and resp[0].get("OK"):
        return {"ok": True}
    return {"ok": False, "error": (resp[0].get("error") if resp else "vdsd unreachable")}


def _detach_sync(address):
    if not re.fullmatch(r"[0-9a-f]{2}(:[0-9a-f]{2}){5}", str(address).lower()):
        return {"ok": False, "error": "Invalid MAC"}
    resp = _vds_request({"command": "detach", "address": address.lower()})
    if resp and len(resp) > 0 and resp[0].get("OK"):
        return {"ok": True}
    return {"ok": False, "error": (resp[0].get("error") if resp else "vdsd unreachable")}


def _install_or_start_vds_sync():
    """Installs vds-mango (on Arch/CachyOS) if missing, and enables/starts vdsd.service."""
    if not (shutil.which("vdsd") or os.path.exists("/usr/bin/vdsd")):
        user, _ = _resolve_desktop_user()
        installed = False
        # Try pacman first (if in custom repo), then paru/yay as normal user
        if shutil.which("pacman"):
            r = subprocess.run(["pacman", "-S", "--noconfirm", "--needed", "vds-mango"], capture_output=True, text=True, timeout=180)
            if r.returncode == 0:
                installed = True
        if not installed and user and user != "root":
            for helper in ("paru", "yay"):
                if shutil.which(helper):
                    r = subprocess.run(
                        ["runuser", "-u", user, "--", helper, "-S", "--noconfirm", "vds-mango"],
                        capture_output=True,
                        text=True,
                        timeout=300,
                    )
                    if r.returncode == 0:
                        installed = True
                        break
        if not installed:
            return {"ok": False, "error": "Nao foi possivel instalar vds-mango automaticamente. Instale via AUR (paru -S vds-mango)."}

    r = subprocess.run(["systemctl", "enable", "--now", "vdsd.service"], capture_output=True, text=True, timeout=15)
    if r.returncode == 0:
        return {"ok": True}
    return {"ok": False, "error": (r.stderr or r.stdout or "Falha ao iniciar vdsd.service").strip()}


def _read_settings_snapshot():
    """Lightweight read of current plugin settings merged over DEFAULT_SETTINGS."""
    merged = dict(DEFAULT_SETTINGS)
    try:
        if os.path.exists(SETTINGS_FILE):
            with open(SETTINGS_FILE, "r", encoding="utf-8") as f:
                data = json.load(f)
            if isinstance(data, dict):
                for k in DEFAULT_SETTINGS:
                    if k in data:
                        merged[k] = data[k]
    except Exception:
        pass
    return merged


def _ensure_kyty_keep_plugins_sync():
    """Ensure VDS Control is listed in KytyPS5-Native keep-plugins so it stays active in games."""
    home, uid, gid = _get_desktop_user_home()
    cfg_dir = os.path.join(home, ".config", "KytyPS5-Native")
    installed = (
        os.path.isdir(cfg_dir)
        or os.path.exists("/usr/bin/kytyps5-run")
        or os.path.exists("/usr/lib/kytyps5-native")
    )
    if not installed:
        return False
    keep_path = os.path.join(cfg_dir, "keep-plugins")
    try:
        os.makedirs(cfg_dir, exist_ok=True)
        lines = []
        if os.path.exists(keep_path):
            with open(keep_path, "r", encoding="utf-8", errors="replace") as f:
                lines = f.read().splitlines()
        if any(line.strip() == "VDS Control" for line in lines):
            return True
        lines.append("VDS Control")
        tmp_path = keep_path + ".tmp"
        with open(tmp_path, "w", encoding="utf-8") as f:
            f.write("\n".join(lines) + "\n")
        if os.getuid() == 0 and uid >= 1000:
            try:
                os.chown(cfg_dir, uid, gid)
                os.chown(tmp_path, uid, gid)
            except OSError:
                pass
        os.replace(tmp_path, keep_path)
        decky.logger.info("VDS Control: registered in KytyPS5-Native keep-plugins")
        return True
    except Exception as e:
        decky.logger.warning(f"VDS Control: keep-plugins update error: {e}")
        return False


def _poll_vds_and_batteries_sync():
    """Single lightweight poll for P2 headset status and connected DualSense power state."""
    headset_present = None
    batteries = []
    fast_controllers = []
    seen_macs = set()
    connected = []

    if os.path.exists(VDS_SOCK):
        items = _vds_request({"command": "list"}, timeout=1.0)
        if items is not None:
            connected = [it for it in items if it.get("connected")]
            headset_present = any(bool(it.get("headset", False)) for it in connected) if connected else False

    sysfs = _read_sysfs_batteries()
    hid_power = {}
    if connected or sysfs:
        need_hid = any(
            not (str(it.get("battery", "")).strip().isdigit() and int(str(it.get("battery", "")).strip()) > 0)
            for it in connected
        ) or any(
            info.get("power_state") in ("charge_paused", "unknown", "full")
            for info in sysfs.values()
        )
        hid_power = _read_dualsense_hid_power(force=need_hid)

    single_vds = len(connected) == 1
    for it in connected:
        mac = str(it.get("address", "")).lower()
        if not mac:
            continue
        pwr = _resolve_controller_power(mac, it, sysfs, hid_power, single_pad=single_vds)
        hs = bool(it.get("headset", False))
        batteries.append((mac, pwr["battery"], pwr["charging"], pwr["power_state"]))
        fast_controllers.append({
            "address": mac,
            "battery": pwr["battery"],
            "charging": pwr["charging"],
            "power_state": pwr["power_state"],
            "hid_diag": pwr["hid_diag"],
            "headset": hs,
        })
        for key in _mac_variants(mac):
            seen_macs.add(key)

    remaining_sysfs = [mac for mac in sysfs if mac not in seen_macs]
    single_sysfs = len(remaining_sysfs) == 1 and not fast_controllers
    for mac in remaining_sysfs:
        pwr = _resolve_controller_power(mac, None, sysfs, hid_power, single_pad=single_sysfs)
        batteries.append((mac, pwr["battery"], pwr["charging"], pwr["power_state"]))
        fast_controllers.append({
            "address": mac,
            "battery": pwr["battery"],
            "charging": pwr["charging"],
            "power_state": pwr["power_state"],
            "hid_diag": pwr["hid_diag"],
            "headset": False,
        })
        for key in _mac_variants(mac):
            seen_macs.add(key)

    return headset_present, batteries, fast_controllers


class Plugin:
    _bg_task = None

    async def _background_watch_loop(self):
        """Unified background watcher: P2 auto-switch, fast header telemetry push, periodic low-battery LED glow, Kyty exit LED restore, and Kyty speaker/lightbar sync (works even when Steam is closed)."""
        global _FAST_HEADER_CACHE
        last_headset = None
        last_fast_sig = None
        low_batt_last_glow = {}
        last_kyty_mtime = 0.0
        was_kyty_running = False
        last_hw_dev = None
        kyty_hw_reapply_at = 0.0
        LOW_BATT_GLOW_INTERVAL = 60.0

        while True:
            try:
                await asyncio.sleep(1.5)
                cfg = _read_settings_snapshot()
                auto_switch = bool(cfg.get("auto_switch_headphone", True))
                low_led_enabled = bool(cfg.get("low_battery_led_flash", True))
                red_threshold = max(5, min(90, int(cfg.get("red_threshold", 20))))
                sync_kyty = bool(cfg.get("sync_kyty_speaker", True))
                sync_kyty_light = bool(cfg.get("sync_kyty_lightbar", True))

                # 1. P2 headset auto-switch + battery/power/headset snapshot (single vdsd socket call)
                headset_present, batteries, fast_controllers = await asyncio.to_thread(_poll_vds_and_batteries_sync)
                _FAST_HEADER_CACHE = fast_controllers
                fast_sig = tuple(
                    (c["address"], c["battery"], c["charging"], c["power_state"], c["hid_diag"], c["headset"])
                    for c in fast_controllers
                )
                if last_fast_sig is not None and fast_sig != last_fast_sig:
                    try:
                        await decky.emit("vds_fast_state", fast_controllers)
                    except Exception:
                        pass
                last_fast_sig = fast_sig

                if not auto_switch:
                    last_headset = None
                elif headset_present is not None:
                    if last_headset is None:
                        last_headset = headset_present
                    elif headset_present != last_headset:
                        last_headset = headset_present
                        decky.logger.info(
                            f"VDS Control: P2 headset {'plugged in' if headset_present else 'unplugged'} -> auto-switching audio"
                        )
                        await asyncio.to_thread(_set_headphone_default_sync, headset_present)

                # 2. Apply saved DualSense hardware DSP audio gains on pad connect & after Kyty starts; restore lightbar on exit
                cur_hw_dev = await asyncio.to_thread(_find_dualsense_usb_hidraw)
                if cur_hw_dev and cur_hw_dev != last_hw_dev:
                    hw_res = await asyncio.to_thread(_apply_dualsense_hw_gains_sync)
                    if hw_res.get("ok"):
                        decky.logger.info(
                            f"VDS Control: applied DualSense HW gains on {cur_hw_dev} "
                            f"(pre={hw_res['speaker_pre_gain']}, hp={hw_res['headphone_hw_gain']}, mic={hw_res['mic_hw_gain']})"
                        )
                last_hw_dev = cur_hw_dev

                kyty_running = await asyncio.to_thread(_is_kyty_game_running)
                if not was_kyty_running and kyty_running:
                    kyty_hw_reapply_at = time.monotonic() + 8.0
                if was_kyty_running and not kyty_running:
                    kyty_hw_reapply_at = 0.0
                    decky.logger.info("VDS Control: KytyPS5-Native exited -> restoring saved lightbar")
                    await asyncio.sleep(1.0)
                    st = _get_saved_lightbar_state()
                    await asyncio.to_thread(_apply_lightbar_preset_sync, st["preset"], st["brightness"], False)
                was_kyty_running = kyty_running

                if kyty_hw_reapply_at > 0 and time.monotonic() >= kyty_hw_reapply_at:
                    kyty_hw_reapply_at = 0.0
                    if cur_hw_dev:
                        hw_res = await asyncio.to_thread(_apply_dualsense_hw_gains_sync)
                        if hw_res.get("ok"):
                            decky.logger.info(
                                f"VDS Control: reapplied DualSense HW gains after Kyty launch "
                                f"(pre={hw_res['speaker_pre_gain']}, hp={hw_res['headphone_hw_gain']}, mic={hw_res['mic_hw_gain']})"
                            )

                # 3. Periodic low-battery red breathing glow (ONLY when truly discharging with 0 < bat <= threshold)
                now = time.monotonic()
                if low_led_enabled:
                    should_glow = None
                    active_macs = set()
                    for mac, bat, charging, power_state in batteries:
                        active_macs.add(mac)
                        if (
                            power_state != "discharging"
                            or charging
                            or not isinstance(bat, int)
                            or bat <= 0
                            or bat >= red_threshold + 5
                        ):
                            low_batt_last_glow.pop(mac, None)
                        elif bat <= red_threshold:
                            last_ts = low_batt_last_glow.get(mac)
                            if last_ts is None or (now - last_ts) >= LOW_BATT_GLOW_INTERVAL:
                                low_batt_last_glow[mac] = now
                                if should_glow is None:
                                    should_glow = (mac, bat)
                    for old_mac in list(low_batt_last_glow.keys()):
                        if old_mac not in active_macs:
                            low_batt_last_glow.pop(old_mac, None)
                    if should_glow is not None:
                        mac, bat = should_glow
                        decky.logger.info(
                            f"VDS Control: low-battery glow triggered ({mac}: {bat}% <= {red_threshold}%)"
                        )
                        await asyncio.to_thread(_flash_low_battery_led_sync)
                else:
                    low_batt_last_glow.clear()

                # 4. Bidirectional KytyPS5-Native DualSense speaker & light_brightness sync (mtime-gated, zero I/O when unchanged)
                if sync_kyty or sync_kyty_light:
                    installed, mtime = await asyncio.to_thread(_get_kyty_profile_mtime)
                    if not installed:
                        last_kyty_mtime = 0.0
                    elif last_kyty_mtime == 0.0:
                        last_kyty_mtime = mtime
                    elif mtime > last_kyty_mtime and mtime > (_LAST_SELF_KYTY_MTIME + 0.05):
                        kyty = await asyncio.to_thread(_get_kyty_speaker_info_sync)
                        if sync_kyty:
                            kv = int(kyty.get("speaker_vol", 100))
                            mapped_vol = _map_kyty_to_speaker(kv, bool(cfg.get("speaker_boost", False)))
                            sink = await asyncio.to_thread(_get_dualsense_sink_info)
                            if sink and abs(int(sink.get("speaker_vol", 85)) - mapped_vol) >= 2:
                                decky.logger.info(
                                    f"VDS Control: syncing Kyty speaker_volume={kv} -> PipeWire {mapped_vol}%"
                                )
                                await asyncio.to_thread(
                                    _set_dualsense_volumes_sync,
                                    mapped_vol,
                                    int(sink.get("haptics_vol", 100)),
                                    False,
                                    False,
                                )
                        if sync_kyty_light and kyty.get("has_light_brightness"):
                            k_br = int(kyty.get("light_brightness", 100))
                            if abs(int(cfg.get("lightbar_brightness", 100)) - k_br) >= 1:
                                decky.logger.info(
                                    f"VDS Control: syncing Kyty light_brightness={k_br}% -> VDS Control"
                                )
                                await asyncio.to_thread(_update_saved_lightbar_brightness_sync, k_br)
                                target_preset = cfg.get("lightbar_color", "cyan")
                                if target_preset == "off":
                                    target_preset = "cyan"
                                await asyncio.to_thread(_apply_lightbar_preset_sync, target_preset, k_br, False)
                        last_kyty_mtime = mtime
                    elif mtime != last_kyty_mtime:
                        last_kyty_mtime = mtime
                else:
                    last_kyty_mtime = 0.0
            except asyncio.CancelledError:
                break
            except Exception as e:
                decky.logger.warning(f"VDS Control: background watcher error: {e}")

    async def _main(self):
        os.makedirs(SETTINGS_DIR, exist_ok=True)
        await asyncio.to_thread(_ensure_kyty_keep_plugins_sync)
        self._bg_task = asyncio.create_task(self._background_watch_loop())
        decky.logger.info(f"VDS Control v{PLUGIN_VERSION} initialized")

    async def _unload(self):
        if self._bg_task and not self._bg_task.done():
            self._bg_task.cancel()
        decky.logger.info(f"VDS Control v{PLUGIN_VERSION} unloaded")

    async def get_state(self):
        return await asyncio.to_thread(_query_state_sync)

    async def get_fast_state(self):
        return list(_FAST_HEADER_CACHE)

    async def check_plugin_update(self):
        return await asyncio.to_thread(_check_plugin_update_sync, True)

    async def install_plugin_update(self):
        return await asyncio.to_thread(_install_plugin_update_sync)

    async def set_audio_volumes(self, speaker_vol, haptics_vol, play_chime=False, sync_kyty=False):
        return await asyncio.to_thread(_set_dualsense_volumes_sync, speaker_vol, haptics_vol, play_chime, sync_kyty)

    async def set_kyty_speaker_vol(self, vol):
        return await asyncio.to_thread(_set_kyty_speaker_vol_sync, vol)

    async def play_speaker_chime(self):
        return await asyncio.to_thread(_play_speaker_chime_sync)

    async def update_controller_vds(self, address, haptics_strength, rumble_strength, audio_buffer, pad_click):
        return await asyncio.to_thread(_update_vds_controller_sync, address, haptics_strength, rumble_strength, audio_buffer, pad_click)

    async def buzz_controller(self, address):
        return await asyncio.to_thread(_buzz_sync, address)

    async def set_lightbar_color(self, preset, brightness_pct=None, sync_kyty=False):
        return await asyncio.to_thread(_apply_lightbar_preset_sync, preset, brightness_pct, sync_kyty)

    async def set_lightbar_raw(self, rgb_str, brightness_pct, sync_kyty=False):
        return await asyncio.to_thread(_apply_lightbar_raw_sync, rgb_str, brightness_pct, sync_kyty)

    async def set_kyty_light_brightness(self, pct):
        return await asyncio.to_thread(_set_kyty_light_brightness_sync, pct)

    async def test_lightbar(self):
        return await asyncio.to_thread(_test_lightbar_sync)

    async def flash_low_battery_led(self):
        return await asyncio.to_thread(_flash_low_battery_led_sync)

    async def test_adaptive_triggers(self):
        return await asyncio.to_thread(_test_adaptive_triggers_sync)

    async def set_mic_enabled(self, enabled):
        return await asyncio.to_thread(_set_mic_enabled_sync, enabled)

    async def set_mic_volume(self, mic_vol):
        return await asyncio.to_thread(_set_mic_volume_sync, mic_vol)

    async def apply_hw_audio_gains(self, speaker_pre_gain=None, headphone_hw_gain=None, mic_hw_gain=None, play_chime=False):
        res = await asyncio.to_thread(_apply_dualsense_hw_gains_sync, speaker_pre_gain, headphone_hw_gain, mic_hw_gain)
        if play_chime and res.get("ok"):
            await asyncio.to_thread(_play_speaker_chime_sync)
        return res

    async def set_headphone_default(self, enabled):
        return await asyncio.to_thread(_set_headphone_default_sync, enabled)

    async def attach_controller(self, address):
        return await asyncio.to_thread(_attach_sync, address)

    async def detach_controller(self, address):
        return await asyncio.to_thread(_detach_sync, address)

    async def install_or_start_vds(self):
        return await asyncio.to_thread(_install_or_start_vds_sync)

    async def get_settings(self):
        try:
            if os.path.exists(SETTINGS_FILE):
                with open(SETTINGS_FILE, "r", encoding="utf-8") as f:
                    data = json.load(f)
                merged = dict(DEFAULT_SETTINGS)
                for k, default_val in DEFAULT_SETTINGS.items():
                    if k in data:
                        merged[k] = data[k]
                return merged
        except Exception as e:
            decky.logger.warning(f"VDS Control: failed reading settings: {e}")
        return dict(DEFAULT_SETTINGS)

    async def set_settings(self, settings):
        def _save_sync():
            with _SETTINGS_LOCK:
                os.makedirs(SETTINGS_DIR, exist_ok=True)
                merged = dict(DEFAULT_SETTINGS)
                if os.path.exists(SETTINGS_FILE):
                    try:
                        with open(SETTINGS_FILE, "r", encoding="utf-8") as f:
                            existing = json.load(f)
                        for k in DEFAULT_SETTINGS:
                            if k in existing:
                                merged[k] = existing[k]
                    except Exception:
                        pass
                if isinstance(settings, dict):
                    for k, default_val in DEFAULT_SETTINGS.items():
                        if k in settings:
                            if isinstance(default_val, bool):
                                merged[k] = bool(settings[k])
                            elif isinstance(default_val, int):
                                merged[k] = int(settings[k])
                            else:
                                merged[k] = str(settings[k])
                    merged["yellow_threshold"] = max(20, min(90, merged["yellow_threshold"]))
                    merged["red_threshold"] = max(5, min(merged["yellow_threshold"] - 5, merged["red_threshold"]))
                    merged["lightbar_brightness"] = max(0, min(100, merged["lightbar_brightness"]))
                    merged["lightbar_rgb"] = _sanitize_rgb_str(merged["lightbar_rgb"])
                    merged["speaker_pre_gain"] = max(0, min(7 if merged["speaker_boost"] else 2, merged["speaker_pre_gain"]))
                    merged["headphone_hw_gain"] = max(0, min(127, merged["headphone_hw_gain"]))
                    merged["mic_hw_gain"] = max(0, min(64 if merged["mic_boost"] else 8, merged["mic_hw_gain"]))
                tmp_path = SETTINGS_FILE + ".tmp"
                with open(tmp_path, "w", encoding="utf-8") as f:
                    json.dump(merged, f, indent=2)
                os.replace(tmp_path, SETTINGS_FILE)
                return merged

        try:
            return await asyncio.to_thread(_save_sync)
        except Exception as e:
            decky.logger.error(f"VDS Control: failed saving settings: {e}")
            return dict(DEFAULT_SETTINGS)
