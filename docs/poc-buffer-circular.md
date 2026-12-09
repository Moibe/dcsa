# Prueba de concepto: buffer circular con FFmpeg (2026-12-09)

Objetivo: grabar continuamente la webcam (estilo dashcam / PlayStation) reciclando lo más viejo,
y poder guardar "los últimos N minutos" al instante.

## Equipo

- Cámara: `GENERAL WEBCAM` (USB), solo MJPEG a 1080p/720p, micrófono `Microphone (GENERAL WEBCAM)`.
- GPU: Intel Iris Xe → codificación por hardware `h264_qsv`.
- FFmpeg: `C:\ffmpeg\bin\ffmpeg.exe` (gyan.dev full build).

## Hallazgo importante: la cámara miente con los timestamps

La cámara anuncia 30 fps pero entrega ~20 fps reales (en cualquier resolución, aun con `-c copy`;
probablemente exposición automática con poca luz). El driver estampa cada cuadro como si fuera 30 fps,
así que sin corrección el video sale acelerado (~1.48x) y el audio se desfasa (`speed=0.68x`).

Solución: `-use_wallclock_as_timestamps 1` en la entrada + `-fps_mode cfr -r 30` en la salida
(duplica cuadros para tener 30 fps constantes) + `-af aresample=async=1`. Con eso `speed=1x`.

## Grabar (buffer circular)

```powershell
ffmpeg -f dshow -use_wallclock_as_timestamps 1 -rtbufsize 256M `
  -vcodec mjpeg -video_size 1920x1080 -framerate 30 `
  -i 'video=GENERAL WEBCAM:audio=Microphone (GENERAL WEBCAM)' `
  -fps_mode cfr -r 30 `
  -c:v h264_qsv -preset veryfast -b:v 5M -g 150 -forced_idr 1 `
  -force_key_frames 'expr:gte(t,n_forced*5)' `
  -af aresample=async=1 -c:a aac -b:a 128k `
  -f segment -segment_time 5 -segment_wrap 12 -segment_format mpegts seg_%03d.ts
```

- `-segment_time` = duración de cada pedazo; `-segment_wrap` = cuántos pedazos antes de sobrescribir.
  Ventana = `segment_time × segment_wrap`. En la prueba: 5 s × 12 = 60 s.
- Keyframe forzado al inicio de cada segmento para que cada `.ts` sea independiente.

## Guardar los últimos N segundos

Tomar los segmentos más recientes **por fecha de modificación** (los nombres dan la vuelta) y unirlos
sin recodificar:

```powershell
$segs = Get-ChildItem seg_*.ts | Sort-Object LastWriteTime | Select-Object -Last 6
ffmpeg -i ('concat:' + ($segs.FullName -join '|')) -c copy -movflags +faststart clip.mp4
```

Resultado de la prueba: clip de 30.0 s, 1920x1080 a 30 fps + AAC, 19.6 MB, **unido en ~100 ms**,
audio y video alineados.

## Consumo medido

~3.2 MB por segmento de 5 s (~5.2 Mbps) → **~1.2 GB para una ventana de 30 min**.

## Pendiente para la versión real

- El segmento que se está escribiendo no se puede incluir (está a medio escribir): el clip termina
  hasta el último segmento cerrado (≤ 5 s de retraso). Opción: al guardar, esperar a que cierre.
- Vigilante que reinicie FFmpeg si la cámara se desconecta o la laptop se suspende.
- Atajo de teclado global para disparar el guardado.
- Arranque automático con Windows.

## Actualización: lo que cambió en la versión real ([dcsa.py](../dcsa.py))

Mediciones con capturas de 40 s y `-c copy`:

| | `-use_wallclock_as_timestamps 1` (PoC) | `-use_video_device_timestamps 0` (final) |
|---|---|---|
| Video | 20.44 fps reales, saltos de 30–75 ms | 20.46 fps reales, saltos de 44–66 ms |
| Audio | arranca ~0.35 s **tarde** (el bloque de 0.5 s se marca al terminar) | alineado con el video |

- **Timestamps:** `-use_video_device_timestamps 0` (opción de dshow para cámaras con tiempos
  falsos) y `-audio_buffer_size 50`. El video toma el reloj de DirectShow, el mismo del audio.
- **Deriva del micrófono:** unos +300–400 ppm (~30 s/día). Se corrige con
  `aresample=async=100:min_hard_comp=1`, que estira el audio hasta 100 muestras/s.
- **Framerate variable** (`-fps_mode vfr`) en vez de duplicar cuadros a 30 fps. Después de una
  suspensión, el modo cfr intentaría "rellenar" horas de cuadros.
- **Sin cuadros B (`-bf 0`).** Con framerate variable, `h264_qsv` generaba ~170 avisos/min de
  "Non-monotonic DTS".
- **Keyframes** con `expr:if(isnan(prev_forced_t),1,gte(t,prev_forced_t+5))`: cuentan desde el
  anterior, así un salto de tiempo no los dispara en cadena.
- **Flujo continuo:** `-individual_header_trailer 0` deja un solo flujo MPEG-TS partido en archivos.
  Pegar pedazos independientes daba "Packet corrupt" en cada unión porque los contadores de
  continuidad reiniciaban.
- **Nombres** `<hora>_<corrida>.ts` (`-strftime 1`). Al guardar, cada corrida se pega byte a byte
  (`concat:a|b|c`, línea de tiempo exacta) y las corridas se encadenan con el demuxer concat
  (`-protocol_whitelist file,concat,crypto,data`). Usar solo el demuxer concat daba ~10 ms de
  audio encimado en cada unión.
- **Teclado Latinoamericano:** `AltGr` = `Ctrl+Alt`, pero `AltGr+0…9` no producen caracteres
  (verificado con `ToUnicodeEx`), así que los atajos `Ctrl+Alt+dígito` no interfieren al escribir.
- **Python de la Microsoft Store:** redirige lo que se escribe en `AppData` a
  `AppData\Local\Packages\PythonSoftwareFoundation...\LocalCache`. El registro (HKCU) no se redirige,
  y la cámara funciona desde un ffmpeg lanzado por ese Python.

Prueba final (ventana de 1 min): atajo → clip en ~5 s (0.2 s de unión), ffmpeg matado a la mitad →
se reinicia en 5 s, clip que cruza la caída = 61.1 s con 0 avisos al unir y un solo cuadro dañado
(el que se escribía al matar el proceso). CPU de ffmpeg: 2.8 % del equipo, 225 MB de RAM.
