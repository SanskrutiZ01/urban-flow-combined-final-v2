import math
import os
import threading
import time
from collections import defaultdict, deque
from pathlib import Path
from typing import Any, Dict, Optional

import cv2
import numpy as np
from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse, StreamingResponse
from ultralytics import YOLO

BASE_DIR = Path(__file__).resolve().parent
VIDEO_PATH = Path(os.getenv("VIDEO_SOURCE_PATH", str(BASE_DIR / "video.mp4")))
MODEL_PATH = os.getenv("YOLO_MODEL_PATH", "yolov8n.pt")
CONFIDENCE = float(os.getenv("YOLO_CONF", "0.35"))
FRAME_WIDTH = int(os.getenv("FRAME_WIDTH", "640"))
INFERENCE_EVERY_N_FRAMES = int(os.getenv("INFERENCE_EVERY_N_FRAMES", "3"))
PIXELS_PER_METER = float(os.getenv("PIXELS_PER_METER", "12.0"))

BASE_GREEN_TIME = 12.0
MIN_GREEN_TIME = 10.0
MAX_GREEN_TIME = 45.0
YELLOW_TIME = 3.0
SECONDARY_GREEN = {"B": 12.0, "C": 10.0, "D": 10.0}

CLASS_WEIGHTS = {
    "car": 2.0,
    "motorcycle": 1.0,
    "truck": 3.5,
    "bus": 3.5,
    "rickshaw": 1.8,
    "ambulance": 99.0,
}

# Adjust these points for your own camera if needed.
ROI_POINTS = np.array([
    [180, 180],
    [760, 180],
    [930, 650],
    [80, 650],
], dtype=np.int32)

YOLO_TO_APP_CLASS = {
    "car": "car",
    "motorcycle": "motorcycle",
    "truck": "truck",
    "bus": "bus",
}
SUPPORTED_CLASSES = {"car", "motorcycle", "truck", "bus", "rickshaw", "ambulance"}

app = FastAPI(title="Adaptive Traffic Control Backend")
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

state_lock = threading.Lock()
current_frame_bytes: Optional[bytes] = None

traffic_data: Dict[str, Any] = {
    "vehicles_in_lane": 0,
    "signal_state": "RED",
    "locked_green_time": 0.0,
    "red_wait_timer": 5.0,
    "emergency_detected": False,
    "green_wave_active": False,
    "calculated_time": BASE_GREEN_TIME,
    "system_mode": "ADAPTIVE",
    "active_node": "A",
    "phase": "GREEN",
    "nodes": {
        "A": {"state": "GREEN", "timer": BASE_GREEN_TIME, "phase": "AI_PRIMARY"},
        "B": {"state": "RED", "timer": 0.0, "phase": "WAITING"},
        "C": {"state": "RED", "timer": 0.0, "phase": "WAITING"},
        "D": {"state": "RED", "timer": 0.0, "phase": "WAITING"},
    },
    "vehicle_counts": {key: 0 for key in SUPPORTED_CLASSES},
    "vehicle_speeds": {key: 0.0 for key in SUPPORTED_CLASSES},
    "weighted_load": 0.0,
    "avg_estimated_speed": 0.0,
    "fps": 0.0,
    "backend_ok": True,
    "message": "booting",
    "video_path": str(VIDEO_PATH),
}

track_history = defaultdict(lambda: deque(maxlen=8))
last_analytics: Dict[str, Any] = {
    "counts": {key: 0 for key in SUPPORTED_CLASSES},
    "speeds": {key: 0.0 for key in SUPPORTED_CLASSES},
    "weighted_load": 0.0,
    "avg_speed": 0.0,
    "recommended_green": BASE_GREEN_TIME,
    "vehicles_in_roi": 0,
    "emergency": False,
}


def clamp(value: float, low: float, high: float) -> float:
    return max(low, min(high, value))


def point_in_roi(x: int, y: int) -> bool:
    return cv2.pointPolygonTest(ROI_POINTS, (x, y), False) >= 0


def estimate_green_time(counts: Dict[str, int], emergency: bool) -> float:
    if emergency:
        return MAX_GREEN_TIME
    weighted = sum(CLASS_WEIGHTS.get(name, 0.0) * count for name, count in counts.items())
    return float(clamp(BASE_GREEN_TIME + weighted, MIN_GREEN_TIME, MAX_GREEN_TIME))


def is_emergency_vehicle(frame: np.ndarray, x1: int, y1: int, x2: int, y2: int) -> bool:
    crop = frame[max(0, y1):max(0, y2), max(0, x1):max(0, x2)]
    if crop.size == 0:
        return False
    hsv = cv2.cvtColor(crop, cv2.COLOR_BGR2HSV)
    lower_red1, upper_red1 = np.array([0, 120, 80]), np.array([10, 255, 255])
    lower_red2, upper_red2 = np.array([160, 120, 80]), np.array([179, 255, 255])
    red_mask = cv2.inRange(hsv, lower_red1, upper_red1) + cv2.inRange(hsv, lower_red2, upper_red2)
    lower_white, upper_white = np.array([0, 0, 180]), np.array([180, 40, 255])
    white_mask = cv2.inRange(hsv, lower_white, upper_white)
    total_pixels = max(1, crop.shape[0] * crop.shape[1])
    red_ratio = cv2.countNonZero(red_mask) / total_pixels
    white_ratio = cv2.countNonZero(white_mask) / total_pixels
    return red_ratio > 0.18 and white_ratio > 0.12


def to_app_class(yolo_name: str, frame: np.ndarray, x1: int, y1: int, x2: int, y2: int) -> Optional[str]:
    base = YOLO_TO_APP_CLASS.get(yolo_name)
    if yolo_name in {"car", "bus", "truck"} and is_emergency_vehicle(frame, x1, y1, x2, y2):
        return "ambulance"
    return base


class JunctionController:
    def __init__(self) -> None:
        self.cycle = ["A", "B", "C", "D"]
        self.active_index = 0
        self.active_node = "A"
        self.phase = "GREEN"
        self.phase_remaining = BASE_GREEN_TIME
        self.pending_a_green = BASE_GREEN_TIME

    def tick(self, dt: float, recommended_a_green: float, emergency: bool) -> None:
        if emergency:
            self.active_index = 0
            self.active_node = "A"
            self.phase = "GREEN"
            self.phase_remaining = MAX_GREEN_TIME
            self.pending_a_green = MAX_GREEN_TIME
            return

        self.pending_a_green = recommended_a_green
        self.phase_remaining -= dt
        if self.phase_remaining > 0:
            return

        if self.phase == "GREEN":
            self.phase = "YELLOW"
            self.phase_remaining = YELLOW_TIME
            return

        self.phase = "GREEN"
        self.active_index = (self.active_index + 1) % len(self.cycle)
        self.active_node = self.cycle[self.active_index]
        self.phase_remaining = self.pending_a_green if self.active_node == "A" else SECONDARY_GREEN[self.active_node]

    def build_nodes(self) -> Dict[str, Dict[str, Any]]:
        nodes: Dict[str, Dict[str, Any]] = {}
        for node in self.cycle:
            if node == self.active_node:
                nodes[node] = {
                    "state": self.phase,
                    "timer": round(self.phase_remaining, 1),
                    "phase": "AI_PRIMARY" if node == "A" else "SECONDARY_ACTIVE",
                }
            else:
                nodes[node] = {"state": "RED", "timer": 0.0, "phase": "WAITING"}
        return nodes


controller = JunctionController()


def load_model() -> YOLO:
    # If MODEL_PATH is a local file and exists, use it. Otherwise let Ultralytics download by name.
    local_path = Path(MODEL_PATH)
    if local_path.exists():
        return YOLO(str(local_path))
    return YOLO(MODEL_PATH)


def run_ai_engine() -> None:
    global current_frame_bytes, last_analytics

    if not VIDEO_PATH.exists():
        with state_lock:
            traffic_data["backend_ok"] = False
            traffic_data["message"] = f"Video not found: {VIDEO_PATH}"
        return

    try:
        model = load_model()
    except Exception as exc:  # pragma: no cover
        with state_lock:
            traffic_data["backend_ok"] = False
            traffic_data["message"] = f"Model load failed: {exc}"
        return

    cap = cv2.VideoCapture(str(VIDEO_PATH))
    cap.set(cv2.CAP_PROP_BUFFERSIZE, 1)
    prev_time = time.time()
    frame_count = 0

    while True:
        if not cap.isOpened():
            cap = cv2.VideoCapture(str(VIDEO_PATH))
            time.sleep(0.2)
            continue

        ok, frame = cap.read()
        if not ok:
            cap.set(cv2.CAP_PROP_POS_FRAMES, 0)
            continue

        frame_count += 1
        h0, w0 = frame.shape[:2]
        scale = FRAME_WIDTH / float(w0)
        frame = cv2.resize(frame, (FRAME_WIDTH, int(h0 * scale)))

        now = time.time()
        dt = max(0.001, now - prev_time)
        prev_time = now
        display_fps = 1.0 / dt

        if frame_count % INFERENCE_EVERY_N_FRAMES == 0:
            counts = {key: 0 for key in SUPPORTED_CLASSES}
            class_speed_buckets = defaultdict(list)
            emergency_detected = False
            try:
                results = model.track(
                    source=frame,
                    persist=True,
                    conf=CONFIDENCE,
                    verbose=False,
                    tracker="bytetrack.yaml",
                )
            except Exception as exc:
                with state_lock:
                    traffic_data["backend_ok"] = False
                    traffic_data["message"] = f"Inference error: {exc}"
                time.sleep(0.5)
                continue

            if results:
                result = results[0]
                names = result.names
                if result.boxes is not None and result.boxes.xyxy is not None:
                    boxes = result.boxes.xyxy.cpu().numpy()
                    classes = result.boxes.cls.cpu().numpy().astype(int)
                    track_ids = result.boxes.id.cpu().numpy().astype(int) if result.boxes.id is not None else np.array([-1] * len(boxes))

                    for box, cls_id, track_id in zip(boxes, classes, track_ids):
                        x1, y1, x2, y2 = map(int, box.tolist())
                        cx, cy = int((x1 + x2) / 2), int(y2)
                        if not point_in_roi(cx, cy):
                            continue
                        yolo_name = names[int(cls_id)]
                        app_class = to_app_class(yolo_name, frame, x1, y1, x2, y2)
                        if not app_class:
                            continue
                        counts[app_class] += 1
                        emergency_detected = emergency_detected or app_class == "ambulance"

                        if track_id >= 0:
                            track_history[track_id].append((time.time(), cx, cy))
                            hist = track_history[track_id]
                            if len(hist) >= 2:
                                t1, px1, py1 = hist[0]
                                t2, px2, py2 = hist[-1]
                                dt_hist = max(0.001, t2 - t1)
                                meters = math.hypot(px2 - px1, py2 - py1) / PIXELS_PER_METER
                                class_speed_buckets[app_class].append((meters / dt_hist) * 3.6)

                        color = (0, 255, 255) if app_class == "ambulance" else (0, 255, 0)
                        cv2.rectangle(frame, (x1, y1), (x2, y2), color, 2)
                        label = f"{app_class}{f' #{track_id}' if track_id >= 0 else ''}"
                        cv2.putText(frame, label, (x1, max(20, y1 - 8)), cv2.FONT_HERSHEY_SIMPLEX, 0.55, color, 2)

            speeds = {key: 0.0 for key in SUPPORTED_CLASSES}
            all_speeds = []
            weighted_load = 0.0
            for cls_name, count in counts.items():
                weighted_load += CLASS_WEIGHTS.get(cls_name, 0.0) * count
                values = class_speed_buckets.get(cls_name, [])
                if values:
                    speeds[cls_name] = round(sum(values) / len(values), 1)
                    all_speeds.extend(values)
            avg_speed = round(sum(all_speeds) / len(all_speeds), 1) if all_speeds else 0.0
            last_analytics = {
                "counts": counts,
                "speeds": speeds,
                "weighted_load": round(weighted_load, 1),
                "avg_speed": avg_speed,
                "recommended_green": round(estimate_green_time(counts, emergency_detected), 1),
                "vehicles_in_roi": int(sum(counts.values())),
                "emergency": emergency_detected,
            }

        controller.tick(dt, last_analytics["recommended_green"], last_analytics["emergency"])
        nodes = controller.build_nodes()
        active_node = controller.active_node
        active_phase = controller.phase
        active_timer = controller.phase_remaining

        signal_state = active_phase if active_node == "A" else "RED"
        locked_green_time = active_timer if active_node == "A" and active_phase == "GREEN" else 0.0
        red_wait_timer = active_timer if active_node != "A" else 0.0

        cv2.polylines(frame, [ROI_POINTS], True, (255, 0, 0), 2)
        cv2.putText(frame, f"Node A Vehicles: {last_analytics['vehicles_in_roi']}", (20, 35), cv2.FONT_HERSHEY_SIMPLEX, 0.8, (255, 255, 255), 2)
        cv2.putText(frame, f"Recommended A Green: {last_analytics['recommended_green']:.0f}s", (20, 65), cv2.FONT_HERSHEY_SIMPLEX, 0.7, (0, 255, 255), 2)
        cv2.putText(frame, f"Weighted Load: {last_analytics['weighted_load']:.1f}", (20, 95), cv2.FONT_HERSHEY_SIMPLEX, 0.7, (200, 200, 200), 2)
        cv2.putText(frame, f"Avg Est. Speed: {last_analytics['avg_speed']:.1f} km/h", (20, 125), cv2.FONT_HERSHEY_SIMPLEX, 0.7, (200, 255, 200), 2)
        if last_analytics["emergency"]:
            cv2.putText(frame, "EMERGENCY PRIORITY ACTIVE", (20, frame.shape[0] - 25), cv2.FONT_HERSHEY_SIMPLEX, 0.9, (0, 0, 255), 3)

        x0, y0 = frame.shape[1] - 290, 20
        for idx, node_name in enumerate(["A", "B", "C", "D"]):
            node = nodes[node_name]
            yy = y0 + idx * 48
            color = (0, 255, 0) if node["state"] == "GREEN" else (0, 220, 255) if node["state"] == "YELLOW" else (0, 0, 255)
            cv2.circle(frame, (x0, yy), 12, color, -1)
            cv2.putText(frame, f"NODE {node_name}: {node['state']} {int(node['timer'])}s", (x0 + 24, yy + 5), cv2.FONT_HERSHEY_SIMPLEX, 0.58, (255, 255, 255), 2)

        ok, buffer = cv2.imencode('.jpg', frame, [int(cv2.IMWRITE_JPEG_QUALITY), 65])
        if ok:
            current_frame_bytes = buffer.tobytes()

        with state_lock:
            traffic_data.update({
                "vehicles_in_lane": last_analytics["vehicles_in_roi"],
                "signal_state": signal_state,
                "locked_green_time": round(locked_green_time, 1),
                "red_wait_timer": round(red_wait_timer, 1),
                "emergency_detected": last_analytics["emergency"],
                "green_wave_active": last_analytics["vehicles_in_roi"] >= 8 or last_analytics["emergency"],
                "calculated_time": last_analytics["recommended_green"],
                "system_mode": "EMERGENCY" if last_analytics["emergency"] else "ADAPTIVE",
                "active_node": active_node,
                "phase": active_phase,
                "nodes": nodes,
                "vehicle_counts": last_analytics["counts"],
                "vehicle_speeds": last_analytics["speeds"],
                "weighted_load": last_analytics["weighted_load"],
                "avg_estimated_speed": last_analytics["avg_speed"],
                "fps": round(display_fps, 1),
                "backend_ok": True,
                "message": "running",
            })
        time.sleep(0.02)


def mjpeg_stream():
    while True:
        if current_frame_bytes is not None:
            yield (b"--frame\r\n" b"Content-Type: image/jpeg\r\n\r\n" + current_frame_bytes + b"\r\n")
        time.sleep(0.05)


@app.on_event("startup")
def startup_event() -> None:
    thread = threading.Thread(target=run_ai_engine, daemon=True)
    thread.start()


@app.get("/video_feed")
def video_feed() -> StreamingResponse:
    return StreamingResponse(mjpeg_stream(), media_type="multipart/x-mixed-replace; boundary=frame")


@app.get("/api/traffic_data")
def get_traffic_data() -> JSONResponse:
    with state_lock:
        return JSONResponse(content=traffic_data)


@app.get("/api/health")
def health() -> Dict[str, Any]:
    with state_lock:
        return {
            "ok": traffic_data["backend_ok"],
            "message": traffic_data["message"],
            "video_path": traffic_data["video_path"],
            "model_path": str(MODEL_PATH),
        }
