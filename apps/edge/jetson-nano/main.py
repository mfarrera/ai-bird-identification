import logging
import os
import queue
import signal
import sys
import threading
import time
from collections import deque
from datetime import datetime, timezone

os.environ.setdefault("FFREPORT", "file=/dev/null")

import cv2
from ultralytics import YOLO

from src import config as cfg
from src.capture import VideoIO
from src.media_io import cleanup_clips_worker, cleanup_worker, extract_crop
from src.sender import (
    create_http_session,
    frame_upload_worker,
    prepare_payload,
    sender_worker,
    video_sender_worker,
)


# -----------------------------
# CONFIGURACIÓ DEL LOGGING
# ------------------------------

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s - [%(threadName)s] - %(levelname)s - %(message)s"
)
logger = logging.getLogger("EDGE")

#------------------------------
# GESTOR DE PARADA CONTROLADA
# ------------------------------

stop_event = threading.Event()


def signal_handler(sig, frame):
    """Gestiona la parada del sistema amb Ctrl+C."""
    logger.info("Senyal de parada rebuda. Iniciant tancament controlat...")
    stop_event.set()


def main():
    signal.signal(signal.SIGINT, signal_handler)
    signal.signal(signal.SIGTERM, signal_handler)

    http_session = create_http_session()
    video_http_session = create_http_session()

    # ------------------------------------
    # CÀRREGA DEL MODEL YOLO
    # ------------------------------------

    logger.info("Carregant model YOLO des de %s...", cfg.MODEL_PATH)
    model = YOLO(cfg.MODEL_PATH, task="detect")
    logger.info("Model carregat i llest per a la inferència.")

    # ------------------------------------
    # INICIALITZACIÓ DE LA CÀMERA I EL STREAMING
    # ------------------------------------

    video_io = VideoIO()
    if not video_io.open_capture():
        http_session.close()
        video_http_session.close()
        sys.exit(1)

    video_io.open_stream_out()

    # ------------------------------------
    # LLANÇAMENT DELS FILS SECUNDARIS
    # ------------------------------------
    # Cua i fils dedicats a les imatges
    send_queue = queue.Queue(maxsize=cfg.SEND_QUEUE_MAXSIZE)

    sender_thread = threading.Thread(
        target=sender_worker,
        args=(send_queue, stop_event, http_session),
        name="Sender",
        daemon=True
    )

    cleanup_thread = threading.Thread(
        target=cleanup_worker,
        args=(stop_event,),
        name="Cleanup",
        daemon=True
    )

    sender_thread.start()
    cleanup_thread.start()

    # Cua i fils dedicats als clips de vídeo
    video_queue = queue.Queue(maxsize=cfg.VIDEO_QUEUE_MAXSIZE)

    video_sender_thread = threading.Thread(
        target=video_sender_worker,
        args=(video_queue, stop_event, video_http_session),
        name="VideoSender",
        daemon=True
    )

    clip_cleanup_thread = threading.Thread(
        target=cleanup_clips_worker,
        args=(stop_event,),
        name="ClipCleanup",
        daemon=True
    )

    video_sender_thread.start()
    clip_cleanup_thread.start()

    # Cua i fil opcional per enviar frames complets (guia de la professora)
    frame_upload_queue = None
    frame_upload_thread = None
    last_frame_upload = 0.0
    if cfg.FRAME_UPLOAD_ENABLED:
        frame_upload_queue = queue.Queue(maxsize=1)
        frame_upload_thread = threading.Thread(
            target=frame_upload_worker,
            args=(frame_upload_queue, stop_event),
            name="FrameUploader",
            daemon=True
        )
        frame_upload_thread.start()

    # ------------------------------------
    # BUCLE PRINCIPAL DE CAPTURA I INFERÈNCIA
    # ------------------------------------

    previous = time.time()
    frame_id = 0
    detections_processed = 0
    detections_skipped = 0
    inference_times = deque(maxlen=100)
    last_detection_time = {}
    consecutive_read_errors = 0

    # Buffer circular de frames reduïts per als clips (pre + post)
    frame_buffer = deque(maxlen=cfg.FRAME_BUFFER_SIZE)
    pending_clips = []
    clips_generated = 0

    source_lower = cfg.CAMERA_SOURCE.strip().lower()
    is_live_source = (
        source_lower == "csi"
        or source_lower.startswith("rtsp://")
        or source_lower.isdigit()
    )

    crop_info = "original" if cfg.CROP_WIDTH is None else f"{cfg.CROP_WIDTH}x{cfg.CROP_HEIGHT}"

    logger.info("=" * 60)
    logger.info("Agent Edge per a detecció d'ocells en temps real")
    logger.info("Càmera ID        : %d", cfg.CAMERA_ID)
    logger.info("Resolució        : %dx%d", cfg.WIDTH, cfg.HEIGHT)
    logger.info("FPS objectiu     : %d", cfg.FPS)
    logger.info("Backend          : %s", cfg.BACKEND_URL)
    logger.info("Servidor streaming: %s:%d", cfg.MEDIA_SERVER, cfg.RTSP_PORT)
    logger.info("Confiança mínima : %.1f", cfg.MIN_CONFIDENCE)
    logger.info("Espècies permeses: %s", cfg.ALLOWED_SPECIES if cfg.ALLOWED_SPECIES else "Totes")
    logger.info("Cooldown per zona: %.1f s", cfg.MIN_DETECTION_INTERVAL)
    logger.info("Resolució crops  : %s (JPEG 90%%)", crop_info)
    logger.info("Cua màxima       : %d deteccions", cfg.SEND_QUEUE_MAXSIZE)
    logger.info("Mida del lot     : %d deteccions", cfg.BATCH_MAX_SIZE)
    logger.info("Streaming RTSP   : %s", "ACTIU" if video_io.is_stream_active() else "DESACTIVAT")
    logger.info("=" * 60)
    logger.info("Clips de vídeo   : %ds (%.1fs pre + %.1fs post) a %dx%d",
                int(cfg.CLIP_PRE_SEC + cfg.CLIP_POST_SEC), cfg.CLIP_PRE_SEC, cfg.CLIP_POST_SEC,
                cfg.CLIP_RESIZE_W, cfg.CLIP_RESIZE_H)

    try:
        while not stop_event.is_set():

            # -------- Captura del frame --------
            ret, frame = video_io.read()
            if not ret:
                consecutive_read_errors += 1
                if not is_live_source:
                    logger.info("Final del fitxer de vídeo assolit.")
                    break
                logger.warning("No s'ha rebut cap frame de la càmera.")
                if source_lower.startswith("rtsp://") and consecutive_read_errors >= 10:
                    if not video_io.reconnect_capture(stop_event):
                        break
                    consecutive_read_errors = 0
                else:
                    time.sleep(0.01)
                continue

            consecutive_read_errors = 0
            frame_h, frame_w = frame.shape[:2]

            # Enviament opcional del frame complet (sense bloquejar la inferència)
            if frame_upload_queue is not None:
                now_upload = time.time()
                if now_upload - last_frame_upload >= cfg.FRAME_UPLOAD_DELAY:
                    last_frame_upload = now_upload
                    if frame_upload_queue.full():
                        try:
                            frame_upload_queue.get_nowait()
                        except queue.Empty:
                            pass
                    try:
                        frame_upload_queue.put_nowait(frame.copy())
                    except queue.Full:
                        pass

            # -------- Inferència YOLO --------
            start = time.time()
            results = model.predict(frame, verbose=False)
            inference = (time.time() - start) * 1000
            inference_times.append(inference)

            # -------- Buffer de frames per als clips (amb deteccions) --------
            small_frame = cv2.resize(
                frame,
                (cfg.CLIP_RESIZE_W, cfg.CLIP_RESIZE_H),
                interpolation=cv2.INTER_NEAREST
            )
            sx = cfg.CLIP_RESIZE_W / frame_w
            sy = cfg.CLIP_RESIZE_H / frame_h
            small_detections = []
            for box in results[0].boxes:
                cf = float(box.conf[0])
                if cf >= cfg.CLIP_TRACK_MIN_CONF:
                    bx1, by1, bx2, by2 = map(int, box.xyxy[0])
                    small_detections.append((
                        int(bx1 * sx), int(by1 * sy), int(bx2 * sx), int(by2 * sy),
                        model.names[int(box.cls[0])], cf
                    ))
            frame_buffer.append((time.time(), small_frame, small_detections))

            # -------- Processament de les deteccions --------
            frame_id += 1
            timestamp = datetime.now(timezone.utc).isoformat()

            for box in results[0].boxes:
                class_id = int(box.cls[0])
                species = model.names[class_id]
                confidence = float(box.conf[0])
                x1, y1, x2, y2 = map(int, box.xyxy[0])

                # Filtrar per confiança
                if confidence < cfg.MIN_CONFIDENCE:
                    detections_skipped += 1
                    continue

                # Filtrar per espècie (si n'hi ha llista)
                if cfg.ALLOWED_SPECIES and species not in cfg.ALLOWED_SPECIES:
                    detections_skipped += 1
                    continue

                # Evitar deteccions repetides en la mateixa zona
                bbox_key = f"{x1 // 100}_{y1 // 100}"
                current_time = time.time()
                if bbox_key in last_detection_time:
                    if current_time - last_detection_time[bbox_key] < cfg.MIN_DETECTION_INTERVAL:
                        detections_skipped += 1
                        continue
                last_detection_time[bbox_key] = current_time

                # Extreure i enviar el retall
                crop_path, crop_filename = extract_crop(frame, [x1, y1, x2, y2])
                if crop_path is None:
                    continue

                payload = prepare_payload(crop_path, crop_filename, timestamp)

                try:
                    send_queue.put_nowait(payload)
                    detections_processed += 1
                except queue.Full:
                    logger.error("Cua plena. Es descarta la detecció de %s.", species)
                    detections_skipped += 1

                # -------- Disparar clip de vídeo (pre-buffer per temps) --------
                t_det = time.time()
                pre_entries = [e for e in frame_buffer if e[0] >= t_det - cfg.CLIP_PRE_SEC]
                small_bbox = [int(x1 * sx), int(y1 * sy), int(x2 * sx), int(y2 * sy)]

                pending_clips.append({
                    "entries": pre_entries,
                    "bbox": small_bbox,
                    "species": species,
                    "confidence": confidence,
                    "end_time": t_det + cfg.CLIP_POST_SEC,
                    "timestamp": timestamp
                })

            # Neteja periòdica del diccionari de duplicats
            if frame_id % 300 == 0:
                cutoff = time.time() - 10
                last_detection_time = {
                    k: v for k, v in last_detection_time.items() if v > cutoff
                }

            # -------- Tancar i encuar clips pendents (post-buffer) --------
            now_clip = time.time()
            still_pending = []
            for clip in pending_clips:
                if now_clip < clip["end_time"]:
                    if not clip["entries"] or clip["entries"][-1][1] is not small_frame:
                        clip["entries"].append((now_clip, small_frame, small_detections))
                    still_pending.append(clip)
                else:
                    try:
                        video_queue.put_nowait(clip)
                        clips_generated += 1
                    except queue.Full:
                        logger.warning("Cua de clips plena. Es descarta el clip.")
            pending_clips = still_pending

            # -------- Renderitzat del frame anotat --------
            annotated = results[0].plot()

            now = time.time()
            fps = 1 / max(now - previous, 1e-6)
            previous = now

            avg_inference = sum(inference_times) / len(inference_times) if inference_times else 0

            cv2.putText(annotated, f"FPS: {fps:.1f}", (20, 40),
                        cv2.FONT_HERSHEY_SIMPLEX, 1, (0, 255, 0), 2)
            cv2.putText(annotated, f"Inferencia: {inference:.1f} ms", (20, 80),
                        cv2.FONT_HERSHEY_SIMPLEX, 1, (255, 255, 0), 2)
            cv2.putText(annotated, f"Mitjana: {avg_inference:.1f} ms", (20, 120),
                        cv2.FONT_HERSHEY_SIMPLEX, 1, (255, 100, 100), 2)
            cv2.putText(annotated, f"Cua: {send_queue.qsize()}/{cfg.SEND_QUEUE_MAXSIZE}", (20, 160),
                        cv2.FONT_HERSHEY_SIMPLEX, 0.7, (255, 255, 0), 2)

            # Informe periòdic de rendiment
            if frame_id % 150 == 0:
                logger.info(
                    "Metrica: Frames=%d | FPS=%.1f | Inferencia=%.1f ms | Cua=%d | Processades=%d | Saltades=%d",
                    frame_id, fps, avg_inference, send_queue.qsize(),
                    detections_processed, detections_skipped
                )
                logger.info("Clips generats: %d | Pendents: %d | Cua vídeo: %d",
                            clips_generated, len(pending_clips), video_queue.qsize())

            # -------- Publicació del frame al servidor de streaming --------
            video_io.write_frame(annotated)

    except KeyboardInterrupt:
        logger.info("Interrupció d'usuari rebuda. Iniciant tancament...")

    finally:
        logger.info("Alliberant recursos del sistema...")

        stop_event.set()
        video_io.close()

        sender_thread.join(timeout=5)
        cleanup_thread.join(timeout=5)
        video_sender_thread.join(timeout=5)
        clip_cleanup_thread.join(timeout=5)
        if frame_upload_thread is not None:
            frame_upload_thread.join(timeout=5)

        if not sender_thread.is_alive():
            http_session.close()
        else:
            logger.warning("Sender encara actiu; no es tanca http_session abruptament.")

        if not video_sender_thread.is_alive():
            video_http_session.close()
        else:
            logger.warning("VideoSender encara actiu; no es tanca video_http_session abruptament.")

        logger.info(
            "Sistema aturat. Resum: %d deteccions processades, %d descartades.",
            detections_processed, detections_skipped
        )


if __name__ == "__main__":
    main()

