import cv2
import time
import logging
import requests
import os
import threading
import queue
import signal
import sys
from collections import deque
from datetime import datetime, timezone
from ultralytics import YOLO


# ----------------------
# CONFIGURACIÓ GENERAL (via variables d'entorn)
# ---------------------

# Model YOLO optimitzat amb TensorRT per a la Jetson Nano Orin
MODEL_PATH = os.getenv("MODEL_PATH", "/app/bestgen.pt")

# Adreça del servidor Cloud (Docker)
DOCKER_HOST = os.getenv("DOCKER_HOST", "192.168.1.144")

# Backend FastAPI
BACKEND_URL = os.getenv("BACKEND_URL", f"http://{DOCKER_HOST}:8000")
DETECTION_ENDPOINT = f"{BACKEND_URL}/api/detections_frame"

# Servidor de streaming (MediaMTX)
MEDIA_SERVER = os.getenv("MEDIA_SERVER", DOCKER_HOST)
RTSP_PORT = int(os.getenv("RTSP_PORT", "8554"))

# Credencials de la càmera registrades a la base de dades
CAMERA_ID = int(os.getenv("CAMERA_ID", "1"))
PUBLISH_TOKEN = os.getenv("PUBLISH_TOKEN", "secreto_edge_123")

# Paràmetres de captura de la càmera CSI
WIDTH = int(os.getenv("WIDTH", "1920"))
HEIGHT = int(os.getenv("HEIGHT", "1080"))
FPS = int(os.getenv("FPS", "30"))

# Emmagatzematge temporal dels retalls al dispositiu Edge
CROP_DIR = os.getenv("CROP_DIR", "/tmp/detection_crops")
CROP_WIDTH = None       #None = manté la resolució original del retall
CROP_HEIGHT = None      #None = manté la resolució original del retall
MAX_CROPS_AGE_HOURS = int(os.getenv("MAX_CROPS_AGE_HOURS", "1"))
CLEANUP_INTERVAL = int(os.getenv("CLEANUP_INTERVAL", "300"))  # Cada 5 minuts

# ---------------------
# FILTRES DE DETECCIÓ
#---------------------

MIN_CONFIDENCE = float(os.getenv("MIN_CONFIDENCE", "0.8"))
ALLOWED_SPECIES = os.getenv("ALLOWED_SPECIES", "").split(",") if os.getenv("ALLOWED_SPECIES") else []
MIN_DETECTION_INTERVAL = float(os.getenv("MIN_DETECTION_INTERVAL", "3.0"))

# Cua de comunicació entre el thread d'inferència i el d'enviament
SEND_QUEUE_MAXSIZE = int(os.getenv("SEND_QUEUE_MAXSIZE", "200"))
BATCH_INTERVAL = float(os.getenv("BATCH_INTERVAL", "0.5"))
BATCH_MAX_SIZE = int(os.getenv("BATCH_MAX_SIZE", "20"))

os.makedirs(CROP_DIR, exist_ok=True)


# --------------------
# CLIPS DE VÍDEO (5 s)
# ---------------------

# Endpoint de vídeo del Cloud
VIDEO_ENDPOINT = f"{BACKEND_URL}/api/detections_video"

# Directori temporal dels clips al dispositiu Edge
CLIP_DIR = os.getenv("CLIP_DIR", "/tmp/detection_clips")
CLIP_PRE_SEC = float(os.getenv("CLIP_PRE_SEC", "2.0"))    # Segons abans de la detecció
CLIP_POST_SEC = float(os.getenv("CLIP_POST_SEC", "3.0"))  # Segons després de la detecció
CLIP_FPS = int(os.getenv("CLIP_FPS", "15"))               # FPS del clip
CLIP_RESIZE_W = int(os.getenv("CLIP_RESIZE_W", "640"))    # Amplada del buffer
CLIP_RESIZE_H = int(os.getenv("CLIP_RESIZE_H", "480"))    # Alçada del buffer
MAX_CLIPS_AGE_HOURS = int(os.getenv("MAX_CLIPS_AGE_HOURS", "2"))

# Confiança mínima per seguir l'animal dins del clip (inferior a MIN_CONFIDENCE)
CLIP_TRACK_MIN_CONF = float(os.getenv("CLIP_TRACK_MIN_CONF", "0.3"))

# Mida del buffer circular: només el pre-buffer (+ petit marge)
FRAME_BUFFER_SIZE = int(CLIP_PRE_SEC * FPS) + 10

os.makedirs(CLIP_DIR, exist_ok=True)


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


signal.signal(signal.SIGINT, signal_handler)
signal.signal(signal.SIGTERM, signal_handler)


# -----------------------------------------
# SESSIÓ HTTP AMB CAPÇALERES D'AUTENTICACIÓ
# -----------------------------------------

http_session = requests.Session()
http_session.headers.update({
    "X-Camera-Id": str(CAMERA_ID),
    "X-Publish-Token": PUBLISH_TOKEN,
    "Connection": "keep-alive"
})

# Sessió HTTP dedicada per als clips de vídeo (evita competir amb la d'imatges)
video_http_session = requests.Session()
video_http_session.headers.update({
    "X-Camera-Id": str(CAMERA_ID),
    "X-Publish-Token": PUBLISH_TOKEN,
    "Connection": "keep-alive"
})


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

        # Acotar les coordenades als límits de la imatge
        x1 = max(0, min(x1, w - 1))
        y1 = max(0, min(y1, h - 1))
        x2 = max(x1 + 1, min(x2, w))
        y2 = max(y1 + 1, min(y2, h))

        bird_crop = frame[y1:y2, x1:x2]

        if CROP_WIDTH and CROP_HEIGHT:
            bird_crop = cv2.resize(bird_crop, (CROP_WIDTH, CROP_HEIGHT))

        timestamp_file = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S_%f")
        crop_filename = f"bird_{timestamp_file}.jpg"
        crop_path = os.path.join(CROP_DIR, crop_filename)

        cv2.imwrite(crop_path, bird_crop, [cv2.IMWRITE_JPEG_QUALITY, 90])

        return crop_path, crop_filename

    except Exception as e:
        logger.error(f"Error en l'extracció del crop: {e}")
        return None, None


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

def send_batch(batch):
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
                    DETECTION_ENDPOINT,
                    data=form_data,
                    files=files_payload,
                    timeout=10
                )

            if response.status_code == 200:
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
    best_d = 0.2 * CLIP_RESIZE_W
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
                next_t += 1.0 / CLIP_FPS

        if len(selected) < 5:
            return None, None

        timestamp_file = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S_%f")
        clip_filename = f"bird_clip_{timestamp_file}.mp4"
        clip_path = os.path.join(CLIP_DIR, clip_filename)

        h, w = selected[0][0].shape[:2]
        fourcc = cv2.VideoWriter_fourcc(*'mp4v')
        writer = cv2.VideoWriter(clip_path, fourcc, CLIP_FPS, (w, h))

        if not writer.isOpened():
            logger.error("No s'ha pogut obrir el VideoWriter per al clip.")
            return None, None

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

        writer.release()
        logger.info("Clip generat: %s (%d frames, %s)", clip_filename, len(selected), species)
        return clip_path, clip_filename

    except Exception as e:
        logger.error(f"Error en l'extracció del clip: {e}")
        return None, None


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

def send_video_clip(item):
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
                VIDEO_ENDPOINT,
                data={
                    "detected_at": detected_at,
                    "duration": int(CLIP_PRE_SEC + CLIP_POST_SEC),
                    "confidence": confidence
                },
                files={"file": (clip_filename, vid_file, "video/mp4")},
                timeout=30
            )

        if response.status_code == 200:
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

def video_sender_worker(video_queue):
    """
    Consumeix la cua de clips i els envia al backend.
    S'executa en un fil independent per no bloquejar la inferència.
    """
    logger.info("Fil d'enviament de clips iniciat.")

    while not stop_event.is_set():
        try:
            item = video_queue.get(timeout=0.2)
            send_video_clip(item)
        except queue.Empty:
            continue

    # Buidar la cua pendent durant l'aturada
    while not video_queue.empty():
        try:
            item = video_queue.get_nowait()
            send_video_clip(item)
        except queue.Empty:
            break

    logger.info("Fil d'enviament de clips finalitzat.")



# -----------------------------------
# FIL DE NETEJA DE FITXERS (IMATGES) TEMPORALS
#-----------------------------------

def cleanup_worker():
    """Elimina periòdicament els crops que superen la data màxima."""
    logger.info("Fil de neteja de crops iniciat.")

    while not stop_event.is_set():
        try:
            now = time.time()
            max_age = MAX_CROPS_AGE_HOURS * 3600
            deleted = 0
            total_size = 0

            for filename in os.listdir(CROP_DIR):
                filepath = os.path.join(CROP_DIR, filename)
                if os.path.isfile(filepath):
                    file_age = now - os.path.getmtime(filepath)
                    file_size = os.path.getsize(filepath)

                    if file_age > max_age:
                        os.remove(filepath)
                        deleted += 1
                    else:
                        total_size += file_size

            if deleted > 0:
                logger.info(
                    "Neteja completada: %d fitxers eliminats. Espai restant: %.1f MB",
                    deleted,
                    total_size / (1024 * 1024)
                )

        except Exception as e:
            logger.error(f"Error durant la neteja de crops: {e}")

        stop_event.wait(CLEANUP_INTERVAL)

    logger.info("Fil de neteja de crops finalitzat.")



# ------------------------------------------
# FIL DE NETEJA DE FITXERS (CLIPS) TEMPORALS
#----------------------------------------...

def cleanup_clips_worker():
    """Elimina periòdicament els clips que superen la data màxima."""
    logger.info("Fil de neteja de clips iniciat.")

    while not stop_event.is_set():
        try:
            now = time.time()
            max_age = MAX_CLIPS_AGE_HOURS * 3600
            deleted = 0

            for filename in os.listdir(CLIP_DIR):
                filepath = os.path.join(CLIP_DIR, filename)
                if os.path.isfile(filepath):
                    if now - os.path.getmtime(filepath) > max_age:
                        os.remove(filepath)
                        deleted += 1

            if deleted > 0:
                logger.info("Neteja de clips: %d fitxers eliminats.", deleted)

        except Exception as e:
            logger.error(f"Error durant la neteja de clips: {e}")

        stop_event.wait(CLEANUP_INTERVAL)

    logger.info("Fil de neteja de clips finalitzat.")
    
    
#---------------------------------
# FIL D'ENVIAMENT DE DETECCIONS
#---------------------------------

def sender_worker(send_queue):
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

            if send_queue.qsize() < SEND_QUEUE_MAXSIZE * 0.5:
                queue_saturated = False

            current_time = time.time()
            if len(batch) >= BATCH_MAX_SIZE or (current_time - last_send >= BATCH_INTERVAL and batch):
                send_batch(batch)
                batch.clear()
                last_send = current_time

        except queue.Empty:
            current_time = time.time()
            if batch and (current_time - last_send >= BATCH_INTERVAL):
                send_batch(batch)
                batch.clear()
                last_send = current_time

        if send_queue.qsize() >= SEND_QUEUE_MAXSIZE * 0.9 and not queue_saturated:
            logger.error(
                "Cua d'enviament saturada (%d/%d). El backend no processa les dades amb prou rapidesa.",
                send_queue.qsize(),
                SEND_QUEUE_MAXSIZE
            )
            queue_saturated = True

    if batch:
        logger.info("Enviant lot final de %d deteccions.", len(batch))
        send_batch(batch)

    logger.info("Fil d'enviament de deteccions finalitzat.")


# ------------------------------------
# CÀRREGA DEL MODEL YOLO AMB TENSORRT
# ------------------------------------

logger.info("Carregant model TensorRT des de %s...", MODEL_PATH)
model = YOLO(MODEL_PATH, task="detect")
logger.info("Model carregat i llest per a la inferència.")


# ------------------------------------
# PIPELINES DE GSTREAMER
# ------------------------------------

# CSI -> OpenCV
read_pipeline = (
    "nvarguscamerasrc ! "
    f"video/x-raw(memory:NVMM),width={WIDTH},height={HEIGHT},framerate={FPS}/1 ! "
    "nvvidconv ! "
    "video/x-raw,format=BGRx ! "
    "videoconvert ! "
    "video/x-raw,format=BGR ! "
    "appsink drop=true sync=false"
)

# OpenCV -> RTSP (MediaMTX)
write_pipeline = (
    "appsrc ! "
    f"video/x-raw,format=BGR,width={WIDTH},height={HEIGHT},framerate={FPS}/1 ! "
    "videoconvert ! "
    "video/x-raw,format=I420 ! "
    "x264enc tune=zerolatency speed-preset=ultrafast bitrate=500 qp-min=20 qp-max=40 key-int-max=30 ! "
    "h264parse config-interval=1 ! "
    "rtspclientsink "
    f"location=rtsp://{MEDIA_SERVER}:{RTSP_PORT}/cam{CAMERA_ID} "
    f"user-id={CAMERA_ID} "
    f"user-pw={PUBLISH_TOKEN}"
)

# ------------------------------------
# INICIALITZACIÓ DE LA CÀMERA I EL STREAMING
# ------------------------------------

logger.info("Obrint connexió amb la càmera CSI...")
cap = cv2.VideoCapture(read_pipeline, cv2.CAP_GSTREAMER)

if not cap.isOpened():
    logger.error("No s'ha pogut obrir la càmera CSI. Comproveu la connexió física.")
    sys.exit(1)

logger.info("Iniciant transmissió RTSP cap a MediaMTX...")
out = cv2.VideoWriter(write_pipeline, cv2.CAP_GSTREAMER, 0, FPS, (WIDTH, HEIGHT), True)

if not out.isOpened():
    logger.warning("No s'ha pogut establir la connexió RTSP amb MediaMTX.")
    logger.warning("El sistema funcionarà sense streaming de vídeo.")
    logger.warning("Comproveu que MediaMTX estigui actiu a %s:%d", MEDIA_SERVER, RTSP_PORT)
    out = None
else:
    logger.info("Transmissió RTSP establerta correctament.")


# ------------------------------------
# LLANÇAMENT DELS FILS SECUNDARIS
# ------------------------------------
# Cua i fils dedicats a les imatges
send_queue = queue.Queue(maxsize=SEND_QUEUE_MAXSIZE)

sender_thread = threading.Thread(
    target=sender_worker,
    args=(send_queue,),
    name="Sender",
    daemon=True
)

cleanup_thread = threading.Thread(
    target=cleanup_worker,
    name="Cleanup",
    daemon=True
)

sender_thread.start()
cleanup_thread.start()

# Cua i fils dedicats als clips de vídeo
video_queue = queue.Queue(maxsize=SEND_QUEUE_MAXSIZE)

video_sender_thread = threading.Thread(
    target=video_sender_worker,
    args=(video_queue,),
    name="VideoSender",
    daemon=True
)

clip_cleanup_thread = threading.Thread(
    target=cleanup_clips_worker,
    name="ClipCleanup",
    daemon=True
)

video_sender_thread.start()
clip_cleanup_thread.start()


# ------------------------------------
# BUCLE PRINCIPAL DE CAPTURA I INFERÈNCIA
# ------------------------------------

previous = time.time()
frame_id = 0
detections_processed = 0
detections_skipped = 0
inference_times = deque(maxlen=100)
last_detection_time = {}

# Buffer circular de frames reduïts per als clips (pre + post)
frame_buffer = deque(maxlen=FRAME_BUFFER_SIZE)
pending_clips = []
clips_generated = 0

crop_info = "original" if CROP_WIDTH is None else f"{CROP_WIDTH}x{CROP_HEIGHT}"

logger.info("=" * 60)
logger.info("Agent Edge per a detecció d'ocells en temps real")
logger.info("Càmera ID        : %d", CAMERA_ID)
logger.info("Resolució        : %dx%d", WIDTH, HEIGHT)
logger.info("FPS objectiu     : %d", FPS)
logger.info("Backend          : %s", BACKEND_URL)
logger.info("Servidor streaming: %s:%d", MEDIA_SERVER, RTSP_PORT)
logger.info("Confiança mínima : %.1f", MIN_CONFIDENCE)
logger.info("Espècies permeses: %s", ALLOWED_SPECIES if ALLOWED_SPECIES else "Totes")
logger.info("Cooldown per zona: %.1f s", MIN_DETECTION_INTERVAL)
logger.info("Resolució crops  : %s (JPEG 90%%)", crop_info)
logger.info("Cua màxima       : %d deteccions", SEND_QUEUE_MAXSIZE)
logger.info("Mida del lot     : %d deteccions", BATCH_MAX_SIZE)
logger.info("Streaming RTSP   : %s", "ACTIU" if out is not None else "DESACTIVAT")
logger.info("=" * 60)
logger.info("Clips de vídeo   : %ds (%.1fs pre + %.1fs post) a %dx%d",
            int(CLIP_PRE_SEC + CLIP_POST_SEC), CLIP_PRE_SEC, CLIP_POST_SEC,
            CLIP_RESIZE_W, CLIP_RESIZE_H)

try:
    while not stop_event.is_set():

        # -------- Captura del frame --------
        ret, frame = cap.read()
        if not ret:
            logger.warning("No s'ha rebut cap frame de la càmera.")
            time.sleep(0.01)
            continue

        # -------- Inferència YOLO --------
        start = time.time()
        results = model.predict(frame, verbose=False)
        inference = (time.time() - start) * 1000
        inference_times.append(inference)

        # -------- Buffer de frames per als clips (amb deteccions) --------
        small_frame = cv2.resize(frame, (CLIP_RESIZE_W, CLIP_RESIZE_H))
        sx = CLIP_RESIZE_W / WIDTH
        sy = CLIP_RESIZE_H / HEIGHT
        small_detections = []
        for box in results[0].boxes:
            cf = float(box.conf[0])
            if cf >= CLIP_TRACK_MIN_CONF:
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
            if confidence < MIN_CONFIDENCE:
                detections_skipped += 1
                continue

            # Filtrar per espècie (si n'hi ha llista)
            if ALLOWED_SPECIES and species not in ALLOWED_SPECIES:
                detections_skipped += 1
                continue

            # Evitar deteccions repetides en la mateixa zona
            bbox_key = f"{x1 // 100}_{y1 // 100}"
            current_time = time.time()
            if bbox_key in last_detection_time:
                if current_time - last_detection_time[bbox_key] < MIN_DETECTION_INTERVAL:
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
            pre_entries = [e for e in frame_buffer if e[0] >= t_det - CLIP_PRE_SEC]
            small_bbox = [int(x1 * sx), int(y1 * sy), int(x2 * sx), int(y2 * sy)]

            pending_clips.append({
                "entries": pre_entries,
                "bbox": small_bbox,
                "species": species,
                "confidence": confidence,
                "end_time": t_det + CLIP_POST_SEC,
                "timestamp": timestamp
            })

        # Neteja periòdica del diccionari de duplicats
        if frame_id % 300 == 0:
            cutoff = time.time() - 10
            last_detection_time = {
                k: v for k, v in last_detection_time.items() if v > cutoff
            }

        # -------- Tancar i generar clips pendents (post-buffer) --------
        now_clip = time.time()
        still_pending = []
        for clip in pending_clips:
            if now_clip < clip["end_time"]:
                clip["entries"].append((now_clip, small_frame, small_detections))
                still_pending.append(clip)
            else:
                cp, cf = extract_video_clip(clip["entries"], clip["bbox"], clip["species"])
                if cp:
                    vpayload = prepare_video_payload(cp, cf, clip["timestamp"], clip["confidence"])
                    try:
                        video_queue.put_nowait(vpayload)
                        clips_generated += 1
                    except queue.Full:
                        logger.warning("Cua de clips plena. Es descarta el clip.")
        pending_clips = still_pending

        # -------- Renderitzat del frame anotat --------
        annotated = results[0].plot()

        now = time.time()
        fps = 1 / (now - previous)
        previous = now

        avg_inference = sum(inference_times) / len(inference_times) if inference_times else 0

        cv2.putText(annotated, f"FPS: {fps:.1f}", (20, 40),
                    cv2.FONT_HERSHEY_SIMPLEX, 1, (0, 255, 0), 2)
        cv2.putText(annotated, f"Inferencia: {inference:.1f} ms", (20, 80),
                    cv2.FONT_HERSHEY_SIMPLEX, 1, (255, 255, 0), 2)
        cv2.putText(annotated, f"Mitjana: {avg_inference:.1f} ms", (20, 120),
                    cv2.FONT_HERSHEY_SIMPLEX, 1, (255, 100, 100), 2)
        cv2.putText(annotated, f"Cua: {send_queue.qsize()}/{SEND_QUEUE_MAXSIZE}", (20, 160),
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
        if out is not None:
            out.write(annotated)

except KeyboardInterrupt:
    logger.info("Interrupció d'usuari rebuda. Iniciant tancament...")

finally:
    logger.info("Alliberant recursos del sistema...")

    stop_event.set()
    cap.release()
    if out is not None:
        out.release()
    http_session.close()
    video_http_session.close()

    sender_thread.join(timeout=5)
    cleanup_thread.join(timeout=5)
    video_sender_thread.join(timeout=5)
    clip_cleanup_thread.join(timeout=5)

    logger.info(
        "Sistema aturat. Resum: %d deteccions processades, %d descartades.",
        detections_processed, detections_skipped
    )
