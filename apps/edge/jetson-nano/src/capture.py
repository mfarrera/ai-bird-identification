import logging
import os
import shutil
import subprocess
from urllib.parse import quote

import cv2

from . import config as cfg

logger = logging.getLogger("EDGE")


# ------------------------------------
# PIPELINES DE GSTREAMER I FFMPEG
# ------------------------------------

def _build_read_pipeline():
    # CSI -> OpenCV (Jetson)
    return (
        "nvarguscamerasrc ! "
        f"video/x-raw(memory:NVMM),width={cfg.WIDTH},height={cfg.HEIGHT},framerate={cfg.FPS}/1 ! "
        "nvvidconv ! "
        "video/x-raw,format=BGRx ! "
        "videoconvert ! "
        "video/x-raw,format=BGR ! "
        "appsink drop=true sync=false"
    )


def _build_write_pipeline():
    # OpenCV -> RTSP (MediaMTX via GStreamer)
    return (
        "appsrc is-live=true do-timestamp=true ! "
        f"video/x-raw,format=BGR,width={cfg.WIDTH},height={cfg.HEIGHT},framerate={cfg.FPS}/1 ! "
        "queue max-size-buffers=2 leaky=downstream ! "
        "videoconvert ! "
        "video/x-raw,format=I420 ! "
        "x264enc tune=zerolatency speed-preset=ultrafast bitrate=500 qp-min=20 qp-max=40 key-int-max=30 ! "
        "h264parse config-interval=1 ! "
        "rtspclientsink protocols=tcp "
        f"location=rtsp://{cfg.MEDIA_SERVER}:{cfg.RTSP_PORT}/cam{cfg.CAMERA_ID} "
        f"user-id={cfg.CAMERA_ID} "
        f"user-pw={cfg.PUBLISH_TOKEN}"
    )



def _build_ffmpeg_command():
    # OpenCV (rawvideo BGR) -> RTSP (MediaMTX via ffmpeg, per a PC / RPi sense GStreamer)
    auth_part = ""
    if cfg.PUBLISH_TOKEN:
        user = quote(str(cfg.CAMERA_ID), safe="")
        pwd = quote(str(cfg.PUBLISH_TOKEN), safe="")
        auth_part = f"{user}:{pwd}@"

    rtsp_url = f"rtsp://{auth_part}{cfg.MEDIA_SERVER}:{cfg.RTSP_PORT}/cam{cfg.CAMERA_ID}"

    return [
        "ffmpeg",
        "-loglevel", "warning",
        "-y",
        "-f", "rawvideo",
        "-vcodec", "rawvideo",
        "-pix_fmt", "bgr24",
        "-s", f"{cfg.WIDTH}x{cfg.HEIGHT}",
        "-r", str(cfg.FPS),
        "-i", "-",
        "-c:v", "libx264",
        "-pix_fmt", "yuv420p",
        "-preset", "ultrafast",
        "-tune", "zerolatency",
        "-b:v", "500k",
        "-g", str(cfg.FPS),
        "-f", "rtsp",
        "-rtsp_transport", "tcp",
        rtsp_url,
    ]


class VideoIO:
    def __init__(self):
        self.cap = None
        self.out = None
        self.ffmpeg_proc = None
        self._is_file_source = False

    def is_stream_active(self):
        return self.out is not None or self.ffmpeg_proc is not None

    def open_capture(self):
        source = cfg.CAMERA_SOURCE.strip()
        source_lower = source.lower()
        self._is_file_source = False

        if source_lower == "csi":
            logger.info("Obrint connexió amb la càmera CSI...")
            self.cap = cv2.VideoCapture(_build_read_pipeline(), cv2.CAP_GSTREAMER)
            if not self.cap.isOpened():
                logger.error("No s'ha pogut obrir la càmera CSI. Comproveu la connexió física.")
                return False
            return True

        if source_lower.startswith("rtsp://"):
            os.environ.setdefault("FFREPORT", "file=/dev/null")
            os.environ.setdefault("OPENCV_FFMPEG_CAPTURE_OPTIONS", "rtsp_transport;tcp")
            safe_source = f"rtsp://***@{source.rsplit('@', 1)[1]}" if "@" in source else source
            logger.info("Obrint connexió RTSP: %s", safe_source)
            self.cap = cv2.VideoCapture(source, cv2.CAP_FFMPEG)
            self.cap.set(cv2.CAP_PROP_BUFFERSIZE, 1)
        elif source.isdigit():
            logger.info("Obrint càmera local índex %s...", source)
            self.cap = cv2.VideoCapture(int(source))
            self.cap.set(cv2.CAP_PROP_FRAME_WIDTH, cfg.WIDTH)
            self.cap.set(cv2.CAP_PROP_FRAME_HEIGHT, cfg.HEIGHT)
            self.cap.set(cv2.CAP_PROP_FPS, cfg.FPS)
        else:
            logger.info("Obrint fitxer de vídeo local: %s", source)
            self.cap = cv2.VideoCapture(source)
            self._is_file_source = True

        if self.cap is None or not self.cap.isOpened():
            logger.error("No s'ha pogut obrir la font de vídeo: %s", source)
            return False
        return True

    def open_stream_out(self):
        if not cfg.ENABLE_RTSP_OUT:
            logger.info("Streaming RTSP desactivat per configuració.")
            self.out = None
            self.ffmpeg_proc = None
            return

        logger.info("Iniciant transmissió RTSP cap a MediaMTX...")

        # 1) Intent via GStreamer (entorn Jetson)
        out = None
        try:
            out = cv2.VideoWriter(
                _build_write_pipeline(),
                cv2.CAP_GSTREAMER,
                0,
                cfg.FPS,
                (cfg.WIDTH, cfg.HEIGHT),
                True,
            )
        except Exception as e:
            logger.debug("GStreamer no disponible per a sortida RTSP: %s", e)

        if out is not None and out.isOpened():
            logger.info("Transmissió RTSP establerta correctament (GStreamer).")
            self.out = out
            return

        # 2) Fallback via ffmpeg (PC Ubuntu / Raspberry Pi sense GStreamer)
        if shutil.which("ffmpeg"):
            try:
                self.ffmpeg_proc = subprocess.Popen(
                    _build_ffmpeg_command(),
                    stdin=subprocess.PIPE,
                )
                logger.info("Transmissió RTSP iniciada via ffmpeg cap a MediaMTX.")
                return
            except Exception as e:
                logger.warning("No s'ha pogut iniciar ffmpeg per a RTSP: %s", e)
                self.ffmpeg_proc = None

        logger.warning("No s'ha pogut establir la connexió RTSP amb MediaMTX.")
        logger.warning("El sistema funcionarà sense streaming de vídeo.")
        logger.warning("Comproveu que MediaMTX estigui actiu a %s:%d", cfg.MEDIA_SERVER, cfg.RTSP_PORT)
        self.out = None

    def read(self):
        if self.cap is None or not self.cap.isOpened():
            return False, None
        ret, frame = self.cap.read()
        if not ret and self._is_file_source and getattr(cfg, "VIDEO_LOOP", False):
            self.cap.set(cv2.CAP_PROP_POS_FRAMES, 0)
            ret, frame = self.cap.read()
        return ret, frame

    def reconnect_capture(self, stop_event, delay=2.0):
        if self.cap is not None:
            self.cap.release()
            self.cap = None
        while not stop_event.is_set():
            if self.open_capture():
                logger.info("Connexió amb la font de vídeo restablerta.")
                return True
            stop_event.wait(delay)
        return False

    def write_frame(self, frame):
        if frame is None or not self.is_stream_active():
            return

        h, w = frame.shape[:2]
        if w != cfg.WIDTH or h != cfg.HEIGHT:
            frame = cv2.resize(frame, (cfg.WIDTH, cfg.HEIGHT))

        if self.out is not None:
            self.out.write(frame)
            return

        if self.ffmpeg_proc is not None and self.ffmpeg_proc.stdin is not None:
            if self.ffmpeg_proc.poll() is not None:
                logger.warning("El procés ffmpeg ha finalitzat; es desactiva el streaming RTSP.")
                self.ffmpeg_proc = None
                return
            try:
                self.ffmpeg_proc.stdin.write(frame.tobytes())
            except (BrokenPipeError, OSError) as e:
                logger.warning("Error escrivint al pipe de ffmpeg: %s", e)
                self.ffmpeg_proc = None

    def close(self):
        if self.cap is not None:
            self.cap.release()
            self.cap = None
        if self.out is not None:
            self.out.release()
            self.out = None
        if self.ffmpeg_proc is not None:
            try:
                if self.ffmpeg_proc.stdin is not None:
                    self.ffmpeg_proc.stdin.close()
                self.ffmpeg_proc.wait(timeout=3)
            except subprocess.TimeoutExpired:
                self.ffmpeg_proc.terminate()
                try:
                    self.ffmpeg_proc.wait(timeout=2)
                except subprocess.TimeoutExpired:
                    self.ffmpeg_proc.kill()
            except OSError:
                pass
            finally:
                self.ffmpeg_proc = None

