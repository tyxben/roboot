"""Apple-Silicon-native Whisper ASR via mlx-whisper."""

from __future__ import annotations

import asyncio
import importlib.util
import logging
import os

logger = logging.getLogger(__name__)

DEFAULT_MODEL_REPO = "mlx-community/whisper-large-v3-turbo"
DEFAULT_LANGUAGE = "zh"


def _normalize_model_repo(model: str) -> str:
    """Allow short HF repo names like 'whisper-large-v3-mlx' by prefixing
    'mlx-community/' when no org namespace is present."""
    model = model.strip()
    if "/" not in model:
        return f"mlx-community/{model}"
    return model


class MlxWhisperBackend:
    """Whisper ASR using Apple's MLX framework.

    Arm64 macOS only in practice — `mlx_whisper` (which initializes Metal via
    `mlx.core`) is imported lazily on first `transcribe()`, never during
    `__init__`. That prevents Objective-C `NSRangeException` / `SIGABRT` in
    headless, sandboxed, CI, or Intel/Linux environments where Metal GPU
    devices are unavailable.
    """

    def __init__(
        self,
        model: str | None = None,
        language: str | None = None,
        fp16: bool | None = None,
    ) -> None:
        raw_model = (
            model
            or os.environ.get("ROBOOT_WHISPER_MODEL")
            or DEFAULT_MODEL_REPO
        )
        self.model = _normalize_model_repo(raw_model)
        self.language = (
            language
            or os.environ.get("ROBOOT_WHISPER_LANGUAGE")
            or DEFAULT_LANGUAGE
        )
        if fp16 is None:
            env_fp16 = os.environ.get("ROBOOT_WHISPER_FP16", "1").strip().lower()
            self.fp16 = env_fp16 not in {"0", "false", "no", "off"}
        else:
            self.fp16 = bool(fp16)

        self._mlx_whisper = None
        self._import_error: Exception | None = None
        try:
            self._spec_found = importlib.util.find_spec("mlx_whisper") is not None
        except Exception as e:  # pragma: no cover - env-dependent
            self._spec_found = False
            self._import_error = e

    def _ensure_module(self):
        if self._mlx_whisper is not None:
            return self._mlx_whisper
        try:
            import mlx_whisper  # type: ignore

            self._mlx_whisper = mlx_whisper
            return mlx_whisper
        except Exception as e:  # pragma: no cover - env-dependent
            self._import_error = e
            self._spec_found = False
            raise RuntimeError(f"mlx-whisper not importable: {e}") from e

    def is_available(self) -> bool:
        return self._mlx_whisper is not None or self._spec_found

    def unavailable_reason(self) -> str:
        if self._import_error is not None:
            return f"mlx-whisper not importable: {self._import_error}"
        if not self._spec_found:
            return "mlx-whisper is not installed"
        return ""

    def _transcribe_sync(self, path: str) -> str:
        mod = self._ensure_module()
        result = mod.transcribe(
            path,
            path_or_hf_repo=self.model,
            language=self.language,
            fp16=self.fp16,
        )
        return (result.get("text") or "").strip()

    async def transcribe(self, audio_path: str) -> str:
        if not self.is_available():
            raise RuntimeError(
                self.unavailable_reason() or "mlx_whisper unavailable"
            )
        path = str(audio_path)
        logger.info("whisper transcribe start: %s (model=%s)", path, self.model)
        text = await asyncio.to_thread(self._transcribe_sync, path)
        logger.info("whisper transcribe done (%d chars)", len(text))
        return text

    async def prewarm(self) -> None:
        """Ensure the model weights are cached on disk without loading them
        into RAM. Idempotent: HuggingFace Hub resumes partial downloads and
        skips files that are already fully present.

        We call `snapshot_download` directly rather than doing a dummy
        `transcribe()` so idle RAM stays flat until a real voice message
        arrives — otherwise a bot that nobody's talking to would sit on
        ~2 GB of model weights forever."""
        if not self.is_available():
            logger.info(
                "skipping whisper prewarm: %s", self.unavailable_reason()
            )
            return
        try:
            from huggingface_hub import snapshot_download  # type: ignore
        except Exception as e:
            logger.warning("huggingface_hub unavailable; cannot prewarm: %s", e)
            return

        logger.info("whisper prewarm: caching %s to disk", self.model)

        def _download() -> None:
            snapshot_download(repo_id=self.model)

        try:
            await asyncio.to_thread(_download)
            logger.info("whisper prewarm done: %s", self.model)
        except Exception as e:
            # Network down during setup shouldn't kill the bot; the user
            # will see a clear error on their first voice message instead.
            logger.warning("whisper prewarm failed (%s): %s", self.model, e)
