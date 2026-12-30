import math
from pathlib import Path
import sys
import unittest

import cv2
import numpy as np
from PyQt5.QtWidgets import QApplication

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "HUD_Client"))
from screen_scan import AzimuthCaptureThread, minimap_rect
from widgets import AzimuthWidget, CompassWidget


def minimap_frame(heading, span=117):
    # 실제 미니맵처럼 중앙 아이콘이 가리는 부분은 비워 둔다.
    frame = np.full((260, 298, 4), (55, 65, 60, 255), dtype=np.uint8)
    for side in (-1, 1):
        angle = math.radians(heading - 90 + side * span / 2)
        points = [(round(149 + r * math.cos(angle)), round(130 + r * math.sin(angle)))
                  for r in (15, 120)]
        cv2.line(frame, *points, (175, 175, 175, 255), 1, cv2.LINE_AA)
    return frame


class AzimuthCaptureTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.worker = AzimuthCaptureThread(minimap_rect(3440))

    def test_thin_rays(self):
        for heading in (0, 45, 90, 164, 171, 180, 270, 359):
            with self.subTest(heading=heading):
                self.worker.middle_ema = None
                self.worker.prev_pair = None
                frame = minimap_frame(heading)
                # 길 안내선이 시야선과 겹쳐도 방위각을 유지한다.
                cv2.line(frame, (139, 138), (165, 196), (200, 225, 255, 255), 2)
                angle = self.worker.calculate_angle(frame)
                self.assertIsNotNone(angle)
                self.assertLessEqual(abs((angle - heading + 180) % 360 - 180), 2)

    def test_reject_unrelated_lines(self):
        self.assertIsNone(self.worker.calculate_angle(minimap_frame(90, span=90)))
        self.assertIsNone(self.worker.calculate_angle(np.zeros((260, 298, 4), np.uint8)))


class CompassTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def test_repeated_north_crossings(self):
        compass = CompassWidget()
        number = AzimuthWidget()
        for target in (359, 1, 90, 180, 270, 359, 1):
            compass.set_rotation_start_ani(target)
            number.set_azimuth_start_ani(target)
            for animation in (compass.compass_ani, number.azimuth_ani):
                if target == 1:
                    self.assertEqual(animation.endValue() - animation.startValue(), 2)
                animation.setCurrentTime(animation.duration())
            self.assertEqual(compass.rotation, target)
            self.assertEqual(number.azimuth, target)
