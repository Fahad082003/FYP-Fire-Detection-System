"""Frame -> detections -> tracking -> confirmation -> Sentinel detection payload (DetectionPayloadDto)."""
from __future__ import annotations

from datetime import datetime, timezone

import numpy as np

from .detector import Det, YoloxDetector
from .tracker import IouTracker, iou

DEFAULTS = {
    "confirm_frames": 3,          # fire/smoke track must be seen in this many frames before it is reported
    "severity_area_percent": {"Medium": 2.0, "High": 10.0, "Critical": 25.0},  # fire boxes as % of frame; below Medium = Low
    "fire_zone_margin": 0.25,     # AI danger zone around confirmed fire = fire box grown by this fraction per side
    "fire_zoom_margin": 1.0,      # people are looked for again in a crop around each fire, grown by this per side; 0 = off
    "heatmap": {"rows": 9, "cols": 16, "decay": 0.8},
}

MAX_FIRE_ZOOMS = 2  # largest fires only: every zoom is one more person inference


def fire_severity(area_percent: float, thresholds: dict) -> str:
    """shortcut: on-screen area, not physical size; depends on camera distance. Calibrate per camera."""
    for level in ("Critical", "High", "Medium"):
        if area_percent >= thresholds[level]:
            return level
    return "Low"


def fire_area_percent(boxes, fw: int, fh: int) -> float:
    """Union of the fire boxes as % of the frame: overlapping or duplicate boxes are counted once, parts outside the frame not at all."""
    mask = np.zeros((fh, fw), bool)
    for x, y, w, h in boxes:
        mask[max(0, int(y)):max(0, min(fh, int(np.ceil(y + h)))), max(0, int(x)):max(0, min(fw, int(np.ceil(x + w))))] = True
    return float(mask.mean() * 100)


def _overlap_of_smaller(a, b) -> float:
    iw = max(0.0, min(a[0] + a[2], b[0] + b[2]) - max(a[0], b[0]))
    ih = max(0.0, min(a[1] + a[3], b[1] + b[3]) - max(a[1], b[1]))
    return iw * ih / max(1e-6, min(a[2] * a[3], b[2] * b[3]))


class CameraPipeline:
    def __init__(self, detectors: list[YoloxDetector], camera_id: str, simulated: bool,
                 settings: dict | None = None, zones: list | None = None, missing: list[str] | None = None):
        self.detectors, self.camera_id, self.simulated = detectors, camera_id, simulated
        settings = settings or {}
        # Merge nested dicts too, so a config that sets only {"High": 8} keeps the default Medium/Critical.
        self.s = {k: {**v, **settings.get(k, {})} if isinstance(v, dict) else settings.get(k, v) for k, v in DEFAULTS.items()}
        self.zones = zones or []
        self.tracker = IouTracker()
        hm = self.s["heatmap"]
        self.heat = np.zeros((hm["rows"], hm["cols"]), dtype=np.float32)
        loaded = [f"{d.name}:{d.file.rsplit('.', 1)[0]}" for d in detectors]
        self.model = " ".join(loaded + [f"{m}:missing" for m in (missing or [])])[:64]

    def process(self, bgr: np.ndarray, temporal: bool = True) -> dict:
        """temporal=False for single test images: nothing to confirm against, so every detection above threshold counts."""
        fh, fw = bgr.shape[:2]
        dets: list[Det] = [d for det in self.detectors for d in det.detect(bgr)]
        dets += self._people_near_fire(bgr, dets)
        if temporal:
            dets = self.tracker.update(dets)
        need = self.s["confirm_frames"] if temporal else 1
        reported = [d for d in dets if d.category == "Human" or d.hits >= need]

        fire = [d for d in reported if d.category == "Fire"]
        area = fire_area_percent([d.box for d in fire], fw, fh)
        severity = fire_severity(area, self.s["severity_area_percent"]) if fire else None
        for d in reported:
            d.explanation = self._explain(d, fw, fh, temporal, need)

        zones = list(self.zones)
        m = self.s["fire_zone_margin"]
        for d in fire:  # people whose feet stand in/near a confirmed fire are flagged by the backend's zone check
            x, y, w, h = d.box
            x0, y0, x1, y1 = max(0, x - w * m), max(0, y - h * m), min(fw, x + w * (1 + m)), min(fh, y + h * (1 + m))
            zones.append({"label": f"AI fire area {d.track_id or ''}".strip(), "level": "Danger",
                          "polygon": [[x0, y0], [x1, y0], [x1, y1], [x0, y1]]})

        return {
            "cameraId": self.camera_id,
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "frameWidth": int(fw), "frameHeight": int(fh), "normalized": False,
            # hits only from the tracker: a single test image has no track, so the backend keeps its old rule for it.
            "detections": [{"label": d.label, "category": d.category, "confidence": d.confidence, "bbox": list(d.box),
                            "trackId": d.track_id, "explanation": d.explanation, **({"hits": d.hits} if temporal else {})}
                           for d in reported],
            "dangerZones": zones,
            "heatmap": self._heatmap(reported, fw, fh),
            "fireDetected": bool(fire),
            "fireSeverity": severity,
            "simulated": self.simulated,
            "model": self.model,
        }

    def _people_near_fire(self, bgr: np.ndarray, dets: list[Det]) -> list[Det]:
        """Second look for people in an enlarged crop around each fire: small, dark or burning people are often missed in the
        whole frame. Same model and threshold; returns only people the whole frame did not already give."""
        m = self.s["fire_zoom_margin"]
        fires = sorted((d.box for d in dets if d.category == "Fire"), key=lambda b: b[2] * b[3], reverse=True)[:MAX_FIRE_ZOOMS]
        if m <= 0 or not fires:
            return []
        finders = [d for d in self.detectors if "Human" in d.categories.values()]
        fh, fw = bgr.shape[:2]
        people, found = [d for d in dets if d.category == "Human"], []
        for x, y, w, h in fires:
            x0, y0 = int(max(0, x - w * m)), int(max(0, y - h * m))
            x1, y1 = int(min(fw, np.ceil(x + w * (1 + m)))), int(min(fh, np.ceil(y + h * (1 + m))))
            if min((x1 - x0) / fw, (y1 - y0) / fh) > 0.9:
                continue  # nearly the whole frame: nothing would be enlarged
            for d in (d for det in finders for d in det.detect(bgr[y0:y1, x0:x1]) if d.category == "Human"):
                bx, by, bw, bh = d.box
                # a person cut by the crop is only part of a box: compare by overlap with the smaller box, not by IoU
                cut = ((x0 > 0 and bx <= 2) or (y0 > 0 and by <= 2) or (x1 < fw and bx + bw >= x1 - x0 - 2)
                       or (y1 < fh and by + bh >= y1 - y0 - 2))
                d.box, d.zoomed = (round(bx + x0, 1), round(by + y0, 1), bw, bh), True
                if not any(iou(d.box, p.box) >= 0.45 or (cut and _overlap_of_smaller(d.box, p.box) >= 0.7) for p in people):
                    people.append(d)
                    found.append(d)
        return found

    def _explain(self, d: Det, fw: int, fh: int, temporal: bool, need: int) -> str:
        parts = [f"{d.label} {d.confidence:.2f} >= threshold {d.threshold:.2f} ({d.model})",
                 f"box {d.box[2] * d.box[3] / (fw * fh) * 100:.1f}% of frame"]
        if d.zoomed:
            parts.append("found by zooming in on the fire")
        if not temporal:
            parts.append("single image: no multi-frame confirmation")
        elif d.category == "Human":
            parts.append(f"track {d.track_id} seen {d.hits}/{d.age} frames")
        else:
            parts.append(f"confirmed: track {d.track_id} seen {d.hits}/{d.age} frames (need {need})")
        return "; ".join(parts)[:240]

    def _heatmap(self, dets: list[Det], fw: int, fh: int) -> dict | None:
        """Decaying density of confirmed fire/smoke boxes (a detection map, NOT a fire-spread prediction)."""
        rows, cols = self.heat.shape
        frame = np.zeros_like(self.heat)
        for d in dets:
            if d.category not in ("Fire", "Smoke"):
                continue
            x, y, w, h = d.box
            c0, c1 = int(x / fw * cols), min(cols - 1, int((x + w) / fw * cols))
            r0, r1 = int(y / fh * rows), min(rows - 1, int((y + h) / fh * rows))
            frame[r0:r1 + 1, c0:c1 + 1] = np.maximum(frame[r0:r1 + 1, c0:c1 + 1], d.confidence)
        self.heat = np.maximum(self.heat * self.s["heatmap"]["decay"], frame)
        if self.heat.max() < 0.05:
            return None
        return {"rows": rows, "cols": cols, "values": [round(float(v), 3) for v in self.heat.clip(0, 1).ravel()]}
