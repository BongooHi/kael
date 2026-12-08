"""Local offline wake-word detection for Kael (Vosk decoy-hardened grammar)."""

from __future__ import annotations

import asyncio
from collections import deque
import json
import os
from pathlib import Path
import time
from typing import Any

import numpy as np

from audio import AudioIO, INPUT_SAMPLE_RATE, WAKEWORD_CHUNK, apply_mic_gain
from config import load_config

VOSK_MODEL_DIR = (
    Path(__file__).resolve().parent / "models" / "vosk-model-small-en-us-0.15"
)
SETUP_LOCK_PATH = Path(
    os.environ.get("XDG_RUNTIME_DIR", f"/run/user/{os.getuid()}")
) / "kael-setup.lock"

# Identical-pronunciation spellings in Vosk's lexicon split Kaldi lattice posteriors
# 50/50 (capping word confidence at ~0.50). Canonicalize known homophone aliases so
# true utterances score ~0.90-1.00 while false matches stay low.
HOMOPHONE_CANONICAL: dict[str, str] = {
    "kael": "kale",
}

# Focused multi-phoneme English & TikTok/conversational decoy words.
# Competing words prevent Kaldi's constrained FST from forcing everyday speech
# ("okay", "call", "kill", "scale", "well", "hey guys", ...) into the wake word.
# Intentionally avoids 1-2 letter words ("a", "i", "or", "to") that fragment short
# wake words and avoids exact /keɪl/ near-homophones ("caleb", "gale", "hail").
WAKE_DECOY_WORDS: tuple[str, ...] = (
    "okay", "call", "called", "calling", "tell", "telling", "well", "hell",
    "sell", "fell", "yell", "shell", "spell", "smell", "kill", "killed",
    "killing", "skill", "still", "will", "chill", "cool", "school", "pool",
    "tool", "fool", "coal", "cold", "could", "can't", "come", "coming",
    "care", "carl", "carol", "kyle", "kelly", "kevin", "fail", "failed",
    "scale", "detail", "details", "email", "female", "girl", "world", "ball",
    "fall", "hall", "mall", "tall", "wall", "small", "real", "really", "feel",
    "deal", "steal", "wheel", "whole", "hold", "told", "gold", "sold", "like",
    "look", "little", "people", "actually", "literally", "basically",
    "seriously", "finally", "crazy", "insane",
    "hey guys", "hey everyone", "hey there", "hey wait", "hey bro", "hey man",
    "hey you", "hello", "yeah", "bro", "guys", "dude", "what", "why", "this",
    "that", "there", "here", "just", "right", "now", "let's", "going", "want",
    "know", "think", "good", "great", "check", "watch", "wait", "stop",
    "never", "always", "friend", "home", "video", "music",
)


def speech_band_rms(raw: bytes, sample_rate: int = INPUT_SAMPLE_RATE) -> float:
    """Compute speech-band (300-3400 Hz) RMS while rejecting low-freq bass/thuds.

    Returns 0.0 when low-frequency rumble or music bass dominates (<35% energy in
    human speech band), keeping the scale directly comparable to broadband PCM RMS
    for normal close-mic speech.
    """
    if not raw or len(raw) < 128:
        return 0.0
    arr = np.frombuffer(raw, dtype=np.int16).astype(np.float32)
    n = arr.size
    if n < 64:
        return 0.0
    arr = arr - float(np.mean(arr))  # remove DC offset
    spec = np.abs(np.fft.rfft(arr)) ** 2
    total_power = float(np.sum(spec))
    if total_power <= 1e-6:
        return 0.0
    freqs = np.fft.rfftfreq(n, d=1.0 / sample_rate)
    speech_mask = (freqs >= 300.0) & (freqs <= 3400.0)
    speech_power = float(np.sum(spec[speech_mask]))
    if (speech_power / total_power) < 0.35:
        return 0.0
    # Parseval scaling for one-sided rfft -> equivalent time-domain RMS
    return float(np.sqrt((2.0 * speech_power) / (n * n)))


def is_setup_mode_active() -> bool:
    """True when Kael Settings holds a live setup/preview quiet-mode lock."""
    if not SETUP_LOCK_PATH.exists():
        return False
    try:
        raw = SETUP_LOCK_PATH.read_text(encoding="utf-8").strip()
        if not raw:
            return False
        pid = int(raw)
        os.kill(pid, 0)  # Verify owning settings process is still alive
        return True
    except (ValueError, ProcessLookupError):
        # Stale lock left behind by a crashed/killed process -> clean up automatically
        try:
            SETUP_LOCK_PATH.unlink(missing_ok=True)
        except OSError:
            pass
        return False
    except PermissionError:
        return True
    except OSError:
        return False


class KaelWakeWordListener:
    """Offline decoy-hardened Vosk wake-word listener with speech-band RMS & confidence gating."""

    def __init__(
        self,
        keywords: list[str],
        min_confidence: float = 0.78,
        min_rms: float = 320.0,
        mic_gain: float = 1.0,
    ) -> None:
        import vosk

        vosk.SetLogLevel(-1)
        if not VOSK_MODEL_DIR.is_dir():
            raise RuntimeError(f"Vosk model directory not found: {VOSK_MODEL_DIR}")

        raw_keywords = [" ".join(k.strip().lower().split()) for k in keywords if k.strip()]
        if not raw_keywords:
            raise ValueError("At least one wake word is required.")

        self._model = vosk.Model(str(VOSK_MODEL_DIR))

        # Canonicalize identical-pronunciation homophones so Vosk doesn't split
        # posterior confidence 50/50 across duplicate lattice arcs.
        deduped: list[str] = []
        seen: set[str] = set()
        for kw in raw_keywords:
            canon = " ".join(HOMOPHONE_CANONICAL.get(tok, tok) for tok in kw.split())
            if canon and canon not in seen:
                seen.add(canon)
                deduped.append(canon)

        self.keywords = deduped
        self._multi_word_keywords: list[list[str]] = [
            kw.split() for kw in self.keywords if " " in kw
        ]
        self._single_word_keywords: set[str] = {
            kw for kw in self.keywords if " " not in kw
        }
        self._keyword_tokens: set[str] = set()
        for kw in self.keywords:
            self._keyword_tokens.update(kw.split())

        self.min_confidence = max(0.0, min(1.0, float(min_confidence)))
        self.min_rms = max(0.0, float(min_rms))
        self.mic_gain = max(0.25, min(4.0, float(mic_gain)))

        # Build decoy-hardened grammar, excluding any decoy overlapping user wake words
        decoys = [
            w for w in WAKE_DECOY_WORDS
            if w not in seen
            and not any(tok in self._single_word_keywords for tok in w.split())
            and all(self._model.vosk_model_find_word(tok) >= 0 for tok in w.split())
        ]
        self._grammar = json.dumps(self.keywords + decoys + ["[unk]"])

    def refresh_runtime_tuning(self) -> None:
        """Refresh calibrated mic gain, RMS gate, and confidence threshold from config.json."""
        cfg = load_config()
        self.min_confidence = max(0.0, min(1.0, float(cfg.get("wake_confidence", self.min_confidence))))
        self.min_rms = max(0.0, float(cfg.get("wake_min_rms", self.min_rms)))
        self.mic_gain = max(0.25, min(4.0, float(cfg.get("mic_gain", self.mic_gain))))

    def score_wake_candidates(self, word_items: Any) -> tuple[str, float] | None:
        """Extract raw best wake-phrase match & word confidence without threshold gating.

        Used by the Guided Voice Calibration wizard to measure true Vosk wake-word
        confidence on the user's actual voice & microphone.
        """
        if not isinstance(word_items, list) or not word_items:
            return None
        toks: list[str] = []
        confs: list[float] = []
        for item in word_items:
            if not isinstance(item, dict):
                continue
            w = str(item.get("word", "")).strip().lower()
            if not w:
                continue
            toks.append(HOMOPHONE_CANONICAL.get(w, w))
            confs.append(float(item.get("conf", 0.0)))
        if not toks:
            return None

        best: tuple[str, float] | None = None
        for phrase in self._multi_word_keywords:
            plen = len(phrase)
            for idx in range(0, max(0, len(toks) - plen + 1)):
                if toks[idx : idx + plen] == phrase:
                    span = confs[idx : idx + plen]
                    # Main wake token confidence weighted with prefix
                    score = float(min(span[-1], (sum(span) / len(span)) + 0.04))
                    if best is None or score > best[1]:
                        best = (" ".join(phrase), score)

        if best is not None:
            return best

        for idx, tok in enumerate(toks):
            if tok in self._single_word_keywords:
                score = confs[idx]
                if best is None or score > best[1]:
                    best = (tok, score)
        return best

    def _match_words(
        self,
        word_items: Any,
        speech_rms: float,
        *,
        is_partial: bool,
    ) -> tuple[str, float] | None:
        """Evaluate word-level Vosk output with strict confidence, position & duration rules.

        - Multi-word phrases (e.g. 'hey kale') must appear consecutively near the start
          of the utterance with both tokens passing confidence.
        - Bare single-word wake words (e.g. 'kale') must be standalone (not buried inside
          continuous background speech/TikTok chatter), louder, and higher confidence.
        """
        if not isinstance(word_items, list) or not word_items:
            return None

        toks: list[str] = []
        confs: list[float] = []
        starts: list[float] = []
        ends: list[float] = []
        for item in word_items:
            if not isinstance(item, dict):
                continue
            w = str(item.get("word", "")).strip().lower()
            if not w:
                continue
            toks.append(w)
            confs.append(float(item.get("conf", 0.0)))
            starts.append(float(item.get("start", 0.0)))
            ends.append(float(item.get("end", 0.0)))

        if not toks:
            return None

        # 1. Multi-word wake phrases (e.g. "hey kale") — responsive & very low false-positive
        if speech_rms >= self.min_rms:
            prefix_min_conf = max(0.55, self.min_confidence - 0.16)
            for phrase in self._multi_word_keywords:
                plen = len(phrase)
                if len(toks) < plen:
                    continue
                # Must start at token 0 or 1 (ignores random mid-chatter hits)
                max_start = min(len(toks) - plen + 1, 2)
                for idx in range(max_start):
                    if toks[idx : idx + plen] == phrase:
                        span_confs = confs[idx : idx + plen]
                        main_conf = span_confs[-1]
                        prefix_ok = all(c >= prefix_min_conf for c in span_confs[:-1])
                        dur = ends[idx + plen - 1] - starts[idx]
                        if (
                            main_conf >= self.min_confidence
                            and prefix_ok
                            and (dur <= 0.0 or dur >= 0.24)
                        ):
                            return (" ".join(phrase), min(span_confs))

        # 2. Standalone single-word wake words (e.g. "kale") — strict anti-chatter gating
        if self._single_word_keywords and len(toks) == 1 and toks[0] in self._single_word_keywords:
            single_conf_req = max(self.min_confidence, 0.85)
            single_rms_req = self.min_rms * 1.25
            dur = ends[0] - starts[0]
            if (
                confs[0] >= single_conf_req
                and speech_rms >= single_rms_req
                and (dur <= 0.0 or dur >= 0.18)
            ):
                return (toks[0], confs[0])

        return None

    async def wait_for_wakeword(
        self,
        audio_io: AudioIO,
        external_trigger: asyncio.Event,
        stop_event: asyncio.Event,
    ) -> str | None:
        import vosk

        self.refresh_runtime_tuning()
        rec = vosk.KaldiRecognizer(self._model, INPUT_SAMPLE_RATE, self._grammar)
        rec.SetWords(True)
        rec.SetPartialWords(True)
        mic = await audio_io.open_mic(chunk_size=WAKEWORD_CHUNK, stream_name="WakeWord")

        # Rolling 1.4s speech-band RMS window: wide enough to span Vosk's ~0.7s
        # end-of-utterance silence pause, while using the 2nd-highest frame so a
        # single 80ms click/tap can't unlock the gate.
        recent_rms: deque[tuple[float, float]] = deque(maxlen=20)
        partial_hits = 0
        last_partial_kw = ""
        was_in_setup = False

        trigger_wait = asyncio.create_task(external_trigger.wait())
        stop_wait = asyncio.create_task(stop_event.wait())

        try:
            while not stop_event.is_set():
                if external_trigger.is_set():
                    external_trigger.clear()
                    return "hotkey"

                read_task = asyncio.create_task(mic.read_chunk())
                done, _ = await asyncio.wait(
                    {read_task, trigger_wait, stop_wait},
                    return_when=asyncio.FIRST_COMPLETED,
                )

                if stop_wait in done:
                    read_task.cancel()
                    await asyncio.gather(read_task, return_exceptions=True)
                    return None

                if trigger_wait in done:
                    read_task.cancel()
                    await asyncio.gather(read_task, return_exceptions=True)
                    external_trigger.clear()
                    return "hotkey"

                try:
                    raw = read_task.result()
                except OSError:
                    await mic.restart()
                    recent_rms.clear()
                    partial_hits = 0
                    last_partial_kw = ""
                    continue

                # Pause voice wake-word while Kael Settings is in Setup/Quiet Mode
                # (prevents voice previews or setup tests from waking Kael!)
                if is_setup_mode_active():
                    was_in_setup = True
                    if partial_hits or recent_rms:
                        rec.Reset()
                        recent_rms.clear()
                        partial_hits = 0
                        last_partial_kw = ""
                    continue
                if was_in_setup:
                    was_in_setup = False
                    self.refresh_runtime_tuning()

                gained = apply_mic_gain(raw, self.mic_gain)
                now = time.monotonic()
                rms = speech_band_rms(gained, INPUT_SAMPLE_RATE)
                recent_rms.append((now, rms))
                cutoff = now - 1.4
                while recent_rms and recent_rms[0][0] < cutoff:
                    recent_rms.popleft()
                vals = [v for _, v in recent_rms]
                sustained_rms = sorted(vals)[-2] if len(vals) >= 2 else rms

                if rec.AcceptWaveform(gained):
                    partial_hits = 0
                    last_partial_kw = ""

                    res = json.loads(rec.Result())
                    match = self._match_words(
                        res.get("result"),
                        sustained_rms,
                        is_partial=False,
                    )
                    recent_rms.clear()
                    if match is not None:
                        kw, conf = match
                        rec.Reset()
                        return f"wakeword:{kw} (conf={conf:.2f}, rms={int(sustained_rms)})"
                else:
                    pres = json.loads(rec.PartialResult())
                    match = self._match_words(
                        pres.get("partial_result"),
                        sustained_rms,
                        is_partial=True,
                    )
                    if match is not None:
                        kw, conf = match
                        if kw == last_partial_kw:
                            partial_hits += 1
                        else:
                            last_partial_kw = kw
                            partial_hits = 1
                        # Multi-word phrases wake after 3 stable chunks (~240ms);
                        # standalone single-word wakes require 4 chunks (~320ms).
                        needed_hits = 3 if " " in kw else 4
                        if partial_hits >= needed_hits:
                            rec.Reset()
                            return f"wakeword:{kw} (conf={conf:.2f}, rms={int(sustained_rms)})"
                    else:
                        partial_hits = 0
                        last_partial_kw = ""
        finally:
            for t in (trigger_wait, stop_wait):
                if not t.done():
                    t.cancel()
            await asyncio.gather(trigger_wait, stop_wait, return_exceptions=True)
            await mic.close()

        return None
