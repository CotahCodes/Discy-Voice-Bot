from collections import deque
import queue
import re
import threading
import time
from typing import Callable

import discord
from faster_whisper import WhisperModel
import numpy as np

DISCORD_SAMPLE_RATE = 48000
WHISPER_SAMPLE_RATE = 16000
CHANNELS = 2
BYTES_PER_SAMPLE = 2  # int16
DECIMATION_FACTOR = DISCORD_SAMPLE_RATE // WHISPER_SAMPLE_RATE  # 3
FRAME_SECONDS = 0.02  # Discord sends ~20ms voice frames


def normalize_text(text: str) -> str:
    if not text:
        return ""
    lowered = text.lower()
    lowered = re.sub(r"['\u2018\u2019\u02bc]", "", lowered)
    cleaned = re.sub(r"[^a-z0-9\s]", " ", lowered)
    return " ".join(cleaned.split())


def pcm48_stereo_to_mono_f32(pcm_bytes: bytes) -> np.ndarray:
    frame_bytes = CHANNELS * BYTES_PER_SAMPLE
    usable = (len(pcm_bytes) // frame_bytes) * frame_bytes
    if usable == 0:
        return np.empty(0, dtype=np.float32)
    samples = np.frombuffer(pcm_bytes[:usable], dtype=np.int16)
    stereo = samples.reshape(-1, CHANNELS).astype(np.float32)
    return stereo.mean(axis=1) / 32768.0


def downsample_48k_to_16k(mono_48k: np.ndarray) -> np.ndarray:
    usable = (len(mono_48k) // DECIMATION_FACTOR) * DECIMATION_FACTOR
    if usable == 0:
        return np.empty(0, dtype=np.float32)
    return mono_48k[:usable].reshape(-1, DECIMATION_FACTOR).mean(axis=1)


class _UserBuffer:
    def __init__(self, pre_roll_frames: int):
        self.pre_roll: deque[np.ndarray] = deque(maxlen=pre_roll_frames)
        self.chunks: list[np.ndarray] = []
        self.in_speech: bool = False
        self.speech_samples: int = 0
        self.last_voice_time: float = 0.0
        self.peak_rms: float = 0.0


class VoiceListener:
    def __init__(
        self,
        config: dict,
        on_transcript: Callable[[int, str, bool], None] | None = None,
    ):
        self.allowed_user_ids: set[int] = {
            int(uid) for uid in config.get("allowed_user_ids", [])
        }
        self.wake_phrases: list[str] = [
            normalize_text(p)
            for p in config.get(
                "wake_phrases",
                ["hey discy", "discy", "hey disky", "disky"],
            )
        ]
        self.debug_transcripts: bool = bool(config.get("debug_transcripts", True))
        self.on_transcript = on_transcript

        whisper_cfg = config.get("whisper", {})
        self.model_size: str = whisper_cfg.get("model_size", "base.en")
        self.compute_type: str = whisper_cfg.get("compute_type", "int8")
        self.cpu_threads: int = int(whisper_cfg.get("cpu_threads", 2))
        self.language: str = whisper_cfg.get("language", "en")
        self.initial_prompt: str = whisper_cfg.get(
            "initial_prompt",
            "Hey Discy, what is the schedule today?",
        )

        vad_cfg = config.get("vad", {})
        self.rms_threshold: float = float(vad_cfg.get("rms_threshold", 0.015))
        pre_roll_seconds = float(vad_cfg.get("pre_roll_seconds", 0.3))
        self._pre_roll_frames = max(1, int(pre_roll_seconds / FRAME_SECONDS))
        self.silence_seconds: float = float(vad_cfg.get("silence_seconds", 0.85))
        self.min_speech_seconds: float = float(vad_cfg.get("min_speech_seconds", 0.55))
        max_speech_seconds = float(vad_cfg.get("max_speech_seconds", 8.0))
        self._max_samples = int(max_speech_seconds * DISCORD_SAMPLE_RATE)
        queue_size = int(vad_cfg.get("queue_size", 3))

        self._model: WhisperModel | None = None
        self._buffers: dict[int, _UserBuffer] = {}
        self._seen_users: set[int] = set()
        self._lock = threading.Lock()
        self._queue: queue.Queue = queue.Queue(maxsize=max(1, queue_size))
        self._stop_event = threading.Event()
        self._worker: threading.Thread | None = None
        self._paused = False

    def load_model(self) -> None:
        print(
            f"[Whisper] Loading '{self.model_size}' on CPU "
            f"({self.compute_type}, {self.cpu_threads} threads)..."
        )
        t0 = time.monotonic()
        self._model = WhisperModel(
            self.model_size,
            device="cpu",
            compute_type=self.compute_type,
            cpu_threads=self.cpu_threads,
        )
        print(f"[Whisper] Model ready in {time.monotonic() - t0:.1f}s.")

    def start_worker(self) -> None:
        if self._worker is not None and self._worker.is_alive():
            return
        self._stop_event.clear()
        self._worker = threading.Thread(target=self._worker_loop, daemon=True)
        self._worker.start()

    def stop_worker(self) -> None:
        self._stop_event.set()
        if self._worker is not None:
            self._worker.join(timeout=2.0)

    def set_allowed_users(self, user_ids: set[int]) -> None:
        with self._lock:
            self.allowed_user_ids = {int(uid) for uid in user_ids}
            self._buffers = {
                uid: buf for uid, buf in self._buffers.items() if uid in self.allowed_user_ids
            }

    def set_paused(self, paused: bool) -> None:
        with self._lock:
            self._paused = paused
            if paused:
                self._buffers.clear()

    def reset_buffers(self) -> None:
        with self._lock:
            self._buffers.clear()
            self._seen_users.clear()

    def ingest_pcm(self, user_id: int, pcm_bytes: bytes) -> None:
        if self._paused or user_id not in self.allowed_user_ids:
            return

        mono = pcm48_stereo_to_mono_f32(pcm_bytes)
        if mono.size == 0:
            return

        rms = float(np.sqrt(np.mean(mono * mono)))
        now = time.monotonic()

        with self._lock:
            if user_id not in self._seen_users:
                self._seen_users.add(user_id)
                print(
                    f"[Listener] Receiving decrypted audio packets from user {user_id} "
                    f"(first packet RMS={rms:.4f})"
                )

            buf = self._buffers.get(user_id)
            if buf is None:
                buf = _UserBuffer(self._pre_roll_frames)
                self._buffers[user_id] = buf

            if rms >= self.rms_threshold:
                if not buf.in_speech:
                    buf.in_speech = True
                    buf.chunks = list(buf.pre_roll)
                    buf.speech_samples = sum(c.size for c in buf.chunks)
                    buf.peak_rms = rms
                buf.chunks.append(mono)
                buf.speech_samples += mono.size
                buf.last_voice_time = now
                if rms > buf.peak_rms:
                    buf.peak_rms = rms
                if buf.speech_samples >= self._max_samples:
                    self._flush_user_locked(user_id, buf)
            else:
                if buf.in_speech:
                    buf.chunks.append(mono)
                    buf.speech_samples += mono.size
                    if (
                        (now - buf.last_voice_time) >= self.silence_seconds
                        or buf.speech_samples >= self._max_samples
                    ):
                        self._flush_user_locked(user_id, buf)
                else:
                    buf.pre_roll.append(mono)

    def _flush_user_locked(self, user_id: int, buf: _UserBuffer) -> None:
        chunks = buf.chunks
        total_samples = buf.speech_samples
        peak_rms = buf.peak_rms

        buf.chunks = []
        buf.in_speech = False
        buf.speech_samples = 0
        buf.peak_rms = 0.0
        buf.pre_roll.clear()

        duration = total_samples / DISCORD_SAMPLE_RATE
        if duration < self.min_speech_seconds or not chunks:
            return

        try:
            self._queue.put_nowait((user_id, chunks, duration, peak_rms))
        except queue.Full:
            print("[Listener] Queue full — dropping audio clip to prevent lag.")

    def _flush_stale_buffers(self) -> None:
        now = time.monotonic()
        with self._lock:
            for user_id, buf in list(self._buffers.items()):
                if buf.in_speech and (now - buf.last_voice_time) >= self.silence_seconds:
                    self._flush_user_locked(user_id, buf)

    def _worker_loop(self) -> None:
        while not self._stop_event.is_set():
            self._flush_stale_buffers()
            try:
                user_id, chunks, duration, peak_rms = self._queue.get(timeout=0.15)
            except queue.Empty:
                continue

            try:
                audio_48k = np.concatenate(chunks)
                audio_16k = downsample_48k_to_16k(audio_48k)
                if audio_16k.size == 0:
                    continue
                self._transcribe_and_dispatch(user_id, audio_16k, duration, peak_rms)
            except Exception as e:
                print(f"[Listener] Processing error: {e}")

    def _transcribe_and_dispatch(
        self,
        user_id: int,
        audio_16k: np.ndarray,
        duration: float,
        peak_rms: float,
    ) -> None:
        if self._model is None:
            return

        t0 = time.monotonic()
        segments, _ = self._model.transcribe(
            audio_16k,
            language=self.language,
            beam_size=1,
            vad_filter=True,
            condition_on_previous_text=False,
            initial_prompt=self.initial_prompt,
        )
        text = " ".join(seg.text.strip() for seg in segments).strip()
        elapsed = time.monotonic() - t0

        if not text:
            return

        norm = normalize_text(text)
        matched = any(
            re.search(rf"\b{re.escape(phrase)}\b", norm)
            for phrase in self.wake_phrases
            if phrase
        )

        if matched:
            print(
                f"[WAKE] user={user_id} | {duration:.2f}s audio | "
                f"{elapsed:.2f}s decode | rms={peak_rms:.3f} | \"{text}\""
            )
        elif self.debug_transcripts:
            print(
                f"[Heard] user={user_id} | {duration:.2f}s audio | "
                f"{elapsed:.2f}s decode | rms={peak_rms:.3f} | \"{text}\""
            )

        if self.on_transcript is not None:
            self.on_transcript(user_id, text, matched)


class VoiceSink(discord.sinks.Sink):
    def __init__(self, listener: VoiceListener):
        super().__init__()
        self.listener = listener

    def write(self, data, user):
        if user is None or not data:
            return
        try:
            user_id = user.id if hasattr(user, "id") else int(user)
        except (TypeError, ValueError):
            return
        if user_id not in self.listener.allowed_user_ids:
            return

        raw = data.pcm if hasattr(data, "pcm") else data
        pcm = raw if isinstance(raw, (bytes, bytearray)) else bytes(raw)
        self.listener.ingest_pcm(user_id, pcm)

    def format_audio(self, audio):
        pass

    def cleanup(self):
        self.finished = True
