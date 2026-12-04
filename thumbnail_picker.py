#!/usr/bin/env python3
"""
이현 미적분 쇼츠/릴스 자동 썸네일 프레임 선정기 (MediaPipe FaceLandmarker + OpenCV).

선정 우선순위:
  1순위 (frontal_open)      : 정면 (|yaw| <= 18°) + 양눈 뜬 상태 (max blink <= 0.35)
  2순위 (near_frontal_open) : 준정면 (|yaw| <= 32°) + 양눈 뜬 상태 (max blink <= 0.38)
  3순위 (profile_open)      : 측면 (|yaw| <= 65°) + 보이는 눈 뜬 상태 (min blink <= 0.38)
  4순위 (fallback_face)     : 얼굴 검출 프레임 중 눈 뜬/정면도 최선
  Fallback (no_face)        : 판서 선명도가 가장 높은 중간 프레임 (빈 시작/엔딩 CTA 구간 제외)

특징:
  - 9:16 쇼츠의 상단 배너(0~28%)·엔딩 전환 카드(마지막 max(4.2s, min(7.2s, dur*0.35))) 구간 제외
  - 전체 ROI 검출 실패 시 좌/우 타일 크롭(2x 줌 효과) 재탐색으로 작은/가장자리 얼굴까지 포착
  - Buffer(`thumbnailOffset` ms)와 YouTube(`thumbnails().set` JPG 추출) 공용 엔진으로 사용
"""

import math
import os
import sys
from pathlib import Path
from typing import Any, Dict, Optional

import cv2
import mediapipe as mp
from mediapipe.tasks import python as mp_python
from mediapipe.tasks.python import vision

HERE = os.path.dirname(os.path.abspath(__file__))
DEFAULT_MODEL_PATH = os.path.join(HERE, "models", "face_landmarker.task")


def _extract_yaw_deg(mat) -> float:
    """4x4 facial transformation matrix에서 Yaw(좌우 회전 각도, degree) 추출."""
    return abs(math.degrees(math.atan2(float(mat[0, 2]), float(mat[2, 2]))))


def _eval_roi(landmarker, roi_bgr) -> Optional[dict]:
    """단일 BGR ROI에서 얼굴 랜드마크·Yaw·눈깜빡임·선명도를 평가한다."""
    rh0, rw0 = roi_bgr.shape[:2]
    if rw0 > 640:
        nh = max(2, int(round(rh0 * (640.0 / rw0))))
        roi_bgr = cv2.resize(roi_bgr, (640, nh), interpolation=cv2.INTER_AREA)
    rgb = cv2.cvtColor(roi_bgr, cv2.COLOR_BGR2RGB)
    mp_img = mp.Image(image_format=mp.ImageFormat.SRGB, data=rgb)
    res = landmarker.detect(mp_img)
    if not (res.face_landmarks and res.face_blendshapes):
        return None

    lm = res.face_landmarks[0]
    bs = {b.category_name: b.score for b in res.face_blendshapes[0]}
    blink_l = float(bs.get("eyeBlinkLeft", 0.5))
    blink_r = float(bs.get("eyeBlinkRight", 0.5))
    max_blink = max(blink_l, blink_r)
    min_blink = min(blink_l, blink_r)
    avg_blink = (blink_l + blink_r) / 2.0

    if res.facial_transformation_matrixes:
        yaw_deg = _extract_yaw_deg(res.facial_transformation_matrixes[0])
    else:
        d_left = abs(lm[1].x - lm[234].x)
        d_right = abs(lm[454].x - lm[1].x)
        yaw_deg = abs(d_left - d_right) / (d_left + d_right + 1e-6) * 70.0

    xs = [p.x for p in lm]
    ys = [p.y for p in lm]
    rh, rw = roi_bgr.shape[:2]
    fx1 = max(0, int(min(xs) * rw))
    fx2 = min(rw, int(max(xs) * rw))
    fy1 = max(0, int(min(ys) * rh))
    fy2 = min(rh, int(max(ys) * rh))
    sharpness = 0.0
    if fx2 > fx1 + 10 and fy2 > fy1 + 10:
        gray_face = cv2.cvtColor(roi_bgr[fy1:fy2, fx1:fx2], cv2.COLOR_BGR2GRAY)
        sharpness = float(cv2.Laplacian(gray_face, cv2.CV_64F).var())

    if yaw_deg <= 18.0 and max_blink <= 0.35:
        tier_rank = 1
        tier_name = "frontal_open"
        eyes = 2
        score = (18.0 - yaw_deg) / 18.0 * 2.0 + (1.0 - avg_blink) * 3.0 + min(sharpness, 400.0) / 800.0
    elif yaw_deg <= 32.0 and max_blink <= 0.38:
        tier_rank = 2
        tier_name = "near_frontal_open"
        eyes = 2
        score = (32.0 - yaw_deg) / 32.0 * 1.8 + (1.0 - avg_blink) * 2.8 + min(sharpness, 400.0) / 800.0
    elif yaw_deg <= 65.0 and min_blink <= 0.38:
        tier_rank = 3
        tier_name = "profile_open"
        eyes = 1
        score = (65.0 - yaw_deg) / 65.0 * 1.5 + (1.0 - min_blink) * 2.5 + min(sharpness, 400.0) / 800.0
    else:
        tier_rank = 4
        tier_name = "fallback_face"
        eyes = 1 if min_blink <= 0.42 else 0
        score = max(0.0, (90.0 - yaw_deg) / 90.0) + (1.0 - min_blink) * 1.5

    return {
        "tier_rank": tier_rank,
        "tier": tier_name,
        "eyes": eyes,
        "score": round(score, 4),
        "yaw_deg": round(yaw_deg, 1),
        "blink_l": round(blink_l, 3),
        "blink_r": round(blink_r, 3),
        "sharpness": round(sharpness, 1),
    }


def _scan_pass(
    cap,
    landmarker,
    start_t: float,
    end_t: float,
    step_sec: float,
    roi_y0: Optional[int],
    roi_y1: Optional[int],
    tile_crops: bool = False,
) -> tuple[list[dict], Optional[tuple[int, float]]]:
    candidates: list[dict] = []
    best_board: Optional[tuple[float, int]] = None

    fps = cap.get(cv2.CAP_PROP_FPS) or 30.0
    start_f = max(0, int(round(start_t * fps)))
    end_f = max(start_f, int(round(end_t * fps)))
    step_f = max(1, int(round(step_sec * fps)))

    cap.set(cv2.CAP_PROP_POS_FRAMES, start_f)
    f_idx = start_f
    found_frontal = False
    while f_idx <= end_f:
        ok = cap.grab()
        if not ok:
            break
        if (f_idx - start_f) % step_f == 0:
            ok_d, frame = cap.retrieve()
            if ok_d and frame is not None:
                h, w = frame.shape[:2]
                y1 = max(0, roi_y0) if roi_y0 is not None else int(h * 0.25)
                y2 = min(h, roi_y1) if roi_y1 is not None else int(h * 0.80)
                if y2 <= y1 + 40:
                    y1, y2 = int(h * 0.20), int(h * 0.85)
                roi = frame[y1:y2, :]

                edge_score = float(cv2.Laplacian(cv2.cvtColor(roi, cv2.COLOR_BGR2GRAY), cv2.CV_64F).var())
                ms = int(round((f_idx / fps) * 1000.0))
                if best_board is None or edge_score > best_board[0]:
                    best_board = (edge_score, ms)

                hit = _eval_roi(landmarker, roi)
                if hit is None and tile_crops and not found_frontal:
                    for x0, x1 in ((int(w * 0.45), w), (0, int(w * 0.55))):
                        sub = _eval_roi(landmarker, roi[:, x0:x1])
                        if sub is not None:
                            hit = sub
                            break

                if hit is not None:
                    hit["offset_ms"] = ms
                    candidates.append(hit)
                    if hit["tier_rank"] == 1:
                        found_frontal = True
        f_idx += 1

    return candidates, (best_board[1], best_board[0]) if best_board else None


def analyze_video_thumbnail(
    video_path: str,
    step_sec: float = 0.40,
    exclude_start_sec: float = 0.6,
    exclude_end_sec: Optional[float] = None,
    default_offset_ms: int = 5000,
    model_path: str = DEFAULT_MODEL_PATH,
    roi_y0: Optional[int] = None,
    roi_y1: Optional[int] = None,
) -> Dict[str, Any]:
    """영상을 스캔하여 정면 → 준정면 → 측면 눈 뜬 상태의 최적 thumbnailOffset(ms)와 진단 정보를 반환."""
    vp = str(video_path or "")
    if not vp or not os.path.exists(vp):
        return {
            "offset_ms": default_offset_ms,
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

    # 엔딩 전환 카드(보통 마지막 3.8~6.8초) 구간은 썸네일 후보에서 제외
    eff_end_excl = exclude_end_sec if exclude_end_sec is not None else min(7.2, max(4.2, duration * 0.35))
    start_t = min(exclude_start_sec, max(0.0, duration * 0.08))
    end_t = max(start_t + 0.5, duration - eff_end_excl)
    if duration <= eff_end_excl + 1.5:
        start_t = min(0.4, max(0.0, duration * 0.1))
        end_t = max(start_t + 0.5, duration - 1.5)

    def _run_with_conf(conf: float, step: float, tiles: bool):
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
            return _scan_pass(cap, lm, start_t, end_t, step, roi_y0, roi_y1, tile_crops=tiles)

    try:
        candidates, best_board = _run_with_conf(0.22, step_sec, tiles=False)
        has_good = any(c["tier_rank"] <= 3 for c in candidates)
        if not has_good:
            # 2차 정밀 탐색: 좌/우 확대 타일 + 더 촘촘한 간격 + 낮은 임계값
            fine_step = min(0.22, step_sec)
            c2, b2 = _run_with_conf(0.14, fine_step, tiles=True)
            if c2:
                candidates.extend(c2)
            if best_board is None and b2 is not None:
                best_board = b2
    finally:
        cap.release()

    if not candidates:
        board_ms = best_board[0] if best_board else (
            int(min(default_offset_ms, max(1000, (duration * 0.45) * 1000))) if duration > 3 else 1000
        )
        return {
            "offset_ms": board_ms,
            "tier": "fallback_board" if best_board else "fallback_no_face",
            "eyes": 0,
            "yaw_deg": None,
            "blink_l": None,
            "blink_r": None,
            "reason": f"얼굴 미검출 — 판서 최선 프레임 사용 (t={board_ms}ms)",
        }

    candidates.sort(key=lambda c: (c["tier_rank"], -c["score"]))
    best = candidates[0]
    labels = {
        "frontal_open": "정면 눈 뜬 상태",
        "near_frontal_open": "준정면 눈 뜬 상태",
        "profile_open": "측면 눈 뜬 상태",
        "fallback_face": "얼굴 검출 최선 프레임",
    }
    best["reason"] = (
        f"{labels.get(best['tier'], best['tier'])} "
        f"(t={best['offset_ms']}ms, yaw={best['yaw_deg']}°, blink={best['blink_l']}/{best['blink_r']})"
    )
    return best


def pick_best_thumbnail_offset(video_path: str, default_offset_ms: int = 5000) -> int:
    """간편 래퍼: 최적 thumbnailOffset(ms) 정수만 반환."""
    return int(analyze_video_thumbnail(video_path, default_offset_ms=default_offset_ms)["offset_ms"])


def extract_best_thumbnail_jpg(
    video_path: str | Path,
    out_jpg: str | Path,
    step_sec: float = 0.30,
    exclude_end_sec: Optional[float] = None,
    roi_y0: Optional[int] = None,
    roi_y1: Optional[int] = None,
) -> Dict[str, Any]:
    """
    정면 → 준정면 → 측면 눈 뜬 최적 프레임을 분석해 out_jpg로 저장하고 메타 반환.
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
        "tier": info.get("tier"),
        "eyes": info.get("eyes", 0),
        "yaw_deg": info.get("yaw_deg"),
        "score": info.get("score", 0.0),
        "sharp": info.get("sharpness", 0.0),
        "reason": info.get("reason", ""),
    }


if __name__ == "__main__":
    if len(sys.argv) < 2:
        print("Usage: python3 thumbnail_picker.py <video_path>")
        sys.exit(1)
    print(analyze_video_thumbnail(sys.argv[1]))
