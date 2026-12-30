import math
from pathlib import Path
import sys
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import cv2
import numpy as np
from PyQt5.QtCore import Qt
from PyQt5.QtWidgets import QApplication

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "HUD_Client"))
from screen_scan import AzimuthCaptureThread, bright_lines_cpu, minimap_rect
from widgets import AzimuthWidget, CompassWidget, HitTableWidget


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

    def test_brightness_threshold(self):
        frame = np.full((15, 15, 4), 50, np.uint8)
        frame[4, 4] = (95, 95, 95, 0)
        frame[9, 9] = (255, 94, 255, 255)
        frame[0, 1] = 255
        mask = bright_lines_cpu(frame)
        self.assertEqual(mask[4, 4], 255)
        self.assertEqual(cv2.countNonZero(mask), 1)

    def test_stationary_frames_keep_smoothing_and_skip_detection(self):
        worker = AzimuthCaptureThread(minimap_rect(3440))
        east = minimap_frame(90)
        changed_alpha = east.copy()
        changed_alpha[:, :, 3] = 0
        frames = [minimap_frame(0), east, changed_alpha] + [east] * 18
        frames += [np.zeros_like(east), east]
        signals = []
        worker.angle_signal.connect(signals.append)

        def shots():
            for index, frame in enumerate(frames):
                worker.running = index < len(frames) - 1
                yield SimpleNamespace(raw=bytearray(frame), height=260, width=298)

        with patch("screen_scan.mss") as capture, patch.object(worker, "msleep"), \
                patch.object(worker, "_detect_rays", wraps=worker._detect_rays) as detect:
            capture.return_value.__enter__.return_value.grab.side_effect = shots()
            worker.run()
        self.assertEqual(detect.call_count, 4)
        self.assertEqual(signals[0], 0)
        self.assertTrue(0 < signals[1] < 90)
        self.assertEqual(signals[:-1], sorted(set(signals)))
        self.assertEqual(signals[-2:], [90, 90])  # 인식 복구 시 같은 각도도 다시 알린다.


class CompassTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def test_dial_reuse_and_hidden_table(self):
        compass = CompassWidget()
        before = compass.grab().toImage()
        dial = compass._dial
        compass.rotation = 37
        self.assertNotEqual(before, compass.grab().toImage())
        self.assertIs(compass._dial, dial)

        table = HitTableWidget()
        table.setAttribute(Qt.WA_DontShowOnScreen)
        self.assertFalse(table.widget_timer_33_150.isActive())
        table.show()
        self.assertTrue(table.widget_timer_33_150.isActive())
        table.hide()
        self.assertFalse(table.widget_timer_33_150.isActive())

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
