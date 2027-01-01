#!/usr/bin/env python3
"""
이현 미적분 쇼츠/릴스 자동 썸네일 프레임 선정기 (Haar Frontal + MediaPipe FaceLandmarker + EAR).

핵심 보장 사항:
  - 등 돌린 모습, 심한 측면(90°), 저신뢰 얼굴 오검출(back-of-head hallucination) 원천 차단:
      1) 저해상도(540px) 축소 스캔 폐기 -> 원본 해상도(최대 1080px) ROI + 얼굴 크롭 정밀 검증
      2) MediaPipe FaceLandmarker 고신뢰 임계값(>=0.45/0.55) + OpenCV Haar 정면 얼굴 2종(default/alt2) 교차 검증
      3) 코-양볼 좌우 대칭도(sym) + 양안 거리비 + 2D 눈 종횡비(EAR) + 블렌드쉐이프(eyeBlink) 이중 눈뜸 검증
  - 우선순위 (정면 + 눈 뜬 상태 최우선, 판서 밀도는 동률 타이브레이커로만 반영):
      1순위 (frontal_open)       : Haar 정면 확정 + |yaw| <= 18° + sym >= 0.45 + max_blink <= 0.28 + min_ear >= 0.22
      2순위 (near_frontal_open)  : Haar 정면 확정 + |yaw| <= 32° + sym >= 0.20 + max_blink <= 0.34 + min_ear >= 0.19
      3순위 (three_quarter_open) : Haar 또는 고신뢰(>=0.65) + |yaw| <= 42° + min_blink <= 0.24 + max_ear >= 0.20
      4순위 (profile_open)       : 고신뢰(>=0.65) + |yaw| <= 55° + min_blink <= 0.22 + max_ear >= 0.20
      5순위 (fallback_face)      : 위 조건이 전 구간 없을 때의 얼굴 검출 최선 프레임
      최후 (fallback_board)      : 전 구간 얼굴 미검출 시 선명한 판서 프레임
  - Buffer(`thumbnailOffset` ms), YouTube(`thumbnails().set`), Threads(`_th.mp4` 0초 커버) 공용 엔진
"""

import math
import os
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import cv2
import numpy as np
import mediapipe as mp
from mediapipe.tasks import python as mp_python
from mediapipe.tasks.python import vision

HERE = os.path.dirname(os.path.abspath(__file__))
DEFAULT_MODEL_PATH = os.path.join(HERE, "models", "face_landmarker.task")

# MediaPipe FaceLandmarker 2D 눈 윤곽 인덱스 (EAR 계산용)
_LEFT_EYE_EAR = (33, 160, 158, 133, 153, 144)
_RIGHT_EYE_EAR = (362, 385, 387, 263, 373, 380)

_HAAR_DEFAULT = None
_HAAR_ALT2 = None


def _get_haar_cascades():
    global _HAAR_DEFAULT, _HAAR_ALT2
    if _HAAR_DEFAULT is None:
        _HAAR_DEFAULT = cv2.CascadeClassifier(
            cv2.data.haarcascades + "haarcascade_frontalface_default.xml"
        )
    if _HAAR_ALT2 is None:
        _HAAR_ALT2 = cv2.CascadeClassifier(
            cv2.data.haarcascades + "haarcascade_frontalface_alt2.xml"
        )
    return _HAAR_DEFAULT, _HAAR_ALT2


def _extract_yaw_deg(mat) -> float:
    """4x4 facial transformation matrix에서 Yaw(좌우 회전 각도, degree) 추출."""
    return abs(math.degrees(math.atan2(float(mat[0, 2]), float(mat[2, 2]))))


def _calc_ear(lm, idxs: Tuple[int, int, int, int, int, int], img_w: int, img_h: int) -> float:
    """픽셀 좌표계 기준 2D Eye Aspect Ratio(눈 뜬 정도). 완전히 감으면 ~0.05-0.14, 뜨면 ~0.22-0.45."""
    pts = [(lm[i].x * img_w, lm[i].y * img_h) for i in idxs]
    v1 = math.hypot(pts[1][0] - pts[5][0], pts[1][1] - pts[5][1])
    v2 = math.hypot(pts[2][0] - pts[4][0], pts[2][1] - pts[4][1])
    h = math.hypot(pts[0][0] - pts[3][0], pts[0][1] - pts[3][1]) + 1e-6
    return (v1 + v2) / (2.0 * h)


def _board_density(frame_bgr, y0: int, y1: int) -> float:
    """칠판 영역([y0:y1])의 수식/도형 판서 밀도(Canny 에지 비율)를 계산."""
    roi = frame_bgr[y0:y1, int(frame_bgr.shape[1] * 0.04):int(frame_bgr.shape[1] * 0.96)]
    if roi.size == 0:
        return 0.0
    gray = cv2.cvtColor(roi, cv2.COLOR_BGR2GRAY)
    return float(cv2.Canny(gray, 60, 160).mean() / 255.0)


def _has_bottom_subtitle(frame_bgr) -> bool:
    """9:16 쇼츠 하단 자막 영역(y: 62%~76%)에 자막 박스/흰 글씨가 있는지 판별."""
    h, w = frame_bgr.shape[:2]
    y0, y1 = int(h * 0.62), int(h * 0.76)
    x0, x1 = int(w * 0.18), int(w * 0.82)
    sub = frame_bgr[y0:y1, x0:x1]
    if sub.size == 0:
        return False
    white = (sub[:, :, 0] > 215) & (sub[:, :, 1] > 215) & (sub[:, :, 2] > 215)
    dark = (sub[:, :, 0] < 45) & (sub[:, :, 1] < 45) & (sub[:, :, 2] < 45)
    return float(white.mean()) > 0.008 and float(dark.mean()) > 0.10


def _detect_haar_boxes(gray_roi) -> Tuple[List[Tuple[int, int, int, int]], List[Tuple[int, int, int, int]]]:
    """OpenCV 정면 Haar Cascade 2종으로 정면 얼굴 후보 박스 검출."""
    haar_def, haar_alt2 = _get_haar_cascades()
    rh, rw = gray_roi.shape[:2]
    min_sz = max(40, int(min(rw, rh) * 0.07))
    b_def = haar_def.detectMultiScale(gray_roi, scaleFactor=1.08, minNeighbors=4, minSize=(min_sz, min_sz))
    b_alt = haar_alt2.detectMultiScale(gray_roi, scaleFactor=1.08, minNeighbors=4, minSize=(min_sz, min_sz))
    list_def = [tuple(int(v) for v in b) for b in b_def] if len(b_def) > 0 else []
    list_alt = [tuple(int(v) for v in b) for b in b_alt] if len(b_alt) > 0 else []
    return list_def, list_alt


def _boxes_overlap(a: Tuple[int, int, int, int], b: Tuple[int, int, int, int]) -> bool:
    """(x, y, w, h) 두 박스가 실질적으로 같은 얼굴을 가리키는지(IoU>=0.20 또는 중심 포함) 판별."""
    ax1, ay1, aw, ah = a
    ax2, ay2 = ax1 + aw, ay1 + ah
    bx1, by1, bw, bh = b
    bx2, by2 = bx1 + bw, by1 + bh
    ix1, iy1 = max(ax1, bx1), max(ay1, by1)
    ix2, iy2 = min(ax2, bx2), min(ay2, by2)
    if ix2 <= ix1 or iy2 <= iy1:
        return False
    inter = (ix2 - ix1) * (iy2 - iy1)
    union = aw * ah + bw * bh - inter
    if union > 0 and inter / union >= 0.20:
        return True
    acx, acy = (ax1 + ax2) / 2.0, (ay1 + ay2) / 2.0
    bcx, bcy = (bx1 + bx2) / 2.0, (by1 + by2) / 2.0
    return (bx1 <= acx <= bx2 and by1 <= acy <= by2) or (ax1 <= bcx <= ax2 and ay1 <= bcy <= ay2)


def _crop_around_box(roi_bgr, box: Tuple[int, int, int, int], pad_ratio: float = 0.65):
    """검출된 얼굴 박스 주변을 넉넉히 크롭해 원본 해상도 그대로 FaceLandmarker에 전달."""
    rh, rw = roi_bgr.shape[:2]
    x, y, bw, bh = box
    px, py = int(bw * pad_ratio), int(bh * pad_ratio)
    x1, y1 = max(0, x - px), max(0, y - py)
    x2, y2 = min(rw, x + bw + px), min(rh, y + bh + py)
    return roi_bgr[y1:y2, x1:x2], x1, y1


def _score_landmarks(
    res,
    crop_bgr,
    x_offset: int,
    y_offset: int,
    roi_w: int,
    roi_h: int,
    haar_def_boxes: List[Tuple[int, int, int, int]],
    haar_alt_boxes: List[Tuple[int, int, int, int]],
    board_density: float,
    has_subtitle: bool,
    high_conf_source: bool = False,
) -> Optional[dict]:
    """원본 해상도 크롭에서 검출된 MediaPipe 랜드마크 + Haar 교차검증 + EAR로 프레임 점수 계산."""
    if not (res.face_landmarks and res.face_blendshapes):
        return None

    lm = res.face_landmarks[0]
    bs = {b.category_name: b.score for b in res.face_blendshapes[0]}
    blink_l = float(bs.get("eyeBlinkLeft", 1.0))
    blink_r = float(bs.get("eyeBlinkRight", 1.0))
    jaw_open = float(bs.get("jawOpen", 0.0))
    max_blink = max(blink_l, blink_r)
    min_blink = min(blink_l, blink_r)
    avg_blink = (blink_l + blink_r) / 2.0

    ch, cw = crop_bgr.shape[:2]
    ear_l = _calc_ear(lm, _LEFT_EYE_EAR, cw, ch)
    ear_r = _calc_ear(lm, _RIGHT_EYE_EAR, cw, ch)
    min_ear = min(ear_l, ear_r)
    max_ear = max(ear_l, ear_r)
    avg_ear = (ear_l + ear_r) / 2.0

    # 좌우 볼 대비 코 중심 대칭도 (정면에 가까울수록 1.0, 옆으로 돌수록 0에 근접)
    d_left = abs(lm[1].x - lm[234].x)
    d_right = abs(lm[454].x - lm[1].x)
    sym = min(d_left, d_right) / (max(d_left, d_right) + 1e-6)

    # 양안 외안각 수평 거리 대비 얼굴 폭 비율 (등돌림/극단 측면 오검출 추가 필터)
    xs = [p.x for p in lm]
    ys = [p.y for p in lm]
    face_w_norm = max(xs) - min(xs)
    face_h_norm = max(ys) - min(ys)
    eye_span_ratio = abs(lm[263].x - lm[33].x) / (face_w_norm + 1e-6)

    if res.facial_transformation_matrixes:
        yaw_deg = _extract_yaw_deg(res.facial_transformation_matrixes[0])
    else:
        yaw_deg = (1.0 - sym) * 70.0

    # 원본 ROI 좌표계 기준 얼굴 박스 계산
    fx1_c = max(0, int(min(xs) * cw))
    fx2_c = min(cw, int(max(xs) * cw))
    fy1_c = max(0, int(min(ys) * ch))
    fy2_c = min(ch, int(max(ys) * ch))
    if fx2_c <= fx1_c + 12 or fy2_c <= fy1_c + 12:
        return None

    # ROI 좌표계 얼굴 박스 및 Haar 교차 검증
    mp_box_roi = (x_offset + fx1_c, y_offset + fy1_c, fx2_c - fx1_c, fy2_c - fy1_c)
    in_def = any(_boxes_overlap(mp_box_roi, hb) for hb in haar_def_boxes)
    in_alt = any(_boxes_overlap(mp_box_roi, hb) for hb in haar_alt_boxes)
    haar_confirmed = in_def or in_alt
    haar_both = in_def and in_alt

    # 명백한 비정상 비율(오검출/가려짐) 컷
    if face_h_norm < 0.01 or face_w_norm / (face_h_norm + 1e-6) > 1.8:
        return None
    # 얼굴 ROI 안 피부/명도 Sanity (너무 어둡거나 뒷통수/머리카락 덩어리 배제)
    face_bgr = crop_bgr[fy1_c:fy2_c, fx1_c:fx2_c]
    gray_face = cv2.cvtColor(face_bgr, cv2.COLOR_BGR2GRAY)
    sharpness = float(cv2.Laplacian(gray_face, cv2.CV_64F).var())
    yc = cv2.cvtColor(face_bgr, cv2.COLOR_BGR2YCrCb)
    skin_frac = float(
        ((yc[:, :, 1] >= 133) & (yc[:, :, 1] <= 173) & (yc[:, :, 2] >= 77) & (yc[:, :, 2] <= 127)).mean()
    )
    if skin_frac < 0.35:
        return None

    # 얼굴 중심 위치/가장자리/하단 자막 페널티
    cx_roi = (mp_box_roi[0] + mp_box_roi[2] / 2.0) / max(1, roi_w)
    cy_roi = (mp_box_roi[1] + mp_box_roi[3] / 2.0) / max(1, roi_h)
    edge_penalty = -1.0 if (cx_roi < 0.06 or cx_roi > 0.94) else 0.0
    face_sub_penalty = -0.8 if cy_roi > 0.85 else 0.0
    sub_bonus = 0.0 if has_subtitle else 0.5
    mouth_penalty = -0.6 if jaw_open > 0.65 else (-0.2 if jaw_open > 0.45 else 0.0)

    # 정면/눈뜸 최우선 점수 설계 (판서 밀도는 최대 0.5점 타이브레이커)
    sharp_bonus = min(sharpness, 600.0) / 600.0 * 1.0
    board_bonus = min(board_density / 0.045, 1.0) * 0.5
    haar_bonus = 0.6 if haar_both else (0.3 if haar_confirmed else 0.0)

    if (
        haar_confirmed
        and yaw_deg <= 18.0
        and sym >= 0.45
        and eye_span_ratio >= 0.42
        and max_blink <= 0.28
        and min_ear >= 0.22
        and sharpness >= 70.0
    ):
        tier_rank = 1
        tier_name = "frontal_open"
        eyes = 2
        yaw_score = (18.0 - yaw_deg) / 18.0 * 2.8 + sym * 1.4
        eye_score = (1.0 - avg_blink) * 2.2 + min(min_ear, 0.40) / 0.40 * 1.6
    elif (
        haar_confirmed
        and yaw_deg <= 32.0
        and sym >= 0.20
        and eye_span_ratio >= 0.34
        and max_blink <= 0.34
        and min_ear >= 0.19
        and sharpness >= 60.0
    ):
        tier_rank = 2
        tier_name = "near_frontal_open"
        eyes = 2
        yaw_score = (32.0 - yaw_deg) / 32.0 * 2.4 + sym * 1.2
        eye_score = (1.0 - avg_blink) * 2.0 + min(min_ear, 0.40) / 0.40 * 1.4
    elif (
        (haar_confirmed or high_conf_source)
        and yaw_deg <= 42.0
        and eye_span_ratio >= 0.28
        and min_blink <= 0.24
        and max_ear >= 0.20
        and sharpness >= 60.0
    ):
        tier_rank = 3
        tier_name = "three_quarter_open"
        eyes = 2 if (max_blink <= 0.35 and min_ear >= 0.18) else 1
        yaw_score = (42.0 - yaw_deg) / 42.0 * 2.0 + sym * 0.8
        eye_score = (1.0 - min_blink) * 1.8 + min(avg_ear, 0.40) / 0.40 * 1.0
    elif (
        (haar_confirmed or high_conf_source)
        and yaw_deg <= 55.0
        and min_blink <= 0.22
        and max_ear >= 0.20
        and sharpness >= 60.0
    ):
        tier_rank = 4
        tier_name = "profile_open"
        eyes = 1
        yaw_score = (55.0 - yaw_deg) / 55.0 * 1.6
        eye_score = (1.0 - min_blink) * 1.6
    elif haar_confirmed and max_blink <= 0.40 and min_ear >= 0.16:
        tier_rank = 5
        tier_name = "fallback_face"
        eyes = 2 if min_ear >= 0.18 else 1
        yaw_score = max(0.0, (70.0 - yaw_deg) / 70.0) * 1.2 + sym * 0.6
        eye_score = (1.0 - avg_blink) * 1.4 + min(avg_ear, 0.40) / 0.40 * 0.8
    else:
        # 눈 감음·극단 측면·저신뢰 미확정 프레임은 후보에서 아예 제외
        return None

    score = (
        eye_score
        + yaw_score
        + haar_bonus
        + sharp_bonus
        + sub_bonus
        + board_bonus
        + edge_penalty
        + face_sub_penalty
        + mouth_penalty
    )

    return {
        "tier_rank": tier_rank,
        "tier": tier_name,
        "eyes": eyes,
        "score": round(score, 4),
        "yaw_deg": round(yaw_deg, 1),
        "sym": round(sym, 2),
        "eye_span": round(eye_span_ratio, 2),
        "blink_l": round(blink_l, 3),
        "blink_r": round(blink_r, 3),
        "ear_l": round(ear_l, 2),
        "ear_r": round(ear_r, 2),
        "jaw_open": round(jaw_open, 2),
        "haar_confirmed": haar_confirmed,
        "haar_both": haar_both,
        "skin_frac": round(skin_frac, 2),
        "sharpness": round(sharpness, 1),
        "board_density": round(board_density, 4),
    }


def _eval_frame(
    frame_bgr,
    landmarker_strict,
    roi_y0: Optional[int] = None,
    roi_y1: Optional[int] = None,
    try_full_roi: bool = False,
) -> Tuple[Optional[dict], float]:
    """단일 전체 프레임에서 Haar 정면 검출 -> 원본 해상도 크롭 MediaPipe 검증 -> 평가."""
    h, w = frame_bgr.shape[:2]
    # 전체 화면이 어둡거나 페이드인 중이면 스킵
    if float(frame_bgr.mean()) < 15.0:
        return None, 0.0

    y0 = int(h * 0.28) if roi_y0 is None else max(0, roi_y0)
    y1 = int(h * 0.74) if roi_y1 is None else min(h, roi_y1)
    if y1 <= y0 + 40:
        y0, y1 = 0, h
    roi = frame_bgr[y0:y1, :]
    rh, rw = roi.shape[:2]
    if float(roi.std()) < 8.0:
        return None, 0.0

    b_dens = _board_density(frame_bgr, y0, min(h, int(h * 0.72)))
    has_sub = _has_bottom_subtitle(frame_bgr)

    gray_roi = cv2.cvtColor(roi, cv2.COLOR_BGR2GRAY)
    haar_def, haar_alt = _detect_haar_boxes(gray_roi)

    # 중복되지 않은 모든 Haar 정면 후보 박스에서 원본 해상도 크롭 검증
    candidate_boxes: List[Tuple[int, int, int, int]] = []
    for hb in haar_alt + haar_def:
        if not any(_boxes_overlap(hb, prev) for prev in candidate_boxes):
            candidate_boxes.append(hb)

    best_hit: Optional[dict] = None
    for hb in candidate_boxes:
        crop, ox, oy = _crop_around_box(roi, hb, pad_ratio=0.70)
        rgb_crop = cv2.cvtColor(crop, cv2.COLOR_BGR2RGB)
        res = landmarker_strict.detect(mp.Image(image_format=mp.ImageFormat.SRGB, data=rgb_crop))
        hit = _score_landmarks(
            res, crop, ox, oy, rw, rh,
            haar_def, haar_alt, b_dens, has_sub,
            high_conf_source=True,
        )
        if hit is not None:
            if best_hit is None or (hit["tier_rank"], -hit["score"]) < (best_hit["tier_rank"], -best_hit["score"]):
                best_hit = hit

    # Haar가 놓쳤을 때만 옵션으로 원본 해상도 ROI 직접 스캔 (고신뢰 landmarker_strict 사용!)
    if best_hit is None and try_full_roi:
        # 최대 1080px 유지 (절대 540px까지 축소하지 않음)
        if rw > 1080:
            sc = 1080.0 / rw
            det = cv2.resize(roi, (1080, max(1, int(round(rh * sc)))), interpolation=cv2.INTER_AREA)
            h_def_s = [(int(x*sc), int(y*sc), int(bw*sc), int(bh*sc)) for (x,y,bw,bh) in haar_def]
            h_alt_s = [(int(x*sc), int(y*sc), int(bw*sc), int(bh*sc)) for (x,y,bw,bh) in haar_alt]
            dw, dh = det.shape[1], det.shape[0]
        else:
            det, h_def_s, h_alt_s, dw, dh = roi, haar_def, haar_alt, rw, rh
        rgb = cv2.cvtColor(det, cv2.COLOR_BGR2RGB)
        res = landmarker_strict.detect(mp.Image(image_format=mp.ImageFormat.SRGB, data=rgb))
        best_hit = _score_landmarks(
            res, det, 0, 0, dw, dh,
            h_def_s, h_alt_s, b_dens, has_sub,
            high_conf_source=True,
        )

    return best_hit, b_dens


def _has_ending_cta_overlay(frame_bgr: np.ndarray) -> bool:
    """1080x1920 쇼츠/릴스 프레임에 하단 엔딩 전환 카드(청록 서브바 또는 노랑 메인 테두리)가 겹쳤는지 판별."""
    if frame_bgr is None or frame_bgr.shape[0] < 1300 or frame_bgr.shape[1] < 1000:
        return False
    sub = frame_bgr[1120:1270, 120:960]
    br = sub[:, :, 0].astype(np.float32) - sub[:, :, 2].astype(np.float32)
    if float(br.mean(axis=1).max()) > 14.0:
        return True
    top = frame_bgr[850:940, 120:960]
    yg = (top[:, :, 2].astype(np.float32) + top[:, :, 1].astype(np.float32)) * 0.5 - top[:, :, 0].astype(np.float32)
    if float(yg.mean(axis=1).max()) > 22.0:
        return True
    return False


def verify_frame_is_frontal_open(
    video_path: str,
    offset_ms: int,
    model_path: str = DEFAULT_MODEL_PATH,
    max_tier_rank: int = 2,
) -> Optional[dict]:
    """지정한 offset_ms 프레임 1장만 빠르게 검증해 정면+눈뜸 기준 통과 시 dict, 미달 시 None 반환."""
    if not video_path or not os.path.exists(video_path) or not os.path.exists(model_path):
        return None
    cap = cv2.VideoCapture(str(video_path))
    if not cap.isOpened():
        return None
    try:
        cap.set(cv2.CAP_PROP_POS_MSEC, float(offset_ms))
        ok, frame = cap.read()
    finally:
        cap.release()
    if not ok or frame is None or _has_ending_cta_overlay(frame):
        return None

    options = vision.FaceLandmarkerOptions(
        base_options=mp_python.BaseOptions(model_asset_path=model_path),
        running_mode=vision.RunningMode.IMAGE,
        num_faces=1,
        min_face_detection_confidence=0.45,
        min_face_presence_confidence=0.45,
        output_face_blendshapes=True,
        output_facial_transformation_matrixes=True,
    )
    with vision.FaceLandmarker.create_from_options(options) as lm:
        hit, _ = _eval_frame(frame, lm, try_full_roi=False)
    if hit and hit["tier_rank"] <= max_tier_rank:
        hit["offset_ms"] = int(offset_ms)
        return hit
    return None


def _scan_pass(
    cap,
    landmarker_strict,
    start_t: float,
    end_t: float,
    step_sec: float,
    roi_y0: Optional[int],
    roi_y1: Optional[int],
    try_full_roi: bool = False,
) -> Tuple[List[dict], Optional[Tuple[int, float]]]:
    candidates: List[dict] = []
    best_board: Optional[Tuple[float, int]] = None

    fps = cap.get(cv2.CAP_PROP_FPS) or 30.0
    start_f = max(0, int(round(start_t * fps)))
    end_f = max(start_f, int(round(end_t * fps)))
    step_f = max(1, int(round(step_sec * fps)))

    cap.set(cv2.CAP_PROP_POS_FRAMES, start_f)
    f_idx = start_f
    while f_idx <= end_f:
        if not cap.grab():
            break
        if (f_idx - start_f) % step_f == 0:
            ok, frame = cap.retrieve()
            if not ok or frame is None:
                f_idx += 1
                continue
            if _has_ending_cta_overlay(frame):
                f_idx += 1
                continue
            ms = int(round(f_idx / fps * 1000))
            hit, b_dens = _eval_frame(
                frame, landmarker_strict,
                roi_y0=roi_y0, roi_y1=roi_y1,
                try_full_roi=try_full_roi,
            )
            if b_dens > 0 and (best_board is None or b_dens > best_board[0]):
                best_board = (b_dens, ms)
            if hit is not None:
                hit["offset_ms"] = ms
                candidates.append(hit)
        f_idx += 1

    return candidates, (best_board[1], best_board[0]) if best_board else None


def _format_reason(best: dict) -> str:
    labels = {
        "frontal_open": "정면 눈 뜬 상태 (Haar교차검증)",
        "near_frontal_open": "준정면 눈 뜬 상태 (Haar교차검증)",
        "three_quarter_open": "3/4 각도 눈 뜬 상태",
        "profile_open": "측면 눈 뜬 상태",
        "fallback_face": "얼굴 검출 최선 프레임",
    }
    return (
        f"{labels.get(best['tier'], best['tier'])} "
        f"(t={best['offset_ms']}ms, yaw={best['yaw_deg']}°, sym={best.get('sym')}, "
        f"blink={best['blink_l']}/{best['blink_r']}, ear={best.get('ear_l')}/{best.get('ear_r')}, "
        f"haar={best.get('haar_confirmed')}, sharp={best.get('sharpness')})"
    )


def analyze_video_thumbnail(
    video_path: str,
    step_sec: float = 0.35,
    exclude_start_sec: float = 0.6,
    exclude_end_sec: Optional[float] = None,
    default_offset_ms: int = 5000,
    model_path: str = DEFAULT_MODEL_PATH,
    roi_y0: Optional[int] = None,
    roi_y1: Optional[int] = None,
) -> Dict[str, Any]:
    """영상을 정밀 스캔하여 Haar+MediaPipe+EAR 검증을 통과한 최적 정면 눈 뜬 thumbnailOffset(ms) 반환."""
    vp = str(video_path or "")
    if not vp or not os.path.exists(vp):
        return {
            "offset_ms": default_offset_ms,
            "tier_rank": 9,
            "tier": "fallback_missing",
            "eyes": 0,
            "yaw_deg": None,
            "blink_l": None,
            "blink_r": None,
            "reason": "영상 파일 없음 (기본값 사용)",
        }

    if not os.path.exists(model_path):
        return {
            "offset_ms": default_offset_ms,
            "tier_rank": 9,
            "tier": "fallback_no_model",
            "eyes": 0,
            "yaw_deg": None,
            "blink_l": None,
            "blink_r": None,
            "reason": f"FaceLandmarker 모델 없음: {model_path}",
        }

    cap = cv2.VideoCapture(vp)
    if not cap.isOpened():
        return {
            "offset_ms": default_offset_ms,
            "tier_rank": 9,
            "tier": "fallback_open_error",
            "eyes": 0,
            "yaw_deg": None,
            "blink_l": None,
            "blink_r": None,
            "reason": "영상 열기 실패 (기본값 사용)",
        }

    fps = cap.get(cv2.CAP_PROP_FPS) or 30.0
    frame_count = cap.get(cv2.CAP_PROP_FRAME_COUNT) or 0
    duration = frame_count / fps if fps > 0 else 0.0

    # 엔딩 전환 카드(보통 마지막 3.8~9.5초) 구간은 썸네일 후보에서 제외
    eff_end_excl = exclude_end_sec if exclude_end_sec is not None else min(10.0, max(4.5, duration * 0.40))
    start_t = min(exclude_start_sec, max(0.0, duration * 0.08))
    end_t = max(start_t + 0.5, duration - eff_end_excl)
    if duration <= eff_end_excl + 1.5:
        start_t = min(0.4, max(0.0, duration * 0.1))
        end_t = max(start_t + 0.5, duration - 1.5)

    def _run(conf: float, step: float, full_roi: bool):
        options = vision.FaceLandmarkerOptions(
            base_options=mp_python.BaseOptions(model_asset_path=model_path),
            running_mode=vision.RunningMode.IMAGE,
            num_faces=1,
            min_face_detection_confidence=conf,
            min_face_presence_confidence=conf,
            output_face_blendshapes=True,
            output_facial_transformation_matrixes=True,
        )
        with vision.FaceLandmarker.create_from_options(options) as lm:
            return _scan_pass(cap, lm, start_t, end_t, step, roi_y0, roi_y1, try_full_roi=full_roi)

    try:
        # 1차: Haar 정면 검출 -> 원본 해상도 얼굴 크롭 MediaPipe 고신뢰(0.45) 검증
        candidates, best_board = _run(0.45, step_sec, full_roi=False)

        # 2차: 정면 눈뜸(tier 1) 후보가 2개 미만이면 더 촘촘하게(0.18s) 전 구간 재탐색
        if sum(1 for c in candidates if c["tier_rank"] == 1) < 2:
            fine_step = min(0.18, step_sec)
            c2, b2 = _run(0.45, fine_step, full_roi=False)
            if c2:
                candidates.extend(c2)
            if best_board is None and b2 is not None:
                best_board = b2

        # 3차: 그래도 정면/준정면(tier 1~2)이 전혀 없으면 원본 해상도 ROI 직접 스캔 (고신뢰 0.65)
        if not any(c["tier_rank"] <= 2 for c in candidates):
            c3, b3 = _run(0.65, min(0.25, step_sec), full_roi=True)
            if c3:
                candidates.extend(c3)
            if best_board is None and b3 is not None:
                best_board = b3

        if not candidates:
            board_ms = best_board[0] if best_board else (
                int(min(default_offset_ms, max(1000, (duration * 0.45) * 1000))) if duration > 3 else 1000
            )
            return {
                "offset_ms": board_ms,
                "tier_rank": 8,
                "tier": "fallback_board" if best_board else "fallback_no_face",
                "eyes": 0,
                "yaw_deg": None,
                "blink_l": None,
                "blink_r": None,
                "reason": f"⚠️ 정면/측면 얼굴 미검출 — 판서 최선 프레임 사용 (t={board_ms}ms)",
            }

        # 중복 ms 제거 후 우선순위 정렬
        dedup: Dict[int, dict] = {}
        for c in candidates:
            prev = dedup.get(c["offset_ms"])
            if prev is None or (c["tier_rank"], -c["score"]) < (prev["tier_rank"], -prev["score"]):
                dedup[c["offset_ms"]] = c
        ranked = sorted(dedup.values(), key=lambda c: (c["tier_rank"], -c["score"]))

        # 최종 프레임 일관성 재검증: 실제 CAP_PROP_POS_MSEC 디코딩 프레임에서도 동일하게 통과하는지 확인
        verify_opts = vision.FaceLandmarkerOptions(
            base_options=mp_python.BaseOptions(model_asset_path=model_path),
            running_mode=vision.RunningMode.IMAGE,
            num_faces=1,
            min_face_detection_confidence=0.45,
            min_face_presence_confidence=0.45,
            output_face_blendshapes=True,
            output_facial_transformation_matrixes=True,
        )
        best = ranked[0]
        with vision.FaceLandmarker.create_from_options(verify_opts) as lm_v:
            for cand in ranked[:12]:
                cap.set(cv2.CAP_PROP_POS_MSEC, float(cand["offset_ms"]))
                ok, fr = cap.read()
                if not ok or fr is None or _has_ending_cta_overlay(fr):
                    continue
                vhit, _ = _eval_frame(fr, lm_v, roi_y0=roi_y0, roi_y1=roi_y1, try_full_roi=(cand["tier_rank"] >= 3))
                if vhit is not None and vhit["tier_rank"] <= max(cand["tier_rank"], 2):
                    vhit["offset_ms"] = cand["offset_ms"]
                    best = vhit
                    break
    finally:
        cap.release()

    best["reason"] = _format_reason(best)
    return best


def pick_best_thumbnail_offset(video_path: str, default_offset_ms: int = 5000) -> int:
    """간편 래퍼: 최적 thumbnailOffset(ms) 정수만 반환."""
    return int(analyze_video_thumbnail(video_path, default_offset_ms=default_offset_ms)["offset_ms"])


def extract_best_thumbnail_jpg(
    video_path: str | Path,
    out_jpg: str | Path,
    step_sec: float = 0.35,
    exclude_end_sec: Optional[float] = None,
    roi_y0: Optional[int] = None,
    roi_y1: Optional[int] = None,
) -> Dict[str, Any]:
    """
    Haar + MediaPipe + EAR 정밀 검증으로 정면 눈 뜬 최적 프레임을 out_jpg로 저장하고 메타 반환.
    Buffer thumbnailOffset(ms) 및 YouTube thumbnails().set() 커버 이미지 공용 추출기.
    """
    vp = str(video_path)
    info = analyze_video_thumbnail(
        vp,
        step_sec=step_sec,
        exclude_end_sec=exclude_end_sec,
        roi_y0=roi_y0,
        roi_y1=roi_y1,
    )
    offset_ms = int(info["offset_ms"])
    cap = cv2.VideoCapture(vp)
    ok, frame = False, None
    if cap.isOpened():
        cap.set(cv2.CAP_PROP_POS_MSEC, float(offset_ms))
        ok, frame = cap.read()
        cap.release()

    out_p = Path(out_jpg)
    out_p.parent.mkdir(parents=True, exist_ok=True)
    if ok and frame is not None:
        cv2.imwrite(str(out_p), frame, [cv2.IMWRITE_JPEG_QUALITY, 95])
    else:
        import subprocess
        sec_str = f"{offset_ms / 1000.0:.3f}"
        subprocess.run(
            ["/opt/homebrew/bin/ffmpeg", "-y", "-v", "error", "-ss", sec_str,
             "-i", vp, "-frames:v", "1", "-q:v", "2", str(out_p)],
            check=True,
        )

    return {
        "thumb_sec": round(offset_ms / 1000.0, 2),
        "thumb_offset_ms": offset_ms,
        "offset_ms": offset_ms,
        "tier_rank": info.get("tier_rank"),
        "tier": info.get("tier"),
        "eyes": info.get("eyes", 0),
        "yaw_deg": info.get("yaw_deg"),
        "sym": info.get("sym"),
        "haar_confirmed": info.get("haar_confirmed", False),
        "score": info.get("score", 0.0),
        "sharp": info.get("sharpness", 0.0),
        "board_density": info.get("board_density", 0.0),
        "reason": info.get("reason", ""),
    }


def build_threads_cover_video(
    src_video_path: str,
    out_video_path: str,
    offset_ms: Optional[int] = None,
    cover_image_path: Optional[str] = None,
    cover_duration_sec: float = 0.1,
) -> float:
    """
    Threads 전용 영상 생성:
    Threads API는 동영상 썸네일 오프셋을 지원하지 않고 0초 첫 프레임을 사용하므로,
    영상 맨 앞(0.1초)에 정면 눈 뜬 상태(Haar+MediaPipe+EAR 검증) 프레임을 삽입합니다.
    """
    import subprocess
    import tempfile

    if not cover_image_path:
        if offset_ms is not None:
            if verify_frame_is_frontal_open(src_video_path, int(offset_ms), max_tier_rank=2) is None:
                offset_ms = pick_best_thumbnail_offset(src_video_path)
        else:
            offset_ms = pick_best_thumbnail_offset(src_video_path)

    os.makedirs(os.path.dirname(os.path.abspath(out_video_path)), exist_ok=True)
    sr = (
        subprocess.check_output(
            [
                "ffprobe", "-v", "error", "-select_streams", "a:0",
                "-show_entries", "stream=sample_rate",
                "-of", "default=noprint_wrappers=1:nokey=1", src_video_path,
            ]
        )
        .decode()
        .strip()
        or "48000"
    )

    tmp_cover = None
    try:
        if cover_image_path and os.path.exists(cover_image_path):
            cover_p = cover_image_path
        else:
            fd, tmp_cover = tempfile.mkstemp(suffix=".png", prefix="th_cover_")
            os.close(fd)
            subprocess.run(
                [
                    "ffmpeg", "-y", "-ss", f"{(offset_ms or 5000) / 1000.0:.3f}",
                    "-i", src_video_path, "-vframes", "1", tmp_cover,
                ],
                check=True,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            cover_p = tmp_cover

        fc = (
            "[0:v]fps=30,scale=1080:1920,format=yuv420p,setsar=1[v0];"
            "[2:v]fps=30,scale=1080:1920,format=yuv420p,setsar=1[v1];"
            "[v0][1:a][v1][2:a]concat=n=2:v=1:a=1[v][a]"
        )
        subprocess.run(
            [
                "ffmpeg", "-y", "-loop", "1", "-t", f"{cover_duration_sec:.2f}", "-i", cover_p,
                "-f", "lavfi", "-t", f"{cover_duration_sec:.2f}", "-i", f"anullsrc=r={sr}:cl=stereo",
                "-i", src_video_path, "-filter_complex", fc,
                "-map", "[v]", "-map", "[a]",
                "-c:v", "libx264", "-crf", "23", "-preset", "fast",
                "-c:a", "aac", "-b:a", "128k", "-movflags", "+faststart",
                out_video_path,
            ],
            check=True,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
    finally:
        if tmp_cover and os.path.exists(tmp_cover):
            os.remove(tmp_cover)

    return os.path.getsize(out_video_path) / (1024 * 1024)


if __name__ == "__main__":
    if len(sys.argv) < 2:
        print("Usage: python3 thumbnail_picker.py <video_path>")
        sys.exit(1)
    print(analyze_video_thumbnail(sys.argv[1]))
