import os
import sys
from unittest import mock

import numpy as np

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from r_facelib.utils import face_restoration_helper as frh


class _FakeDetector:
    def __init__(self, bboxes):
        self._bboxes = np.asarray(bboxes, dtype=np.float32)

    def detect_faces(self, img):
        return self._bboxes.copy()


def _make_helper(bboxes):
    with mock.patch.object(frh, "init_detection_model", return_value=_FakeDetector(bboxes)), \
         mock.patch.object(frh, "init_parsing_model", return_value=None):
        helper = frh.FaceRestoreHelper(upscale_factor=1, device="cpu")
    helper.input_img = np.zeros((512, 512, 3), dtype=np.uint8)
    return helper


def _detection(left_eye, right_eye, nose):
    # layout: x1, y1, x2, y2, score, left_eye(x, y), right_eye(x, y), nose(x, y), mouth_l(x, y), mouth_r(x, y)
    return [50, 50, 200, 200, 0.99, *left_eye, *right_eye, *nose, 110, 170, 140, 171]


def test_eye_distance_uses_the_two_eye_landmarks():
    # Eyes are 28 px apart; the nose x happens to be close to the right eye's x.
    helper = _make_helper([_detection((100, 100), (128, 101), (129, 130))])

    helper.get_face_landmarks_5(eye_dist_threshold=5)

    assert len(helper.det_faces) == 1


def test_small_eye_distance_is_still_filtered():
    helper = _make_helper([_detection((100, 100), (102, 100), (101, 130))])

    result = helper.get_face_landmarks_5(eye_dist_threshold=5)

    assert result == 0
    assert helper.det_faces == []
