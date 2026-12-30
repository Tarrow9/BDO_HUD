import math
import cv2
import numpy as np
from PyQt5.QtCore import QThread, pyqtSignal
from mss.windows import MSS as mss
from conf import AZIMUTH_USE_OPENCL


def minimap_rect(screen_width):
    # 기본 UI에서 시야선의 교점은 화면 오른쪽에서 169px, 위에서 175px 지점이다.
    cx, cy = screen_width - 169, 175
    return cx - 149, cy - 130, cx + 149, cy + 130


def bright_lines_cpu(image):
    """OpenCL 필터와 같은 밝기 조건을 적용한다. BGRA의 알파 채널은 제외한다."""
    blue, green, red, _ = cv2.split(image)
    brightness = cv2.min(blue, green)
    cv2.min(brightness, red, dst=brightness)

    # 가로 또는 세로 방향에서 양쪽 2px 거리보다 45 이상 밝은 선만 남긴다.
    horizontal = cv2.max(brightness[2:-2, :-4], brightness[2:-2, 4:])
    vertical = cv2.max(brightness[:-4, 2:-2], brightness[4:, 2:-2])
    background = cv2.min(horizontal, vertical)
    contrast = cv2.subtract(brightness[2:-2, 2:-2], background)
    mask = np.zeros_like(brightness)
    cv2.compare(contrast, 45, cv2.CMP_GE, dst=mask[2:-2, 2:-2])
    return mask


class AzimuthCaptureThread(QThread):
    """
    미니맵캡처, 시야각 인식 및 방위각 측정
    (x1, y1, x2, y2)
    """
    angle_signal = pyqtSignal(int)
    
    def __init__(self, capture_rect, parent=None):
        super().__init__(parent)
        self.capture_rect = capture_rect
        self.running = True
        self.azimuth_threshold = 7
        if AZIMUTH_USE_OPENCL:
            from gpu_util import GPUUtils
            self._bright_lines = GPUUtils().bright_lines
        else:
            self._bright_lines = bright_lines_cpu
        self._last_mask = None
        self._rays = []
        self.prev_pair = None
        self.middle_ema = None
        self.ema_alpha = 0.35

    def run(self):
        with mss() as sct:
            last_raw = None
            last_angle = None
            while self.running:
                shot = sct.grab(self.capture_rect)
                # Windows MSS는 캡처마다 독립적인 bytearray를 반환한다.
                if shot.raw == last_raw:
                    calculated_angle = self._update_angle()
                else:
                    last_raw = shot.raw
                    image = np.frombuffer(shot.raw, dtype=np.uint8).reshape(shot.height, shot.width, 4)
                    calculated_angle = self.calculate_angle(image)

                if calculated_angle is not None and calculated_angle != last_angle:
                    self.angle_signal.emit(calculated_angle)
                last_angle = calculated_angle

                self.msleep(33)

    def _candidates(self, lines, center):
        cx, cy = center
        cands = []
        for line in lines:
            x1, y1, x2, y2 = map(int, line[0])
            dx, dy = x2 - x1, y2 - y1
            length = math.hypot(dx, dy)
            if not length:
                continue

            # 아이콘에 가려진 선도 연장하면 미니맵 중심을 지나야 한다.
            offset = abs((cx - x1) * dy - (cy - y1) * dx) / length
            if offset > 6:
                continue

            # 중심에서 바깥쪽으로 향하도록 선분의 방향을 맞춘다.
            if math.hypot(x1 - cx, y1 - cy) > math.hypot(x2 - cx, y2 - cy):
                dx, dy = -dx, -dy
            azimuth = math.degrees(math.atan2(dy, dx)) % 360
            cands.append({"az": azimuth, "score": length / (1 + offset / 6)})
        return cands

    def _cluster_angles(self, cands, merge_deg=6):
        # azimuth를 0~360로 정렬 후, 가까운 각도끼리 묶어서
        # 각 클러스터에서 score가 가장 높은 것만 대표로 남김
        cands = sorted(cands, key=lambda c: c["az"])
        clusters = []
        for c in cands:
            placed = False
            for cl in clusters:
                # 대표 각도와 원형 차이 비교
                d = abs(c["az"] - cl["rep"]["az"])
                d = min(d, 360 - d)
                if d <= merge_deg:
                    # 더 점수가 높은 후보를 대표로
                    if c["score"] > cl["rep"]["score"]:
                        cl["rep"] = c
                    placed = True
                    break
            if not placed:
                clusters.append({"rep": c})
        return [cl["rep"] for cl in clusters]

    def _ang_diff(self, a, b):
        d = abs(a - b) % 360
        return min(d, 360 - d)

    def _ang_ema(self, prev, new, alpha):
        if prev is None:
            return new
        delta = (new - prev + 540) % 360 - 180
        return (prev + alpha * delta) % 360

    def _pick_pair_120(self, reps, prev_pair=None, target=120, tol=6):
        best = None
        best_score = -1e18

        for i in range(len(reps)):
            for j in range(i+1, len(reps)):
                a, b = reps[i]["az"], reps[j]["az"]
                if abs(self._ang_diff(a, b) - target) > tol:
                    continue

                pair_score = reps[i]["score"] + reps[j]["score"]

                # 이전 프레임과의 연속성 가점(튀는 것 방지)
                if prev_pair is not None:
                    p1, p2 = prev_pair
                    dmatch = min(
                        self._ang_diff(a, p1) + self._ang_diff(b, p2),
                        self._ang_diff(a, p2) + self._ang_diff(b, p1),
                    )
                    pair_score += 200.0 / (1.0 + dmatch)  # 가중치는 상황에 따라 조절

                if pair_score > best_score:
                    best_score = pair_score
                    best = (a, b)

        return best

    def _detect_rays(self, mask):
        lines = cv2.HoughLinesP(mask, 1, np.pi / 360, threshold=30, minLineLength=36, maxLineGap=10)
        if lines is None:
            return []

        h, w = mask.shape
        cands = self._candidates(lines, (w // 2, h // 2))
        return self._cluster_angles(cands, merge_deg=self.azimuth_threshold)

    def calculate_angle(self, image):
        mask = self._bright_lines(image)
        if self._last_mask is None or not np.array_equal(mask, self._last_mask):
            # OpenCL은 같은 출력 버퍼를 덮어쓰므로 비교용 마스크를 별도로 보관한다.
            self._last_mask = mask.copy()
            self._rays = self._detect_rays(mask)
        return self._update_angle()

    def _update_angle(self):
        # 같은 화면에서도 회전 직후의 평활화는 계속 진행해야 한다.
        pair = self._pick_pair_120(self._rays, prev_pair=self.prev_pair)
        if pair is None:
            return None

        middle = self._calculate_middle_azimuth(*pair)
        self.middle_ema = self._ang_ema(self.middle_ema, middle, self.ema_alpha)
        self.prev_pair = pair

        return round(self.middle_ema) % 360

    def _calculate_middle_azimuth(self, azimuth1, azimuth2):
        azimuth1 %= 360
        azimuth2 %= 360
        diff = (azimuth2 - azimuth1 + 360) % 360

        # 중간값 계산
        middle = (azimuth1 + diff / 2) % 360 if diff <= 180 else (azimuth1 - (360 - diff) / 2 + 360) % 360

        # x축 기준 각도이므로 90도 더해서 정규화
        return (middle + 90) % 360

    def stop(self):
        self.running = False
        self.wait()
