from pathlib import Path
import subprocess
import sys
import tempfile

BASE_DIR = Path(__file__).resolve().parent


def resolve_piper_model(config: dict) -> tuple[Path | None, Path | None]:
    tts_cfg = config.get("tts", {})
    raw_model = str(tts_cfg.get("model_path", "") or "").strip()
    raw_cfg = str(tts_cfg.get("config_path", "") or "").strip()

    model_path: Path | None = None
    if raw_model:
        candidate = Path(raw_model)
        if not candidate.is_absolute():
            candidate = BASE_DIR / candidate
        if candidate.exists():
            model_path = candidate
    else:
        voices_dir = Path(tts_cfg.get("voices_dir", "voices") or "voices")
        if not voices_dir.is_absolute():
            voices_dir = BASE_DIR / voices_dir
        if voices_dir.exists():
            onnx_files = sorted(voices_dir.glob("*.onnx"))
            if onnx_files:
                model_path = onnx_files[0]

    if model_path is None:
        return None, None

    cfg_path: Path | None = None
    if raw_cfg:
        candidate_cfg = Path(raw_cfg)
        if not candidate_cfg.is_absolute():
            candidate_cfg = BASE_DIR / candidate_cfg
        if candidate_cfg.exists():
            cfg_path = candidate_cfg
    else:
        sidecar = Path(f"{model_path}.json")
        if sidecar.exists():
            cfg_path = sidecar

    return model_path, cfg_path


def get_status_label(config: dict) -> str:
    tts_cfg = config.get("tts", {})
    if not tts_cfg.get("enabled", True):
        return "disabled in config"

    engine = str(tts_cfg.get("engine", "piper")).strip().lower()
    if engine != "piper":
        return f"unsupported engine '{engine}'"

    model_path, cfg_path = resolve_piper_model(config)
    if model_path is None:
        voices_dir = tts_cfg.get("voices_dir", "voices")
        return f"waiting for .onnx voice in '{voices_dir}'"

    if cfg_path is None:
        return f"found {model_path.name}, missing {model_path.name}.json"

    return f"piper ready ({model_path.name})"


def synthesize_to_wav(text: str, config: dict) -> Path | None:
    tts_cfg = config.get("tts", {})
    if not tts_cfg.get("enabled", True):
        return None

    engine = str(tts_cfg.get("engine", "piper")).strip().lower()
    if engine != "piper":
        raise ValueError(f"Unsupported TTS engine: {engine}")

    clean_text = text.strip()
    if not clean_text:
        return None

    model_path, cfg_path = resolve_piper_model(config)
    if model_path is None:
        print(
            "[TTS] No Piper .onnx voice found. Put a voice (.onnx + .onnx.json) "
            "inside the 'voices' folder or set tts.model_path in config.json."
        )
        return None

    if cfg_path is None:
        print(
            f"[TTS] Warning: Missing matching config file '{model_path.name}.json' "
            f"next to '{model_path.name}'."
        )

    tmp_in = tempfile.NamedTemporaryFile(
        mode="w",
        encoding="utf-8",
        suffix=".txt",
        prefix="discy_in_",
        delete=False,
    )
    tmp_out = tempfile.NamedTemporaryFile(
        suffix=".wav",
        prefix="discy_out_",
        delete=False,
    )
    in_path = Path(tmp_in.name)
    out_path = Path(tmp_out.name)
    tmp_out.close()

    try:
        tmp_in.write(clean_text)
        tmp_in.close()

        cmd = [
            sys.executable,
            "-m",
            "piper",
            "-m",
            str(model_path),
            "-i",
            str(in_path),
            "-f",
            str(out_path),
        ]

        if cfg_path is not None:
            cmd.extend(["-c", str(cfg_path)])

        speaker = tts_cfg.get("speaker")
        if speaker is not None:
            cmd.extend(["-s", str(int(speaker))])

        length_scale = tts_cfg.get("length_scale")
        if length_scale is not None:
            cmd.extend(["--length-scale", str(float(length_scale))])

        noise_scale = tts_cfg.get("noise_scale")
        if noise_scale is not None:
            cmd.extend(["--noise-scale", str(float(noise_scale))])

        noise_w_scale = tts_cfg.get("noise_w_scale")
        if noise_w_scale is not None:
            cmd.extend(["--noise-w-scale", str(float(noise_w_scale))])

        sentence_silence = tts_cfg.get("sentence_silence")
        if sentence_silence is not None:
            cmd.extend(["--sentence-silence", str(float(sentence_silence))])

        if tts_cfg.get("no_normalize", False):
            cmd.append("--no-normalize")

        result = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=30,
        )
        if result.returncode != 0:
            details = (result.stderr or result.stdout or "").strip()
            raise RuntimeError(f"Piper exited with code {result.returncode}: {details}")

        if not out_path.exists() or out_path.stat().st_size == 0:
            raise RuntimeError("Piper finished without creating a non-empty WAV file.")

        return out_path
    except Exception:
        try:
            out_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise
    finally:
        try:
            if not tmp_in.closed:
                tmp_in.close()
        except OSError:
            pass
        try:
            in_path.unlink(missing_ok=True)
        except OSError:
            pass
