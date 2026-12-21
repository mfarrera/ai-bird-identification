import logging
import os
import time
from datetime import datetime, timezone

import cv2

from . import config as cfg

logger = logging.getLogger("EDGE")


# -----------------------------------
# FUNCIÓ: EXTRACCIÓ DEL RETALL (CROP)
# ----------------------------------

def extract_crop(frame, bbox):
    """
    Extreu la subimatge corresponent a la detecció.
    Si CROP_WIDTH/CROP_HEIGHT estan definits, redimensiona;
    en cas contrari, manté la resolució original del sensor.
    """
    try:
        x1, y1, x2, y2 = bbox
        h, w = frame.shape[:2]

        if cfg.CROP_MARGIN_RATIO > 0:
            mx = int(max(0, x2 - x1) * cfg.CROP_MARGIN_RATIO)
            my = int(max(0, y2 - y1) * cfg.CROP_MARGIN_RATIO)
            x1 -= mx
            y1 -= my
            x2 += mx
            y2 += my

        # Acotar les coordenades als límits de la imatge
        x1 = max(0, min(x1, w - 1))
        y1 = max(0, min(y1, h - 1))
        x2 = max(x1 + 1, min(x2, w))
        y2 = max(y1 + 1, min(y2, h))

        bird_crop = frame[y1:y2, x1:x2]

        if cfg.CROP_WIDTH and cfg.CROP_HEIGHT:
            bird_crop = cv2.resize(bird_crop, (cfg.CROP_WIDTH, cfg.CROP_HEIGHT))

        timestamp_file = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S_%f")
        crop_filename = f"bird_{timestamp_file}.jpg"
        crop_path = os.path.join(cfg.CROP_DIR, crop_filename)

        cv2.imwrite(crop_path, bird_crop, [cv2.IMWRITE_JPEG_QUALITY, 90])

        return crop_path, crop_filename

    except Exception as e:
        logger.error(f"Error en l'extracció del crop: {e}")
        return None, None


# -----------------------------------
# FUNCIÓ: ASSOCIACIÓ DEL BBOX OBJECTIU
# -----------------------------------

def _match_target_box(dets, target, species):
    """
    Selecciona la detecció d'aquest frame que millor continua el bbox
    objectiu: primer per IoU (solapament) i, si no n'hi ha, pel centre
    més proper dins d'un radi màxim. Així el requadre segueix l'animal.
    """
    tx1, ty1, tx2, ty2 = target
    best, best_iou = None, 0.0

    for (x1, y1, x2, y2, sp, cf) in dets:
        if sp != species:
            continue
        ix1, iy1 = max(tx1, x1), max(ty1, y1)
        ix2, iy2 = min(tx2, x2), min(ty2, y2)
        inter = max(0, ix2 - ix1) * max(0, iy2 - iy1)
        union = (tx2 - tx1) * (ty2 - ty1) + (x2 - x1) * (y2 - y1) - inter
        iou = inter / union if union > 0 else 0.0
        if iou > best_iou:
            best_iou, best = iou, [x1, y1, x2, y2]

    if best is not None:
        return best

    # Sense solapament: centre més proper dins d'un radi màxim
    tcx, tcy = (tx1 + tx2) / 2, (ty1 + ty2) / 2
    best_d = 0.2 * cfg.CLIP_RESIZE_W
    for (x1, y1, x2, y2, sp, cf) in dets:
        if sp != species:
            continue
        cx, cy = (x1 + x2) / 2, (y1 + y2) / 2
        d = ((cx - tcx) ** 2 + (cy - tcy) ** 2) ** 0.5
        if d < best_d:
            best_d, best = d, [x1, y1, x2, y2]

    return best


# -----------------------------------
# FUNCIÓ: EXTRACCIÓ DEL CLIP DE VÍDEO
# ------------------------------------

def extract_video_clip(entries, initial_bbox, species):
    """
    Genera un clip MP4 a partir del buffer (pre + post).
    - Mostreja per temps real perquè la durada sigui PRE+POST segons,
      independentment dels FPS reals de captura.
    - El bbox segueix  l'animal frame a frame associant les deteccions
      d'aquell frame (sobre còpies per no alterar el buffer compartit).
    Retorna (clip_path, clip_filename) o (None, None) si falla.
    """
    try:
        if len(entries) < 5:
            return None, None

        # Mostreig temporal: CLIP_FPS frames per segon reals
        selected = []
        next_t = entries[0][0]
        for (t, f, dets) in entries:
            if t >= next_t:
                selected.append((f, dets))
                next_t += 1.0 / cfg.CLIP_FPS

        if len(selected) < 5:
            return None, None

        timestamp_file = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S_%f")
        clip_filename = f"bird_clip_{timestamp_file}.mp4"
        clip_path = os.path.join(cfg.CLIP_DIR, clip_filename)

        h, w = selected[0][0].shape[:2]
        fourcc = cv2.VideoWriter_fourcc(*'mp4v')
        writer = cv2.VideoWriter(clip_path, fourcc, cfg.CLIP_FPS, (w, h))

        if not writer.isOpened():
            logger.error("No s'ha pogut obrir el VideoWriter per al clip.")
            return None, None

        try:
            target = list(initial_bbox)
            for f, dets in selected:
                f = f.copy()  # Còpia per no alterar el buffer compartit
                m = _match_target_box(dets, target, species)
                if m is not None:
                    target = m  # El requadre segueix l'animal
                x1, y1, x2, y2 = target
                cv2.rectangle(f, (x1, y1), (x2, y2), (0, 255, 0), 2)
                cv2.putText(f, species, (x1, max(20, y1 - 10)),
                            cv2.FONT_HERSHEY_SIMPLEX, 0.6, (0, 255, 0), 2)
                writer.write(f)
        finally:
            writer.release()

        logger.info("Clip generat: %s (%d frames, %s)", clip_filename, len(selected), species)
        return clip_path, clip_filename

    except Exception as e:
        logger.error(f"Error en l'extracció del clip: {e}")
        return None, None


# -----------------------------------
# FIL DE NETEJA DE FITXERS (IMATGES) TEMPORALS
#-----------------------------------

def cleanup_worker(stop_event):
    """Elimina periòdicament els crops que superen la data màxima."""
    logger.info("Fil de neteja de crops iniciat.")

    while not stop_event.is_set():
        try:
            now = time.time()
            max_age = cfg.MAX_CROPS_AGE_HOURS * 3600
            deleted = 0
            total_size = 0

            for filename in os.listdir(cfg.CROP_DIR):
                filepath = os.path.join(cfg.CROP_DIR, filename)
                try:
                    if os.path.isfile(filepath):
                        file_age = now - os.path.getmtime(filepath)

                        if file_age > max_age:
                            os.remove(filepath)
                            deleted += 1
                        else:
                            total_size += os.path.getsize(filepath)
                except FileNotFoundError:
                    continue
                except OSError as e:
                    logger.warning("No s'ha pogut processar el crop %s: %s", filepath, e)

            if deleted > 0:
                logger.info(
                    "Neteja completada: %d fitxers eliminats. Espai restant: %.1f MB",
                    deleted,
                    total_size / (1024 * 1024)
                )

        except Exception as e:
            logger.error(f"Error durant la neteja de crops: {e}")

        stop_event.wait(cfg.CLEANUP_INTERVAL)

    logger.info("Fil de neteja de crops finalitzat.")


# ------------------------------------------
# FIL DE NETEJA DE FITXERS (CLIPS) TEMPORALS
#-------------------------------------------

def cleanup_clips_worker(stop_event):
    """Elimina periòdicament els clips que superen la data màxima."""
    logger.info("Fil de neteja de clips iniciat.")

    while not stop_event.is_set():
        try:
            now = time.time()
            max_age = cfg.MAX_CLIPS_AGE_HOURS * 3600
            deleted = 0

            for filename in os.listdir(cfg.CLIP_DIR):
                filepath = os.path.join(cfg.CLIP_DIR, filename)
                try:
                    if os.path.isfile(filepath):
                        if now - os.path.getmtime(filepath) > max_age:
                            os.remove(filepath)
                            deleted += 1
                except FileNotFoundError:
                    continue
                except OSError as e:
                    logger.warning("No s'ha pogut processar el clip %s: %s", filepath, e)

            if deleted > 0:
                logger.info("Neteja de clips: %d fitxers eliminats.", deleted)

        except Exception as e:
            logger.error(f"Error durant la neteja de clips: {e}")

        stop_event.wait(cfg.CLEANUP_INTERVAL)

    logger.info("Fil de neteja de clips finalitzat.")

