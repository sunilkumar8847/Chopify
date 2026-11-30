"""Small local object detector for gameplay framing and visual verification.

Model: NanoDet-Plus-m 416 from the OpenCV model zoo
(object_detection_nanodet_2022nov.onnx, Apache-2.0, about 3.8 MB on disk,
well under 100 MB of RAM, CPU only through cv2.dnn - no GPU memory is used,
so it never competes with Whisper). It is downloaded once into models/ the
same way the YuNet face model is (temporary file, renamed only when complete).

It knows the 80 COCO classes. The ones Chopify uses for gameplay are listed in
SUBJECT_CLASSES. COCO has NO helicopter class: a helicopter may or may not be
reported as "airplane", so helicopter footage can never be *verified* here and
is reported as unverifiable rather than guessed.

Detections are plain dicts in normalized coordinates of the analysed frame:
    {"cls": "car", "conf": 0.71, "box": (x1, y1, x2, y2)}
"""
import os
import shutil
import tempfile
import urllib.request
from pathlib import Path

NANODET_URL = ("https://github.com/opencv/opencv_zoo/raw/main/models/"
               "object_detection_nanodet/object_detection_nanodet_2022nov.onnx")
NANODET_FILE = "nanodet_plus_m_416.onnx"
NANODET_MIN_BYTES = 3_000_000
NANODET_LICENSE = "Apache-2.0 (OpenCV model zoo, NanoDet-Plus)"
INPUT = 416
STRIDES = (8, 16, 32, 64)
REG_MAX = 7

COCO = ("person bicycle car motorcycle airplane bus train truck boat traffic_light "
        "fire_hydrant stop_sign parking_meter bench bird cat dog horse sheep cow "
        "elephant bear zebra giraffe backpack umbrella handbag tie suitcase frisbee "
        "skis snowboard sports_ball kite baseball_bat baseball_glove skateboard "
        "surfboard tennis_racket bottle wine_glass cup fork knife spoon bowl banana "
        "apple sandwich orange broccoli carrot hot_dog pizza donut cake chair couch "
        "potted_plant bed dining_table toilet tv laptop mouse remote keyboard "
        "cell_phone microwave oven toaster sink refrigerator book clock vase "
        "scissors teddy_bear hair_drier toothbrush").split()
VEHICLES = ("car", "truck", "bus", "motorcycle", "bicycle", "airplane", "boat", "train")
SUBJECT_CLASSES = ("person",) + VEHICLES
UNSUPPORTED = ("helicopter",)       # asked for, but not a class this model knows


def model_dir():
    return Path(os.environ.get("CHOPIFY_MODELS")
                or Path(__file__).resolve().parent / "models")


def ensure_model(directory=None, url=NANODET_URL, timeout=60):
    """Path to the complete NanoDet model, downloading it once; None on failure."""
    directory = Path(directory or model_dir())
    target = directory / NANODET_FILE
    if target.is_file() and target.stat().st_size >= NANODET_MIN_BYTES:
        return target
    if os.environ.get("CHOPIFY_NO_MODEL_DOWNLOAD"):
        return None
    try:
        directory.mkdir(parents=True, exist_ok=True)
        fd, temp = tempfile.mkstemp(prefix="nanodet-", suffix=".part", dir=directory)
        os.close(fd)
        try:
            with urllib.request.urlopen(url, timeout=timeout) as response, \
                    open(temp, "wb") as handle:
                shutil.copyfileobj(response, handle)
            if Path(temp).stat().st_size < NANODET_MIN_BYTES:
                raise OSError("downloaded detection model is incomplete")
            os.replace(temp, target)
        finally:
            if os.path.exists(temp):
                os.unlink(temp)
        return target
    except Exception as exc:  # network, disk, permissions
        print(f"  Object model download failed ({exc}); gameplay tracking is off.",
              flush=True)
        return None


class Detector:
    """NanoDet-Plus on CPU. ``detect(bgr_frame)`` -> list of detections."""

    name = "nanodet-plus-m-416"

    def __init__(self, path, conf=0.35, iou=0.6, classes=SUBJECT_CLASSES):
        import cv2
        import numpy as np
        self.np, self.cv2 = np, cv2
        self.conf, self.iou = conf, iou
        self.keep = {COCO.index(c) for c in classes}
        self.net = cv2.dnn.readNet(str(path))
        self.mean = np.array([103.53, 116.28, 123.675], np.float32).reshape(1, 1, 3)
        self.std = np.array([57.375, 57.12, 58.395], np.float32).reshape(1, 1, 3)
        self.project = np.arange(REG_MAX + 1, dtype=np.float32)
        self.anchors = []
        for stride in STRIDES:
            size = INPUT // stride
            xs, ys = np.meshgrid(np.arange(size) * stride, np.arange(size) * stride)
            self.anchors.append(np.column_stack((xs.flatten() + 0.5 * (stride - 1),
                                                 ys.flatten() + 0.5 * (stride - 1))))

    def _letterbox(self, rgb):
        cv2 = self.cv2
        h, w = rgb.shape[:2]
        if h <= w:
            nh, nw = int(INPUT * h / w), INPUT
        else:
            nh, nw = INPUT, int(INPUT * w / h)
        img = cv2.resize(rgb, (nw, nh), interpolation=cv2.INTER_AREA)
        top, left = (INPUT - nh) // 2, (INPUT - nw) // 2
        img = cv2.copyMakeBorder(img, top, INPUT - nh - top, left, INPUT - nw - left,
                                 cv2.BORDER_CONSTANT, value=0)
        return img, (top, left, nh, nw)

    def detect(self, bgr):
        np, cv2 = self.np, self.cv2
        rgb = cv2.cvtColor(bgr, cv2.COLOR_BGR2RGB)
        img, (top, left, nh, nw) = self._letterbox(rgb)
        blob = cv2.dnn.blobFromImage((img.astype(np.float32) - self.mean) / self.std)
        self.net.setInput(blob)
        outs = self.net.forward(self.net.getUnconnectedOutLayersNames())
        boxes, scores = [], []
        # Output order differs between OpenCV versions: pair the class and
        # box outputs by their grid size instead of by position.
        by_size = {}
        for out in outs:
            out = out.reshape(-1, out.shape[-1])
            by_size.setdefault(out.shape[0], {})[out.shape[-1]] = out
        levels = []
        for stride, anchors in zip(STRIDES, self.anchors):
            pair = by_size.get(len(anchors)) or {}
            if len(COCO) in pair and 4 * (REG_MAX + 1) in pair:
                levels.append((stride, pair[len(COCO)], pair[4 * (REG_MAX + 1)], anchors))
        for stride, cls, reg, anchors in levels:
            cls = cls.reshape(-1, len(COCO))
            reg = np.exp(reg.reshape(-1, REG_MAX + 1))
            reg = (reg / reg.sum(axis=1, keepdims=True)) @ self.project
            dist = reg.reshape(-1, 4) * stride
            boxes.append(np.column_stack((anchors[:, 0] - dist[:, 0], anchors[:, 1] - dist[:, 1],
                                          anchors[:, 0] + dist[:, 2], anchors[:, 1] + dist[:, 3])))
            scores.append(cls)
        boxes = np.clip(np.concatenate(boxes), 0, INPUT)
        scores = np.concatenate(scores)
        ids = scores.argmax(axis=1)
        conf = scores.max(axis=1)
        mask = (conf >= self.conf) & np.isin(ids, list(self.keep))
        if not mask.any():
            return []
        boxes, ids, conf = boxes[mask], ids[mask], conf[mask]
        wh = boxes.copy()
        wh[:, 2:] -= wh[:, :2]
        picked = cv2.dnn.NMSBoxes(wh.tolist(), conf.tolist(), self.conf, self.iou)
        found = []
        for i in np.array(picked).flatten():
            x1, y1, x2, y2 = boxes[i]
            x1, x2 = (x1 - left) / nw, (x2 - left) / nw
            y1, y2 = (y1 - top) / nh, (y2 - top) / nh
            box = tuple(round(float(min(max(v, 0.0), 1.0)), 4) for v in (x1, y1, x2, y2))
            if box[2] - box[0] > 0.005 and box[3] - box[1] > 0.005:
                found.append({"cls": COCO[int(ids[i])], "conf": round(float(conf[i]), 3),
                              "box": box})
        return found


_CACHED = {}


def load_detector(directory=None):
    """A shared Detector, or None when the model is unavailable."""
    key = str(directory or "")
    if key in _CACHED:
        return _CACHED[key]
    path = ensure_model(directory)
    detector = None
    if path is not None:
        try:
            detector = Detector(path)
        except Exception as exc:
            print(f"  Object model failed to load ({exc}); gameplay tracking is off.",
                  flush=True)
    _CACHED[key] = detector
    return detector
