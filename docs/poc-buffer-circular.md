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
