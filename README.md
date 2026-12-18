# DCSA: dashcam para la webcam

Graba la webcam sin parar, como una dashcam o la grabación del PlayStation: siempre conserva los
últimos 30 minutos y borra solo lo más viejo. Cuando pasa algo que quieres guardar, aprietas un
atajo y guarda los últimos N minutos como MP4. Tarda unos segundos y no pierde calidad.

## Atajos

| Atajo | Guarda |
|---|---|
| `Ctrl+Alt+1` | últimos 5 min |
| `Ctrl+Alt+2` | últimos 10 min |
| `Ctrl+Alt+3` | últimos 15 min |
| `Ctrl+Alt+0` | los 30 min completos |
| `Ctrl+Alt+9` | no guarda nada: muestra 2 s el aviso "Ok, running" si está grabando |

Si sale "DCSA offline", el programa vive pero no entra video (p. ej. cámara desconectada).
Si no aparece nada, DCSA está cerrado: abre `DCSA.exe`.

## DCSA.exe

`DCSA.exe` (en la raíz del proyecto, junto a `config.toml`) es la app completa en un archivo:

- **Doble clic:** arranca la grabación y avisa "DCSA iniciado". Si ya estaba prendida, solo avisa "Ok, running".
- En el Administrador de tareas aparece como **DCSA** (dos procesos `DCSA.exe` más `ffmpeg.exe`).
- Acepta los mismos comandos: `DCSA.exe stop`, `DCSA.exe install`, etc. `DCSA.exe stop` avisa
  "DCSA apagado" (o "DCSA ya estaba apagado").
- En la carpeta de clips hay dos accesos directos: **Encender DCSA** (el exe sin argumentos) y
  **Apagar DCSA** (`DCSA.exe stop`). No están en git; si se borran, se recrean a mano.
- El arranque automático de Windows apunta a este exe.

El exe no se guarda en git. Después de cambiar `dcsa.py` hay que regenerarlo:

```powershell
DCSA.exe stop
powershell -ExecutionPolicy Bypass -File build.ps1
```

Los clips quedan en `C:\Users\usuario\Videos\DCSA` con nombres como
`DCSA_2026-12-09_11-28-52_10min.mp4` (fecha y hora en que apretaste el atajo). No hay notificación:
el archivo aparece en la carpeta unos 5 segundos después.

## Comandos

```powershell
python dcsa.py start       # arrancar en segundo plano (sin ventana)
python dcsa.py stop        # detener
python dcsa.py status      # ¿está grabando?, cuánto buffer hay, cuántos clips
python dcsa.py save 10     # guardar los últimos 10 min desde la terminal
python dcsa.py run         # grabar en primer plano, viendo el log (Ctrl+C para salir)
python dcsa.py install     # arrancar solo al iniciar sesión en Windows
python dcsa.py uninstall   # quitar el arranque automático
```

El arranque automático también se puede apagar desde el Administrador de tareas, en *Aplicaciones de arranque*.

## Transcribir un clip (opcional)

`transcribir.py` pasa a texto lo que se dice en un clip, para saber si las voces quedaron
entendibles. Usa [faster-whisper](https://github.com/SYSTRAN/faster-whisper) en el procesador de la
laptop: el audio no sale del equipo. De internet solo se baja el modelo, la primera vez (~1.5 GB).

```powershell
.venv\Scripts\python transcribir.py                                 # el clip más reciente
.venv\Scripts\python transcribir.py CLIP.mp4 --desde 2:30 --hasta 3:10
.venv\Scripts\python transcribir.py CLIP.mp4 --srt                  # además deja CLIP.srt (subtítulos)
.venv\Scripts\python transcribir.py CLIP.mp4 --modelo small         # el doble de rápido, menos preciso
```

Si `config.toml` tiene `microfono2`, cada video lleva dos pistas de audio: la primera es `microfono`
(la que tocan los reproductores) y la segunda `microfono2`. Con `--pista 1` se transcribe la segunda.

Cómo leer el resultado:

- Cada renglón trae el minuto dentro del clip y la confianza media por palabra. Las palabras que
  Whisper no oyó con claridad salen `[así?]`. Al final dice qué porcentaje fueron dudosas: con voz
  clara y cerca del micrófono sale alrededor de 10 %.
- `(N s sin texto)` es una pausa, o un tramo que Whisper se saltó.
- `(¿inventado?)` marca frases que Whisper escribe sobre ruido sin voz, como "Gracias por ver el
  video" o un "Gracias" suelto. El minuto que les asigna tampoco es confiable.
- `(Whisper duda que esto sea voz)`: el texto de ese renglón probablemente sea relleno.

Solo procesa los tramos con sonido de voz y corre con prioridad baja para no quitarle CPU a la
grabación. En esta laptop, `large-v3-turbo` (el modelo por omisión) tarda lo mismo que dura la voz,
más unos 10 s de carga. `--modelo small` va al doble de rápido, pero duda en 1 de cada 4 palabras
(turbo, en 1 de cada 14).

Para instalarlo en otra máquina: `.venv\Scripts\python -m pip install faster-whisper`.

## Requisitos

- Windows 10/11, Python 3.11+ (sin paquetes extra) y FFmpeg en el `PATH` (aquí: `C:\ffmpeg\bin`).
- Configuración en [config.toml](config.toml): cámara, micrófono, resolución, ventana, atajos y carpetas.
  Después de cambiarla hay que correr `stop` y luego `start`.

## Dónde queda cada cosa

| Qué | Dónde |
|---|---|
| Clips guardados | `~/Videos/DCSA` |
| Buffer circular (~1 GB para 30 min) | `~/.dcsa/buffer` |
| Log de la app | `~/.dcsa/dcsa.log` |
| Log de ffmpeg | `~/.dcsa/ffmpeg.log` |
| Modelos de Whisper | `~/.cache/huggingface/hub` |

`~` es `C:\Users\usuario`. Los datos van fuera de `AppData` a propósito: el Python de la Microsoft
Store redirige lo que se escribe ahí a una carpeta privada.

## Cómo funciona

1. **Grabar.** ffmpeg captura la webcam (MJPEG) y el micrófono, los codifica con la GPU Intel
   (`h264_qsv`, ~3 % de CPU) y escribe pedazos de 5 s: `~/.dcsa/buffer/<hora>_<corrida>.ts`.
2. **Reciclar.** Cada 30 s se borran los pedazos con más de 31 minutos.
3. **Guardar.** El atajo espera a que cierre el pedazo en curso, toma los que cubren los últimos N
   minutos y los une sin recodificar: los de una misma corrida de ffmpeg se pegan byte a byte y
   las corridas distintas se encadenan.
4. **Vigilar.** Si ffmpeg se cae o deja de escribir 20 s, se reinicia solo (5, 10, 20… hasta 60 s
   de espera si falla seguido). Antes de que el equipo se suspenda se detiene, y se reanuda al
   despertar.
5. **No dormirse.** Mientras entra video, DCSA le pide a Windows que no suspenda el equipo por
   inactividad (`mantener_despierto` en `config.toml`). La pantalla se apaga igual.

Detalles técnicos y pruebas: [docs/poc-buffer-circular.md](docs/poc-buffer-circular.md).

## A tener en cuenta

- **La cámara queda ocupada.** Mientras DCSA graba, otras apps (Teams, Zoom) no pueden usar la
  `GENERAL WEBCAM`; para juntas usa la cámara integrada. El LED de la webcam queda encendido.
- **Precisión de ±5 s.** "Últimos 10 min" da entre 10:00 y 10:10, porque se corta en los bordes de los pedazos.
- **Huecos.** Si la cámara estuvo desconectada o el equipo suspendido, el clip salta ese hueco
  (no lo rellena con negro).
- **Sin cámara.** DCSA sigue vivo y reintenta abrirla cada 60 s, sin límite: empieza a grabar a
  más tardar un minuto después de conectarla. Mientras tanto `Ctrl+Alt+9` dice "DCSA offline" y el
  equipo se puede suspender como siempre.
- **Con batería el equipo sí se duerme.** Conectado a la corriente no se suspende mientras graba.
  Con batería Windows ignora la petición a los 5 minutos de vencido su tiempo de suspensión (aquí
  3 min: se duerme tras ~8 min sin usarlo). Tampoco evita la suspensión que pides tú (menú, botón).
- **Esta webcam entrega ~20 fps** (con poca luz), aunque anuncia 30. Se graba con los tiempos reales,
  así que el video no sale acelerado.
