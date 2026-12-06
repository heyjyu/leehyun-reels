#!/usr/bin/env python3
"""
미분적분학2 01~11강 누락분 46편 TikTok & Threads 일일 19:00 KST 릴레이 예약/발행 스크립트.
- 매 실행 시 Buffer의 TikTok·Threads(sent + scheduled)를 직접 조회하여:
  1) 이미 올라간 영상은 절대 중복 발행하지 않고,
  2) 한쪽 채널에만 누락된 영상도 자동으로 보충하며,
  3) Threads는 항상 0초 커버 프레임(*_th.mp4) 영상을 사용합니다.
- Buffer 무료 플랜 한도(채널당 scheduled 10개) 내에서 매일 최대 --daily-limit(기본 7)개씩 순차 릴레이 발행.
"""
import argparse
import json
import os
import sys
import time
from datetime import datetime, timedelta, timezone

BASE_DIR = "/Users/jiwoo/leehyun-reels"
sys.path.insert(0, BASE_DIR)

from buffer_scheduler import (
    get_organization_and_channels,
    get_posts_by_status,
    get_token,
    schedule_post_for_service,
    to_buffer_utc_iso,
)

KST = timezone(timedelta(hours=9))
MANIFEST_PATH = os.path.join(BASE_DIR, "backfill_01_11_full_manifest.json")
STATE_PATH = os.path.join(BASE_DIR, "backfill_full_state.json")
LOG_PATH = os.path.join(BASE_DIR, "backfill_daily_1900.log")
BUFFER_SCHEDULE_LIMIT = 10


def log(msg: str) -> None:
    ts = datetime.now(KST).strftime("%Y-%m-%d %H:%M:%S KST")
    line = f"[{ts}] {msg}"
    print(line, flush=True)
    with open(LOG_PATH, "a", encoding="utf-8") as f:
        f.write(line + "\n")


def load_json(path: str, default: dict) -> dict:
    if os.path.exists(path):
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    return default


def save_json(path: str, data: dict) -> None:
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
    os.replace(tmp, path)


def first_line(text: str) -> str:
    return (text or "").strip().splitlines()[0].strip() if text else ""


def norm_title(s: str) -> str:
    return "".join(c for c in (s or "").lower() if c.isalnum())


def has_title(title: str, title_set: set) -> bool:
    if title in title_set:
        return True
    nt = norm_title(title)[:14]
    return bool(nt) and any(nt in norm_title(x) or norm_title(x)[:14] in norm_title(title) for x in title_set)


def fetch_channel_titles(token: str, org_id: str, tt_id: str, th_id: str):
    tt_titles, th_titles = set(), set()
    for cid, is_th in [(tt_id, False), (th_id, True)]:
        posts = get_posts_by_status(
            token, org_id, statuses=["scheduled", "sent"], channel_ids=[cid], limit=100
        )
        for p in posts:
            t = first_line(p.get("text", ""))
            if not t:
                continue
            if not is_th:
                tt_titles.add(t)
            else:
                src = ((p.get("assets") or [{}])[0]).get("source", "")
                if "_th.mp4" in src:
                    th_titles.add(t)
    return tt_titles, th_titles


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--daily-limit", type=int, default=7)
    parser.add_argument("--poll-interval", type=int, default=45)
    parser.add_argument("--max-wait-sec", type=int, default=480)
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()

    manifest = load_json(MANIFEST_PATH, {})
    items = manifest.get("items", [])
    if not items:
        log("ERROR: manifest items empty")
        return 1

    state = load_json(STATE_PATH, {"completed": {}, "daily_counts": {}})
    state.setdefault("completed", {})
    state.setdefault("daily_counts", {})

    token = get_token()
    org_id, _, by_svc = get_organization_and_channels(token)
    tt_id = by_svc["tiktok"]["id"]
    th_id = by_svc["threads"]["id"]

    tt_titles, th_titles = fetch_channel_titles(token, org_id, tt_id, th_id)

    def pending_items():
        return [
            it for it in items
            if not (has_title(it["title"], tt_titles) and has_title(it["title"], th_titles))
        ]

    pending = pending_items()
    log(f"Start: total={len(items)}, tt_have={sum(1 for it in items if has_title(it['title'], tt_titles))}, th_have={sum(1 for it in items if has_title(it['title'], th_titles))}, pending={len(pending)}")
    if not pending:
        log("All 46 items present on both TikTok & Threads! Nothing to do.")
        return 0

    now_kst = datetime.now(KST)
    today_kst = now_kst.strftime("%Y-%m-%d")
    done_today = state["daily_counts"].get(today_kst, 0)
    log(f"Relay mode: date={today_kst}, done_today={done_today}/{args.daily_limit}")

    waited = 0
    while done_today < args.daily_limit:
        pending = pending_items()
        if not pending:
            log("All 46 items completed on both channels!")
            break

        sched_posts = get_posts_by_status(
            token, org_id, statuses=["scheduled"], channel_ids=[tt_id, th_id], limit=50
        )
        used_tt = sum(1 for p in sched_posts if p.get("channelId") == tt_id)
        used_th = sum(1 for p in sched_posts if p.get("channelId") == th_id)
        free_tt = max(0, BUFFER_SCHEDULE_LIMIT - used_tt)
        free_th = max(0, BUFFER_SCHEDULE_LIMIT - used_th)

        if free_tt <= 0 and free_th <= 0:
            if waited >= args.max_wait_sec:
                log(f"Timeout waiting for free Buffer slots (used_tt={used_tt}, used_th={used_th}). Exiting.")
                break
            log(f"Buffer slots full (tt={used_tt}, th={used_th}). Sleeping {args.poll_interval}s...")
            time.sleep(args.poll_interval)
            waited += args.poll_interval
            continue

        waited = 0
        scheduled_any = False
        now_kst = datetime.now(KST)
        wave_limit = args.daily_limit - done_today
        slot_idx = 0
        for item in pending:
            if slot_idx >= wave_limit:
                break
            need_tt = not has_title(item["title"], tt_titles)
            need_th = not has_title(item["title"], th_titles)
            if (need_tt and free_tt <= 0) or (need_th and free_th <= 0):
                continue

            due_dt = now_kst + timedelta(seconds=60 * (slot_idx + 1))
            due_utc = to_buffer_utc_iso(due_dt.isoformat())
            ok = _schedule_one(
                token, tt_id, th_id, item, due_dt.isoformat(), due_utc,
                tt_titles, th_titles, state, today_kst, args.dry_run
            )
            if ok:
                scheduled_any = True
                if need_tt:
                    free_tt -= 1
                if need_th:
                    free_th -= 1
                slot_idx += 1
                done_today = state["daily_counts"].get(today_kst, 0)

        if not scheduled_any:
            if waited >= args.max_wait_sec:
                log(f"No schedulable items with current free slots (free_tt={free_tt}, free_th={free_th}). Exiting.")
                break
            time.sleep(args.poll_interval)
            waited += args.poll_interval
        elif done_today < args.daily_limit and pending_items():
            log(f"Wave queued ({done_today}/{args.daily_limit}). Waiting {args.poll_interval}s for Buffer to send...")
            time.sleep(args.poll_interval)
            waited += args.poll_interval

    log(f"Finished run: date={today_kst}, done_today={state['daily_counts'].get(today_kst, 0)}")
    return 0


def _schedule_one(token, tt_id, th_id, item, due_kst_iso, due_utc,
                  tt_titles, th_titles, state, today_kst, dry_run) -> bool:
    iid = item["id"]
    title = item["title"].strip()
    url = item["github_raw_url"]
    th_url = item.get("threads_github_raw_url") or url
    offset = int(item.get("thumb_offset_ms", 3000))

    if dry_run:
        log(f"[DRY-RUN] Would schedule {iid} ({title}) at {due_kst_iso} (tt={not has_title(title, tt_titles)}, th={not has_title(title, th_titles)})")
        return True

    tt_pid = (state["completed"].get(iid) or {}).get("tiktok_post_id")
    th_pid = (state["completed"].get(iid) or {}).get("threads_post_id")

    if not has_title(title, tt_titles):
        res_tt = schedule_post_for_service(
            token, tt_id, "tiktok", item["tiktok_caption"], url, due_utc, thumbnail_offset=offset
        )
        if res_tt.get("__typename") != "PostActionSuccess":
            log(f"ERROR tiktok {iid}: {res_tt}")
            return False
        tt_pid = (res_tt.get("post") or {}).get("id")
        tt_titles.add(title)

    if not has_title(title, th_titles):
        res_th = schedule_post_for_service(
            token, th_id, "threads", item["threads_caption"], th_url, due_utc, thumbnail_offset=offset
        )
        if res_th.get("__typename") != "PostActionSuccess":
            log(f"ERROR threads {iid}: {res_th}")
            return False
        th_pid = (res_th.get("post") or {}).get("id")
        th_titles.add(title)

    state["completed"][iid] = {
        "order": item["order"],
        "title": title,
        "scheduled_at": due_kst_iso,
        "thumb_offset_ms": offset,
        "tiktok_post_id": tt_pid,
        "threads_post_id": th_pid,
    }
    state["daily_counts"][today_kst] = state["daily_counts"].get(today_kst, 0) + 1
    save_json(STATE_PATH, state)
    log(f"Scheduled [{item['order']}/46] {iid} ({title}) -> {due_kst_iso} (tt={tt_pid}, th={th_pid}, offset={offset}ms)")
    return True


if __name__ == "__main__":
    raise SystemExit(main())
