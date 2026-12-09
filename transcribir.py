"""Transcribe la voz de un clip de DCSA con Whisper (faster-whisper), todo local en la laptop.

Sirve para evaluar si las voces de un clip se entienden: si Whisper transcribe bien lo que se dijo,
la voz quedó inteligible. Solo procesa los tramos con voz (detector VAD), así que un clip largo y
casi en silencio se transcribe rápido. Corre con prioridad baja para no estorbarle a DCSA.

Uso (desde la carpeta del proyecto):
  .venv\\Scripts\\python transcribir.py                         el clip más reciente (carpeta_clips)
  .venv\\Scripts\\python transcribir.py CLIP.mp4 --desde 2:30 --hasta 3:10
  .venv\\Scripts\\python transcribir.py CLIP.mp4 --srt          además deja subtítulos junto al clip
  .venv\\Scripts\\python transcribir.py CLIP.mp4 --modelo small más rápido, menos preciso

La primera vez que se usa un modelo se descarga de Hugging Face a ~/.cache/huggingface.
"""
from __future__ import annotations

import argparse
import ctypes
import os
import re
import sys
import time
import tomllib
from pathlib import Path

CONFIG = Path(__file__).resolve().with_name("config.toml")
DEFAULT_MODEL = "large-v3-turbo"
SR = 16000
DUDOSA = 0.5  # palabras con menos confianza que esto se marcan como dudosas


def clips_dir() -> Path:
    """La carpeta de clips de config.toml (la misma que usa DCSA)."""
    try:
        with open(CONFIG, "rb") as f:
            d = tomllib.load(f).get("carpeta_clips")
    except OSError:
        d = None
    return Path(os.path.expandvars(os.path.expanduser(d or "~/Videos/DCSA")))


def parse_time(s: str) -> float:
    """'150', '2:30' o '1:02:30' -> segundos."""
    t = 0.0
    for part in s.split(":"):
        t = t * 60 + float(part)
    return t


def aviso(text: str, no_speech_prob: float) -> str:
    """Señala renglones poco confiables: frases que Whisper suele inventar sobre ruido (aprendidas de
    subtítulos de YouTube) y renglones donde el propio modelo duda que haya voz."""
    t = re.sub(r"[^\w\s]", "", text.lower()).strip()
    if t in ("gracias", "muchas gracias") or any(
            f in t for f in ("gracias por ver", "suscrib", "amaraorg", "subtítulos", "subtitulos")):
        return "  (¿inventado? frase típica de Whisper sobre ruido)"
    if no_speech_prob > 0.5:
        return "  (Whisper duda que esto sea voz)"
    return ""


def mark(word: str, prob: float) -> str:
    """Encierra en [corchetes?] la palabra que Whisper no oyó con claridad (deja fuera la puntuación)."""
    if prob >= DUDOSA:
        return word
    m = re.fullmatch(r"(\s*)(.*?)([.,;:!?…]*)", word, re.S)
    return f"{m[1]}[{m[2]}?]{m[3]}"


def fmt(t: float) -> str:
    m, s = divmod(t, 60)
    return f"{int(m):02d}:{s:04.1f}"


def srt_time(t: float) -> str:
    ms = int(round(t * 1000))
    h, ms = divmod(ms, 3_600_000)
    m, ms = divmod(ms, 60_000)
    s, ms = divmod(ms, 1000)
    return f"{h:02d}:{m:02d}:{s:02d},{ms:03d}"


def main() -> int:
    for stream in (sys.stdout, sys.stderr):
        stream.reconfigure(errors="replace")
    ap = argparse.ArgumentParser(description="Transcribe la voz de un clip de DCSA con Whisper.")
    ap.add_argument("clip", nargs="?", type=Path, help="clip a transcribir (por omisión, el más reciente)")
    ap.add_argument("--desde", type=parse_time, default=0.0, help="inicio dentro del clip (s o m:ss)")
    ap.add_argument("--hasta", type=parse_time, help="fin dentro del clip (s o m:ss)")
    ap.add_argument("--modelo", default=DEFAULT_MODEL, help=f"modelo Whisper (por omisión {DEFAULT_MODEL})")
    ap.add_argument("--idioma", default="es", help="idioma hablado (por omisión es)")
    ap.add_argument("--pista", type=int, default=0, help="pista de audio: 0 = micrófono principal, 1 = microfono2")
    ap.add_argument("--srt", action="store_true", help="guardar subtítulos .srt junto al clip")
    args = ap.parse_args()

    clip = args.clip
    if clip is None:
        carpeta = clips_dir()
        clips = sorted(carpeta.glob("*.mp4"), key=lambda p: p.stat().st_mtime)
        if not clips:
            print(f"No hay clips en {carpeta}")
            return 1
        clip = clips[-1]
    if not clip.exists():
        print(f"No existe: {clip}")
        return 1

    # Prioridad baja (BELOW_NORMAL_PRIORITY_CLASS) y algunos núcleos libres: DCSA tiene preferencia.
    k32 = ctypes.WinDLL("kernel32")
    k32.GetCurrentProcess.restype = ctypes.c_void_p
    k32.SetPriorityClass.argtypes = [ctypes.c_void_p, ctypes.c_uint32]
    k32.SetPriorityClass(k32.GetCurrentProcess(), 0x4000)
    threads = max(2, (os.cpu_count() or 4) - 4)
    os.environ.setdefault("HF_HUB_DISABLE_TELEMETRY", "1")
    os.environ.setdefault("HF_HUB_DISABLE_SYMLINKS_WARNING", "1")
    os.environ.setdefault("HF_HUB_VERBOSITY", "error")  # sin el aviso de "peticiones sin token"
    from faster_whisper import WhisperModel, decode_audio

    t0 = time.time()
    if args.pista:  # otra pista de audio (p. ej. el segundo micrófono): la extrae ffmpeg
        import subprocess

        import numpy as np
        r = subprocess.run(["ffmpeg", "-v", "error", "-i", str(clip), "-map", f"0:a:{args.pista}", "-ac", "1",
                            "-ar", str(SR), "-f", "f32le", "-"], capture_output=True)
        if r.returncode:
            print(f"El clip no tiene la pista de audio {args.pista}.")
            return 1
        audio = np.frombuffer(r.stdout, dtype=np.float32)
    else:
        audio = decode_audio(str(clip), sampling_rate=SR)
    total = len(audio) / SR
    a = int(args.desde * SR)
    b = int(args.hasta * SR) if args.hasta is not None else len(audio)
    audio = audio[a:b]
    if len(audio) < SR // 2:
        print(f"El tramo pedido no tiene audio: el clip dura {fmt(total)}.")
        return 1
    t1 = time.time()
    opts = dict(device="cpu", compute_type="int8", cpu_threads=threads)
    try:  # primero el modelo ya descargado, sin consultar a internet
        model = WhisperModel(args.modelo, local_files_only=True, **opts)
    except Exception:
        print(f"Descargando el modelo {args.modelo} (solo la primera vez)...", flush=True)
        # Los modelos son públicos: no se manda token (uno guardado y vencido hace que Hugging Face responda 401).
        model = WhisperModel(args.modelo, use_auth_token=False, **opts)
    t2 = time.time()
    segments, info = model.transcribe(audio, language=args.idioma, beam_size=5, vad_filter=True,
                                      condition_on_previous_text=False, word_timestamps=True)

    print(f"Clip:   {clip.name}  [{fmt(args.desde)} - {fmt(args.desde + len(audio) / SR)}]")
    print(f"Modelo: {args.modelo} (CPU int8, {threads} hilos)")
    rows = []
    n_words = n_low = 0
    prev_end = args.desde
    for s in segments:
        start, end = args.desde + s.start, args.desde + s.end
        if start - prev_end >= 2:
            print(f"  ({start - prev_end:.0f} s sin texto)")
        prev_end = end
        words = s.words or []
        n_words += len(words)
        n_low += sum(w.probability < DUDOSA for w in words)
        conf = 100 * sum(w.probability for w in words) / len(words) if words else 0
        text = "".join(mark(w.word, w.probability) for w in words).strip() or s.text.strip()
        print(f"  [{fmt(start)} - {fmt(end)}] {conf:3.0f}%  {text}{aviso(s.text, s.no_speech_prob)}")
        rows.append((start, end, s.text.strip()))
    t3 = time.time()
    if not rows:
        print("  (no se detectó voz)")
    print(f"Tramos con posible voz: {info.duration_after_vad:.0f} s de {info.duration:.0f} s. Tiempos: leer audio "
          f"{t1 - t0:.0f} s, cargar modelo {t2 - t1:.0f} s, transcribir {t3 - t2:.0f} s.")
    if n_words:
        print(f"Palabras: {n_words}; dudosas (confianza < {DUDOSA:.0%}, marcadas [así?]): "
              f"{n_low} ({n_low / n_words:.0%}). El % de cada renglón es la confianza media por palabra.")

    if args.srt and rows:
        srt = clip.with_suffix(".srt")
        srt.write_text("".join(f"{i}\n{srt_time(st)} --> {srt_time(en)}\n{tx}\n\n"
                               for i, (st, en, tx) in enumerate(rows, 1)), encoding="utf-8")
        print(f"Subtítulos: {srt}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
