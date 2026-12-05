#!/usr/bin/env python3
"""
미분적분학2 01~11강 누락분 46편 TikTok & Threads 일일 19:00 KST 릴레이 예약/발행 스크립트.
- Buffer 무료 플랜 한도(채널당 scheduled 10개) 내에서 매일 최대 --daily-limit(기본 7)개씩 순차 릴레이 발행.
- 기존 예약된 기말 8편(12/06~12/13 18:00 KST)은 절대 건드리지 않음.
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


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--daily-limit", type=int, default=7)
    parser.add_argument("--pre-schedule-count", type=int, default=0,
                        help="즉시 N개만 지정 시각부터 1분 간격으로 사전 예약 후 종료")
    parser.add_argument("--start-time-kst", type=str, default="19:00",
                        help="--pre-schedule-count 사용 시 시작 HH:MM (KST)")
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

    # 기존 scheduled + sent 제목 수집 (중복 방지)
    existing_posts = get_posts_by_status(
        token, org_id, statuses=["scheduled", "sent"], channel_ids=[tt_id, th_id], limit=100
    )
    tt_titles = set()
    th_titles = set()
    for p in existing_posts:
        ch_id = (p.get("channel") or {}).get("id")
        t = first_line(p.get("text", ""))
        if not t:
            continue
        if ch_id == tt_id:
            tt_titles.add(t)
        elif ch_id == th_id:
            th_titles.add(t)

    # 이미 양쪽 채널에 올라간 항목은 state에 자동 반영
    for item in items:
        iid = item["id"]
        title = item["title"].strip()
        if iid not in state["completed"] and title in tt_titles and title in th_titles:
            state["completed"][iid] = {"auto_detected": True, "title": title}
            save_json(STATE_PATH, state)

    pending = [it for it in items if it["id"] not in state["completed"]]
    log(f"Start: total={len(items)}, completed={len(state['completed'])}, pending={len(pending)}")
    if not pending:
        log("All 46 items already completed! Nothing to do.")
        return 0

    now_kst = datetime.now(KST)
    today_kst = now_kst.strftime("%Y-%m-%d")

    if args.pre_schedule_count > 0:
        hh, mm = map(int, args.start_time_kst.split(":"))
        base_dt = now_kst.replace(hour=hh, minute=mm, second=0, microsecond=0)
        if base_dt <= now_kst:
            base_dt = now_kst + timedelta(minutes=1)
        sched_posts = get_posts_by_status(
            token, org_id, statuses=["scheduled"], channel_ids=[tt_id, th_id], limit=50
        )
        used_tt = sum(1 for p in sched_posts if (p.get("channel") or {}).get("id") == tt_id)
        used_th = sum(1 for p in sched_posts if (p.get("channel") or {}).get("id") == th_id)
        free_slots = max(0, BUFFER_SCHEDULE_LIMIT - max(used_tt, used_th))
        count = min(args.pre_schedule_count, free_slots, len(pending))
        log(f"Pre-schedule mode: used_tt={used_tt}, used_th={used_th}, free_slots={free_slots}, target={count}")
        for idx in range(count):
            item = pending[idx]
            due_dt = base_dt + timedelta(minutes=idx)
            due_utc = to_buffer_utc_iso(due_dt.isoformat())
            _schedule_one(token, tt_id, th_id, item, due_dt.isoformat(), due_utc,
                          tt_titles, th_titles, state, today_kst, args.dry_run)
        return 0

    # 일일 릴레이 모드
    done_today = state["daily_counts"].get(today_kst, 0)
    log(f"Relay mode: date={today_kst}, done_today={done_today}/{args.daily_limit}")
    waited = 0
    while done_today < args.daily_limit:
        pending = [it for it in items if it["id"] not in state["completed"]]
        if not pending:
            log("All items completed during relay!")
            break

        sched_posts = get_posts_by_status(
            token, org_id, statuses=["scheduled"], channel_ids=[tt_id, th_id], limit=50
        )
        used_tt = sum(1 for p in sched_posts if (p.get("channel") or {}).get("id") == tt_id)
        used_th = sum(1 for p in sched_posts if (p.get("channel") or {}).get("id") == th_id)
        free_slots = max(0, BUFFER_SCHEDULE_LIMIT - max(used_tt, used_th))

        if free_slots <= 0:
            if waited >= args.max_wait_sec:
                log(f"Timeout waiting for free Buffer slots (used_tt={used_tt}, used_th={used_th}). Exiting.")
                break
            log(f"Buffer slots full (tt={used_tt}, th={used_th}). Sleeping {args.poll_interval}s...")
            time.sleep(args.poll_interval)
            waited += args.poll_interval
            continue

        waited = 0
        need = min(free_slots, args.daily_limit - done_today, len(pending))
        batch = pending[:need]
        now_kst = datetime.now(KST)
        log(f"Scheduling wave of {len(batch)} items (free_slots={free_slots}, done_today={done_today}/{args.daily_limit})")

        for idx, item in enumerate(batch):
            due_dt = now_kst + timedelta(seconds=60 * (idx + 1))
            due_utc = to_buffer_utc_iso(due_dt.isoformat())
            ok = _schedule_one(token, tt_id, th_id, item, due_dt.isoformat(), due_utc,
                               tt_titles, th_titles, state, today_kst, args.dry_run)
            if ok:
                done_today = state["daily_counts"].get(today_kst, 0)

        if done_today < args.daily_limit and len(pending) > len(batch):
            log(f"Wave queued ({done_today}/{args.daily_limit}). Waiting {args.poll_interval}s for Buffer to send...")
            time.sleep(args.poll_interval)
            waited += args.poll_interval

    log(f"Finished run: date={today_kst}, done_today={state['daily_counts'].get(today_kst, 0)}, total_completed={len(state['completed'])}/{len(items)}")
    return 0


def _schedule_one(token, tt_id, th_id, item, due_kst_iso, due_utc,
                  tt_titles, th_titles, state, today_kst, dry_run) -> bool:
    iid = item["id"]
    title = item["title"].strip()
    url = item["github_raw_url"]
    offset = int(item.get("thumb_offset_ms", 3000))

    if dry_run:
        log(f"[DRY-RUN] Would schedule {iid} ({title}) at {due_kst_iso} (offset={offset}ms)")
        return True

    tt_pid = None
    th_pid = None
    if title not in tt_titles:
        res_tt = schedule_post_for_service(
            token, tt_id, "tiktok", item["tiktok_caption"], url, due_utc, thumbnail_offset=offset
        )
        if res_tt.get("__typename") != "PostActionSuccess":
            log(f"ERROR tiktok {iid}: {res_tt}")
            return False
        tt_pid = (res_tt.get("post") or {}).get("id")
        tt_titles.add(title)

    if title not in th_titles:
        res_th = schedule_post_for_service(
            token, th_id, "threads", item["threads_caption"], url, due_utc, thumbnail_offset=offset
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
