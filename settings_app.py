#!/usr/bin/env python3
"""Kael Settings — Standalone Cross-Desktop Qt6 QML Settings & Onboarding App."""

from __future__ import annotations

import argparse
import asyncio
import atexit
import json
import os
import shutil
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any

# Use Basic style so our custom dark QML styling looks identical across Hyprland/KDE/GNOME/Sway/X11
os.environ.setdefault("QT_QUICK_CONTROLS_STYLE", "Basic")

from collections import deque
import math
import numpy as np
from PyQt6.QtCore import QT_VERSION_STR, QObject, QTimer, QUrl, pyqtProperty, pyqtSignal, pyqtSlot
from PyQt6.QtGui import QGuiApplication, QIcon
from PyQt6.QtQml import QQmlApplicationEngine

from audio import (
    CALIB_DONE_CHIME,
    CALIB_STEP_CHIME,
    apply_mic_gain,
    pcm_peak,
    pcm_rms,
    voice_energy_rms,
)
from config import (
    APP_AUTHOR,
    APP_ISSUES_URL,
    APP_LICENSE,
    APP_MAINTAINER,
    APP_NAME,
    APP_REPO_URL,
    APP_SOCIALS,
    APP_VERSION,
    APP_WEBSITE_URL,
    CONFIG_FILE,
    HUD_THEMES,
    LIVE_MODEL,
    PERSONA_PRESETS,
    PROJECT_DIR,
    VOICE_CATALOG,
    default_config,
    get_api_key,
    load_config,
    save_config,
)
from tools import MEMORY_FILE, NOTES_DIR, load_memories

RUNTIME_DIR = Path(os.environ.get("XDG_RUNTIME_DIR", f"/run/user/{os.getuid()}"))
HUD_SOCK_PATH = str(RUNTIME_DIR / "kael-hud.sock")
SETUP_LOCK_PATH = RUNTIME_DIR / "kael-setup.lock"
VOICE_CACHE_DIR = Path(
    os.environ.get("XDG_CACHE_HOME", Path.home() / ".cache")
) / "kael" / "voice_previews"

EXAMPLE_PERSONALITY_SNIPPETS: list[dict[str, str]] = [
    {
        "label": "+ Dry sarcasm",
        "text": "Reply with dry sarcasm and light playful teasing, never overly polite.",
    },
    {
        "label": "+ Brutally honest",
        "text": "Be brutally honest and direct — no sugarcoating, just say it straight.",
    },
    {
        "label": "+ Ultra-short replies",
        "text": "Keep every response under 12 words unless I explicitly ask for detail.",
    },
    {
        "label": "+ Tsundere rival",
        "text": "Act like a competitive rival who pretends to be annoyed at helping but always nails it.",
    },
    {
        "label": "+ Cozy late-night",
        "text": "Keep a warm, chill late-night lo-fi vibe — calm, laid-back, and encouraging.",
    },
    {
        "label": "+ Casual Gen-Z slang",
        "text": "Use casual modern slang naturally (bro, lowkey, bet) without forcing it.",
    },
]


def _write_setup_lock() -> None:
    try:
        SETUP_LOCK_PATH.write_text(str(os.getpid()), encoding="utf-8")
    except OSError:
        pass


def _remove_setup_lock() -> None:
    try:
        if SETUP_LOCK_PATH.exists():
            raw = SETUP_LOCK_PATH.read_text(encoding="utf-8").strip()
            if raw == str(os.getpid()):
                SETUP_LOCK_PATH.unlink(missing_ok=True)
    except OSError:
        pass


atexit.register(_remove_setup_lock)


def _send_hud_packet(payload: dict[str, Any]) -> bool:
    try:
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM)
        sock.setblocking(False)
        sock.sendto(json.dumps(payload).encode("utf-8"), HUD_SOCK_PATH)
        sock.close()
        return True
    except OSError:
        return False


def _run_quick(cmd: list[str], timeout: float = 4.0) -> tuple[int, str]:
    try:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
        return proc.returncode, (proc.stdout or proc.stderr or "").strip()
    except Exception as exc:
        return 1, str(exc)


CALIBRATION_PHRASES: list[dict[str, Any]] = [
    {
        "step": 2,
        "title": "Step 2 of 4 · Wake Phrase",
        "prompt": "Hey Kael",
        "hint": "Speak naturally at your normal desk distance.",
        "min_speech_chunks": 4,
    },
    {
        "step": 3,
        "title": "Step 3 of 4 · Screen Vision Command",
        "prompt": "Hey Kael, what's on my screen?",
        "hint": "Say the full sentence smoothly in one natural breath.",
        "min_speech_chunks": 9,
    },
    {
        "step": 4,
        "title": "Step 4 of 4 · System Status Command",
        "prompt": "Hey Kael, check my system stats",
        "hint": "One final command to lock in peak headroom & Hybrid VAD timing.",
        "min_speech_chunks": 9,
    },
]


def _play_chime_sync(pcm_bytes: bytes) -> None:
    """Play a short 24kHz mono s16le chime via PipeWire/PulseAudio without blocking UI."""
    if not pcm_bytes or not shutil.which("pacat"):
        return
    try:
        proc = subprocess.Popen(
            [
                "pacat",
                "--playback",
                "--raw",
                "--rate=24000",
                "--channels=1",
                "--format=s16le",
                "--latency-msec=30",
                "--client-name=Kael-Settings",
                "--stream-name=CalibrationChime",
            ],
            stdin=subprocess.PIPE,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        if proc.stdin is not None:
            proc.stdin.write(pcm_bytes)
            proc.stdin.close()
        proc.wait(timeout=1.5)
    except Exception:
        pass


class KaelSettingsBackend(QObject):
    """Reactive QML bridge for Kael Settings & First-Run Onboarding Wizard."""

    configChanged = pyqtSignal()
    statusChanged = pyqtSignal()
    memoriesChanged = pyqtSignal()
    apiTestChanged = pyqtSignal()
    voicePreviewChanged = pyqtSignal()
    micChanged = pyqtSignal()
    calibChanged = pyqtSignal()
    calibrationApplied = pyqtSignal(str)  # JSON patch of calibrated keys for QML draft
    setupModeChanged = pyqtSignal()
    toastEmitted = pyqtSignal(str, bool)  # message, is_error

    def __init__(self, force_welcome: bool = False, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self._cfg: dict[str, Any] = load_config()
        self._api_key: str = get_api_key()
        self._force_welcome = force_welcome

        self._kael_running = False
        self._hud_running = False
        self._autostart_enabled = False
        self._memories: list[str] = load_memories()
        self._memories_mtime: float = self._read_memories_mtime()

        self._api_testing = False
        self._api_test_ok = False
        self._api_test_msg = ""

        # Fast streaming & cached voice preview state
        self._voice_previewing = False
        self._preview_voice_id = ""
        self._preview_gen = 0
        self._preview_proc: subprocess.Popen[bytes] | None = None
        self._preview_lock = threading.Lock()

        # Live mic calibration state
        self._mic_testing = False
        self._mic_rms = 0.0
        self._mic_proc: subprocess.Popen[bytes] | None = None
        self._mic_thread: threading.Thread | None = None
        self._daemon_busy = False

        # Multi-step Guided Voice Calibration state
        self._calib_lock = threading.Lock()
        self._calib_gen = 0
        self._calib_proc: subprocess.Popen[bytes] | None = None
        self._calib_wake_listener: Any = None
        self._calib_modal_open = False
        self._calib_running = False
        self._calib_dirty_session = False
        self._calib_step = 0  # 0=Intro, 1=Ambient, 2..4=Phrases, 5=Verify
        self._calib_progress = 0.0
        self._calib_live_level = 0.0
        self._calib_live_rms = 0.0
        self._calib_waveform: list[float] = [0.08] * 24
        self._calib_step_title = "Guided Voice & Microphone Calibration"
        self._calib_prompt = "Tune Kael to your voice, mic & room acoustics"
        self._calib_hint = (
            "Measures ambient silence + 3 short phrases to automatically dial in software mic gain, "
            "dynamic noise gate, Vosk wake-word confidence, and Hybrid VAD latency."
        )
        self._calib_status = "Ready to start"
        self._calib_transcript = ""
        self._calib_step_passed = False
        self._calib_verify_triggered = False
        self._calib_verify_text = "Say “Hey Kael” to verify real-time trigger & confidence"
        self._calib_verify_conf = 0.0
        self._calib_verify_count = 0
        self._calib_results: dict[str, Any] = self._snapshot_calib_results(self._cfg)

        # Setup / Quiet mode: suppresses wake-word while tweaking or previewing voices
        self._setup_mode_manual = False
        self._in_welcome_wizard = self.showWelcomeOnStart
        self._sync_setup_lock()

        self._desktop_env = (
            os.environ.get("XDG_CURRENT_DESKTOP")
            or os.environ.get("DESKTOP_SESSION")
            or "Linux Desktop"
        )
        self._session_type = os.environ.get("XDG_SESSION_TYPE", "wayland").capitalize()

        self.refreshStatus()
        self._poll_timer = QTimer(self)
        self._poll_timer.setInterval(3000)
        self._poll_timer.timeout.connect(self.refreshStatus)
        self._poll_timer.start()

    # ---------- Setup / Quiet Mode lock sync ----------

    def _compute_setup_mode(self) -> bool:
        return (
            self._setup_mode_manual
            or self._in_welcome_wizard
            or self._voice_previewing
            or self._mic_testing
            or self._calib_modal_open
            or self._calib_running
        )

    def _sync_setup_lock(self) -> None:
        if self._compute_setup_mode():
            _write_setup_lock()
        else:
            _remove_setup_lock()
        self.setupModeChanged.emit()

    @pyqtProperty(bool, notify=setupModeChanged)
    def setupModeActive(self) -> bool:
        return self._compute_setup_mode()

    @pyqtProperty(bool, notify=setupModeChanged)
    def setupModeManual(self) -> bool:
        return self._setup_mode_manual

    @pyqtSlot(bool)
    def setWelcomeWizardActive(self, active: bool) -> None:
        self._in_welcome_wizard = bool(active)
        self._sync_setup_lock()

    @pyqtSlot(bool)
    def setSetupModeManual(self, enabled: bool) -> None:
        self._setup_mode_manual = bool(enabled)
        self._sync_setup_lock()
        self.toastEmitted.emit(
            "Setup Mode ON — wake word paused while you tweak."
            if self._setup_mode_manual
            else "Setup Mode OFF — wake word listening resumed.",
            False,
        )

    # ---------- Read-only catalogs & environment ----------

    @pyqtProperty("QVariantList", constant=True)
    def voiceCatalog(self) -> list[dict[str, str]]:
        return VOICE_CATALOG

    @pyqtProperty("QVariantList", constant=True)
    def personaPresets(self) -> list[dict[str, str]]:
        return [
            {
                "id": p["id"],
                "name": p["name"],
                "tagline": p["tagline"],
            }
            for p in PERSONA_PRESETS.values()
        ]

    @pyqtProperty("QVariantList", constant=True)
    def exampleSnippets(self) -> list[dict[str, str]]:
        return EXAMPLE_PERSONALITY_SNIPPETS

    @pyqtProperty("QVariantList", constant=True)
    def hudThemes(self) -> list[dict[str, Any]]:
        return [
            {
                "id": t["id"],
                "name": t["name"],
                "desc": t["desc"],
                "swatches": t["swatches"],
            }
            for t in HUD_THEMES.values()
        ]

    @pyqtProperty(str, constant=True)
    def desktopLabel(self) -> str:
        return f"{self._desktop_env} ({self._session_type})"

    @pyqtProperty("QVariantList", constant=True)
    def socials(self) -> list[dict[str, str]]:
        return APP_SOCIALS

    @pyqtProperty("QVariantMap", constant=True)
    def appMeta(self) -> dict[str, str]:
        distro = "Linux"
        os_release = Path("/etc/os-release")
        if os_release.exists():
            try:
                for line in os_release.read_text(encoding="utf-8").splitlines():
                    if line.startswith("PRETTY_NAME="):
                        distro = line.split("=", 1)[1].strip().strip('"').strip("'")
                        break
            except OSError:
                pass
        py_ver = f"{sys.version_info.major}.{sys.version_info.minor}.{sys.version_info.micro}"
        return {
            "name": APP_NAME,
            "version": APP_VERSION,
            "author": APP_AUTHOR,
            "maintainer": APP_MAINTAINER,
            "license": APP_LICENSE,
            "repoUrl": APP_REPO_URL,
            "issuesUrl": APP_ISSUES_URL,
            "websiteUrl": APP_WEBSITE_URL,
            "distro": distro,
            "desktop": self.desktopLabel,
            "pythonVersion": py_ver,
            "qtVersion": QT_VERSION_STR,
            "installDir": str(PROJECT_DIR),
            "configPath": str(CONFIG_FILE),
        }

    @pyqtSlot()
    def copyDiagnostics(self) -> None:
        meta = self.appMeta
        report = (
            f"{meta['name']} v{meta['version']}\n"
            f"OS: {meta['distro']}\n"
            f"Desktop: {meta['desktop']}\n"
            f"Python: {meta['pythonVersion']} | Qt: {meta['qtVersion']}\n"
            f"Services: kael={'active' if self._kael_running else 'stopped'}, "
            f"hud={'active' if self._hud_running else 'stopped'}\n"
            f"Repo: {meta['repoUrl']}\n"
        )
        cb = QGuiApplication.clipboard()
        if cb is not None:
            cb.setText(report)
            self.toastEmitted.emit("Copied system & version info to clipboard!", False)
        else:
            self.toastEmitted.emit("Clipboard unavailable.", True)

    @pyqtProperty("QVariantList", constant=True)
    def systemChecks(self) -> list[dict[str, Any]]:
        vosk_ok = (PROJECT_DIR / "models" / "vosk-model-small-en-us-0.15").is_dir()
        audio_ok = bool(shutil.which("parecord") and shutil.which("pacat"))
        vision_ok = bool(shutil.which("grim") and shutil.which("ffmpeg"))
        hud_ok = Path(HUD_SOCK_PATH).exists()
        return [
            {
                "name": "PipeWire / PulseAudio Streams",
                "detail": "parecord & pacat detected" if audio_ok else "Install libpulse for audio",
                "ok": audio_ok,
            },
            {
                "name": "Offline Vosk Wake-Word Model",
                "detail": "Local English model ready" if vosk_ok else "Model folder missing",
                "ok": vosk_ok,
            },
            {
                "name": "Wayland GPU Glow HUD",
                "detail": "HUD socket active" if hud_ok else "Start kael-hud.service to enable",
                "ok": hud_ok,
            },
            {
                "name": "Screen Vision Capture",
                "detail": "grim + ffmpeg available" if vision_ok else "grim/ffmpeg not found",
                "ok": vision_ok,
            },
        ]

    # ---------- Reactive config properties ----------

    @pyqtProperty(bool, notify=configChanged)
    def showWelcomeOnStart(self) -> bool:
        if self._force_welcome:
            return True
        if not self._api_key or self._api_key == "your_gemini_api_key_here":
            return True
        return not bool(self._cfg.get("onboarding_completed", False))

    @pyqtProperty(str, notify=configChanged)
    def configJson(self) -> str:
        return json.dumps(self._cfg)

    @pyqtProperty(str, notify=configChanged)
    def apiKey(self) -> str:
        return self._api_key

    # ---------- Live status properties ----------

    @pyqtProperty(bool, notify=statusChanged)
    def kaelRunning(self) -> bool:
        return self._kael_running

    @pyqtProperty(bool, notify=statusChanged)
    def hudRunning(self) -> bool:
        return self._hud_running

    @pyqtProperty(bool, notify=statusChanged)
    def autostartEnabled(self) -> bool:
        return self._autostart_enabled

    @pyqtProperty(bool, notify=statusChanged)
    def daemonBusy(self) -> bool:
        return self._daemon_busy

    @pyqtProperty("QStringList", notify=memoriesChanged)
    def memories(self) -> list[str]:
        return self._memories

    # ---------- API test, voice preview & mic calibration properties ----------

    @pyqtProperty(bool, notify=apiTestChanged)
    def apiTesting(self) -> bool:
        return self._api_testing

    @pyqtProperty(bool, notify=apiTestChanged)
    def apiTestOk(self) -> bool:
        return self._api_test_ok

    @pyqtProperty(str, notify=apiTestChanged)
    def apiTestMessage(self) -> str:
        return self._api_test_msg

    @pyqtProperty(bool, notify=voicePreviewChanged)
    def voicePreviewing(self) -> bool:
        return self._voice_previewing

    @pyqtProperty(str, notify=voicePreviewChanged)
    def previewVoiceId(self) -> str:
        return self._preview_voice_id

    @pyqtProperty(bool, notify=micChanged)
    def micTesting(self) -> bool:
        return self._mic_testing

    @pyqtProperty(float, notify=micChanged)
    def micRms(self) -> float:
        return self._mic_rms

    # ---------- Guided Voice Calibration properties ----------

    def _snapshot_calib_results(
        self,
        cfg: dict[str, Any],
        measured_conf: float | None = None,
        preset_label: str | None = None,
    ) -> dict[str, Any]:
        gain = float(cfg.get("mic_gain", 1.0))
        gain_db = round(20.0 * math.log10(max(gain, 0.05)), 1)
        amb = int(cfg.get("ambient_noise_rms", 65))
        sp_avg = int(cfg.get("speech_rms_avg", 650))
        sp_peak = int(cfg.get("speech_rms_peak", 1400))
        snr_db = round(20.0 * math.log10(max(sp_avg, 1) / max(amb, 1)), 1)
        if preset_label is None:
            if not cfg.get("voice_calibrated", False):
                preset_label = "Default Profile"
            elif snr_db >= 18.0:
                preset_label = "Crisp Studio / Quiet Room"
            elif snr_db >= 11.5:
                preset_label = "Balanced Room"
            else:
                preset_label = "Noise-Hardened"
        return {
            "voice_calibrated": bool(cfg.get("voice_calibrated", False)),
            "mic_gain": round(gain, 2),
            "gain_db": gain_db,
            "ambient_noise_rms": amb,
            "speech_rms_avg": sp_avg,
            "speech_rms_peak": sp_peak,
            "noise_gate_rms": int(cfg.get("noise_gate_rms", 180)),
            "wake_min_rms": int(cfg.get("wake_min_rms", 320)),
            "wake_confidence": round(float(cfg.get("wake_confidence", 0.78)), 2),
            "measured_confidence": round(
                float(measured_conf if measured_conf is not None else cfg.get("wake_confidence", 0.78)),
                2,
            ),
            "snr_db": snr_db,
            "hybrid_vad_enabled": bool(cfg.get("hybrid_vad_enabled", True)),
            "local_silence_ms": int(cfg.get("local_silence_ms", 260)),
            "vad_start_sensitivity": str(cfg.get("vad_start_sensitivity", "HIGH")),
            "vad_end_sensitivity": str(cfg.get("vad_end_sensitivity", "HIGH")),
            "vad_prefix_padding_ms": int(cfg.get("vad_prefix_padding_ms", 30)),
            "vad_silence_duration_ms": int(cfg.get("vad_silence_duration_ms", 200)),
            "preset_label": preset_label,
        }

    @pyqtProperty(bool, notify=calibChanged)
    def calibModalOpen(self) -> bool:
        return self._calib_modal_open

    @pyqtProperty(bool, notify=calibChanged)
    def calibRunning(self) -> bool:
        return self._calib_running

    @pyqtProperty(int, notify=calibChanged)
    def calibStep(self) -> int:
        return self._calib_step

    @pyqtProperty(float, notify=calibChanged)
    def calibProgress(self) -> float:
        return self._calib_progress

    @pyqtProperty(float, notify=calibChanged)
    def calibLiveLevel(self) -> float:
        return self._calib_live_level

    @pyqtProperty(float, notify=calibChanged)
    def calibLiveRms(self) -> float:
        return self._calib_live_rms

    @pyqtProperty("QVariantList", notify=calibChanged)
    def calibWaveform(self) -> list[float]:
        return self._calib_waveform

    @pyqtProperty(str, notify=calibChanged)
    def calibStepTitle(self) -> str:
        return self._calib_step_title

    @pyqtProperty(str, notify=calibChanged)
    def calibPrompt(self) -> str:
        return self._calib_prompt

    @pyqtProperty(str, notify=calibChanged)
    def calibHint(self) -> str:
        return self._calib_hint

    @pyqtProperty(str, notify=calibChanged)
    def calibStatus(self) -> str:
        return self._calib_status

    @pyqtProperty(str, notify=calibChanged)
    def calibTranscript(self) -> str:
        return self._calib_transcript

    @pyqtProperty(bool, notify=calibChanged)
    def calibStepPassed(self) -> bool:
        return self._calib_step_passed

    @pyqtProperty(bool, notify=calibChanged)
    def calibVerifyTriggered(self) -> bool:
        return self._calib_verify_triggered

    @pyqtProperty(str, notify=calibChanged)
    def calibVerifyText(self) -> str:
        return self._calib_verify_text

    @pyqtProperty(float, notify=calibChanged)
    def calibVerifyConfidence(self) -> float:
        return self._calib_verify_conf

    @pyqtProperty(int, notify=calibChanged)
    def calibVerifyCount(self) -> int:
        return self._calib_verify_count

    @pyqtProperty("QVariantMap", notify=calibChanged)
    def calibResults(self) -> dict[str, Any]:
        return self._calib_results

    # ---------- Slots called from QML ----------

    def _read_memories_mtime(self) -> float:
        try:
            return MEMORY_FILE.stat().st_mtime if MEMORY_FILE.exists() else 0.0
        except OSError:
            return 0.0

    @pyqtSlot()
    def refreshStatus(self) -> None:
        def _worker() -> None:
            k_code, k_out = _run_quick(["systemctl", "--user", "is-active", "kael.service"])
            h_code, h_out = _run_quick(["systemctl", "--user", "is-active", "kael-hud.service"])
            e_code, e_out = _run_quick(["systemctl", "--user", "is-enabled", "kael.service"])
            new_k = k_code == 0 and k_out == "active"
            new_h = h_code == 0 and h_out == "active"
            new_e = e_code == 0 and e_out == "enabled"
            if (
                new_k != self._kael_running
                or new_h != self._hud_running
                or new_e != self._autostart_enabled
            ):
                self._kael_running = new_k
                self._hud_running = new_h
                self._autostart_enabled = new_e
                self.statusChanged.emit()

            # Keep Memory tab synced live when Kael adds/removes memories via voice
            mtime = self._read_memories_mtime()
            if mtime != self._memories_mtime:
                self._memories_mtime = mtime
                self._memories = load_memories()
                self.memoriesChanged.emit()

        threading.Thread(target=_worker, daemon=True).start()

    @pyqtSlot(str, str, bool)
    def saveAllSettings(self, cfg_json: str, api_key: str, restart_daemon: bool) -> None:
        try:
            incoming = json.loads(cfg_json)
            if not isinstance(incoming, dict):
                raise ValueError("Invalid configuration payload")
            old_wake = (
                self._cfg.get("wake_word_enabled"),
                self._cfg.get("wake_words"),
                self._cfg.get("wake_confidence"),
                self._cfg.get("wake_min_rms"),
                self._cfg.get("mic_gain"),
                self._api_key,
            )
            self._cfg = save_config(incoming, api_key=api_key)
            self._api_key = get_api_key()
            self._force_welcome = False
            self._calib_results = self._snapshot_calib_results(self._cfg)
            self.configChanged.emit()
            self.calibChanged.emit()

            # Live-reload HUD immediately without restarting kael-hud.service
            _send_hud_packet({"reload_config": True})

            new_wake = (
                self._cfg.get("wake_word_enabled"),
                self._cfg.get("wake_words"),
                self._cfg.get("wake_confidence"),
                self._cfg.get("wake_min_rms"),
                self._cfg.get("mic_gain"),
                self._api_key,
            )
            needs_restart = restart_daemon or (old_wake != new_wake)
            if needs_restart and (self._kael_running or restart_daemon):
                def _restart() -> None:
                    _run_quick(
                        ["systemctl", "--user", "restart", "kael-hud.service", "kael.service"],
                        timeout=10.0,
                    )
                    self.refreshStatus()
                    self.toastEmitted.emit("Settings saved & Kael restarted!", False)

                threading.Thread(target=_restart, daemon=True).start()
            elif needs_restart:
                self.toastEmitted.emit("Settings saved! (Will apply next time you enable Kael.)", False)
            else:
                self.toastEmitted.emit("Settings saved & applied live!", False)
        except Exception as exc:
            self.toastEmitted.emit(f"Failed to save settings: {exc}", True)

    @pyqtSlot(str, str)
    def finishOnboarding(self, cfg_json: str, api_key: str) -> None:
        try:
            incoming = json.loads(cfg_json)
            incoming["onboarding_completed"] = True
            self._cfg = save_config(incoming, api_key=api_key)
            self._api_key = get_api_key()
            self._force_welcome = False
            self._in_welcome_wizard = False
            self.stopVoicePreview()
            self.stopMicTest()
            self.stopVoiceCalibration()
            self._calib_modal_open = False
            self._sync_setup_lock()
            self._calib_results = self._snapshot_calib_results(self._cfg)
            self.configChanged.emit()
            self.calibChanged.emit()

            def _launch() -> None:
                _run_quick(
                    ["systemctl", "--user", "enable", "--now", "kael-hud.service", "kael.service"],
                    timeout=10.0,
                )
                _run_quick(
                    ["systemctl", "--user", "restart", "kael-hud.service", "kael.service"],
                    timeout=10.0,
                )
                self.refreshStatus()
                self.toastEmitted.emit("Kael is set up and listening!", False)

            threading.Thread(target=_launch, daemon=True).start()
        except Exception as exc:
            self.toastEmitted.emit(f"Setup error: {exc}", True)

    @pyqtSlot()
    def resetDefaults(self) -> None:
        fresh = default_config()
        fresh["onboarding_completed"] = True
        self._cfg = save_config(fresh)
        self._calib_results = self._snapshot_calib_results(self._cfg)
        self.configChanged.emit()
        self.calibChanged.emit()
        _send_hud_packet({"reload_config": True})
        self.toastEmitted.emit("Restored default settings (API key preserved).", False)

    @pyqtSlot()
    def clearApiTest(self) -> None:
        if self._api_test_msg:
            self._api_test_msg = ""
            self._api_test_ok = False
            self.apiTestChanged.emit()

    @pyqtSlot(str)
    def testApiKey(self, key: str) -> None:
        key = key.strip()
        if not key or key == "your_gemini_api_key_here":
            self._api_testing = False
            self._api_test_ok = False
            self._api_test_msg = "Please enter a Gemini API key first."
            self.apiTestChanged.emit()
            return

        self._api_testing = True
        self._api_test_msg = "Connecting to Gemini API..."
        self.apiTestChanged.emit()

        def _worker() -> None:
            try:
                from google import genai

                client = genai.Client(api_key=key, http_options={"api_version": "v1beta"})
                model = client.models.get(model=LIVE_MODEL)
                name = getattr(model, "display_name", None) or LIVE_MODEL
                self._api_test_ok = True
                self._api_test_msg = f"Connected! Verified key ({name})."
            except Exception as exc:
                self._api_test_ok = False
                err = str(exc)
                if "API_KEY_INVALID" in err or "400" in err or "401" in err or "403" in err:
                    self._api_test_msg = "Invalid API key — check AI Studio and try again."
                else:
                    self._api_test_msg = f"Connection issue: {err[:90]}"
            finally:
                self._api_testing = False
                self.apiTestChanged.emit()

        threading.Thread(target=_worker, daemon=True).start()

    @pyqtSlot()
    def stopVoicePreview(self) -> None:
        with self._preview_lock:
            self._preview_gen += 1
            proc = self._preview_proc
            self._preview_proc = None
        if proc is not None and proc.poll() is None:
            try:
                proc.kill()
            except Exception:
                pass
        if self._voice_previewing:
            self._voice_previewing = False
            self._preview_voice_id = ""
            self.voicePreviewChanged.emit()
            self._sync_setup_lock()

    def _spawn_preview_pacat(self) -> subprocess.Popen[bytes]:
        return subprocess.Popen(
            [
                "pacat",
                "--playback",
                "--raw",
                "--rate=24000",
                "--channels=1",
                "--format=s16le",
                "--latency-msec=30",
                "--client-name=Kael-Settings",
                "--stream-name=VoicePreview",
            ],
            stdin=subprocess.PIPE,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )

    @pyqtSlot(str, str)
    def previewVoice(self, voice_id: str, api_key: str) -> None:
        """Ultra-fast voice preview: instant from local cache, or live-streamed on first play."""
        # Clicking the currently playing voice stops it cleanly
        if self._voice_previewing and self._preview_voice_id == voice_id:
            self.stopVoicePreview()
            return

        key = api_key.strip() or self._api_key
        cache_file = VOICE_CACHE_DIR / f"{voice_id.lower()}.pcm"
        has_cache = cache_file.exists() and cache_file.stat().st_size > 4000

        if not has_cache and (not key or key == "your_gemini_api_key_here"):
            self.toastEmitted.emit("Add your Gemini API key first to preview voices.", True)
            return

        # Cancel any currently playing preview immediately so switching voices feels instant
        with self._preview_lock:
            self._preview_gen += 1
            my_gen = self._preview_gen
            old_proc = self._preview_proc
            self._preview_proc = None
        if old_proc is not None and old_proc.poll() is None:
            try:
                old_proc.kill()
            except Exception:
                pass

        self._voice_previewing = True
        self._preview_voice_id = voice_id
        self.voicePreviewChanged.emit()
        self._sync_setup_lock()

        def _worker() -> None:
            proc: subprocess.Popen[bytes] | None = None
            try:
                if has_cache:
                    # Instant 0.02s local playback from cached PCM!
                    pcm = cache_file.read_bytes()
                    proc = self._spawn_preview_pacat()
                    with self._preview_lock:
                        if my_gen != self._preview_gen:
                            proc.kill()
                            return
                        self._preview_proc = proc
                    assert proc.stdin is not None
                    proc.stdin.write(pcm)
                    proc.stdin.write(b"\x00" * 4800)  # 100ms clean drain tail
                    proc.stdin.close()
                    proc.wait(timeout=8.0)
                    return

                # First time hearing this voice: stream live straight into pacat as chunks arrive!
                async def _stream_and_cache() -> None:
                    nonlocal proc
                    from google import genai
                    from google.genai import types

                    client = genai.Client(api_key=key, http_options={"api_version": "v1beta"})
                    cfg = types.LiveConnectConfig(
                        response_modalities=[types.Modality.AUDIO],
                        speech_config=types.SpeechConfig(
                            voice_config=types.VoiceConfig(
                                prebuilt_voice_config=types.PrebuiltVoiceConfig(voice_name=voice_id)
                            )
                        ),
                        system_instruction=types.Content(
                            parts=[
                                types.Part(
                                    text=(
                                        "Speak exactly this short 6-word voice test naturally and briskly: "
                                        "'Mic check, loud and clear. Ready.'"
                                    )
                                )
                            ]
                        ),
                    )
                    collected: list[bytes] = []
                    async with client.aio.live.connect(model=LIVE_MODEL, config=cfg) as session:
                        if my_gen != self._preview_gen:
                            return
                        await session.send_client_content(
                            turns=types.Content(
                                role="user",
                                parts=[types.Part(text="Go")],
                            ),
                            turn_complete=True,
                        )
                        async for msg in session.receive():
                            if my_gen != self._preview_gen:
                                break
                            sc = msg.server_content
                            if sc and sc.model_turn and sc.model_turn.parts:
                                for part in sc.model_turn.parts:
                                    if part.inline_data and part.inline_data.data:
                                        chunk = part.inline_data.data
                                        collected.append(chunk)
                                        if proc is None:
                                            proc = self._spawn_preview_pacat()
                                            with self._preview_lock:
                                                if my_gen != self._preview_gen:
                                                    proc.kill()
                                                    return
                                                self._preview_proc = proc
                                        if proc.stdin is not None:
                                            try:
                                                proc.stdin.write(chunk)
                                                proc.stdin.flush()
                                            except BrokenPipeError:
                                                return
                            if sc and sc.turn_complete:
                                break

                    if proc is not None and proc.stdin is not None and my_gen == self._preview_gen:
                        try:
                            proc.stdin.write(b"\x00" * 4800)
                            proc.stdin.close()
                        except Exception:
                            pass
                        proc.wait(timeout=8.0)

                    # Cache audio only when complete & non-trivial so broken samples are never cached
                    pcm_all = b"".join(collected)
                    if len(pcm_all) > 8000 and my_gen == self._preview_gen:
                        try:
                            VOICE_CACHE_DIR.mkdir(parents=True, exist_ok=True)
                            cache_file.write_bytes(pcm_all)
                        except OSError:
                            pass

                asyncio.run(asyncio.wait_for(_stream_and_cache(), timeout=12.0))
            except Exception as exc:
                if my_gen == self._preview_gen:
                    self.toastEmitted.emit(f"Voice preview failed: {str(exc)[:80]}", True)
            finally:
                if proc is not None and proc.poll() is None:
                    try:
                        proc.kill()
                        proc.wait(timeout=1.0)
                    except Exception:
                        pass
                with self._preview_lock:
                    if self._preview_proc is proc:
                        self._preview_proc = None
                    if my_gen == self._preview_gen:
                        self._voice_previewing = False
                        self._preview_voice_id = ""
                        self.voicePreviewChanged.emit()
                        # Keep setup lock for 400ms after audio ends so room tail never wakes Kael
                        def _delayed_unlock() -> None:
                            time.sleep(0.45)
                            self._sync_setup_lock()

                        threading.Thread(target=_delayed_unlock, daemon=True).start()

        threading.Thread(target=_worker, daemon=True).start()

    @pyqtSlot(str, float, float, bool, float)
    def previewHud(
        self,
        theme_id: str,
        intensity: float,
        speed: float,
        show_captions: bool,
        caption_scale: float,
    ) -> None:
        """Non-destructive 3.5s live screen glow preview (never overwrites unsaved settings!)."""
        preview_cfg = {
            "hud_theme": theme_id,
            "hud_glow_intensity": intensity,
            "hud_glow_speed": speed,
            "hud_show_captions": show_captions,
            "hud_caption_scale": caption_scale,
        }

        if not Path(HUD_SOCK_PATH).exists():
            _run_quick(["systemctl", "--user", "start", "kael-hud.service"], timeout=4.0)
            time.sleep(0.5)

        def _animate() -> None:
            _send_hud_packet({"preview_config": preview_cfg})
            _send_hud_packet(
                {
                    "state": "listening",
                    "level": 0.45,
                    "subtitle": "You: Hey Kael, how does this glow look?",
                }
            )
            time.sleep(1.0)
            for lvl in (0.65, 0.90, 0.55, 0.85, 0.50, 0.30):
                _send_hud_packet(
                    {
                        "state": "speaking",
                        "level": lvl,
                        "subtitle": "Not terrible. You actually have decent taste.",
                    }
                )
                time.sleep(0.35)
            _send_hud_packet({"state": "standby", "level": 0.0, "subtitle": ""})
            time.sleep(0.5)
            # Restore saved config on HUD so unsaved preview tweaks don't linger unless saved
            _send_hud_packet({"reload_config": True})

        threading.Thread(target=_animate, daemon=True).start()

    @pyqtSlot()
    def toggleMicTest(self) -> None:
        if self._mic_testing:
            self.stopMicTest()
            return
        if not shutil.which("parecord"):
            self.toastEmitted.emit("parecord not found — install libpulse.", True)
            return

        self._mic_testing = True
        self._mic_rms = 0.0
        self.micChanged.emit()
        self._sync_setup_lock()

        def _worker() -> None:
            proc: subprocess.Popen[bytes] | None = None
            try:
                proc = subprocess.Popen(
                    [
                        "parecord",
                        "--raw",
                        "--rate=16000",
                        "--channels=1",
                        "--format=s16le",
                        "--latency-msec=40",
                        "--client-name=Kael-Settings",
                        "--stream-name=MicTest",
                    ],
                    stdout=subprocess.PIPE,
                    stderr=subprocess.DEVNULL,
                )
                self._mic_proc = proc
                chunk_bytes = 1024 * 2
                from wakeword import speech_band_rms

                while self._mic_testing and proc.stdout is not None:
                    raw = proc.stdout.read(chunk_bytes)
                    if not raw or len(raw) < 2:
                        break
                    gain = float(self._cfg.get("mic_gain", 1.0))
                    gained = apply_mic_gain(raw, gain)
                    rms = speech_band_rms(gained, 16000)
                    self._mic_rms = rms
                    self.micChanged.emit()
            except Exception:
                pass
            finally:
                if proc is not None and proc.poll() is None:
                    proc.terminate()
                    try:
                        proc.wait(timeout=1.0)
                    except Exception:
                        proc.kill()
                self._mic_proc = None
                self._mic_testing = False
                self._mic_rms = 0.0
                self.micChanged.emit()
                self._sync_setup_lock()

        self._mic_thread = threading.Thread(target=_worker, daemon=True)
        self._mic_thread.start()

    @pyqtSlot()
    def stopMicTest(self) -> None:
        self._mic_testing = False
        proc = self._mic_proc
        if proc is not None and proc.poll() is None:
            try:
                proc.terminate()
            except Exception:
                pass
        self._mic_rms = 0.0
        self.micChanged.emit()
        self._sync_setup_lock()

    # ---------- Multi-Step Guided Voice Calibration Engine ----------

    def _get_calib_listener(self) -> Any:
        from wakeword import KaelWakeWordListener

        words = [
            w.strip()
            for w in str(self._cfg.get("wake_words", "kale,kael,hey kale,hey kael")).split(",")
            if w.strip()
        ] or ["kale", "kael", "hey kale", "hey kael"]
        if (
            self._calib_wake_listener is None
            or getattr(self._calib_wake_listener, "_raw_cfg_words", None) != tuple(words)
        ):
            listener = KaelWakeWordListener(
                keywords=words,
                min_confidence=float(self._cfg.get("wake_confidence", 0.78)),
                min_rms=float(self._cfg.get("wake_min_rms", 320)),
                mic_gain=float(self._cfg.get("mic_gain", 1.0)),
            )
            listener._raw_cfg_words = tuple(words)  # type: ignore[attr-defined]
            self._calib_wake_listener = listener
        return self._calib_wake_listener

    def _compute_siri_bars(self, pcm_bytes: bytes, prev_bars: list[float], norm_ref: float = 2400.0) -> list[float]:
        """Compute 24 smooth symmetric waveform bars from a 16-bit PCM chunk."""
        if not pcm_bytes or len(pcm_bytes) < 96:
            return [max(0.06, b * 0.72) for b in prev_bars]
        arr = np.frombuffer(pcm_bytes, dtype=np.int16).astype(np.float32)
        arr = arr - float(np.mean(arr))
        slices = np.array_split(arr, 12)
        half: list[float] = []
        for idx, sl in enumerate(slices):
            r = float(np.sqrt(np.mean(sl * sl))) if sl.size else 0.0
            # Gentle center emphasis envelope like Siri / Apple Voice Memos
            taper = 0.52 + 0.48 * math.sin(math.pi * (idx + 0.5) / 12.0)
            norm = min(1.0, (r / max(norm_ref, 200.0)) * 1.35) * taper
            half.append(max(0.06, min(1.0, norm)))
        # Mirror outward from center for organic symmetry with slight temporal variation
        mirrored = half[:6] + half[6:][::-1] + half[6:] + half[:6][::-1]
        out: list[float] = []
        for prev, cur in zip(prev_bars, mirrored):
            smoothed = prev * 0.48 + cur * 0.52 if cur >= prev else prev * 0.65 + cur * 0.35
            out.append(round(max(0.06, min(1.0, smoothed)), 3))
        return out

    @staticmethod
    def _pretty_transcript(text: str) -> str:
        if not text:
            return ""
        words = text.strip().split()
        out = ["Kael" if w.lower() in ("kale", "kael") else w for w in words]
        return " ".join(out)

    @pyqtSlot()
    def openCalibrationModal(self) -> None:
        self.stopVoicePreview()
        self.stopMicTest()
        self._calib_modal_open = True
        self._calib_dirty_session = False
        self._calib_results = self._snapshot_calib_results(self._cfg)
        if not self._calib_running:
            self._calib_step = 0
            self._calib_progress = 0.0
            self._calib_live_level = 0.0
            self._calib_live_rms = 0.0
            self._calib_waveform = [0.08] * 24
            self._calib_step_title = "Guided Voice & Microphone Calibration"
            self._calib_prompt = "Tune Kael to your voice, mic & room acoustics"
            self._calib_hint = (
                "Captures 2.5s of room silence and 3 guided phrases to automatically optimize "
                "input gain, noise-gate threshold, Vosk wake confidence, and Hybrid VAD speed."
            )
            self._calib_status = "Ready — click Start Calibration"
            self._calib_transcript = ""
            self._calib_step_passed = False
        self._sync_setup_lock()
        self.calibChanged.emit()

    @pyqtSlot(bool)
    def closeCalibrationModal(self, restart_if_needed: bool = True) -> None:
        was_dirty = self._calib_dirty_session
        self._calib_dirty_session = False
        self.stopVoiceCalibration()
        self._calib_modal_open = False
        self.calibChanged.emit()

        def _release_and_restart() -> None:
            time.sleep(0.45)
            self._sync_setup_lock()
            if restart_if_needed and was_dirty and self._kael_running and not self._in_welcome_wizard:
                _run_quick(["systemctl", "--user", "restart", "kael.service"], timeout=10.0)
                self.refreshStatus()

        threading.Thread(target=_release_and_restart, daemon=True).start()

    @pyqtSlot()
    def stopVoiceCalibration(self) -> None:
        with self._calib_lock:
            self._calib_gen += 1
            proc = self._calib_proc
            self._calib_proc = None
        if proc is not None and proc.poll() is None:
            try:
                proc.terminate()
            except Exception:
                pass
        if self._calib_running:
            self._calib_running = False
            self._calib_live_level = 0.0
            self._calib_live_rms = 0.0
            self._calib_waveform = [0.08] * 24
            self.calibChanged.emit()
            self._sync_setup_lock()

    @pyqtSlot()
    def resetCalibrationDefaults(self) -> None:
        was_verifying = self._calib_running and self._calib_step == 5
        self.stopVoiceCalibration()
        defaults = default_config()
        patch = {
            "voice_calibrated": False,
            "mic_gain": defaults["mic_gain"],
            "ambient_noise_rms": defaults["ambient_noise_rms"],
            "speech_rms_avg": defaults["speech_rms_avg"],
            "speech_rms_peak": defaults["speech_rms_peak"],
            "noise_gate_rms": defaults["noise_gate_rms"],
            "wake_min_rms": defaults["wake_min_rms"],
            "wake_confidence": defaults["wake_confidence"],
            "hybrid_vad_enabled": defaults["hybrid_vad_enabled"],
            "local_silence_ms": defaults["local_silence_ms"],
            "vad_start_sensitivity": defaults["vad_start_sensitivity"],
            "vad_end_sensitivity": defaults["vad_end_sensitivity"],
            "vad_prefix_padding_ms": defaults["vad_prefix_padding_ms"],
            "vad_silence_duration_ms": defaults["vad_silence_duration_ms"],
        }
        self._cfg = save_config(patch)
        self._calib_dirty_session = True
        self._calib_results = self._snapshot_calib_results(self._cfg, preset_label="Default Profile")
        self._calib_verify_triggered = False
        self._calib_verify_conf = 0.0
        self._calib_verify_count = 0
        self._calib_verify_text = "Restored default audio, gain & Hybrid VAD parameters."
        self._calib_status = "Defaults restored"
        self.calibrationApplied.emit(json.dumps(patch))
        self.calibChanged.emit()
        self.toastEmitted.emit("Reset voice calibration & VAD parameters to defaults.", False)
        if was_verifying:
            self.startVerificationOnly()
        elif self._kael_running and not self._calib_modal_open and not self._in_welcome_wizard:
            threading.Thread(
                target=lambda: _run_quick(["systemctl", "--user", "restart", "kael.service"], timeout=10.0),
                daemon=True,
            ).start()

    @pyqtSlot()
    def startVoiceCalibration(self) -> None:
        self._launch_calibration_worker(verify_only=False)

    @pyqtSlot()
    def startVerificationOnly(self) -> None:
        self._launch_calibration_worker(verify_only=True)

    def _launch_calibration_worker(self, verify_only: bool) -> None:
        if not shutil.which("parecord"):
            self.toastEmitted.emit("parecord not found — install libpulse to calibrate.", True)
            return
        self.stopVoicePreview()
        self.stopMicTest()

        with self._calib_lock:
            self._calib_gen += 1
            my_gen = self._calib_gen
            old_proc = self._calib_proc
            self._calib_proc = None
        if old_proc is not None and old_proc.poll() is None:
            try:
                old_proc.terminate()
            except Exception:
                pass

        self._calib_running = True
        self._calib_step_passed = False
        self._calib_verify_triggered = False
        self._calib_verify_conf = 0.0
        self._calib_verify_count = 0
        self._calib_transcript = ""
        self._calib_waveform = [0.08] * 24
        if verify_only:
            self._calib_step = 5
            self._calib_progress = 1.0
            self._calib_step_title = "Live Trigger & Confidence Verification"
            self._calib_prompt = "Say “Hey Kael” to test real-time trigger"
            self._calib_hint = "Listening with your active gain, noise gate & Vosk confidence thresholds."
            self._calib_status = "Initializing offline Vosk listener..."
            self._calib_verify_text = "Listening — say “Hey Kael” at normal speaking volume..."
        else:
            self._calib_step = 1
            self._calib_progress = 0.0
            self._calib_step_title = "Step 1 of 4 · Ambient Noise Floor"
            self._calib_prompt = "Stay quiet for 2.5 seconds..."
            self._calib_hint = "Measuring baseline room silence over PipeWire so Kael ignores fan & room hum."
            self._calib_status = "Sampling room silence..."
        self._sync_setup_lock()
        self.calibChanged.emit()

        def _worker() -> None:
            proc: subprocess.Popen[bytes] | None = None
            chunk_samples = 1024  # 64ms at 16kHz
            chunk_bytes = chunk_samples * 2

            def _alive() -> bool:
                return my_gen == self._calib_gen and self._calib_running

            def _play_and_drain(chime: bytes, pause_sec: float = 0.55) -> None:
                if not _alive() or proc is None or proc.stdout is None:
                    return
                threading.Thread(target=_play_chime_sync, args=(chime,), daemon=True).start()
                end_t = time.monotonic() + pause_sec
                while _alive() and time.monotonic() < end_t:
                    raw_skip = proc.stdout.read(chunk_bytes)
                    if not raw_skip:
                        break
                    self._calib_waveform = self._compute_siri_bars(b"", self._calib_waveform)
                    self._calib_live_level = max(0.0, self._calib_live_level * 0.65)
                    self.calibChanged.emit()

            try:
                import vosk
                from wakeword import speech_band_rms

                listener = self._get_calib_listener()
                if not _alive():
                    return

                proc = subprocess.Popen(
                    [
                        "parecord",
                        "--raw",
                        "--rate=16000",
                        "--channels=1",
                        "--format=s16le",
                        "--latency-msec=30",
                        "--client-name=Kael-Settings",
                        "--stream-name=VoiceCalibration",
                    ],
                    stdout=subprocess.PIPE,
                    stderr=subprocess.DEVNULL,
                )
                with self._calib_lock:
                    if not _alive():
                        proc.terminate()
                        return
                    self._calib_proc = proc

                assert proc.stdout is not None

                # Discard initial 2 chunks (~128ms) of PipeWire stream startup transient
                for _ in range(2):
                    if not _alive():
                        return
                    _ = proc.stdout.read(chunk_bytes)

                if not verify_only:
                    # ==================== STEP 1: 2.5s AMBIENT NOISE FLOOR ====================
                    total_ambient_chunks = 40  # ~2.56 seconds
                    amb_voice_vals: list[float] = []
                    amb_broad_vals: list[float] = []

                    for idx in range(total_ambient_chunks):
                        if not _alive():
                            return
                        raw = proc.stdout.read(chunk_bytes)
                        if not raw or len(raw) < chunk_bytes:
                            break
                        v_rms = voice_energy_rms(raw, 16000)
                        b_rms = pcm_rms(raw)
                        amb_voice_vals.append(v_rms if v_rms > 0.0 else b_rms * 0.5)
                        amb_broad_vals.append(b_rms)

                        rem = max(0.0, 2.5 - (idx + 1) * 0.064)
                        self._calib_progress = min(1.0, (idx + 1) / float(total_ambient_chunks))
                        self._calib_live_rms = round(b_rms, 1)
                        self._calib_live_level = min(1.0, b_rms / 1200.0)
                        self._calib_waveform = self._compute_siri_bars(raw, self._calib_waveform, norm_ref=900.0)
                        self._calib_status = f"Measuring ambient room floor... {rem:.1f}s"
                        self.calibChanged.emit()

                    if not _alive():
                        return

                    raw_ambient_rms = (
                        max(12.0, float(np.percentile(amb_voice_vals, 75)))
                        if amb_voice_vals
                        else 45.0
                    )
                    self._calib_progress = 1.0
                    self._calib_step_passed = True
                    self._calib_status = (
                        f"✓ Ambient noise floor locked at {int(round(raw_ambient_rms))} RMS"
                    )
                    self.calibChanged.emit()
                    _play_and_drain(CALIB_STEP_CHIME, pause_sec=0.60)

                    # ==================== STEPS 2-4: GUIDED WAKE & COMMAND PHRASES ====================
                    all_speech_rms: list[float] = []
                    all_speech_peaks: list[int] = []
                    phrase_pcms: list[bytes] = []
                    step_wake_confs: list[float] = []

                    speech_floor = max(raw_ambient_rms * 2.25 + 22.0, 50.0)

                    for p_spec in CALIBRATION_PHRASES:
                        if not _alive():
                            return
                        step_num = int(p_spec["step"])
                        min_sp_chunks = int(p_spec["min_speech_chunks"])
                        attempt = 0

                        while _alive():
                            attempt += 1
                            self._calib_step = step_num
                            self._calib_step_title = str(p_spec["title"])
                            self._calib_prompt = str(p_spec["prompt"])
                            self._calib_hint = str(p_spec["hint"])
                            self._calib_step_passed = False
                            self._calib_progress = 0.06
                            self._calib_transcript = ""
                            self._calib_status = (
                                "Listening — speak the phrase clearly..."
                                if attempt == 1
                                else "Try saying the phrase once more (start with “Hey Kael”)..."
                            )
                            self.calibChanged.emit()

                            wake_rec = vosk.KaldiRecognizer(listener._model, 16000, listener._grammar)
                            wake_rec.SetWords(True)
                            wake_rec.SetPartialWords(True)
                            full_rec = vosk.KaldiRecognizer(listener._model, 16000)
                            full_rec.SetWords(True)
                            full_rec.SetPartialWords(True)

                            started = False
                            onset_cnt = 0
                            silence_cnt = 0
                            speech_rms_buf: list[float] = []
                            speech_peak_buf: list[int] = []
                            utterance_pcm = bytearray()
                            pre_buf: deque[bytes] = deque(maxlen=4)
                            best_conf = 0.0
                            provisional_gain = 2.0 if raw_ambient_rms < 30.0 else 1.25

                            while _alive():
                                raw = proc.stdout.read(chunk_bytes)
                                if not raw or len(raw) < chunk_bytes:
                                    return

                                v_rms = voice_energy_rms(raw, 16000)
                                b_rms = pcm_rms(raw)
                                eff_rms = max(v_rms, b_rms * 0.75)
                                pk = pcm_peak(raw)

                                self._calib_live_rms = round(eff_rms, 1)
                                self._calib_live_level = min(1.0, eff_rms / 2600.0)
                                self._calib_waveform = self._compute_siri_bars(
                                    raw, self._calib_waveform, norm_ref=2200.0
                                )

                                if not started:
                                    pre_buf.append(raw)
                                    if eff_rms >= speech_floor:
                                        onset_cnt += 1
                                        if onset_cnt >= 2:
                                            started = True
                                            for pb in pre_buf:
                                                utterance_pcm.extend(pb)
                                                pb_boost = apply_mic_gain(pb, provisional_gain)
                                                wake_rec.AcceptWaveform(pb_boost)
                                                full_rec.AcceptWaveform(pb_boost)
                                            pre_buf.clear()
                                    else:
                                        onset_cnt = 0
                                    self.calibChanged.emit()
                                    continue

                                # Actively recording spoken phrase
                                utterance_pcm.extend(raw)
                                boosted = apply_mic_gain(raw, provisional_gain)

                                if eff_rms >= speech_floor * 0.78:
                                    silence_cnt = 0
                                    speech_rms_buf.append(eff_rms)
                                    speech_peak_buf.append(pk)
                                else:
                                    silence_cnt += 1

                                if wake_rec.AcceptWaveform(boosted):
                                    w_res = json.loads(wake_rec.Result())
                                    cand = listener.score_wake_candidates(w_res.get("result"))
                                    if cand is not None and cand[1] > best_conf:
                                        best_conf = cand[1]
                                else:
                                    w_pres = json.loads(wake_rec.PartialResult())
                                    cand = listener.score_wake_candidates(w_pres.get("partial_result"))
                                    if cand is not None and cand[1] > best_conf:
                                        best_conf = cand[1]

                                if full_rec.AcceptWaveform(boosted):
                                    f_res = json.loads(full_rec.Result())
                                    txt = str(f_res.get("text", "")).strip()
                                    if txt:
                                        self._calib_transcript = self._pretty_transcript(txt)
                                else:
                                    f_pres = json.loads(full_rec.PartialResult())
                                    ptxt = str(f_pres.get("partial", "")).strip()
                                    if ptxt:
                                        self._calib_transcript = self._pretty_transcript(ptxt)

                                target_prog = min(
                                    0.90,
                                    0.14 + 0.76 * (len(speech_rms_buf) / float(max(min_sp_chunks + 4, 8))),
                                )
                                self._calib_progress = max(self._calib_progress, round(target_prog, 3))
                                self._calib_status = "Capturing voice profile..."
                                self.calibChanged.emit()

                                # End of phrase: ~512ms of quiet after enough speech, or 5.5s max
                                enough_speech = len(speech_rms_buf) >= min_sp_chunks
                                timed_out = len(utterance_pcm) >= (chunk_bytes * 86)
                                aborted_short = silence_cnt >= 12 and not enough_speech

                                if (enough_speech and silence_cnt >= 8) or timed_out or aborted_short:
                                    break

                            if not _alive():
                                return

                            # Finalize Vosk lattices for this phrase
                            w_final = json.loads(wake_rec.FinalResult())
                            cand_f = listener.score_wake_candidates(w_final.get("result"))
                            if cand_f is not None and cand_f[1] > best_conf:
                                best_conf = cand_f[1]

                            f_final = json.loads(full_rec.FinalResult())
                            ftxt = str(f_final.get("text", "")).strip()
                            if ftxt and len(ftxt) >= len(self._calib_transcript):
                                self._calib_transcript = self._pretty_transcript(ftxt)

                            if len(speech_rms_buf) < max(3, min_sp_chunks - 2):
                                # Too brief (e.g. accidental cough/tap) -> retry step cleanly
                                continue

                            # Re-score raw PCM at auto-normalized level so quiet laptop mics score fairly
                            avg_p_rms = float(np.mean(speech_rms_buf))
                            auto_g = max(0.6, min(3.6, 1250.0 / max(avg_p_rms, 40.0)))
                            verify_rec = vosk.KaldiRecognizer(listener._model, 16000, listener._grammar)
                            verify_rec.SetWords(True)
                            norm_pcm = apply_mic_gain(bytes(utterance_pcm), auto_g)
                            verify_rec.AcceptWaveform(norm_pcm)
                            vr = json.loads(verify_rec.FinalResult())
                            vc = listener.score_wake_candidates(vr.get("result"))
                            if vc is not None and vc[1] > best_conf:
                                best_conf = vc[1]

                            if best_conf < 0.42 and attempt < 2:
                                # Ask user once to repeat if wake word wasn't heard
                                continue

                            eff_conf = best_conf if best_conf > 0.0 else 0.78
                            all_speech_rms.extend(speech_rms_buf)
                            all_speech_peaks.extend(speech_peak_buf)
                            phrase_pcms.append(bytes(utterance_pcm))
                            step_wake_confs.append(eff_conf)

                            self._calib_progress = 1.0
                            self._calib_step_passed = True
                            self._calib_status = (
                                f"✓ Captured · Vosk confidence {int(round(eff_conf * 100))}% "
                                f"· {int(round(avg_p_rms))} raw RMS"
                            )
                            self.calibChanged.emit()
                            _play_and_drain(CALIB_STEP_CHIME, pause_sec=0.60)
                            break

                    if not _alive():
                        return

                    # ==================== COMPUTE & SAVE OPTIMAL PARAMETERS ====================
                    raw_sp_avg = float(np.median(all_speech_rms)) if all_speech_rms else 550.0
                    max_pk = int(max(all_speech_peaks)) if all_speech_peaks else 4000
                    p98_pk = int(np.percentile(all_speech_peaks, 98)) if all_speech_peaks else max_pk

                    # Boost quiet mics toward ~1,250 RMS while keeping peak safely <= 27,000 (-1.7 dBFS)
                    desired_gain = 1250.0 / max(raw_sp_avg, 45.0)
                    headroom_gain = 27000.0 / max(float(max(p98_pk, int(max_pk * 0.92))), 250.0)
                    optimal_gain = max(0.45, min(3.60, min(desired_gain, headroom_gain)))
                    optimal_gain = round(optimal_gain * 20.0) / 20.0
                    if 0.94 <= optimal_gain <= 1.06:
                        optimal_gain = 1.0

                    # Re-validate Vosk wake-word confidence across all 3 phrases at final optimal_gain
                    post_confs: list[float] = []
                    for pcm_buf in phrase_pcms:
                        g_pcm = apply_mic_gain(pcm_buf, optimal_gain)
                        v_rec = vosk.KaldiRecognizer(listener._model, 16000, listener._grammar)
                        v_rec.SetWords(True)
                        v_rec.AcceptWaveform(g_pcm)
                        vres = json.loads(v_rec.FinalResult())
                        vc = listener.score_wake_candidates(vres.get("result"))
                        if vc is not None and vc[1] > 0.0:
                            post_confs.append(vc[1])
                    if not post_confs:
                        post_confs = step_wake_confs or [0.86]

                    measured_avg_conf = float(np.mean(post_confs))
                    measured_min_conf = float(np.min(post_confs))
                    tuned_wake_conf = round(max(0.54, min(0.82, measured_min_conf - 0.12)), 2)

                    cal_ambient = max(12, min(800, int(round(raw_ambient_rms * optimal_gain))))
                    cal_speech_avg = max(
                        cal_ambient + 90,
                        min(8000, int(round(raw_sp_avg * optimal_gain))),
                    )
                    cal_speech_peak = max(
                        cal_speech_avg,
                        min(32767, int(round(max_pk * optimal_gain))),
                    )

                    # Position dynamic noise gate at the dB geometric midpoint between ambient & speech
                    geom_mid = math.sqrt(float(cal_ambient) * float(cal_speech_avg))
                    cal_noise_gate = int(
                        round(
                            max(
                                cal_ambient * 2.0 + 20.0,
                                min(cal_speech_avg * 0.55, geom_mid * 0.92),
                            )
                        )
                    )
                    cal_noise_gate = max(40, min(1400, cal_noise_gate))
                    cal_wake_min_rms = max(65, min(1100, int(round(cal_noise_gate * 1.22))))

                    snr_db = round(20.0 * math.log10(max(cal_speech_avg, 1) / max(cal_ambient, 1)), 1)
                    if snr_db >= 18.0:
                        preset_label = "Crisp Studio / Quiet Room"
                        local_silence_ms = 240
                        vad_start = "HIGH"
                        vad_end = "HIGH"
                        vad_pad = 30
                        vad_sil = 200
                    elif snr_db >= 11.5:
                        preset_label = "Balanced Room"
                        local_silence_ms = 290
                        vad_start = "HIGH"
                        vad_end = "HIGH"
                        vad_pad = 35
                        vad_sil = 220
                    else:
                        preset_label = "Noise-Hardened"
                        local_silence_ms = 350
                        vad_start = "LOW"
                        vad_end = "HIGH"
                        vad_pad = 45
                        vad_sil = 260

                    patch: dict[str, Any] = {
                        "voice_calibrated": True,
                        "mic_gain": optimal_gain,
                        "ambient_noise_rms": cal_ambient,
                        "speech_rms_avg": cal_speech_avg,
                        "speech_rms_peak": cal_speech_peak,
                        "noise_gate_rms": cal_noise_gate,
                        "wake_min_rms": cal_wake_min_rms,
                        "wake_confidence": tuned_wake_conf,
                        "hybrid_vad_enabled": True,
                        "local_silence_ms": local_silence_ms,
                        "vad_start_sensitivity": vad_start,
                        "vad_end_sensitivity": vad_end,
                        "vad_prefix_padding_ms": vad_pad,
                        "vad_silence_duration_ms": vad_sil,
                    }
                    self._cfg = save_config(patch)
                    self._calib_dirty_session = True
                    self._calib_results = self._snapshot_calib_results(
                        self._cfg,
                        measured_conf=measured_avg_conf,
                        preset_label=preset_label,
                    )
                    self.calibrationApplied.emit(json.dumps(patch))
                    self.toastEmitted.emit(
                        f"Voice calibrated! Gain {optimal_gain:.2f}× · Gate {cal_noise_gate} RMS · {preset_label}",
                        False,
                    )
                    _play_and_drain(CALIB_DONE_CHIME, pause_sec=0.55)

                # ==================== STEP 5: LIVE REAL-TIME VERIFICATION ====================
                if not _alive():
                    return

                listener.min_confidence = float(self._cfg.get("wake_confidence", 0.78))
                listener.min_rms = float(self._cfg.get("wake_min_rms", 320))
                listener.mic_gain = float(self._cfg.get("mic_gain", 1.0))

                self._calib_step = 5
                self._calib_step_passed = True
                self._calib_progress = 1.0
                self._calib_step_title = "Calibration Complete · Live Verification"
                self._calib_prompt = "Say “Hey Kael” to verify real-time trigger"
                self._calib_hint = (
                    "Speak naturally to test your calibrated gain, dynamic noise gate, and Vosk confidence live."
                )
                self._calib_status = "Live verification active"
                self._calib_verify_triggered = False
                self._calib_verify_text = "Listening — say “Hey Kael” anytime to test..."
                self.calibChanged.emit()

                rec = vosk.KaldiRecognizer(listener._model, 16000, listener._grammar)
                rec.SetWords(True)
                rec.SetPartialWords(True)
                recent_rms: deque[tuple[float, float]] = deque(maxlen=22)
                partial_hits = 0
                last_partial_kw = ""
                flash_until = 0.0

                while _alive():
                    raw = proc.stdout.read(chunk_bytes)
                    if not raw or len(raw) < chunk_bytes:
                        break
                    now = time.monotonic()
                    if self._calib_verify_triggered and now >= flash_until:
                        self._calib_verify_triggered = False
                        self._calib_verify_text = "Ready — say “Hey Kael” again to re-test..."

                    gained = apply_mic_gain(raw, listener.mic_gain)
                    s_rms = speech_band_rms(gained, 16000)
                    v_rms = voice_energy_rms(gained, 16000)
                    disp_rms = max(s_rms, v_rms)

                    recent_rms.append((now, s_rms))
                    cutoff = now - 1.4
                    while recent_rms and recent_rms[0][0] < cutoff:
                        recent_rms.popleft()
                    vals = [v for _, v in recent_rms]
                    sustained_rms = sorted(vals)[-2] if len(vals) >= 2 else s_rms

                    self._calib_live_rms = round(disp_rms, 1)
                    self._calib_live_level = min(1.0, disp_rms / 2400.0)
                    self._calib_waveform = self._compute_siri_bars(
                        gained, self._calib_waveform, norm_ref=2200.0
                    )

                    fired_match: tuple[str, float] | None = None
                    if rec.AcceptWaveform(gained):
                        partial_hits = 0
                        last_partial_kw = ""
                        res = json.loads(rec.Result())
                        fired_match = listener._match_words(
                            res.get("result"),
                            sustained_rms,
                            is_partial=False,
                        )
                        recent_rms.clear()
                    else:
                        pres = json.loads(rec.PartialResult())
                        pm = listener._match_words(
                            pres.get("partial_result"),
                            sustained_rms,
                            is_partial=True,
                        )
                        if pm is not None:
                            kw, conf = pm
                            if kw == last_partial_kw:
                                partial_hits += 1
                            else:
                                last_partial_kw = kw
                                partial_hits = 1
                            needed = 3 if " " in kw else 4
                            if partial_hits >= needed:
                                fired_match = (kw, conf)
                                rec.Reset()
                                partial_hits = 0
                                last_partial_kw = ""
                        else:
                            partial_hits = 0
                            last_partial_kw = ""

                    if fired_match is not None:
                        kw_disp = self._pretty_transcript(fired_match[0])
                        conf_val = float(fired_match[1])
                        self._calib_verify_triggered = True
                        self._calib_verify_conf = round(conf_val, 2)
                        self._calib_verify_count += 1
                        self._calib_verify_text = (
                            f"✓ Triggered “{kw_disp}” · {int(round(conf_val * 100))}% confidence "
                            f"· {int(round(sustained_rms))} RMS"
                        )
                        flash_until = time.monotonic() + 2.0
                        self.calibChanged.emit()
                        _play_and_drain(CALIB_STEP_CHIME, pause_sec=0.45)
                        recent_rms.clear()
                        continue

                    self.calibChanged.emit()
            except Exception as exc:
                if _alive():
                    self._calib_status = f"Calibration error: {str(exc)[:80]}"
                    self.toastEmitted.emit(f"Calibration error: {str(exc)[:80]}", True)
                    self.calibChanged.emit()
            finally:
                if proc is not None and proc.poll() is None:
                    try:
                        proc.terminate()
                        proc.wait(timeout=1.0)
                    except Exception:
                        try:
                            proc.kill()
                        except Exception:
                            pass
                with self._calib_lock:
                    if self._calib_proc is proc:
                        self._calib_proc = None
                    if my_gen == self._calib_gen:
                        self._calib_running = False
                        self._calib_live_level = 0.0
                        self._calib_live_rms = 0.0
                        self._calib_waveform = [0.08] * 24
                        self.calibChanged.emit()
                        self._sync_setup_lock()

        threading.Thread(target=_worker, daemon=True).start()

    def cleanupOnQuit(self) -> None:
        self.stopVoicePreview()
        self.stopMicTest()
        self.stopVoiceCalibration()
        _remove_setup_lock()

    # ---------- Service & desktop actions ----------

    @pyqtSlot()
    def wakeKael(self) -> None:
        code, _ = _run_quick(
            ["systemctl", "--user", "kill", "-s", "SIGUSR1", "--kill-who=main", "kael.service"]
        )
        if code == 0:
            self.toastEmitted.emit("Woke Kael!", False)
        else:
            self.toastEmitted.emit("Kael isn't running — start the daemon first.", True)

    @pyqtSlot()
    def restartServices(self) -> None:
        def _worker() -> None:
            code, err = _run_quick(
                ["systemctl", "--user", "restart", "kael-hud.service", "kael.service"],
                timeout=10.0,
            )
            self.refreshStatus()
            if code == 0:
                self.toastEmitted.emit("Kael & HUD restarted cleanly!", False)
            else:
                self.toastEmitted.emit(f"Restart failed: {err[:80]}", True)

        threading.Thread(target=_worker, daemon=True).start()

    @pyqtSlot(bool)
    def setDaemonRunning(self, enable: bool) -> None:
        if self._daemon_busy:
            return
        self._daemon_busy = True
        self.statusChanged.emit()

        def _worker() -> None:
            try:
                if enable:
                    code, err = _run_quick(
                        ["systemctl", "--user", "start", "kael-hud.service", "kael.service"],
                        timeout=10.0,
                    )
                else:
                    code, err = _run_quick(
                        ["systemctl", "--user", "stop", "kael.service", "kael-hud.service"],
                        timeout=10.0,
                    )
                if code == 0:
                    self._kael_running = enable
                    self._hud_running = enable
                    self.toastEmitted.emit(
                        "Kael enabled & ready!" if enable else "Kael disabled — background services & mic stopped.",
                        False,
                    )
                else:
                    self.toastEmitted.emit(f"Action failed: {err[:80]}", True)
            finally:
                self._daemon_busy = False
                self.statusChanged.emit()
                self.refreshStatus()

        threading.Thread(target=_worker, daemon=True).start()

    @pyqtSlot(bool)
    def setAutostart(self, enable: bool) -> None:
        def _worker() -> None:
            verb = "enable" if enable else "disable"
            code, err = _run_quick(
                ["systemctl", "--user", verb, "kael-hud.service", "kael.service"],
                timeout=6.0,
            )
            self.refreshStatus()
            if code == 0:
                self.toastEmitted.emit(
                    "Auto-start on login enabled." if enable else "Auto-start disabled.",
                    False,
                )
            else:
                self.toastEmitted.emit(f"Failed: {err[:80]}", True)

        threading.Thread(target=_worker, daemon=True).start()

    @pyqtSlot(str)
    def addMemory(self, fact: str) -> None:
        fact = fact.strip()
        if not fact:
            return
        NOTES_DIR.mkdir(parents=True, exist_ok=True)
        mems = load_memories()
        if fact not in mems:
            mems.append(fact)
            mems = mems[-50:]
            MEMORY_FILE.write_text(json.dumps(mems, indent=2, ensure_ascii=False), encoding="utf-8")
        self._memories = mems
        self.memoriesChanged.emit()
        self.toastEmitted.emit("Saved memory.", False)

    @pyqtSlot(int)
    def deleteMemory(self, index: int) -> None:
        mems = load_memories()
        if 0 <= index < len(mems):
            mems.pop(index)
            NOTES_DIR.mkdir(parents=True, exist_ok=True)
            MEMORY_FILE.write_text(json.dumps(mems, indent=2, ensure_ascii=False), encoding="utf-8")
            self._memories = mems
            self.memoriesChanged.emit()
            self.toastEmitted.emit("Removed memory.", False)

    @pyqtSlot()
    def openNotesFolder(self) -> None:
        NOTES_DIR.mkdir(parents=True, exist_ok=True)
        subprocess.Popen(
            ["xdg-open", str(NOTES_DIR)],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )

    @pyqtSlot()
    def openLogsTerminal(self) -> None:
        term = (
            shutil.which("kitty")
            or shutil.which("ghostty")
            or shutil.which("alacritty")
            or shutil.which("konsole")
            or shutil.which("gnome-terminal")
            or shutil.which("foot")
        )
        if not term:
            self.toastEmitted.emit("No terminal emulator found.", True)
            return
        cmd = [term, "-e", "journalctl", "--user", "-u", "kael.service", "-u", "kael-hud.service", "-f"]
        subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)

    @pyqtSlot(str)
    def openUrl(self, url: str) -> None:
        subprocess.Popen(
            ["xdg-open", url],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )


def main() -> None:
    parser = argparse.ArgumentParser(description="Kael Settings & Onboarding App")
    parser.add_argument(
        "--welcome",
        action="store_true",
        help="Open directly on the First-Run Welcome Setup Wizard",
    )
    args, qt_args = parser.parse_known_args()

    app = QGuiApplication([sys.argv[0], *qt_args])
    app.setApplicationName("Kael Settings")
    app.setApplicationDisplayName("Kael Settings")
    app.setDesktopFileName("kael-settings")

    icon_path = PROJECT_DIR / "ui" / "kael-icon.svg"
    if icon_path.exists():
        app.setWindowIcon(QIcon(str(icon_path)))

    backend = KaelSettingsBackend(force_welcome=args.welcome, parent=app)
    app.aboutToQuit.connect(backend.cleanupOnQuit)

    engine = QQmlApplicationEngine()
    engine.rootContext().setContextProperty("backend", backend)
    qml_path = PROJECT_DIR / "ui" / "SettingsApp.qml"
    engine.load(QUrl.fromLocalFile(str(qml_path)))

    if not engine.rootObjects():
        print(f"Error: Failed to load QML UI at {qml_path}", file=sys.stderr)
        sys.exit(1)

    rc = app.exec()
    del engine
    sys.exit(rc)


if __name__ == "__main__":
    main()
