"""
main_controller.py
Primary orchestrator for SCTE-35 insertion, integrating video extraction and image matching.
"""

import argparse
import json
import logging
import os
import queue
import signal
import sys
import threading
import time
from datetime import timedelta
from pathlib import Path

import cv2
import numpy as np

from image_matcher import ImageMatcher
from scte35_injector import SCTE35Injector

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s.%(msecs)03d [%(levelname)s] %(name)s: %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
    handlers=[
        logging.StreamHandler(sys.stdout),
        logging.FileHandler("controller.log", encoding="utf-8"),
    ],
)
logger = logging.getLogger("Controller")

IMAGE_EXTENSIONS = {".jpg", ".jpeg", ".png", ".bmp"}
DEFAULT_DURATION = 60


def _parse_args() -> argparse.Namespace:
    p = argparse.ArgumentParser(description="SCTE-35 Controller")

    p.add_argument("--input-ip", required=True)
    p.add_argument("--input-port", required=True, type=int)
    p.add_argument("--local-ip", default="0.0.0.0")
    p.add_argument("--output-ip", required=True)
    p.add_argument("--output-port", required=True, type=int)
    p.add_argument("--frame-fifo", default=None)
    p.add_argument("--frame-width", default=640, type=int)
    p.add_argument("--frame-height", default=0, type=int)
    p.add_argument("--spool-dir", required=True)
    p.add_argument("--scte35-pid", default=3000, type=lambda x: int(x, 0))
    p.add_argument("--ref-folder", default="images")
    p.add_argument("--default-duration", default=DEFAULT_DURATION, type=int)
    p.add_argument("--skip-frames", default=4, type=int)
    p.add_argument("--processing-width", default=640, type=int)
    p.add_argument("--cooldown", default=0, type=int)

    return p.parse_args()


def _load_image_configs(ref_folder: str, default_duration: int) -> list[dict]:
    folder = Path(ref_folder)
    if not folder.is_dir():
        raise FileNotFoundError(f"Reference directory missing: {folder}")

    duration_map: dict[str, int] = {}
    df_path = folder / "durations.json"
    
    if df_path.exists():
        with df_path.open(encoding="utf-8") as f:
            raw_data = json.load(f)
        duration_map = {k: int(v) for k, v in raw_data.items()}

    configs = []
    for path in sorted(folder.iterdir()):
        if path.suffix.lower() not in IMAGE_EXTENSIONS:
            continue
        duration = duration_map.get(path.name, default_duration)
        configs.append({"filename": path.name, "duration": duration})

    if not configs:
        raise RuntimeError(f"No valid reference images located in: {folder}")
    
    return configs


def _detect_frame_height(input_ip: str, input_port: int, local_ip: str, width: int) -> int:
    url = f"udp://@{input_ip}:{input_port}?reuse=1&localaddr={local_ip}&fifo_size=5000000&overrun_nonfatal=1"
    os.environ["OPENCV_FFMPEG_CAPTURE_OPTIONS"] = "protocol_whitelist;file,udp,rtp|timeout;5000000"
    
    cap = cv2.VideoCapture(url, cv2.CAP_FFMPEG)
    if not cap.isOpened():
        return 360
        
    ret, frame = cap.read()
    cap.release()
    
    if not ret or frame is None:
        return 360
    
    h, w = frame.shape[:2]
    scaled_height = int(width * h / w)
    
    if scaled_height % 2 != 0:
        scaled_height += 1
        
    return scaled_height


class MainController:
    def __init__(self, args: argparse.Namespace):
        self._args = args
        self._use_frame_fifo = args.frame_fifo is not None

        image_configs = _load_image_configs(args.ref_folder, args.default_duration)
        self.matcher = ImageMatcher(args.ref_folder, image_configs)
        self.injector = SCTE35Injector(spool_dir=args.spool_dir)

        if self._use_frame_fifo:
            self._frame_width = args.frame_width
            self._frame_height = args.frame_height or _detect_frame_height(
                args.input_ip, args.input_port, args.local_ip, args.frame_width
            )
            self._frame_size = self._frame_width * self._frame_height * 3

        self.input_url = (
            f"udp://@{args.input_ip}:{args.input_port}"
            f"?reuse=1&localaddr={args.local_ip}&fifo_size=5000000&overrun_nonfatal=1"
        )

        self._running = False
        self._frame_q: queue.Queue = queue.Queue(maxsize=30)
        self._global_cooldown_until = 0.0
        self._stats = {"frames": 0, "matches": 0, "xml_writes": 0}

    def start(self):
        self._running = True
        logger.info("Initializing SCTE-35 Controller on %s:%d", self._args.input_ip, self._args.input_port)

        extractor_target = self._frame_extractor_fifo if self._use_frame_fifo else self._frame_extractor_legacy

        threads = [
            ("FrameExtractor", extractor_target),
            ("ImageMatcher", self._image_matcher),
            ("HeartbeatGenerator", self._heartbeat),
            ("TelemetryLogger", self._status_printer),
        ]

        for name, target_fn in threads:
            threading.Thread(target=target_fn, daemon=True, name=name).start()

        def _shutdown_handler(*_):
            self._running = False
            
        signal.signal(signal.SIGINT, _shutdown_handler)
        if sys.platform != "win32":
            signal.signal(signal.SIGTERM, _shutdown_handler)

        try:
            while self._running:
                time.sleep(0.5)
        except KeyboardInterrupt:
            pass
        finally:
            self.stop()

    def stop(self):
        self._running = False
        self.injector.clear_spool()
        logger.info("Controller halted. Processed Frames: %d, Total Matches: %d", self._stats["frames"], self._stats["matches"])

    def _frame_extractor_fifo(self):
        fifo_path = self._args.frame_fifo
        frame_size = self._frame_size
        width, height = self._frame_width, self._frame_height

        base_skip = self._args.skip_frames
        current_skip = base_skip
        max_skip = 30
        max_q_size = self._frame_q.maxsize
        frame_counter = 0

        while self._running:
            try:
                with open(fifo_path, 'rb') as fifo:
                    buffer_data = b''
                    while self._running:
                        while len(buffer_data) < frame_size:
                            chunk = fifo.read(frame_size - len(buffer_data))
                            if not chunk:
                                raise IOError("EOF reached")
                            buffer_data += chunk

                        raw_frame = buffer_data[:frame_size]
                        buffer_data = buffer_data[frame_size:]
                        frame_counter += 1

                        if frame_counter % current_skip != 0:
                            continue

                        frame = np.frombuffer(raw_frame, dtype=np.uint8).reshape((height, width, 3))
                        q_size = self._frame_q.qsize()
                        
                        if q_size > max_q_size * 0.8:
                            current_skip = min(current_skip + 1, max_skip)
                        elif q_size < max_q_size * 0.2 and current_skip > base_skip:
                            current_skip -= 1

                        try:
                            self._frame_q.put_nowait(frame)
                        except queue.Full:
                            try:
                                self._frame_q.get_nowait()
                            except queue.Empty:
                                pass
                            try:
                                self._frame_q.put_nowait(frame)
                            except queue.Full:
                                pass

            except IOError:
                if self._running:
                    time.sleep(2)
            except Exception as e:
                if self._running:
                    logger.error("Extractor encountered an error: %s", e)
                    time.sleep(3)

    def _frame_extractor_legacy(self):
        os.environ["OPENCV_FFMPEG_CAPTURE_OPTIONS"] = "protocol_whitelist;file,udp,rtp|timeout;5000000"

        cap = None
        frame_counter = 0
        retries = 0
        base_skip = self._args.skip_frames
        current_skip = base_skip
        max_skip = 30
        max_q_size = self._frame_q.maxsize

        while self._running:
            if cap is None or not cap.isOpened():
                cap = cv2.VideoCapture(self.input_url, cv2.CAP_FFMPEG)
                if not cap.isOpened():
                    retries += 1
                    time.sleep(5)
                    continue
                retries = 0

            ret, frame = cap.read()
            if not ret:
                cap.release()
                cap = None
                time.sleep(2)
                continue

            frame_counter += 1
            if frame_counter % current_skip == 0:
                q_size = self._frame_q.qsize()
                if q_size > max_q_size * 0.8:
                    current_skip = min(current_skip + 1, max_skip)
                elif q_size < max_q_size * 0.2 and current_skip > base_skip:
                    current_skip -= 1
                    
                try:
                    self._frame_q.put_nowait(frame)
                except queue.Full:
                    try:
                        self._frame_q.get_nowait()
                    except queue.Empty:
                        pass
                    try:
                        self._frame_q.put_nowait(frame)
                    except queue.Full:
                        pass

        if cap:
            cap.release()

    def _image_matcher(self):
        while self._running:
            try:
                frame = self._frame_q.get(timeout=1.0)
            except queue.Empty:
                continue

            current_time = time.time()
            self._stats["frames"] += 1

            if current_time < self._global_cooldown_until:
                continue

            result = self.matcher.match_frame(frame, self._args.processing_width)

            if not result["matched"]:
                continue

            duration = result["duration"]
            cooldown_period = duration + self._args.cooldown
            self._global_cooldown_until = current_time + cooldown_period

            logger.info(
                "Match verified | Target: %s | Confidence: %.1f%% | Algorithm: %s | Splice Duration: %.0fs",
                result["filename"], 
                result["confidence"] * 100, 
                result["method"], 
                duration
            )

            path = self.injector.inject_splice_insert(duration)
            logger.debug("XML Payload generated | File: %s", path.name)

            self._stats["matches"] += 1
            self._stats["xml_writes"] += 1

    def _heartbeat(self):
        while self._running:
            time.sleep(30)
            self.injector.heartbeat()

    def _status_printer(self):
        start_time = time.time()
        while self._running:
            time.sleep(15)
            elapsed = str(timedelta(seconds=int(time.time() - start_time)))
            injector_stats = self.injector.get_stats()
            
            current_time = time.time()
            state = f"[COOLDOWN: {self._global_cooldown_until - current_time:.0f}s]" if current_time < self._global_cooldown_until else "[LISTENING]"

            logger.info(
                "Telemetry | Uptime: %s | Processed: %d | Hits: %d | Queue: %d | State: %s",
                elapsed, 
                self._stats["frames"], 
                self._stats["matches"], 
                injector_stats["pending_files"], 
                state
            )


if __name__ == "__main__":
    MainController(_parse_args()).start()