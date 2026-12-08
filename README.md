<p align="center">
  <img src="assets/kael-hero.svg" alt="Kael — Always-Listening Linux AI Voice Assistant" width="100%" />
</p>

<p align="center">
  <a href="https://github.com/BongooHi/kael/releases"><img src="https://img.shields.io/badge/release-Kael%201.1.0-CBA6F7?style=for-the-badge" alt="Release Kael 1.1.0" /></a>
  <a href="LICENSE"><img src="https://img.shields.io/badge/license-MIT-A6E3A1?style=for-the-badge" alt="MIT License" /></a>
  <img src="https://img.shields.io/badge/Linux-Wayland%20%2F%20PipeWire-74C7EC?style=for-the-badge&logo=linux&logoColor=white" alt="Linux Wayland PipeWire" />
  <img src="https://img.shields.io/badge/Python-3.11%2B-89B4FA?style=for-the-badge&logo=python&logoColor=white" alt="Python 3.11+" />
  <img src="https://img.shields.io/badge/UI-Qt6%20QML%20%2B%20GTK4%20OpenGL-FAB387?style=for-the-badge" alt="Qt6 QML + GTK4 OpenGL" />
</p>

<p align="center">
  <a href="#-demo">Demo</a> •
  <a href="#-features">Features</a> •
  <a href="#-quick-install">Quick Install</a> •
  <a href="#-architecture">Architecture</a> •
  <a href="#-hotkeys--commands">Hotkeys & Commands</a> •
  <a href="#-configuration--privacy">Privacy</a> •
  <a href="#-credits--socials">Credits</a>
</p>

---

**Kael** is an always-listening, low-latency AI voice assistant built for modern Linux desktops. It pairs **offline local wake-word detection (Vosk)** with **Google's Gemini 4 Live API (Hybrid VAD)**, **native PipeWire/PulseAudio async streams**, a hardware-accelerated **OpenGL screen-edge glow HUD** with live dual captions & floating image cards, **24 safe desktop automation tools**, and a cross-desktop **Qt6 QML Settings & Guided Voice Calibration App**.

> [!NOTE]
> This project is completely made by AI, only maintained by a human so this project is expected to get frequently updated and Kael will forever be free. Any feedback is welcome!

---

## 🎬 Demo

https://github.com/user-attachments/assets/ac836aa4-a4a1-4b77-a549-70d57852e9be

*a bit janky of an video.*

---

## ✨ Features

| Category | What Kael Does |
| :--- | :--- |
| **Offline Wake Word** | Runs locally via **Vosk** (`"Kael"`, `"Hey Kael"`, or your own custom phrases) with rolling close-mic loudness gating, confidence checks, and automatic **Setup Mode** pause while tweaking settings or testing voices. |
| **Low-Latency Voice & Smart Barge-In** | Native `parecord` / `pacat` PipeWire streams (zero ALSA `mmap` xruns), speech-band (`350–3400 Hz`) barge-in that rejects desk/touchpad thuds, and exact real-time speaker playhead tracking. |
| **GPU Edge-Glow HUD** | Hardware-accelerated GTK4 + OpenGL GLSL border glow with **7 live themes** (*Apple Rainbow*, *Cyber Cyan*, *Neon Sunset*, *Emerald Aurora*, *Crimson Pulse*, *Violet Nebula*, *Monochrome Ice*), animated dual word-by-word captions, floating on-screen image cards, and click-anywhere-to-dismiss. |
| **Qt6 QML Settings & Voice Calibration** | Cross-desktop Settings app with an animated 5-step **Welcome Setup Wizard**, interactive **Guided Voice & Room Calibration** (auto-tuning mic gain, dynamic noise gate, Vosk confidence & Hybrid VAD), live-streamed & locally cached voice previews, theme previewer, custom personality editor, and memory manager. |
| **Live Screen Vision & Memory** | Captures your active workspace/screen on demand (`grim` / `spectacle` / `gnome-screenshot` / `scrot`) with automatic retry & model fallback, and persists long-term memories in `notes/kael_memory.json` inside your Kael folder. |
| **24 Safe Desktop Tools** | Launch `.desktop` apps, control volume/media/brightness/Wi-Fi/Bluetooth, manage Hyprland workspaces/windows, take screenshots, display images on screen, check weather, search the web (free DuckDuckGo), set timers, manage notes, run safe bash commands, and manage Arch packages. |

---

## 🚀 Quick Install

Supports **Arch Linux** (and derivatives like CachyOS / EndeavourOS / Manjaro), **Fedora**, **Ubuntu / Debian** (and Pop!_OS / Mint), and **openSUSE**.

### Option 1 — Clone & Install (Recommended)

```bash
git clone https://github.com/BongooHi/kael.git
cd kael
./install.sh
```

### Option 2 — One-Line Install

```bash
curl -fsSL https://raw.githubusercontent.com/BongooHi/kael/main/install.sh | bash
```

### What `install.sh` Does Automatically
1. Detects your distro (`pacman`, `dnf`, `apt`, or `zypper`) and installs system packages.
2. Creates a `.venv` (`--system-site-packages`) and installs [`requirements.txt`](requirements.txt).
3. Downloads the offline Vosk wake-word model (`vosk-model-small-en-us-0.15`, ~40 MB).
4. Creates a private `.env` (`chmod 600`) without overwriting existing keys.
5. Renders portable `systemd --user` services (`kael.service` & `kael-hud.service`) and installs `kael`, `kael-settings`, `kael-wake`, and the **Kael Settings** launcher icon.
6. Opens the **Kael Welcome Setup Wizard** so you can paste your free [Google AI Studio API key](https://aistudio.google.com/apikey), preview voices, pick your glow palette, and launch Kael!

<details>
<summary>Installer Flags</summary>

```bash
./install.sh --no-sudo     # Skip OS package installation
./install.sh --no-launch   # Don't open the Welcome Setup GUI after install
./install.sh --dir ~/kael  # Install into a custom directory
```

</details>

---

## 🧠 Architecture

```mermaid
flowchart LR
    Mic["PipeWire Mic (parecord)"] --> Vosk["Offline Vosk Wake Word"]
    Vosk -- "'Kael' detected" --> Daemon["kael.py (Async Daemon)"]
    Hotkey["kael-wake (SIGUSR1)"] --> Daemon
    Daemon <--> Live["Gemini 4 Live WebSocket (Hybrid VAD)"]
    Daemon --> Speaker["PipeWire Speaker (pacat)"]
    Daemon --> Tools["tools.py (24 Safe Linux Tools)"]
    Daemon -- "UDP Socket" --> HUD["hud.py (GTK4 + OpenGL GLSL)"]
    HUD -- "Click to Dismiss (SIGUSR2)" --> Daemon
    Settings["settings_app.py (Qt6 QML)"] -- "config.json + Live Reload" --> Daemon
    Settings -- "Live Theme Reload" --> HUD
```

---

## ⌨️ Hotkeys & Commands

Bind `kael-wake` to any key shortcut on your desktop:

- **Hyprland (`hyprland.conf`):**
  ```ini
  bind = SUPER, K, exec, kael-wake
  ```
- **Hyprland (Lua config):**
  ```lua
  hl.bind("SUPER", "K", function() hl.dispatch(hl.dsp.exec_cmd("kael-wake")) end)
  ```
- **Sway (`~/.config/sway/config`):**
  ```ini
  bindsym $mod+k exec kael-wake
  ```
- **KDE Plasma / GNOME:** Create a custom keyboard shortcut running `~/.local/bin/kael-wake`.

| Command | Description |
| :--- | :--- |
| `kael-settings` | Open the **Kael Settings** app |
| `kael-settings --welcome` | Re-run the animated **Welcome Setup Wizard** |
| `kael-wake` | Wake Kael immediately via `SIGUSR1` |
| `kael --no-wakeword` | Run a direct live voice session in the terminal |
| `systemctl --user status kael.service kael-hud.service` | Check background daemon & HUD status |
| `systemctl --user restart kael.service kael-hud.service` | Restart Kael and the HUD |
| `journalctl --user -u kael.service -f` | Follow live voice & tool logs |

---

## 📝 Changelog (`v1.1.0`)

- **`gemini-4-live` Backend & Hybrid VAD:** Upgraded the Live API WebSocket client to `gemini-4-live` with tunable `automatic_activity_detection` (`start_of_speech_sensitivity`, `end_of_speech_sensitivity`, `prefix_padding_ms`, `silence_duration_ms`) and a fast local PipeWire energy detector that sends `audio_stream_end` immediately when you stop speaking.
- **Guided 4-Step Voice & Microphone Calibration Wizard:** Added an interactive calibration flow in the Welcome Setup Wizard and Settings (**✦ Recalibrate Voice**) that measures 2.5s of ambient silence plus 3 guided phrases to auto-tune software mic gain, dynamic noise gate, Vosk wake confidence, and Hybrid VAD presets, complete with live trigger verification and **Reset to Defaults**.
- **Always-On Wake-Word Disable Toggle:** Added a toggle in **Wake Word & Mic** to disable background Vosk wake-word listening for **Hotkey-Only Mode** (`kael-wake` / Settings).

---

## 🔒 Configuration & Privacy

- **Audio stays local in standby:** Only the offline **Vosk** model listens for your wake phrase — nothing is sent to the cloud until Kael wakes up.
- **API Key:** Stored locally in `.env` (`chmod 600`, gitignored).
- **Settings:** Stored in `~/.config/kael/config.json`.
- **Notes & Memories:** Stored locally in `notes/` inside your Kael folder (`notes/kael_memory.json`, gitignored).
- **Voice Preview Cache:** Stored in `~/.cache/kael/voice_previews/`.
- **Safe Command Guardrails:** `sudo`, `doas`, `mkfs`, `dd`, `shutdown`, `reboot`, and destructive disk/root commands are hard-blocked from voice execution.

---

## 🗑️ Uninstall

```bash
./uninstall.sh          # Removes services, launchers & cache (preserves notes & config)
./uninstall.sh --purge  # Also removes ~/.config/kael
```

---

## 💖 Credits & Socials

- **Created / Coded by:** Gemini
- **Maintained & Managed by:** **BongooHi**
- **License:** [MIT License](LICENSE)

<p align="left">
  <a href="https://github.com/BongooHi"><img src="https://img.shields.io/badge/GitHub-@BongooHi-181825?style=for-the-badge&logo=github&logoColor=CBA6F7" alt="GitHub" /></a>
  <a href="https://x.com/bongoo_hi"><img src="https://img.shields.io/badge/X-@bongoo__hi-181825?style=for-the-badge&logo=x&logoColor=89B4FA" alt="X" /></a>
  <a href="https://www.reddit.com/user/Bongooo_/"><img src="https://img.shields.io/badge/Reddit-u%2FBongooo__-181825?style=for-the-badge&logo=reddit&logoColor=FAB387" alt="Reddit" /></a>
</p>
