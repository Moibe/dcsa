"""DCSA: dashcam para la webcam.

Graba la webcam sin parar en un buffer circular de segmentos (lo más viejo se borra solo) y,
con un atajo de teclado global, guarda los últimos N minutos como MP4 al instante, sin recodificar.

Comandos:
  python dcsa.py run         grabar en primer plano (Ctrl+C para salir)
  python dcsa.py start       arrancar en segundo plano, sin ventana
  python dcsa.py stop        detener la instancia en segundo plano
  python dcsa.py status      ver si está grabando y cuánto buffer hay
  python dcsa.py save 10     guardar los últimos 10 minutos desde la terminal
  python dcsa.py install     arrancar solo al iniciar sesión en Windows
  python dcsa.py uninstall   quitar el arranque automático
"""
from __future__ import annotations

import argparse
import ctypes
import logging
import logging.handlers
import os
import shutil
import subprocess
import sys
import threading
import time
import tomllib
import winreg
from ctypes import wintypes
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path

APP = "DCSA"
FROZEN = getattr(sys, "frozen", False)  # True cuando corre como DCSA.exe (PyInstaller)
ROOT = Path(sys.executable if FROZEN else __file__).resolve().parent
DEFAULT_CONFIG = ROOT / "config.toml"
SEG_FMT = "%Y%m%d-%H%M%S"  # nombre de cada segmento = hora local en que empezó
MUTEX_NAME = "Local\\DCSA_Recorder"  # existe mientras hay una instancia grabando
STOP_EVENT_NAME = "Local\\DCSA_Stop"  # `dcsa stop` lo activa para pedirle que se detenga
RUN_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"
NO_WINDOW = subprocess.CREATE_NO_WINDOW

log = logging.getLogger("dcsa")
datetime.strptime("20000101-000000", SEG_FMT)  # precarga _strptime antes de usar hilos


# --------------------------------------------------------------------------- configuración

@dataclass
class Config:
    path: Path
    camara: str
    microfono: str
    resolucion: str
    fps: int
    bitrate: str
    codificador: str
    ventana_minutos: float
    segmento_segundos: int
    carpeta_clips: Path
    carpeta_datos: Path
    ffmpeg: str
    atajos: dict[str, float]
    atajo_estado: str = ""  # Ctrl+Alt+<tecla> = mostrar si está grabando ("" = sin atajo)
    microfono2: str = ""  # segundo micrófono, en otra pista de audio ("" = solo uno)
    mantener_despierto: bool = True  # mientras entra video, pedir a Windows que no suspenda el equipo

    @property
    def buffer_dir(self) -> Path:
        return self.carpeta_datos / "buffer"

    @property
    def log_file(self) -> Path:
        return self.carpeta_datos / "dcsa.log"

    @property
    def ffmpeg_log(self) -> Path:
        return self.carpeta_datos / "ffmpeg.log"


def _expand(p: str) -> Path:
    return Path(os.path.expandvars(os.path.expanduser(p)))


def load_config(path: Path) -> Config:
    with open(path, "rb") as f:
        d = tomllib.load(f)
    atajos = {str(k).upper(): float(v) for k, v in d.get("atajos", {}).items()}
    estado = str(d.get("atajo_estado", "")).upper()
    for k in [*atajos, *([estado] if estado else [])]:
        if len(k) != 1 or not (k.isdigit() or "A" <= k <= "Z"):
            raise ValueError(f"Atajo inválido en {path}: {k!r} (usa un dígito o una letra)")
    ff = d.get("ffmpeg", "ffmpeg")
    return Config(
        path=path,
        camara=d["camara"],
        microfono=d.get("microfono", ""),
        resolucion=d.get("resolucion", "1920x1080"),
        fps=int(d.get("fps", 30)),
        bitrate=str(d.get("bitrate", "5M")),
        codificador=d.get("codificador", "h264_qsv"),
        ventana_minutos=float(d.get("ventana_minutos", 30)),
        segmento_segundos=int(d.get("segmento_segundos", 5)),
        carpeta_clips=_expand(d.get("carpeta_clips", "~/Videos/DCSA")),
        carpeta_datos=_expand(d.get("carpeta_datos", "~/.dcsa")),
        ffmpeg=shutil.which(ff) or ff,
        atajos=atajos,
        atajo_estado=estado,
        microfono2=d.get("microfono2", "") if d.get("microfono", "") else "",
        mantener_despierto=bool(d.get("mantener_despierto", True)),
    )


# --------------------------------------------------------------------------- Win32 (ctypes)

user32 = ctypes.WinDLL("user32", use_last_error=True)
kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

LRESULT = wintypes.LPARAM
WNDPROC = ctypes.WINFUNCTYPE(LRESULT, wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM)

WM_DESTROY, WM_CLOSE, WM_QUIT, WM_ENDSESSION = 0x0002, 0x0010, 0x0012, 0x0016
WM_POWERBROADCAST, WM_HOTKEY = 0x0218, 0x0312
PBT_APMSUSPEND, PBT_APMRESUMESUSPEND, PBT_APMRESUMEAUTOMATIC = 0x0004, 0x0007, 0x0012
MOD_ALT, MOD_CONTROL, MOD_NOREPEAT = 0x0001, 0x0002, 0x4000
QS_ALLINPUT, PM_REMOVE, WAIT_OBJECT_0, INFINITE = 0x04FF, 0x0001, 0x0, 0xFFFFFFFF
ERROR_ALREADY_EXISTS, SYNCHRONIZE, EVENT_MODIFY_STATE = 183, 0x00100000, 0x0002
JobObjectExtendedLimitInformation, JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 9, 0x2000
POWER_REQUEST_CONTEXT_SIMPLE_STRING, PowerRequestSystemRequired = 0x1, 1
INVALID_HANDLE_VALUE = ctypes.c_void_p(-1).value


class WNDCLASSW(ctypes.Structure):
    _fields_ = [("style", wintypes.UINT), ("lpfnWndProc", WNDPROC),
                ("cbClsExtra", ctypes.c_int), ("cbWndExtra", ctypes.c_int),
                ("hInstance", wintypes.HINSTANCE), ("hIcon", wintypes.HICON),
                ("hCursor", wintypes.HANDLE), ("hbrBackground", wintypes.HBRUSH),
                ("lpszMenuName", wintypes.LPCWSTR), ("lpszClassName", wintypes.LPCWSTR)]


class IO_COUNTERS(ctypes.Structure):
    _fields_ = [(n, ctypes.c_ulonglong) for n in (
        "ReadOperationCount", "WriteOperationCount", "OtherOperationCount",
        "ReadTransferCount", "WriteTransferCount", "OtherTransferCount")]


class JOBOBJECT_BASIC_LIMIT_INFORMATION(ctypes.Structure):
    _fields_ = [("PerProcessUserTimeLimit", ctypes.c_int64), ("PerJobUserTimeLimit", ctypes.c_int64),
                ("LimitFlags", wintypes.DWORD), ("MinimumWorkingSetSize", ctypes.c_size_t),
                ("MaximumWorkingSetSize", ctypes.c_size_t), ("ActiveProcessLimit", wintypes.DWORD),
                ("Affinity", ctypes.c_size_t), ("PriorityClass", wintypes.DWORD),
                ("SchedulingClass", wintypes.DWORD)]


class JOBOBJECT_EXTENDED_LIMIT_INFORMATION(ctypes.Structure):
    _fields_ = [("BasicLimitInformation", JOBOBJECT_BASIC_LIMIT_INFORMATION), ("IoInfo", IO_COUNTERS),
                ("ProcessMemoryLimit", ctypes.c_size_t), ("JobMemoryLimit", ctypes.c_size_t),
                ("PeakProcessMemoryUsed", ctypes.c_size_t), ("PeakJobMemoryUsed", ctypes.c_size_t)]


class _REASON_DETAILED(ctypes.Structure):
    _fields_ = [("LocalizedReasonModule", wintypes.HMODULE), ("LocalizedReasonId", wintypes.ULONG),
                ("ReasonStringCount", wintypes.ULONG), ("ReasonStrings", ctypes.POINTER(wintypes.LPWSTR))]


class _REASON_UNION(ctypes.Union):
    _fields_ = [("Detailed", _REASON_DETAILED), ("SimpleReasonString", wintypes.LPWSTR)]


class REASON_CONTEXT(ctypes.Structure):
    _fields_ = [("Version", wintypes.ULONG), ("Flags", wintypes.DWORD), ("Reason", _REASON_UNION)]


def _sig(fn, args, res=wintypes.BOOL):
    fn.argtypes, fn.restype = args, res


H, HWND, UINT, DWORD, BOOL = wintypes.HANDLE, wintypes.HWND, wintypes.UINT, wintypes.DWORD, wintypes.BOOL
PMSG = ctypes.POINTER(wintypes.MSG)
_sig(user32.DefWindowProcW, [HWND, UINT, wintypes.WPARAM, wintypes.LPARAM], LRESULT)
_sig(user32.RegisterClassW, [ctypes.POINTER(WNDCLASSW)], wintypes.ATOM)
_sig(user32.CreateWindowExW, [DWORD, wintypes.LPCWSTR, wintypes.LPCWSTR, DWORD, ctypes.c_int, ctypes.c_int,
                              ctypes.c_int, ctypes.c_int, HWND, wintypes.HMENU, wintypes.HINSTANCE,
                              wintypes.LPVOID], HWND)
_sig(user32.DestroyWindow, [HWND])
_sig(user32.PostQuitMessage, [ctypes.c_int], None)
_sig(user32.RegisterHotKey, [HWND, ctypes.c_int, UINT, UINT])
_sig(user32.UnregisterHotKey, [HWND, ctypes.c_int])
_sig(user32.RegisterSuspendResumeNotification, [H, DWORD], H)
_sig(user32.MsgWaitForMultipleObjects, [DWORD, ctypes.POINTER(H), BOOL, DWORD, DWORD], DWORD)
_sig(user32.PeekMessageW, [PMSG, HWND, UINT, UINT, UINT])
_sig(user32.TranslateMessage, [PMSG])
_sig(user32.DispatchMessageW, [PMSG], LRESULT)
_sig(kernel32.GetModuleHandleW, [wintypes.LPCWSTR], wintypes.HMODULE)
_sig(kernel32.CreateMutexW, [wintypes.LPVOID, BOOL, wintypes.LPCWSTR], H)
_sig(kernel32.OpenMutexW, [DWORD, BOOL, wintypes.LPCWSTR], H)
_sig(kernel32.CreateEventW, [wintypes.LPVOID, BOOL, BOOL, wintypes.LPCWSTR], H)
_sig(kernel32.OpenEventW, [DWORD, BOOL, wintypes.LPCWSTR], H)
_sig(kernel32.SetEvent, [H])
_sig(kernel32.ResetEvent, [H])
_sig(kernel32.CloseHandle, [H])
_sig(kernel32.CreateJobObjectW, [wintypes.LPVOID, wintypes.LPCWSTR], H)
_sig(kernel32.SetInformationJobObject, [H, ctypes.c_int, wintypes.LPVOID, DWORD])
_sig(kernel32.AssignProcessToJobObject, [H, H])
_sig(kernel32.PowerCreateRequest, [ctypes.POINTER(REASON_CONTEXT)], H)
_sig(kernel32.PowerSetRequest, [H, ctypes.c_int])
_sig(kernel32.PowerClearRequest, [H, ctypes.c_int])


def create_kill_on_close_job():
    """Job object que mata a ffmpeg si este proceso muere, para no dejar la cámara tomada."""
    job = kernel32.CreateJobObjectW(None, None)
    if not job:
        return None
    info = JOBOBJECT_EXTENDED_LIMIT_INFORMATION()
    info.BasicLimitInformation.LimitFlags = JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
    if not kernel32.SetInformationJobObject(job, JobObjectExtendedLimitInformation,
                                            ctypes.byref(info), ctypes.sizeof(info)):
        kernel32.CloseHandle(job)
        return None
    return job


class KeepAwake:
    """Petición a Windows de no suspender el equipo por inactividad mientras esté activa.
    La pantalla sí se puede apagar, y no impide la suspensión que pide el usuario (menú, botón).
    Mientras está activa aparece en `powercfg /requests` (como administrador) con su motivo."""

    def __init__(self, enabled: bool, reason: str):
        self.active = False
        self.handle = None
        if not enabled:
            return
        ctx = REASON_CONTEXT(Version=0, Flags=POWER_REQUEST_CONTEXT_SIMPLE_STRING)
        ctx.Reason.SimpleReasonString = reason
        h = kernel32.PowerCreateRequest(ctypes.byref(ctx))
        if h and h != INVALID_HANDLE_VALUE:
            self.handle = h
        else:
            log.warning("No pude crear la petición de energía (error %d): el equipo se podrá suspender "
                        "aunque DCSA esté grabando", ctypes.get_last_error())

    def set(self, on: bool) -> None:
        if self.handle is None or on == self.active:
            return
        fn = kernel32.PowerSetRequest if on else kernel32.PowerClearRequest
        if fn(self.handle, PowerRequestSystemRequired):
            self.active = on
            log.info("Entra video: le pido a Windows no suspender el equipo" if on
                     else "Sin grabación: el equipo ya se puede suspender")
        else:
            log.warning("Windows rechazó la petición de energía (error %d): ya no la uso",
                        ctypes.get_last_error())
            self.handle = None


def is_running() -> bool:
    h = kernel32.OpenMutexW(SYNCHRONIZE, False, MUTEX_NAME)
    if h:
        kernel32.CloseHandle(h)
        return True
    return False


# --------------------------------------------------------------------------- buffer de segmentos

@dataclass(frozen=True)
class Segment:
    start: datetime  # hora local en que ffmpeg abrió el archivo
    run: str  # id de la corrida de ffmpeg que lo grabó
    path: Path


def list_segments(buf: Path) -> list[Segment]:
    """Segmentos del buffer en orden cronológico. Nombre: <hora>_<corrida>.ts"""
    try:
        entries = list(os.scandir(buf))
    except FileNotFoundError:
        return []
    segs = []
    for e in entries:
        if e.name.endswith(".ts"):
            when, _, run = e.name[:-3].partition("_")
            try:
                segs.append(Segment(datetime.strptime(when, SEG_FMT), run, Path(e.path)))
            except ValueError:
                pass
    segs.sort(key=lambda s: (s.start, s.run))
    return segs


def ffmpeg_record_cmd(cfg: Config, run: str) -> list[str]:
    seg = cfg.segmento_segundos
    src = f"video={cfg.camara}" + (f":audio={cfg.microfono}" if cfg.microfono else "")
    cmd = [cfg.ffmpeg, "-hide_banner", "-nostats", "-loglevel", "warning", "-y",
           # La cámara entrega ~20 fps pero marca sus cuadros como si fueran 30: se usa el reloj
           # de DirectShow para el video (el mismo que usa el audio) en vez de los tiempos de la cámara.
           "-f", "dshow", "-use_video_device_timestamps", "0", "-audio_buffer_size", "50",
           "-rtbufsize", "256M", "-vcodec", "mjpeg", "-video_size", cfg.resolucion,
           "-framerate", str(cfg.fps), "-i", src]
    if cfg.microfono2:
        cmd += ["-f", "dshow", "-audio_buffer_size", "50", "-i", f"audio={cfg.microfono2}"]
    cmd += ["-map", "0:v"]
    if cfg.microfono:
        cmd += ["-map", "0:a"]
    if cfg.microfono2:
        cmd += ["-map", "1:a"]  # segunda pista de audio; los reproductores tocan la primera
    cmd += [
        # Sin duplicar cuadros: si el proceso se congela (suspensión), no "rellena" el hueco.
        "-fps_mode", "vfr",
        "-c:v", cfg.codificador, "-preset", "veryfast", "-b:v", cfg.bitrate,
        # Sin cuadros B: con framerate variable el codificador calcula mal los DTS si los hay.
        "-bf", "0", "-g", str(cfg.fps * seg * 2), "-forced_idr", "1",
        # Un keyframe cada `seg` segundos para que cada segmento empiece con uno y se pueda
        # cortar ahí. Cuenta desde el keyframe anterior, así un salto de tiempo no los dispara en cadena.
        "-force_key_frames", f"expr:if(isnan(prev_forced_t),1,gte(t,prev_forced_t+{seg}))",
    ]
    if cfg.microfono:
        # El reloj del micrófono se desvía unos cientos de ppm: estirar/encoger el audio un poquito
        # para seguir los timestamps y que no se desincronice en grabaciones de días.
        cmd += ["-af", "aresample=async=100:min_hard_comp=1", "-c:a", "aac", "-b:a", "128k"]
    # Un solo flujo MPEG-TS continuo partido en archivos (individual_header_trailer 0): los
    # segmentos de una misma corrida se pueden pegar byte a byte sin romper la continuidad.
    cmd += ["-f", "segment", "-segment_time", str(seg), "-segment_format", "mpegts",
            "-individual_header_trailer", "0", "-strftime", "1",
            (cfg.buffer_dir / f"{SEG_FMT}_{run}.ts").as_posix()]
    return cmd


class Recorder:
    """Mantiene vivo un ffmpeg que graba en segmentos y borra los que salen de la ventana."""

    STALL_SECONDS = 20  # tanto tiempo sin que crezca el último segmento = ffmpeg colgado
    STARTUP_GRACE = 30  # abrir la cámara puede tardar unos segundos

    def __init__(self, cfg: Config, buffer_lock: threading.Lock):
        self.cfg = cfg
        self.buffer_lock = buffer_lock  # compartido con el guardado de clips
        self.lock = threading.Lock()  # protege proc / paused / tiempos
        self.proc: subprocess.Popen | None = None
        self.paused = False  # True mientras el equipo está suspendido
        self.stopping = threading.Event()
        self.job = create_kill_on_close_job()
        self.awake = KeepAwake(cfg.mantener_despierto, "DCSA está grabando la cámara")
        self.thread = threading.Thread(target=self._supervise, name="recorder", daemon=True)
        self._run = ""  # id de la corrida de ffmpeg en curso
        self._started_at = 0.0
        self._next_start = 0.0
        self._fails = 0
        self._progress: tuple[object, float] = (None, 0.0)

    def start(self) -> None:
        self.thread.start()

    def shutdown(self) -> None:
        self.stopping.set()
        if self.thread.is_alive() and threading.current_thread() is not self.thread:
            self.thread.join(15)
        with self.lock:
            self._stop_ffmpeg()

    def suspend(self) -> None:
        with self.lock:
            if not self.paused:
                log.info("El equipo se va a suspender: pauso la grabación")
            self.paused = True
            self._stop_ffmpeg(graceful=False)

    def resume(self) -> None:
        with self.lock:
            if self.paused:
                log.info("El equipo se reanudó: retomo la grabación")
            self.paused = False
            self._fails = 0
            self._next_start = time.time() + 3  # darle un momento a la cámara

    # -- hilo supervisor

    def _supervise(self) -> None:
        last_tick = time.time()
        last_cleanup = 0.0
        while not self.stopping.is_set():
            now = time.time()
            try:
                with self.lock:
                    if now - last_tick > 20:
                        # El proceso estuvo congelado (suspensión sin aviso): la cámara y los
                        # timestamps ya no son confiables, mejor empezar de nuevo.
                        log.warning("El reloj saltó %.0f s (¿suspensión?): reinicio la grabación",
                                    now - last_tick)
                        self._stop_ffmpeg(graceful=False)
                        self._next_start = now + 3
                    if not self.paused and not self.stopping.is_set():
                        self._tick(now)
                if now - last_cleanup >= 30:
                    self.cleanup()
                    last_cleanup = now
            except Exception:
                log.exception("Error en el supervisor de grabación")
            last_tick = now
            self.stopping.wait(1)

    def _tick(self, now: float) -> None:
        p = self.proc
        if p is not None and p.poll() is not None:
            ran = now - self._started_at
            self.proc = None
            self.awake.set(False)
            self._fails = 0 if ran > 60 else self._fails + 1
            delay = min(5 * 2 ** (self._fails - 1), 60) if self._fails else 3
            if self._fails <= 3 or self._fails % 30 == 0:
                log.warning("ffmpeg terminó (código %s) tras %.0f s; reintento en %d s. Detalles en %s",
                            p.returncode, ran, delay, self.cfg.ffmpeg_log)
            self._next_start = now + delay
        elif p is None:
            if now >= self._next_start:
                self._start_ffmpeg(now)
        else:
            self._check_stall(now)

    def _check_stall(self, now: float) -> None:
        segs = list_segments(self.cfg.buffer_dir)
        sig = None
        if segs:
            try:
                sig = (segs[-1].path.name, segs[-1].path.stat().st_size)
            except OSError:
                pass
        if segs and segs[-1].run == self._run:
            # Solo cuando esta corrida ya escribió video: sin cámara ffmpeg muere antes de crear
            # un segmento, y el equipo se puede suspender en vez de quedarse despierto sin grabar.
            self.awake.set(True)
        if sig != self._progress[0]:
            self._progress = (sig, now)
        elif now - self._progress[1] > self.STALL_SECONDS and now - self._started_at > self.STARTUP_GRACE:
            log.warning("ffmpeg lleva %.0f s sin escribir video: lo reinicio", now - self._progress[1])
            self._stop_ffmpeg(graceful=False)
            self._next_start = now + 3

    def _start_ffmpeg(self, now: float) -> None:
        self.cfg.buffer_dir.mkdir(parents=True, exist_ok=True)
        logp = self.cfg.ffmpeg_log
        try:
            if logp.stat().st_size > 5_000_000:
                os.replace(logp, logp.with_name(logp.name + ".1"))
        except OSError:
            pass
        with open(logp, "ab") as lf:
            lf.write(f"\n=== {datetime.now():%Y-%m-%d %H:%M:%S} inicio ===\n".encode())
            lf.flush()
            try:
                run = str(int(time.time()))  # único: entre corridas hay al menos 3 s
                self.proc = subprocess.Popen(ffmpeg_record_cmd(self.cfg, run), stdin=subprocess.PIPE,
                                             stdout=subprocess.DEVNULL, stderr=lf, creationflags=NO_WINDOW)
                self._run = run
            except OSError as e:
                log.error("No pude lanzar ffmpeg (%s): %s", self.cfg.ffmpeg, e)
                self._next_start = now + 60
                return
        if self.job and not kernel32.AssignProcessToJobObject(self.job, int(self.proc._handle)):
            log.warning("No pude atar ffmpeg a este proceso (error %d)", ctypes.get_last_error())
        self._started_at = now
        self._progress = (None, now)
        log.info("Grabando %s%s", self.cfg.camara, "".join(f" + {m}" for m in (self.cfg.microfono, self.cfg.microfono2) if m))

    def _stop_ffmpeg(self, graceful: bool = True) -> None:
        self.awake.set(False)
        p, self.proc = self.proc, None
        if p is None:
            return
        if p.poll() is None:
            stopped = False
            if graceful:  # 'q' = que ffmpeg cierre el segmento actual limpiamente
                try:
                    p.stdin.write(b"q")
                    p.stdin.flush()
                    p.wait(4)
                    stopped = True
                except (OSError, subprocess.TimeoutExpired):
                    pass
            if not stopped:
                p.kill()
                try:
                    p.wait(5)
                except subprocess.TimeoutExpired:
                    log.error("ffmpeg (pid %d) no terminó", p.pid)
        try:
            p.stdin.close()
        except OSError:
            pass

    def cleanup(self) -> None:
        """Borra los segmentos que ya salieron de la ventana (se deja 1 min de margen)."""
        keep_from = datetime.now() - timedelta(minutes=self.cfg.ventana_minutos + 1)
        with self.buffer_lock:
            for s in list_segments(self.cfg.buffer_dir):
                if s.start >= keep_from:
                    break
                try:
                    s.path.unlink()
                except OSError:
                    pass  # en uso; se reintenta en la siguiente pasada


# --------------------------------------------------------------------------- guardar clips

class Clipper:
    def __init__(self, cfg: Config, buffer_lock: threading.Lock):
        self.cfg = cfg
        self.buffer_lock = buffer_lock

    def save(self, minutes: float, pressed_at: datetime | None = None) -> Path | None:
        pressed_at = pressed_at or datetime.now()
        try:
            self._wait_for_segment_close(pressed_at)
            with self.buffer_lock:
                chosen = self._select(minutes, pressed_at)
                if not chosen:
                    log.error("No hay video en el buffer (%s)", self.cfg.buffer_dir)
                    return None
                return self._concat(chosen, minutes, pressed_at)
        except Exception:
            log.exception("Error guardando el clip de %g min", minutes)
            return None

    def _wait_for_segment_close(self, pressed_at: datetime) -> None:
        """Espera a que cierre el segmento que se grababa al pedir el clip, para que el
        clip llegue hasta ese momento (a lo más `segmento_segundos` de espera)."""
        deadline = time.time() + self.cfg.segmento_segundos + 6
        while time.time() < deadline:
            segs = list_segments(self.cfg.buffer_dir)
            if not segs or segs[-1].start > pressed_at:
                return
            try:
                if time.time() - segs[-1].path.stat().st_mtime > 3:
                    return  # nadie lo está escribiendo: la grabación está detenida
            except OSError:
                pass
            time.sleep(0.25)

    def _select(self, minutes: float, pressed_at: datetime) -> list[Segment]:
        segs = list_segments(self.cfg.buffer_dir)
        start = pressed_at - timedelta(minutes=minutes)
        max_len = timedelta(seconds=self.cfg.segmento_segundos + 2)
        chosen = []
        for i, s in enumerate(segs):
            end = s.start + max_len  # si después hubo un hueco (cámara apagada), no se estira
            if i + 1 < len(segs):
                end = min(end, segs[i + 1].start)
            if end > start and s.start <= pressed_at:
                chosen.append(s)
        return chosen

    def _chunks(self, segs: list[Segment]) -> list[list[Segment]]:
        """Agrupa en tramos continuos: misma corrida de ffmpeg y sin huecos de tiempo."""
        gap = timedelta(seconds=self.cfg.segmento_segundos + 3)
        chunks: list[list[Segment]] = []
        for s in segs:
            prev = chunks[-1][-1] if chunks else None
            if prev and prev.run == s.run and s.start - prev.start <= gap:
                chunks[-1].append(s)
            else:
                chunks.append([s])
        return chunks

    def _concat(self, chosen: list[Segment], minutes: float, pressed_at: datetime) -> Path | None:
        clips = self.cfg.carpeta_clips
        clips.mkdir(parents=True, exist_ok=True)
        final = clips / f"DCSA_{pressed_at:%Y-%m-%d_%H-%M-%S}_{minutes:g}min.mp4"
        tmp = final.with_name(final.name + ".tmp")
        # Cada tramo continuo se lee pegando sus archivos byte a byte (protocolo concat: la línea
        # de tiempo queda exacta) y los tramos se encadenan con el demuxer concat, que absorbe
        # los saltos de tiempo entre corridas.
        lst = self.cfg.carpeta_datos / f"concat-{os.getpid()}-{threading.get_ident()}.txt"
        lines = ["file 'concat:%s'\n" % "|".join(s.path.as_posix() for s in chunk).replace("'", r"'\''")
                 for chunk in self._chunks(chosen)]
        lst.write_text("".join(lines), encoding="utf-8")
        cmd = [self.cfg.ffmpeg, "-hide_banner", "-loglevel", "warning", "-y",
               "-protocol_whitelist", "file,concat,crypto,data", "-f", "concat", "-safe", "0", "-i", str(lst),
               "-map", "0", "-c", "copy", "-movflags", "+faststart", "-f", "mp4", str(tmp)]
        t0 = time.time()
        r = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace",
                           creationflags=NO_WINDOW)
        lst.unlink(missing_ok=True)
        if r.returncode != 0 or not tmp.exists():
            log.error("No se pudo guardar el clip: %s", r.stderr.strip()[-1000:])
            tmp.unlink(missing_ok=True)
            return None
        os.replace(tmp, final)
        if r.stderr.strip():
            log.warning("Avisos de ffmpeg al unir: %s", r.stderr.strip()[-1000:])
        log.info("Clip guardado: %s (%d segmentos, %.0f MB, %.1f s)", final, len(chosen),
                 final.stat().st_size / 1e6, time.time() - t0)
        return final


# --------------------------------------------------------------------------- ventana oculta

class HiddenWindow:
    """Ventana invisible que recibe los atajos de teclado y los avisos de suspensión."""

    def __init__(self, on_hotkey, on_suspend, on_resume, on_end_session):
        self.on_hotkey, self.on_suspend = on_hotkey, on_suspend
        self.on_resume, self.on_end_session = on_resume, on_end_session
        self._wndproc = WNDPROC(self._proc)  # mantener la referencia viva
        hinst = kernel32.GetModuleHandleW(None)
        self._wc = WNDCLASSW(lpfnWndProc=self._wndproc, hInstance=hinst, lpszClassName="DCSAHiddenWindow")
        if not user32.RegisterClassW(ctypes.byref(self._wc)):
            raise ctypes.WinError(ctypes.get_last_error())
        # Ventana de nivel superior (no "message-only"): solo esas reciben WM_POWERBROADCAST.
        self.hwnd = user32.CreateWindowExW(0, "DCSAHiddenWindow", APP, 0, 0, 0, 0, 0,
                                           None, None, hinst, None)
        if not self.hwnd:
            raise ctypes.WinError(ctypes.get_last_error())
        user32.RegisterSuspendResumeNotification(self.hwnd, 0)  # 0 = DEVICE_NOTIFY_WINDOW_HANDLE

    def _proc(self, hwnd, msg, wparam, lparam):
        try:
            if msg == WM_HOTKEY:
                self.on_hotkey(int(wparam))
                return 0
            if msg == WM_POWERBROADCAST:
                if wparam == PBT_APMSUSPEND:
                    self.on_suspend()
                elif wparam in (PBT_APMRESUMEAUTOMATIC, PBT_APMRESUMESUSPEND):
                    self.on_resume()
                return 1
            if msg == WM_ENDSESSION and wparam:
                self.on_end_session()
                return 0
            if msg == WM_CLOSE:
                user32.DestroyWindow(hwnd)
                return 0
            if msg == WM_DESTROY:
                user32.PostQuitMessage(0)
                return 0
        except Exception:
            log.exception("Error atendiendo el mensaje 0x%04X", msg)
        return user32.DefWindowProcW(hwnd, msg, wparam, lparam)


def message_loop(stop_event) -> None:
    """Atiende mensajes de Windows hasta WM_QUIT o hasta que `dcsa stop` active el evento.
    Despierta cada 0.5 s para que Ctrl+C funcione en modo consola."""
    msg = wintypes.MSG()
    handles = (H * 1)(stop_event)
    while True:
        r = user32.MsgWaitForMultipleObjects(1, handles, False, 500, QS_ALLINPUT)
        if r == WAIT_OBJECT_0:
            log.info("Recibí la orden de detenerme")
            return
        if r == INFINITE:  # WAIT_FAILED
            raise ctypes.WinError(ctypes.get_last_error())
        while user32.PeekMessageW(ctypes.byref(msg), None, 0, 0, PM_REMOVE):
            if msg.message == WM_QUIT:
                return
            user32.TranslateMessage(ctypes.byref(msg))
            user32.DispatchMessageW(ctypes.byref(msg))


# --------------------------------------------------------------------------- comandos

STATUS_HOTKEY_ID = 1000


def show_toast(text: str, ok: bool) -> None:
    """Lanza el aviso en un proceso aparte (tkinter necesita su propio hilo principal)."""
    args = _self_args() + ["toast", text] + ([] if ok else ["--error"])
    subprocess.Popen(args, creationflags=NO_WINDOW, stdin=subprocess.DEVNULL, env=_self_env(),
                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def cmd_toast(text: str, ok: bool) -> int:
    """Aviso discreto: pastilla oscura abajo a la derecha, 2 s, sin robar el foco."""
    import tkinter as tk
    root = tk.Tk()
    root.overrideredirect(True)
    root.attributes("-topmost", True)
    root.attributes("-alpha", 0.92)
    root.configure(bg="#1f1f1f")
    tk.Label(root, text="●", fg="#3ecf6e" if ok else "#e5534b", bg="#1f1f1f",
             font=("Segoe UI", 11)).pack(side="left", padx=(14, 6), pady=8)
    tk.Label(root, text=text, fg="#f0f0f0", bg="#1f1f1f",
             font=("Segoe UI", 10)).pack(side="left", padx=(0, 16), pady=8)
    root.update_idletasks()
    x = root.winfo_screenwidth() - root.winfo_width() - 24
    y = root.winfo_screenheight() - root.winfo_height() - 72
    root.geometry(f"+{x}+{y}")
    root.after(2000, root.destroy)
    root.mainloop()
    return 0


def cmd_run(cfg: Config) -> int:
    mutex = kernel32.CreateMutexW(None, False, MUTEX_NAME)  # noqa: F841 (vive hasta que salga el proceso)
    if ctypes.get_last_error() == ERROR_ALREADY_EXISTS:
        log.error("DCSA ya está grabando en otra instancia")
        return 1
    stop_event = kernel32.CreateEventW(None, True, False, STOP_EVENT_NAME)
    kernel32.ResetEvent(stop_event)
    cfg.carpeta_clips.mkdir(parents=True, exist_ok=True)  # visible desde el inicio, aunque no haya clips

    buffer_lock = threading.Lock()
    recorder = Recorder(cfg, buffer_lock)
    clipper = Clipper(cfg, buffer_lock)
    clip_threads: list[threading.Thread] = []
    hotkeys: dict[int, tuple[str, float]] = {}

    def on_hotkey(hk_id: int) -> None:
        if hk_id == STATUS_HOTKEY_ID:
            segs = list_segments(cfg.buffer_dir)
            try:
                ok = bool(segs) and time.time() - segs[-1].path.stat().st_mtime < 10
            except OSError:
                ok = False
            log.info("Ctrl+Alt+%s: estado = %s", cfg.atajo_estado, "grabando" if ok else "NO está grabando")
            show_toast("Ok, running" if ok else "DCSA offline", ok)
            return
        if hk_id not in hotkeys:
            return
        key, minutes = hotkeys[hk_id]
        log.info("Ctrl+Alt+%s: guardando los últimos %g min", key, minutes)
        t = threading.Thread(target=clipper.save, args=(minutes, datetime.now()), name=f"clip-{key}")
        t.start()
        clip_threads[:] = [c for c in clip_threads if c.is_alive()] + [t]

    win = HiddenWindow(on_hotkey, recorder.suspend, recorder.resume, recorder.shutdown)
    for i, (key, minutes) in enumerate(sorted(cfg.atajos.items()), start=1):
        if user32.RegisterHotKey(win.hwnd, i, MOD_CONTROL | MOD_ALT | MOD_NOREPEAT, ord(key)):
            hotkeys[i] = (key, minutes)
        else:
            log.error("No pude registrar Ctrl+Alt+%s (¿otra app ya lo usa?)", key)
    if cfg.atajo_estado and not user32.RegisterHotKey(
            win.hwnd, STATUS_HOTKEY_ID, MOD_CONTROL | MOD_ALT | MOD_NOREPEAT, ord(cfg.atajo_estado)):
        log.error("No pude registrar Ctrl+Alt+%s (¿otra app ya lo usa?)", cfg.atajo_estado)
    log.info("DCSA listo. Ventana de %g min; atajos: %s", cfg.ventana_minutos,
             ", ".join(f"Ctrl+Alt+{k} = {m:g} min" for k, m in sorted(cfg.atajos.items())))

    recorder.start()
    try:
        message_loop(stop_event)
    except KeyboardInterrupt:
        pass
    finally:
        log.info("Deteniendo DCSA")
        for i in hotkeys:
            user32.UnregisterHotKey(win.hwnd, i)
        for t in clip_threads:
            t.join(300)  # no cortar un clip que se está guardando
        recorder.shutdown()
        log.info("DCSA detenido")
    return 0


def cmd_save(cfg: Config, minutes: float) -> int:
    path = Clipper(cfg, threading.Lock()).save(minutes)
    if path:
        print(path)
    return 0 if path else 1


def cmd_stop(cfg: Config) -> int:
    def tell(text: str, aviso: str) -> None:
        print(text)
        if FROZEN:  # el .exe no tiene consola: sin aviso, un acceso directo a "stop" no diría nada
            show_toast(aviso, False)

    h = kernel32.OpenEventW(EVENT_MODIFY_STATE, False, STOP_EVENT_NAME)
    if not h or not is_running():
        tell("DCSA no está corriendo.", "DCSA ya estaba apagado")
        return 0
    kernel32.SetEvent(h)
    kernel32.CloseHandle(h)
    for _ in range(60):
        if not is_running():
            tell("DCSA detenido.", "DCSA apagado")
            return 0
        time.sleep(0.5)
    tell(f"Le pedí que se detuviera pero sigue corriendo; revisa {cfg.log_file}", "DCSA no se pudo apagar")
    return 1


def cmd_status(cfg: Config) -> int:
    print(f"Estado:  {'GRABANDO' if is_running() else 'detenido'}")
    segs = list_segments(cfg.buffer_dir)
    if segs:
        size = sum(s.path.stat().st_size for s in segs if s.path.exists())
        span = (segs[-1].start - segs[0].start).total_seconds() + cfg.segmento_segundos
        age = time.time() - segs[-1].path.stat().st_mtime
        print(f"Buffer:  {span / 60:.1f} min en {len(segs)} segmentos, {size / 1e9:.2f} GB ({cfg.buffer_dir})")
        print(f"Último:  {segs[-1].path.name}, escrito hace {age:.0f} s")
    else:
        print(f"Buffer:  vacío ({cfg.buffer_dir})")
    clips = sorted(cfg.carpeta_clips.glob("*.mp4")) if cfg.carpeta_clips.exists() else []
    print(f"Clips:   {len(clips)} en {cfg.carpeta_clips}")
    print("Atajos:  " + ", ".join(f"Ctrl+Alt+{k} = {m:g} min" for k, m in sorted(cfg.atajos.items())))
    print(f"Log:     {cfg.log_file}")
    return 0


def _pythonw() -> str:
    cand = Path(sys.executable).with_name("pythonw.exe")
    return str(cand) if cand.exists() else (shutil.which("pythonw") or sys.executable)


def _self_args() -> list[str]:
    """Cómo volver a lanzar este programa: el .exe, o pythonw + el script."""
    return [sys.executable] if FROZEN else [_pythonw(), str(ROOT / "dcsa.py")]


def _self_env() -> dict[str, str] | None:
    """Entorno para relanzar el .exe como una instancia independiente.

    DCSA.exe (PyInstaller, un solo archivo) se desempaca en una carpeta temporal. Una copia lanzada
    desde él hereda esa carpeta en vez de desempacar la suya. Si quien la lanzó termina antes (el
    comando start) o algo limpia los temporales, la copia se queda sin archivos y Windows muestra
    "Failed to start embedded python interpreter!". Con esta variable cada copia desempaca lo suyo.
    """
    return dict(os.environ, PYINSTALLER_RESET_ENVIRONMENT="1") if FROZEN else None


def cmd_launch(cfg: Config) -> int:
    """Doble clic en DCSA.exe: arranca la grabación, o avisa si ya estaba prendida."""
    if is_running():
        show_toast("Ok, running", True)
        return 0
    setup_logging(cfg)
    show_toast("DCSA iniciado", True)
    try:
        return cmd_run(cfg)
    except Exception:
        log.exception("Error fatal")
        return 1


def _run_args(cfg: Config) -> list[str]:
    args = _self_args()
    if cfg.path != DEFAULT_CONFIG:
        args += ["--config", str(cfg.path)]
    return args + ["run"]


def cmd_start(cfg: Config) -> int:
    if is_running():
        print("DCSA ya está grabando.")
        return 0
    base = subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP
    # Fuera del job de quien lo lanza (si se permite), para que no muera al cerrar esa terminal.
    for flags in (base | subprocess.CREATE_BREAKAWAY_FROM_JOB, base):
        try:
            subprocess.Popen(_run_args(cfg), creationflags=flags, close_fds=True, stdin=subprocess.DEVNULL,
                             env=_self_env(), stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            break
        except OSError:
            continue
    else:
        print("No pude lanzar DCSA en segundo plano.")
        return 1
    for _ in range(20):
        if is_running():
            print(f"DCSA grabando en segundo plano. Log: {cfg.log_file}")
            return 0
        time.sleep(0.5)
    print(f"DCSA no arrancó; revisa {cfg.log_file}")
    return 1


def cmd_install(cfg: Config) -> int:
    cmd = subprocess.list2cmdline(_run_args(cfg))
    with winreg.CreateKey(winreg.HKEY_CURRENT_USER, RUN_KEY) as k:
        winreg.SetValueEx(k, APP, 0, winreg.REG_SZ, cmd)
    print(f"Arranque automático activado (HKCU\\{RUN_KEY}\\{APP}):\n  {cmd}")
    return 0


def cmd_uninstall(cfg: Config) -> int:
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY, 0, winreg.KEY_SET_VALUE) as k:
            winreg.DeleteValue(k, APP)
        print("Arranque automático desactivado.")
    except FileNotFoundError:
        print("El arranque automático no estaba activado.")
    return 0


def setup_logging(cfg: Config) -> None:
    cfg.carpeta_datos.mkdir(parents=True, exist_ok=True)
    handlers: list[logging.Handler] = [logging.handlers.RotatingFileHandler(
        cfg.log_file, maxBytes=1_000_000, backupCount=3, encoding="utf-8")]
    if sys.stderr is not None:  # con pythonw no hay consola
        handlers.append(logging.StreamHandler())
    logging.basicConfig(level=logging.INFO, handlers=handlers,
                        format="%(asctime)s %(levelname)-7s %(message)s", datefmt="%Y-%m-%d %H:%M:%S")
    threading.excepthook = lambda a: log.error("Error en el hilo %s", a.thread.name,
                                               exc_info=(a.exc_type, a.exc_value, a.exc_traceback))


def main(argv: list[str] | None = None) -> int:
    for stream in (sys.stdout, sys.stderr):
        if stream is not None:
            stream.reconfigure(errors="replace")
    ap = argparse.ArgumentParser(prog="dcsa", description="Dashcam para la webcam.")
    ap.add_argument("--config", type=Path, default=DEFAULT_CONFIG, help="archivo de configuración")
    sub = ap.add_subparsers(dest="cmd", required=not FROZEN)
    sub.add_parser("run", help="grabar en primer plano")
    sub.add_parser("start", help="arrancar en segundo plano")
    sub.add_parser("stop", help="detener la instancia en segundo plano")
    sub.add_parser("status", help="ver el estado")
    sub.add_parser("save", help="guardar los últimos N minutos").add_argument("minutos", type=float)
    sub.add_parser("install", help="arrancar al iniciar sesión")
    sub.add_parser("uninstall", help="quitar el arranque automático")
    t = sub.add_parser("toast", help=argparse.SUPPRESS)
    t.add_argument("texto")
    t.add_argument("--error", action="store_true")
    args = ap.parse_args(argv)
    if args.cmd == "toast":
        return cmd_toast(args.texto, not args.error)
    cfg = load_config(args.config.resolve())
    if args.cmd is None:
        return cmd_launch(cfg)

    if args.cmd in ("run", "save"):
        setup_logging(cfg)
        try:
            return cmd_run(cfg) if args.cmd == "run" else cmd_save(cfg, args.minutos)
        except Exception:
            log.exception("Error fatal")
            return 1
    return {"start": cmd_start, "stop": cmd_stop, "status": cmd_status,
            "install": cmd_install, "uninstall": cmd_uninstall}[args.cmd](cfg)


if __name__ == "__main__":
    sys.exit(main())
