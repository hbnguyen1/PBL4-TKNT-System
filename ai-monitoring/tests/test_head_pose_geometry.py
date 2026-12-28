"""Check left/right projection with real OpenCV rather than mocked yaw values."""
import importlib.util
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import patch


class HeadPoseGeometryTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        try:
            import cv2
            import numpy as np
        except ImportError as exc:
            raise unittest.SkipTest("OpenCV and NumPy are required") from exc
        cls.cv2, cls.np = cv2, np
        # Load a separate module so the mocked-library tests can import their own copy.
        source = Path(__file__).resolve().parents[1] / "pbl4" / "head_pose.py"
        spec = importlib.util.spec_from_file_location("pbl4._head_pose_geometry_test", source)
        cls.head_pose = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(cls.head_pose)

    def project_face(self, yaw):
        cv2, np, head_pose = self.cv2, self.np, self.head_pose
        width, height = 640, 480
        camera = np.array([[width, 0, width / 2], [0, width, height / 2], [0, 0, 1]], dtype=float)
        points = np.vstack((head_pose.FACE_MODEL_POINTS, [[-75, -170, 125], [75, -170, 125]]))
        projected, _ = cv2.projectPoints(points, np.array([0., -np.radians(yaw), 0.]),
                                        np.array([0., 0., 2300.]), camera, None)
        landmarks = [None] * 468
        for index, (x, y) in zip((*head_pose.HEAD_LANDMARK_IDS, 133, 362), projected.reshape(-1, 2)):
            landmarks[index] = SimpleNamespace(x=x / width, y=y / height)
        return np.zeros((height, width, 3), dtype=np.uint8), landmarks

    def test_perspective_projection_keeps_both_yaw_signs(self):
        head_pose = self.head_pose
        for angle in (-40., 0., 40.):
            with self.subTest(angle=angle):
                frame, landmarks = self.project_face(angle)
                pose = head_pose.estimate_head_pose(frame, landmarks)
                self.assertIsNotNone(pose)
                self.assertAlmostEqual(pose[0], angle, places=4)
                if angle:
                    eye_midpoint = (landmarks[33].x + landmarks[263].x) / 2
                    self.assertGreater(angle * (landmarks[1].x - eye_midpoint), 0)

    def test_invalid_solution_and_hidden_eye_are_rejected(self):
        cv2, np, head_pose = self.cv2, self.np, self.head_pose
        frame, landmarks = self.project_face(0.)
        with patch.object(cv2, "solvePnP",
                          return_value=(True, np.zeros((3, 1)), np.array([[0.], [0.], [-2300.]]))):
            self.assertIsNone(head_pose.estimate_head_pose(frame, landmarks))
        with patch.object(cv2, "solvePnP",
                          return_value=(True, np.zeros((3, 1)), np.array([[900.], [0.], [2300.]]))):
            self.assertIsNone(head_pose.estimate_head_pose(frame, landmarks))
        landmarks[133] = landmarks[33]
        self.assertIsNone(head_pose.estimate_head_pose(frame, landmarks))

    def test_auto_calibration_with_real_solvepnp_projection(self):
        from pbl4.results import FrameResult

        monitor = self.head_pose.HeadPoseMonitor()
        frame, landmarks = self.project_face(14.0)
        for index in range(15):
            result = FrameResult(face_detected=True)
            monitor.update(frame.copy(), landmarks, result, index * 0.1, allow_auto_calibrate=True)
        self.assertTrue(monitor.auto_calibrated)
        self.assertAlmostEqual(monitor.baseline_yaw, 14.0, places=3)
        self.assertEqual(result.head_status, "LOOKING STRAIGHT")

        turn_frame, turn_landmarks = self.project_face(44.0)
        for step in range(14):
            turn_res = FrameResult(face_detected=True)
            monitor.update(turn_frame.copy(), turn_landmarks, turn_res, 2.0 + step * 0.5)
        self.assertEqual(monitor.turn_direction, "RIGHT")
        self.assertEqual(turn_res.head_status, "DISTRACTED - RIGHT")

    def test_rigid_mesh_pose_ignores_jaw_drop_and_tracks_3d_yaw(self):
        np, head_pose = self.np, self.head_pose
        width, height = 640, 480
        skull = {
            10: (0.0, -240.0, 40.0),
            168: (0.0, -140.0, 10.0),
            2: (0.0, 0.0, -15.0),
            33: (-225.0, -130.0, 65.0),
            133: (-75.0, -130.0, 50.0),
            362: (75.0, -130.0, 50.0),
            263: (225.0, -130.0, 65.0),
            234: (-320.0, -40.0, 160.0),
            454: (320.0, -40.0, 160.0),
        }
        frame = np.zeros((height, width, 3), dtype=np.uint8)
        for angle in (-40.0, -18.0, 0.0, 18.0, 40.0):
            rad = -np.radians(angle)
            rot_y = np.array([
                [np.cos(rad), 0.0, np.sin(rad)],
                [0.0, 1.0, 0.0],
                [-np.sin(rad), 0.0, np.cos(rad)],
            ])
            landmarks = [None] * 468
            for idx, vec in skull.items():
                rx, ry, rz = rot_y @ np.asarray(vec, dtype=float)
                landmarks[idx] = SimpleNamespace(x=0.5 + rx / width, y=0.5 + ry / height, z=rz / width)
            pose = head_pose.estimate_head_pose(frame, landmarks)
            self.assertIsNotNone(pose)
            self.assertAlmostEqual(pose[0], angle, delta=0.5)
