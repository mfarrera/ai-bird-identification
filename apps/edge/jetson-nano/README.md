# Mòdul Edge: Node Modular (Jetson Orin Nano i Simulació) - Detecció i Streaming en Temps Real

Aquest mòdul implementa el component *Edge Computing* del sistema distribuït de monitoratge i detecció d'avifauna en temps real. Suporta dos entorns d'execució amb el mateix codi modular:

- **Producció (`detector`):** **NVIDIA Jetson Orin Nano** amb càmera CSI (Sony IMX219), inferència TensorRT (`.engine`) i pipeline GStreamer.
- **Simulació / Desenvolupament (`detector-sim`):** **Ubuntu PC / Raspberry Pi** amb model PyTorch (`.pt`), sortida via `ffmpeg` i entrada flexible (RTSP/Larix Broadcaster, webcam USB o vídeo `.mp4`).

La seva responsabilitat comprèn l'adquisició de vídeo, la inferència neuronal, la retransmissió de vídeo anotat per RTSP i la tramesa asíncrona de retalls (*crops*), clips de vídeo i metadades cap al servidor Cloud.

---

## 1. Arquitectura del Flux de Dades

El mòdul utilitza un patró concurrent productor-consumidor per desacoblar la captura i la inferència respecte a les operacions d'E/S i la latència de xarxa:

```text
┌─────────────────────────────────────────────────────────────────────────┐
│                    Node Edge (Jetson / detector-sim)                    │
│                                                                         │
│   ┌───────────────────────────┐                                         │
│   │ Font de vídeo             │                                         │
│   │ CSI / RTSP (Larix) / MP4  │                                         │
│   └────────────┬──────────────┘                                         │
│                │ GStreamer (NVMM) / OpenCV (cv2.VideoCapture)           │
│                ▼                                                        │
│   ┌───────────────────────────┐     Inferència YOLO                     │
│   │ main.py + src/capture.py  │──── TensorRT / PyTorch ──▶ Deteccions   │
│   └─────┬──────────┬──────────┴──────────────────┬──────────────────────┘
│         │          │                             │                      │
│         │ Stream   │ Retalls (JPEG 90%)          │ Clips (.mp4)         │
│         │ anotat   │ + Cua de lots               │ buffer pre/post      │
│         ▼          ▼                             ▼                      │
│   ┌───────────┐  ┌─────────────────┐     ┌─────────────────┐            │
│   │ RTSP Out  │  │ src/sender.py   │     │ src/media_io.py │            │
│   │(TCP/H.264)│  │ (Thread-Safe)   │     │ (Neteja /tmp)   │            │
│   └─────┬─────┘  └────────┬────────┘     └────────┬────────┘            │
└─────────┼─────────────────┼───────────────────────┼─────────────────────┘
          │ RTSP (:8554)    │ HTTP Multipart (:8000)│ FS Local (/tmp)
          ▼                 ▼                       ▼
   ┌─────────────┐   ┌──────────────┐        ┌──────────────┐
   │  MediaMTX   │   │   Backend    │        │  Purgat aut. │
   │ (Streaming) │   │  (FastAPI)   │        │ (crops/clips)│
   └──────┬──────┘   └──────┬───────┘        └──────────────┘
          │ HLS (:8888)     │ S3 API
          ▼                 ▼
    Visualització     Base de Dades
      Frontend      (MinIO / RustFS + PostgreSQL)
```

---

## 2. Estructura del Mòdul

```text
apps/edge/jetson-nano/
├── config/
│   ├── entorn.env                # Configuració activa local (no versionada)
│   └── entorn.env.example        # Plantilla de configuració base
├── dades/
│   ├── retalls/                  # Retalls temporals locals (crops)
│   └── clips/                    # Clips de vídeo temporals
├── models/
│   ├── bestgen.pt                # Pesos PyTorch (entorn detector-sim / CPU)
│   └── bestgen.engine            # Motor TensorRT FP16 (només Jetson)
├── src/
│   ├── __init__.py
│   ├── config.py                 # Lectura de variables d'entorn
│   ├── capture.py                # Captura (CSI/RTSP/webcam/MP4) i sortida RTSP
│   ├── media_io.py               # Retalls, clips pre/post i neteja temporal
│   └── sender.py                 # Enviament asíncron per lots al backend
├── main.py                       # Punt d'entrada modular
├── edge_jetson.py                # Versió monolítica antiga (referència/respatller)
├── Dockerfile                    # Imatge Jetson (TensorRT / GStreamer)
├── Dockerfile.sim                # Imatge simulació (Python 3.11 + PyTorch/ffmpeg)
├── docker-compose.yml            # Serveis detector i detector-sim (--profile sim)
├── docker-compose.webcam.yml     # Override opcional per passar /dev/video0
├── requirements-sim.txt          # Dependències de l'entorn de simulació
└── README.md                     # Documentació tècnica del mòdul
```

---

## 3. Configuració (`config/entorn.env`)

Tots els paràmetres es configuren mitjançant variables d'entorn:

```ini
# --- Xarxa i Serveis Cloud ---
# En local (Ubuntu amb network_mode: host): 127.0.0.1
# Des de la Jetson cap al servidor: IP LAN del servidor (ex: 192.168.8.116)
DOCKER_HOST=127.0.0.1
BACKEND_URL=[http://127.0.0.1:8000](http://127.0.0.1:8000)
MEDIA_SERVER=127.0.0.1
RTSP_PORT=8554

# --- Identificació i Seguretat ---
CAMERA_ID=1
PUBLISH_TOKEN=canvia_aquest_token

# --- Model ---
# Jetson: /app/bestgen.engine  |  Ubuntu/CPU: /app/models/bestgen.pt
MODEL_PATH=/app/models/bestgen.pt

# --- Font de vídeo i streaming ---
# opcions: csi | rtsp://... | 0 (webcam) | /app/dades/prova_ocells.mp4
CAMERA_SOURCE=rtsp://127.0.0.1:8554/larix
VIDEO_LOOP=false
ENABLE_RTSP_OUT=true

# --- Resolució i FPS ---
WIDTH=1280
HEIGHT=720
FPS=30

# --- Filtres de Decisió ---
MIN_CONFIDENCE=0.8
MIN_DETECTION_INTERVAL=3.0
# ALLOWED_SPECIES=petirrojo,gorrion

# --- Gestió Local d'Evidències (Crops) ---
CROP_DIR=/tmp/detection_crops
CROP_MARGIN_RATIO=0.0
MAX_CROPS_AGE_HOURS=1
CLEANUP_INTERVAL=300

# --- Cua d'Enviament ---
SEND_QUEUE_MAXSIZE=200
BATCH_INTERVAL=0.5
BATCH_MAX_SIZE=20

# --- Clips de Vídeo ---
CLIP_DIR=/tmp/detection_clips
CLIP_PRE_SEC=2.0
CLIP_POST_SEC=3.0
CLIP_FPS=15
CLIP_RESIZE_W=640
CLIP_RESIZE_H=480
MAX_CLIPS_AGE_HOURS=2
CLIP_TRACK_MIN_CONF=0.3
VIDEO_QUEUE_MAXSIZE=10

# --- Enviament opcional de frames complets JPEG ---
FRAME_UPLOAD_ENABLED=false
FRAME_UPLOAD_URL=[http://127.0.0.1:3000/upload](http://127.0.0.1:3000/upload)
FRAME_UPLOAD_DELAY=0.033
FRAME_UPLOAD_JPEG_QUALITY=80
```

---

## 4. Desplegament i Execució

### 4.1. Mode Producció — Jetson Orin Nano (`detector`)

**Requisits:**
- **NVIDIA JetPack:** 6.x (L4T r36.x o superior).
- **Docker & Runtime:** `nvidia-container-toolkit` configurat amb el runtime predeterminat.

```bash
sudo nvidia-ctk runtime configure --runtime=docker
sudo systemctl restart docker
```

**Arrencada:**
```bash
cp config/entorn.env.example config/entorn.env
# Ajustar DOCKER_HOST, BACKEND_URL, MEDIA_SERVER, CAMERA_SOURCE=csi i MODEL_PATH=/app/bestgen.engine

docker compose build detector
docker compose up -d detector
docker compose logs -t -f detector
```

### 4.2. Mode Simulació — Ubuntu PC / Raspberry Pi (`detector-sim`)

**Preparació:**
1. Assegura't de tenir el model `models/bestgen.pt` i les carpetes `dades/retalls` i `dades/clips`.
2. Ajusta `config/entorn.env` amb `MODEL_PATH=/app/models/bestgen.pt` i la font (`CAMERA_SOURCE`).

**Prova amb Larix Broadcaster (mòbil → MediaMTX → `detector-sim`):**
Per evitar bucles, Larix ha de publicar en una ruta diferent de la de sortida (`/cam1`):
- **MediaMTX (`apps/mediaserver/mediamtx.yml`):** afegeix temporalment una excepció `authHTTPExclude` per a `larix` (o utilitza una segona càmera autenticada `/cam2`).
  ```yaml
  authHTTPExclude:
    - action: publish
      path: larix
    - action: read
      path: larix
  ```
- **Larix Broadcaster (mòbil a la mateixa Wi-Fi):**
  - URL: `rtsp://<IP_UBUNTU>:8554/larix`
  - Mode: `Video only`
- **Comprovar entrada a MediaMTX abans d'arrencar `detector-sim`:**
  ```bash
  docker compose logs -t -f mediaserver
  ```
- **Arrencar `detector-sim`:**
  ```bash
  cd apps/edge/jetson-nano
  docker compose --profile sim build detector-sim
  docker compose --profile sim up detector-sim
  ```

*(Per a webcam USB, afegeix `-f docker-compose.yml -f docker-compose.webcam.yml` a la comanda de Compose i defineix `CAMERA_SOURCE=0`.)*

---

## 5. Decisions Tècniques de Disseny

- **Memòria de Zero-Còpia (Jetson):** `nvarguscamerasrc` connecta l'ISP directament amb la memòria NVMM (`video/x-raw(memory:NVMM)`) i `nvvidconv` fa la conversió de color per maquinari.
- **RTSP forçat a TCP (`protocols=tcp`):** Les versions recents de MediaMTX (`v1.19+`) usen `rtspTransports: [tcp]` i `hlsAllowOrigins`. El pipeline GStreamer de la Jetson força `protocols=tcp` a `rtspclientsink` (amb `is-live=true do-timestamp=true` i cua `leaky=downstream`) per evitar desconnexions `EOF` durant la negociació inicial.
- **Codificació i Control de GOP per a HLS:** `x264enc` amb `key-int-max=30` força un *I-frame* cada segon a 30 FPS per estabilitzar la segmentació HLS a MediaMTX.
- **Estratègia Asimètrica de Qualitat:**
  - **Streaming continu:** baix bitrate (500 kbps) i baixa latència (`zerolatency`).
  - **Evidències (*crops* i clips):** retalls JPEG al 90 % en resolució nativa i clips pre/post esdeveniment redimensionats per conservar detall sense saturar la xarxa.
- **Aïllament de Fallades:** `src/sender.py` agrupa les deteccions en lots en un fil independent; si el backend o la xarxa cauen temporalment, la cua absorbeix les mostres sense bloquejar la captura.

---

## 6. Verificació i Diagnòstic

- **Obtenir la IP local de cada màquina** (ignora `172.17/18.x` de Docker o `192.168.55.x` USB):
  ```bash
  hostname -I
  ```
- **Comprovar connectivitat RTSP (`:8554`):**
  ```bash
  nc -zv <IP_CLOUD> 8554
  ```
- **Comprovar logs de MediaMTX (servidor):**
  ```bash
  docker compose logs -t -f mediaserver
  ```
- **Visualització del flux en directe:**
  - RTSP: `vlc rtsp://<IP_CLOUD>:8554/cam1` (o `ffplay -rtsp_transport tcp rtsp://127.0.0.1:8554/larix` per comprovar Larix).
  - HLS (navegador): `http://<IP_CLOUD>:8888/cam1/`
- **Inspecció de deteccions al magatzem d'objectes (RustFS / MinIO):**
  - Accedir a la consola web del servei d'emmagatzematge configurat al backend i revisar el bucket `detections`.
