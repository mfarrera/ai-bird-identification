import logging
import os
import queue
import time

import cv2
import requests

from . import config as cfg
from .media_io import extract_video_clip

logger = logging.getLogger("EDGE")


# -----------------------------------------
# SESSIÓ HTTP AMB CAPÇALERES D'AUTENTICACIÓ
# -----------------------------------------

def create_http_session():
    session = requests.Session()
    session.headers.update({
        "X-Camera-Id": str(cfg.CAMERA_ID),
        "X-Publish-Token": cfg.PUBLISH_TOKEN,
        "Connection": "keep-alive"
    })
    return session


#----------------------------------------
# FUNCIÓ: PREPARACIÓ DE LA CÀRREGA ÚTIL
#----------------------------------------

def prepare_payload(crop_path, crop_filename, timestamp):
    """Prepara les dades per al thread d'enviament."""
    return {
        "crop_path": crop_path,
        "crop_filename": crop_filename,
        "detected_at": timestamp
    }


# ---------------------------------------------
# FUNCIÓ: ENVIAMENT DE DETECCIONS AL BACKEND
# --------------------------------------------

def send_batch(batch, http_session):
    """
    Envia un lot de deteccions al backend mitjançant peticions
    HTTP multipart/form-data (imatge + timestamp).
    """
    if not batch:
        return 0

    success_count = 0

    for item in batch:
        crop_path = item["crop_path"]
        crop_filename = item["crop_filename"]
        detected_at = item["detected_at"]

        if not os.path.exists(crop_path):
            logger.warning(f"Fitxer local no disponible: {crop_path}")
            continue

        form_data = {"detected_at": detected_at}

        try:
            with open(crop_path, 'rb') as img_file:
                files_payload = {"file": (crop_filename, img_file, "image/jpeg")}

                response = http_session.post(
                    cfg.DETECTION_ENDPOINT,
                    data=form_data,
                    files=files_payload,
                    timeout=10
                )

            if response.ok:
                success_count += 1
            else:
                logger.warning(
                    "Error del backend HTTP %d: %s",
                    response.status_code,
                    response.text[:100]
                )

        except requests.exceptions.RequestException as e:
            logger.error(f"Error de xarxa durant l'enviament: {e}")

    if success_count > 0:
        logger.debug("Lot enviat: %d/%d deteccions acceptades", success_count, len(batch))

    return success_count


#----------------------------------------
# FUNCIÓ: PREPARACIÓ DEL PAYLOAD DE VÍDEO
#----------------------------------------

def prepare_video_payload(clip_path, clip_filename, timestamp, confidence):
    """Prepara les dades del clip per al fil d'enviament de vídeo."""
    return {
        "clip_path": clip_path,
        "clip_filename": clip_filename,
        "detected_at": timestamp,
        "confidence": confidence
    }


# ---------------------------------------------
# FUNCIÓ: ENVIAMENT DEL CLIP DE VÍDEO AL BACKEND
# --------------------------------------------

def send_video_clip(item, video_http_session):
    """
    Envia un clip de vídeo al endpoint /api/detections_video.
    Envia la confidence perquè el Cloud pugui saltar-se la fase 1
    (YOLO ja s'ha executat a l'Edge).
    """
    clip_path = item["clip_path"]
    clip_filename = item["clip_filename"]
    detected_at = item["detected_at"]
    confidence = item["confidence"]

    if not os.path.exists(clip_path):
        logger.warning(f"Clip local no disponible: {clip_path}")
        return False

    try:
        with open(clip_path, 'rb') as vid_file:
            response = video_http_session.post(
                cfg.VIDEO_ENDPOINT,
                data={
                    "detected_at": detected_at,
                    "duration": int(cfg.CLIP_PRE_SEC + cfg.CLIP_POST_SEC),
                    "confidence": confidence
                },
                files={"file": (clip_filename, vid_file, "video/mp4")},
                timeout=30
            )

        if response.ok:
            logger.info("Clip enviat correctament: %s", clip_filename)
            return True

        logger.warning(
            "Error del backend (vídeo) HTTP %d: %s",
            response.status_code,
            response.text[:100]
        )
    except requests.exceptions.RequestException as e:
        logger.error(f"Error de xarxa durant l'enviament del clip: {e}")

    return False


#---------------------------------
# FIL D'ENVIAMENT DE CLIPS DE VÍDEO
#---------------------------------

def video_sender_worker(video_queue, stop_event, video_http_session):
    """
    Consumeix la cua de clips, renderitza el MP4 i l'envia al backend.
    S'executa en un fil independent per no bloquejar la inferència.
    """
    logger.info("Fil d'enviament de clips iniciat.")

    while not stop_event.is_set():
        try:
            clip = video_queue.get(timeout=0.2)
            cp, cf = extract_video_clip(clip["entries"], clip["bbox"], clip["species"])
            if cp:
                vpayload = prepare_video_payload(cp, cf, clip["timestamp"], clip["confidence"])
                send_video_clip(vpayload, video_http_session)
        except queue.Empty:
            continue

    # Buidar la cua pendent durant l'aturada
    while not video_queue.empty():
        try:
            clip = video_queue.get_nowait()
            cp, cf = extract_video_clip(clip["entries"], clip["bbox"], clip["species"])
            if cp:
                vpayload = prepare_video_payload(cp, cf, clip["timestamp"], clip["confidence"])
                send_video_clip(vpayload, video_http_session)
        except queue.Empty:
            break

    logger.info("Fil d'enviament de clips finalitzat.")


#---------------------------------
# FIL D'ENVIAMENT DE DETECCIONS
#---------------------------------

def sender_worker(send_queue, stop_event, http_session):
    """
    Consumeix la cua de deteccions i les envia al backend en lots.
    S'executa en un fil independent per no bloquejar la inferència.
    """
    logger.info("Fil d'enviament de deteccions iniciat.")

    batch = []
    last_send = time.time()
    queue_saturated = False

    while not stop_event.is_set():
        try:
            payload = send_queue.get(timeout=0.2)
            batch.append(payload)

            if send_queue.qsize() < cfg.SEND_QUEUE_MAXSIZE * 0.5:
                queue_saturated = False

            current_time = time.time()
            if len(batch) >= cfg.BATCH_MAX_SIZE or (current_time - last_send >= cfg.BATCH_INTERVAL and batch):
                send_batch(batch, http_session)
                batch.clear()
                last_send = current_time

        except queue.Empty:
            current_time = time.time()
            if batch and (current_time - last_send >= cfg.BATCH_INTERVAL):
                send_batch(batch, http_session)
                batch.clear()
                last_send = current_time

        if send_queue.qsize() >= cfg.SEND_QUEUE_MAXSIZE * 0.9 and not queue_saturated:
            logger.error(
                "Cua d'enviament saturada (%d/%d). El backend no processa les dades amb prou rapidesa.",
                send_queue.qsize(),
                cfg.SEND_QUEUE_MAXSIZE
            )
            queue_saturated = True

    while not send_queue.empty():
        try:
            batch.append(send_queue.get_nowait())
        except queue.Empty:
            break

    if batch:
        logger.info("Enviant lot final de %d deteccions.", len(batch))
        send_batch(batch, http_session)

    logger.info("Fil d'enviament de deteccions finalitzat.")


#---------------------------------
# FIL D'ENVIAMENT DE FRAMES COMPLETS (OPCIONAL)
#---------------------------------

def frame_upload_worker(frame_queue, stop_event):
    """
    Envia frames complets en JPEG al servidor de proves (ex. :3000/upload)
    en un fil independent per no bloquejar la inferència ni MediaMTX.
    """
    logger.info("Fil d'enviament de frames iniciat cap a %s", cfg.FRAME_UPLOAD_URL)
    session = requests.Session()
    frame_count = 0

    try:
        while not stop_event.is_set():
            try:
                frame = frame_queue.get(timeout=0.2)
            except queue.Empty:
                continue

            ok, buffer = cv2.imencode(
                ".jpg", frame, [cv2.IMWRITE_JPEG_QUALITY, cfg.FRAME_UPLOAD_JPEG_QUALITY]
            )
            if not ok:
                continue

            files = {"frame": ("frame.jpg", buffer.tobytes(), "image/jpeg")}
            try:
                response = session.post(cfg.FRAME_UPLOAD_URL, files=files, timeout=5)
                if response.ok:
                    frame_count += 1
                    if frame_count % 30 == 0:
                        logger.debug("Frames enviats al servidor de proves: %d", frame_count)
                else:
                    logger.warning("Error del servidor de proves HTTP %d", response.status_code)
            except requests.exceptions.RequestException as e:
                logger.warning("Error de connexió amb el servidor de proves: %s", e)
                stop_event.wait(1.0)
    finally:
        session.close()
        logger.info("Fil d'enviament de frames finalitzat. Total: %d", frame_count)

