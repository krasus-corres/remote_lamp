"""本地离线高速中文语音识别（SenseVoice-Small via sherpa-onnx）与 7 天语音缓存管理。"""

from __future__ import annotations

import logging
import subprocess
import tempfile
import threading
import time
from datetime import datetime
from pathlib import Path

import soundfile as sf

logger = logging.getLogger("remote_lamp.asr")


class LocalVoiceASR:
    """线程安全的离线语音识别器与 7 天滚动语音缓存管理器。"""

    def __init__(
        self,
        model_dir: Path,
        cache_dir: Path,
        retention_days: int = 7,
        num_threads: int = 4,
    ) -> None:
        self._model_dir = model_dir
        self._cache_dir = cache_dir
        self._retention_days = max(1, retention_days)
        self._num_threads = max(1, num_threads)
        self._lock = threading.Lock()
        self._recognizer = None
        self._cache_dir.mkdir(parents=True, exist_ok=True)

    def cleanup_expired_audio(self) -> int:
        """清理超过 retention_days 天的历史语音缓存文件，返回清理数量。"""
        if not self._cache_dir.exists():
            return 0
        cutoff = time.time() - self._retention_days * 86400
        removed = 0
        for item in self._cache_dir.iterdir():
            if not item.is_file():
                continue
            try:
                if item.stat().st_mtime < cutoff:
                    item.unlink(missing_ok=True)
                    removed += 1
            except OSError:
                continue
        if removed:
            logger.info("已清理 %d 个超过 %d 天的旧语音缓存文件", removed, self._retention_days)
        return removed

    def save_raw_audio(self, data: bytes, message_id: str, suffix: str = ".opus") -> Path:
        """保存原始飞书语音文件到 voice_cache/（保留最近 7 天以便回溯）。"""
        self.cleanup_expired_audio()
        self._cache_dir.mkdir(parents=True, exist_ok=True)
        stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        safe_id = "".join(ch for ch in (message_id or "msg") if ch.isalnum() or ch in ("_", "-"))[:36]
        out_path = self._cache_dir / f"{stamp}_{safe_id}{suffix}"
        out_path.write_bytes(data)
        return out_path

    def _ensure_recognizer(self):
        if self._recognizer is not None:
            return self._recognizer
        import sherpa_onnx

        model_file = self._model_dir / "model.int8.onnx"
        if not model_file.exists():
            model_file = self._model_dir / "model.onnx"
        tokens_file = self._model_dir / "tokens.txt"
        if not model_file.exists() or not tokens_file.exists():
            raise FileNotFoundError(
                f"未找到 SenseVoice 语音识别模型文件，请检查目录: {self._model_dir}"
            )

        t0 = time.monotonic()
        dir_name = self._model_dir.name.lower()
        if "fire-red-asr" in dir_name and "ctc" in dir_name:
            self._recognizer = sherpa_onnx.OfflineRecognizer.from_fire_red_asr_ctc(
                model=str(model_file),
                tokens=str(tokens_file),
                num_threads=self._num_threads,
                decoding_method="greedy_search",
                provider="cpu",
            )
            engine_label = "FireRedASR2-CTC"
        else:
            self._recognizer = sherpa_onnx.OfflineRecognizer.from_sense_voice(
                model=str(model_file),
                tokens=str(tokens_file),
                num_threads=self._num_threads,
                use_itn=True,
                language="zh",
                provider="cpu",
            )
            engine_label = "SenseVoice"
        logger.info("本地 %s ASR 模型加载完成（耗时 %.2fs）", engine_label, time.monotonic() - t0)
        return self._recognizer

    @staticmethod
    def _convert_to_wav_16k(src_path: Path, dst_wav: Path) -> None:
        cmd = [
            "ffmpeg",
            "-y",
            "-hide_banner",
            "-loglevel",
            "error",
            "-i",
            str(src_path),
            "-ar",
            "16000",
            "-ac",
            "1",
            "-c:a",
            "pcm_s16le",
            str(dst_wav),
        ]
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=20)
        if proc.returncode != 0:
            raise RuntimeError(f"ffmpeg 转码失败: {proc.stderr.strip() or proc.returncode}")

    def transcribe_file(self, audio_path: Path) -> tuple[str, float]:
        """将任意音频文件（如飞书 .opus）转码并离线识别为中文文本，返回 (文本, 耗时秒)。"""
        t0 = time.monotonic()
        with tempfile.TemporaryDirectory(prefix="remote_lamp_wav_") as td:
            wav_path = Path(td) / "audio_16k.wav"
            self._convert_to_wav_16k(audio_path, wav_path)
            samples, sample_rate = sf.read(str(wav_path), dtype="float32")
            if samples.ndim > 1:
                samples = samples.mean(axis=1)

            with self._lock:
                recognizer = self._ensure_recognizer()
                stream = recognizer.create_stream()
                stream.accept_waveform(sample_rate, samples)
                recognizer.decode_stream(stream)
                text = (stream.result.text or "").strip()

        elapsed = time.monotonic() - t0
        return text, elapsed
