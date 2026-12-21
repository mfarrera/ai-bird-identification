import os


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
ALLOWED_SPECIES = [s.strip() for s in os.getenv("ALLOWED_SPECIES", "").split(",") if s.strip()]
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


# --------------------
# OPCIONS DE PORTABILITAT (retrocompatibles per defecte)
# ---------------------

# "csi" = càmera Jetson, "rtsp://..." = càmera IP/Larix, "0" = webcam, o ruta a fitxer local
CAMERA_SOURCE = os.getenv("CAMERA_SOURCE", "csi")

VIDEO_QUEUE_MAXSIZE = int(os.getenv("VIDEO_QUEUE_MAXSIZE", "10"))
VIDEO_LOOP = os.getenv("VIDEO_LOOP", "false").lower() == "true"


ENABLE_RTSP_OUT = os.getenv("ENABLE_RTSP_OUT", "true").lower() == "true"
CROP_MARGIN_RATIO = float(os.getenv("CROP_MARGIN_RATIO", "0.0"))

# Enviament opcional de frames complets en JPEG
FRAME_UPLOAD_ENABLED = os.getenv("FRAME_UPLOAD_ENABLED", "false").lower() == "true"
FRAME_UPLOAD_URL = os.getenv("FRAME_UPLOAD_URL", "http://127.0.0.1:3000/upload")
FRAME_UPLOAD_DELAY = float(os.getenv("FRAME_UPLOAD_DELAY", "0.033"))
FRAME_UPLOAD_JPEG_QUALITY = int(os.getenv("FRAME_UPLOAD_JPEG_QUALITY", "80"))

