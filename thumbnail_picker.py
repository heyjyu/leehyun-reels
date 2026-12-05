#!/usr/bin/env python3
"""
이현 미적분 쇼츠/릴스 자동 썸네일 프레임 선정기 (MediaPipe FaceLandmarker + OpenCV).

인스타그램 수동 커버 36건 전수 분석 결과를 반영한 선정 기준:
  1순위 (teaching_open) : 판서(수식·도형)가 충분히 그려져 있고 강사가 정면~3/4 각도(|yaw| <= 46°)로
                          카메라/판서를 보며 눈을 또렷이 뜬 프레임 (중앙값 yaw ~36°, 판서 에지 밀도 반영)
  2순위 (profile_open)  : 측면 판서·지칭 포즈(46° < |yaw| <= 72°) + 보이는 눈 뜬 상태 (min blink <= 0.28)
  3순위 (fallback_face) : 얼굴 검출 프레임 중 눈 뜬/판서/선명도 최선
  Fallback (no_face)    : 판서 선명도가 가장 높은 중간 프레임 (빈 시작/엔딩 CTA 구간 제외)

특징:
  - 9:16 쇼츠의 상단 배너(0~28%)·엔딩 전환 카드(마지막 max(4.2s, min(7.2s, dur*0.35))) 구간 제외
  - 얼굴 점수뿐 아니라 칠판 판서 밀도(board_density)·선명도·눈 뜸·자막 비가림을 통합 점수화하여
    판서가 비어 있는 초반 1~3초 프레임 대신 수식·그래프가 완성된 핵심 프레임을 우선 선정
  - 3/4 각도(yaw > 22°)에서 먼 쪽 눈의 오탐(blink 높게 측정)을 보정해 보이는 눈 기준으로 평가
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
    # 흰색 자막 텍스트 + 어두운 반투명 자막 박스 비율
    white = (sub[:, :, 0] > 215) & (sub[:, :, 1] > 215) & (sub[:, :, 2] > 215)
    dark = (sub[:, :, 0] < 45) & (sub[:, :, 1] < 45) & (sub[:, :, 2] < 45)
    return float(white.mean()) > 0.008 and float(dark.mean()) > 0.10


def _eval_roi(
    landmarker,
    roi_bgr,
    board_density: float = 0.0,
    x_offset: int = 0,
    full_w: int = 0,
    has_subtitle: bool = False,
) -> Optional[dict]:
    """단일 BGR ROI에서 얼굴 랜드마크·Yaw·눈깜빡임·선명도·판서밀도를 종합 평가."""
    rh0, rw0 = roi_bgr.shape[:2]
    if rw0 > 540:
        scale = 540.0 / rw0
        det_bgr = cv2.resize(roi_bgr, (540, max(1, int(round(rh0 * scale)))), interpolation=cv2.INTER_AREA)
    else:
        det_bgr = roi_bgr
    rgb = cv2.cvtColor(det_bgr, cv2.COLOR_BGR2RGB)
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

    # 얼굴 중심 X (전체 폭 기준) 및 하단 자막 영역 침범 여부 확인
    cx_roi = (min(xs) + max(xs)) / 2.0
    cy_roi = (min(ys) + max(ys)) / 2.0
    fw_tot = full_w if full_w > 0 else rw
    cx_full = (x_offset + cx_roi * rw) / fw_tot
    edge_penalty = -0.8 if (cx_full < 0.05 or cx_full > 0.95) else 0.0
    subtitle_penalty = -0.8 if cy_roi > 0.85 else 0.0
    if has_subtitle:
        subtitle_penalty -= 1.0  # 자막 없는 프레임 우선 선정
    blur_penalty = -1.2 if sharpness < 110.0 else 0.0

    # 판서 밀도 보너스 (0.025~0.055 구간에 비례) 및 선명도 보너스
    board_bonus = min(board_density / 0.045, 1.35) * 2.2
    sharp_bonus = min(sharpness, 650.0) / 650.0 * 1.1

    # 눈 뜸 평가: 정면(|yaw|<=22°) 1순위 → 준정면(<=36°) 2순위 → 3/4·측면(<=72°) 3순위
    if yaw_deg <= 22.0 and max_blink <= 0.35:
        tier_rank = 1
        tier_name = "frontal_open"
        eyes = 2
        eye_score = (1.0 - avg_blink) * 2.8
        yaw_score = (22.0 - yaw_deg) / 22.0 * 1.6
    elif yaw_deg <= 36.0 and min_blink <= 0.26:
        tier_rank = 2
        tier_name = "near_frontal_open"
        eyes = 2 if max_blink <= 0.38 else 1
        eye_score = (1.0 - min_blink) * 2.4 + (1.0 - min(max_blink, 0.7)) * 0.4
        yaw_score = (36.0 - yaw_deg) / 36.0 * 1.4
    elif yaw_deg <= 72.0 and min_blink <= 0.28:
        tier_rank = 3
        tier_name = "profile_open"
        eyes = 1
        eye_score = (1.0 - min_blink) * 2.2
        yaw_score = (72.0 - yaw_deg) / 72.0 * 1.1
    else:
        tier_rank = 4
        tier_name = "fallback_face"
        eyes = 1 if min_blink <= 0.42 else 0
        eye_score = (1.0 - min_blink) * 1.5
        yaw_score = max(0.0, (90.0 - yaw_deg) / 90.0) * 0.8

    score = eye_score + yaw_score + board_bonus + sharp_bonus + edge_penalty + subtitle_penalty + blur_penalty

    return {
        "tier_rank": tier_rank,
        "tier": tier_name,
        "eyes": eyes,
        "score": round(score, 4),
        "yaw_deg": round(yaw_deg, 1),
        "blink_l": round(blink_l, 3),
        "blink_r": round(blink_r, 3),
        "sharpness": round(sharpness, 1),
        "board_density": round(board_density, 4),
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
    while f_idx <= end_f:
        grabbed = cap.grab()
        if not grabbed:
            break
        if (f_idx - start_f) % step_f == 0:
            ok, frame = cap.retrieve()
            if not ok or frame is None:
                f_idx += 1
                continue
            h, w = frame.shape[:2]
            y0 = int(h * 0.28) if roi_y0 is None else max(0, roi_y0)
            y1 = int(h * 0.74) if roi_y1 is None else min(h, roi_y1)
            if y1 <= y0 + 40:
                y0, y1 = 0, h
            roi = frame[y0:y1, :]
            ms = int(round(f_idx / fps * 1000))

            b_dens = _board_density(frame, y0, min(h, int(h * 0.72)))
            has_sub = _has_bottom_subtitle(frame)
            if best_board is None or b_dens > best_board[0]:
                best_board = (b_dens, ms)

            hit = _eval_roi(landmarker, roi, board_density=b_dens, x_offset=0, full_w=w, has_subtitle=has_sub)
            if hit is None and tile_crops:
                for x0, x1 in ((int(w * 0.45), w), (0, int(w * 0.55)), (int(w * 0.22), int(w * 0.78))):
                    sub = _eval_roi(landmarker, roi[:, x0:x1], board_density=b_dens, x_offset=x0, full_w=w)
                    if sub is not None:
                        hit = sub
                        break

            if hit is not None:
                # 극초반(1.8초 미만)인데 판서 밀도가 낮으면 살짝 감점해 판서 완성 구간을 우선
                if ms < 1800 and b_dens < 0.025:
                    hit["score"] = round(hit["score"] - 0.8, 4)
                hit["offset_ms"] = ms
                candidates.append(hit)
        f_idx += 1

    return candidates, (best_board[1], best_board[0]) if best_board else None


def analyze_video_thumbnail(
    video_path: str,
    step_sec: float = 0.50,
    exclude_start_sec: float = 0.6,
    exclude_end_sec: Optional[float] = None,
    default_offset_ms: int = 5000,
    model_path: str = DEFAULT_MODEL_PATH,
    roi_y0: Optional[int] = None,
    roi_y1: Optional[int] = None,
) -> Dict[str, Any]:
    """영상을 스캔하여 판서 완성도 + 강사 눈 뜸·각도를 종합 반영한 최적 thumbnailOffset(ms) 반환."""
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
        candidates, best_board = _run_with_conf(0.20, step_sec, tiles=False)
        tier1_count = sum(1 for c in candidates if c["tier_rank"] == 1)
        if tier1_count < 3:
            # 2차 정밀 탐색: 좌/우 확대 타일 + 더 촘촘한 간격 + 낮은 임계값
            fine_step = min(0.25, step_sec)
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
        "frontal_open": "정면 눈 뜬 상태+판서",
        "near_frontal_open": "준정면 눈 뜬 상태+판서",
        "three_quarter_open": "3/4 각도 눈 뜬 상태+판서",
        "profile_open": "측면 눈 뜬 상태+판서",
        "fallback_face": "얼굴 검출 최선 프레임",
    }
    best["reason"] = (
        f"{labels.get(best['tier'], best['tier'])} "
        f"(t={best['offset_ms']}ms, yaw={best['yaw_deg']}°, blink={best['blink_l']}/{best['blink_r']}, "
        f"board={best.get('board_density', 0):.3f})"
    )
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
    판서 완성도 + 정면/3/4/측면 눈 뜬 최적 프레임을 분석해 out_jpg로 저장하고 메타 반환.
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
    영상 맨 앞(0.1초)에 정면/측면 눈 뜬 상태(가능한 한 무자막) 프레임을 삽입합니다.
    반환값: 생성된 파일 크기(MB).
    """
    import subprocess
    import tempfile

    if offset_ms is None and not cover_image_path:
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
