#!/usr/bin/env python3
"""Buffer GraphQL API를 통한 이현 미적분 멀티플랫폼(Instagram · Threads · TikTok) 자동 예약 모듈."""
import json
import os
import re
import sys
from datetime import datetime, timezone
from typing import Dict, List, Optional, Tuple

import requests

HERE = os.path.dirname(os.path.abspath(__file__))
BUFFER_API = "https://api.buffer.com"
RAW_GITHUB_BASE = "https://raw.githubusercontent.com/heyjyu/leehyun-reels/master"
TARGET_ACCOUNT_NAME = "leehyun_calc"
SUPPORTED_SERVICES = ("instagram", "threads", "tiktok")


def get_token() -> str:
    tok_file = os.path.join(HERE, "buffer_token.txt")
    if os.path.exists(tok_file):
        with open(tok_file, "r", encoding="utf-8") as f:
            t = f.read().strip()
            if t:
                return t
    return os.environ.get("BUFFER_ACCESS_TOKEN", "")


def gql_request(token: str, query: str, variables: Optional[dict] = None) -> dict:
    headers = {
        "Authorization": f"Bearer {token}",
        "Content-Type": "application/json",
    }
    r = requests.post(
        BUFFER_API,
        headers=headers,
        json={"query": query, "variables": variables or {}},
        timeout=30,
    )
    r.raise_for_status()
    res = r.json()
    if "errors" in res:
        raise RuntimeError(f"GraphQL Error: {res['errors']}")
    return res.get("data", {})


def get_organization_and_channels(
    token: str, account_name: str = TARGET_ACCOUNT_NAME
) -> Tuple[str, List[dict], Dict[str, dict]]:
    """현재 Buffer 조직 ID와 채널 목록 및 service별(instagram/threads/tiktok) 매핑을 반환."""
    acc = gql_request(token, "query { account { organizations { id name } } }")
    orgs = acc["account"]["organizations"]
    if not orgs:
        raise RuntimeError("조직(Organization)을 찾을 수 없습니다.")
    org_id = orgs[0]["id"]

    q = """
    query GetChannels($input: ChannelsInput!) {
      channels(input: $input) {
        id
        name
        service
        serviceId
        type
        isDisconnected
        isLocked
      }
    }
    """
    channels = gql_request(token, q, {"input": {"organizationId": org_id}}).get("channels", [])
    by_service: Dict[str, dict] = {}
    for svc in SUPPORTED_SERVICES:
        matched = next(
            (
                c
                for c in channels
                if c.get("service") == svc and (c.get("name") or "").lower() == account_name.lower()
            ),
            None,
        )
        if not matched:
            matched = next((c for c in channels if c.get("service") == svc), None)
        if matched:
            by_service[svc] = matched
    return org_id, channels, by_service


def get_channels(token: str) -> List[dict]:
    _, channels, _ = get_organization_and_channels(token)
    return channels


def get_posts_by_status(
    token: str,
    org_id: str,
    statuses: Optional[List[str]] = None,
    channel_ids: Optional[List[str]] = None,
    limit: int = 50,
) -> List[dict]:
    """Buffer 조직 내 scheduled/sent 포스트 목록을 조회한다."""
    q = """
    query GetPosts($input: PostsInput!, $first: Int) {
      posts(input: $input, first: $first) {
        edges {
          node {
            id
            channelId
            status
            dueAt
            sentAt
            text
            assets {
              __typename
              ... on VideoAsset {
                source
              }
            }
          }
        }
      }
    }
    """
    filt: dict = {}
    if statuses:
        filt["status"] = statuses
    if channel_ids:
        filt["channelIds"] = channel_ids
    data = gql_request(
        token,
        q,
        {"input": {"organizationId": org_id, "filter": filt}, "first": limit},
    )
    return [e["node"] for e in data.get("posts", {}).get("edges", [])]


def count_hashtags(text: str) -> int:
    return len(re.findall(r"#[^\s#]+", text or ""))


def strip_shorts_suffix(title: str) -> str:
    return re.sub(r"\s*#shorts\b", "", title or "", flags=re.IGNORECASE).strip()


def extract_hashtags_from_text(text: str, limit: int = 5) -> List[str]:
    raw = re.findall(r"#[^\s#]+", text or "")
    seen = set()
    out: List[str] = []
    for tag in raw:
        if tag.lower() in ("#shorts", "#short"):
            continue
        if tag not in seen:
            seen.add(tag)
            out.append(tag)
        if len(out) >= limit:
            break
    return out


UNISTUDY_COURSE_URLS = {
    "final": "https://www.unistudy.co.kr/course/detail/12515",    # 다변수 미적분 기말
    "midterm": "https://www.unistudy.co.kr/course/detail/12495",  # 다변수 미적분 중간
    "calc2": "https://www.unistudy.co.kr/course/detail/11473",    # 미적분학 2
    "calc1": "https://www.unistudy.co.kr/course/detail/11463",    # 미적분학 1
}


def resolve_unistudy_url(course_key: str = "calc2") -> str:
    if course_key in UNISTUDY_COURSE_URLS:
        return UNISTUDY_COURSE_URLS[course_key]
    k = (course_key or "").lower()
    if k.startswith("f") or "기말" in k or "final" in k:
        return UNISTUDY_COURSE_URLS["final"]
    if k.startswith("m") or "중간" in k or "midterm" in k:
        return UNISTUDY_COURSE_URLS["midterm"]
    return UNISTUDY_COURSE_URLS["calc2"]


def build_platform_captions(
    title: str,
    intro: str,
    tags: Optional[List[str]] = None,
    footer_tags_source: str = "",
    course_key: str = "calc2",
    unistudy_url: Optional[str] = None,
) -> Dict[str, str]:
    """하나의 쇼츠 제목/인트로/태그로부터 Instagram, Threads, TikTok 맞춤 본문을 생성(유니스터디 강의 링크 필수 포함)."""
    clean_title = strip_shorts_suffix(title)
    clean_intro = (intro or "").strip()
    # 우선순위: 명시 URL > config footer 내 강좌 URL > course_key 매핑
    if not unistudy_url:
        m = re.search(r"https://www\.unistudy\.co\.kr/course/detail/\d+", footer_tags_source or "")
        if m:
            unistudy_url = m.group(0)
    u_url = unistudy_url or resolve_unistudy_url(course_key)

    extracted = extract_hashtags_from_text(footer_tags_source, limit=5)
    if not extracted and tags:
        extracted = [
            f"#{t.replace(' ', '')}"
            for t in tags
            if t.lower() not in ("shorts", "short", "쇼츠")
        ][:4]
    if not extracted:
        extracted = ["#미적분", "#대학수학", "#이현미적분"]

    # Instagram: 최대 5개 해시태그 엄수 + 유니스터디 정규강의 직링크 (타 채널에서는 유튜브 링크 미포함)
    ig_tags = ["#릴스"] + [t for t in extracted if t != "#릴스"]
    ig_tags = ig_tags[:5]
    ig_caption = (
        f"{clean_title}\n\n"
        f"{clean_intro}\n\n"
        f"📚 유니스터디 정규강의: {u_url}\n\n"
        "메가스터디 대학인강 유니스터디 · 이현 교수님\n"
        + " ".join(ig_tags)
    )

    # Threads: 500자 제한 + 클릭 가능한 유니스터디 링크 (타 채널에서는 유튜브 링크 미포함)
    th_tags = " ".join([t for t in extracted if t not in ("#릴스", "#Shorts")][:3])
    th_footer = (
        f"\n\n📚 유니스터디 정규강의: {u_url}\n"
        f"{th_tags}"
    ).rstrip()
    th_body = f"{clean_title}\n\n{clean_intro}".strip()
    max_body = 490 - len(th_footer)
    if len(th_body) > max_body:
        th_body = th_body[: max(0, max_body - 1)].rstrip() + "…"
    threads_caption = f"{th_body}{th_footer}"

    # TikTok: 간결한 후킹 + 유니스터디 강의 링크 + 5개 이하 해시태그 (타 채널에서는 유튜브 링크 미포함)
    tt_tags = [t for t in extracted if t != "#릴스"][:4]
    if "#틱톡" not in tt_tags and len(tt_tags) < 5:
        tt_tags.append("#이현미적분")
    tt_tags = list(dict.fromkeys(tt_tags))[:5]
    tiktok_caption = (
        f"{clean_title}\n\n"
        f"{clean_intro}\n\n"
        f"📚 유니스터디 정규강의: {u_url}\n"
        + " ".join(tt_tags)
    )

    return {
        "instagram": ig_caption,
        "threads": threads_caption,
        "tiktok": tiktok_caption,
    }


def to_buffer_utc_iso(iso_str: str) -> str:
    dt = datetime.fromisoformat(iso_str.replace("Z", "+00:00"))
    dt_utc = dt.astimezone(timezone.utc)
    return dt_utc.strftime("%Y-%m-%dT%H:%M:%S.000Z")


def _resolve_local_video_path(video_url: Optional[str], video_path: Optional[str] = None) -> Optional[str]:
    """로컬 파일 경로가 없어도 RAW_GITHUB_BASE URL에서 ~/leehyun-reels 내 로컬 MP4를 찾아낸다."""
    if video_path and os.path.exists(video_path):
        return video_path
    if video_url and video_url.startswith(RAW_GITHUB_BASE + "/"):
        from urllib.parse import unquote
        rel = unquote(video_url[len(RAW_GITHUB_BASE) + 1 :])
        cand = os.path.join(HERE, rel)
        if os.path.exists(cand):
            return cand
    return None


def _ensure_thumbnail_offset(
    service: str,
    thumbnail_offset: Optional[int],
    video_url: Optional[str],
    video_path: Optional[str] = None,
) -> Optional[int]:
    """IG/TikTok 예약 시 정면 → 측면 눈 뜬 thumbnailOffset 자동 선정(고정값 3000ms 남용 방지)."""
    if service not in ("instagram", "tiktok"):
        return thumbnail_offset
    if thumbnail_offset is not None and int(thumbnail_offset) > 500:
        return int(thumbnail_offset)
    local_vp = _resolve_local_video_path(video_url, video_path)
    if local_vp:
        try:
            from thumbnail_picker import analyze_video_thumbnail
            info = analyze_video_thumbnail(local_vp)
            print(f"    🖼 Buffer 자동 썸네일 선정({service}): {info['offset_ms']}ms | {info.get('reason', '')}")
            return int(info["offset_ms"])
        except Exception as e:
            print(f"    ⚠️ thumbnail_picker 자동 분석 실패(기본값 사용): {e}")
    return int(thumbnail_offset) if thumbnail_offset is not None else 5000


def schedule_post_for_service(
    token: str,
    channel_id: str,
    service: str,
    text: str,
    video_url: str,
    due_iso: str,
    thumbnail_offset: Optional[int] = None,
    share_now: bool = False,
    video_path: Optional[str] = None,
) -> dict:
    """Instagram / Threads / TikTok 공통 Buffer GraphQL createPost 실행."""
    from course_links import assert_course_link
    assert_course_link(text, f"Buffer/{service}")  # 유니스터디 강좌 URL 없으면 예약 차단
    if service == "instagram":
        n_tags = count_hashtags(text)
        if n_tags > 5:
            raise ValueError(f"Instagram 해시태그는 최대 5개까지 허용됩니다 (현재 {n_tags}개).")
    elif service == "threads":
        if len(text) > 500:
            raise ValueError(f"Threads 본문은 최대 500자까지 허용됩니다 (현재 {len(text)}자).")

    resolved_offset = _ensure_thumbnail_offset(service, thumbnail_offset, video_url, video_path=video_path)

    mutation = """
    mutation CreatePost($input: CreatePostInput!) {
      createPost(input: $input) {
        __typename
        ... on PostActionSuccess {
          post {
            id
            dueAt
            status
          }
        }
        ... on InvalidInputError { message }
        ... on LimitReachedError { message }
        ... on NotFoundError { message }
        ... on UnauthorizedError { message }
        ... on UnexpectedError { message }
        ... on RestProxyError { code message link }
      }
    }
    """

    video_asset: dict = {"url": video_url}
    if service in ("instagram", "tiktok") and resolved_offset is not None:
        video_asset["metadata"] = {"thumbnailOffset": resolved_offset}

    if service == "instagram":
        metadata = {"instagram": {"type": "reel", "shouldShareToFeed": True}}
    elif service == "threads":
        metadata = {"threads": {"type": "post"}}
    elif service == "tiktok":
        metadata = {"tiktok": {"isAiGenerated": False}}
    else:
        raise ValueError(f"지원하지 않는 서비스입니다: {service}")

    payload = {
        "channelId": channel_id,
        "mode": "shareNow" if share_now else "customScheduled",
        "schedulingType": "automatic",
        "needsApproval": False,
        "text": text,
        "assets": [{"video": video_asset}],
        "metadata": metadata,
    }
    if not share_now:
        payload["dueAt"] = to_buffer_utc_iso(due_iso)

    res = gql_request(token, mutation, {"input": payload})
    return res.get("createPost", {})


def edit_post_for_service(
    token: str,
    post_id: str,
    service: str,
    text: Optional[str] = None,
    video_url: Optional[str] = None,
    thumbnail_offset: Optional[int] = None,
    due_iso: Optional[str] = None,
    video_path: Optional[str] = None,
) -> dict:
    """기존 예약 포스트(Instagram / Threads / TikTok)의 본문·영상·썸네일 오프셋을 수정."""
    if text is not None:
        if service == "instagram" and count_hashtags(text) > 5:
            raise ValueError("Instagram 해시태그는 최대 5개까지 허용됩니다.")
        if service == "threads" and len(text) > 500:
            raise ValueError("Threads 본문은 최대 500자까지 허용됩니다.")

    mutation = """
    mutation EditPost($input: EditPostInput!) {
      editPost(input: $input) {
        __typename
        ... on PostActionSuccess {
          post { id dueAt status text }
        }
        ... on InvalidInputError { message }
        ... on LimitReachedError { message }
        ... on NotFoundError { message }
        ... on UnauthorizedError { message }
        ... on UnexpectedError { message }
        ... on RestProxyError { code message link }
      }
    }
    """
    payload: dict = {"id": post_id}
    if text is not None:
        payload["text"] = text
    if due_iso is not None:
        payload["dueAt"] = to_buffer_utc_iso(due_iso)
    if video_url is not None:
        video_asset: dict = {"url": video_url}
        resolved_offset = _ensure_thumbnail_offset(service, thumbnail_offset, video_url, video_path=video_path)
        if service in ("instagram", "tiktok") and resolved_offset is not None:
            video_asset["metadata"] = {"thumbnailOffset": resolved_offset}
        payload["assets"] = [{"video": video_asset}]
    res = gql_request(token, mutation, {"input": payload})
    return res.get("editPost", {})


def schedule_reel(token, channel_id, text, video_url, due_iso, share_now=False, thumbnail_offset=None, video_path=None):
    """기존 호환용 Instagram 릴스 예약 래퍼."""
    return {
        "createPost": schedule_post_for_service(
            token=token,
            channel_id=channel_id,
            service="instagram",
            text=text,
            video_url=video_url,
            due_iso=due_iso,
            thumbnail_offset=thumbnail_offset,
            share_now=share_now,
            video_path=video_path,
        )
    }


def main():
    token = get_token()
    if not token:
        sys.exit("buffer_token.txt 또는 BUFFER_ACCESS_TOKEN 환경변수 필요.")

    org_id, channels, by_service = get_organization_and_channels(token)
    print(f"✅ Buffer 조직 ID: {org_id}")
    for svc in SUPPORTED_SERVICES:
        ch = by_service.get(svc)
        if ch:
            st = "연결해제됨" if ch.get("isDisconnected") else "정상"
            print(f"  - [{svc:9}] @{ch['name']} (ID: {ch['id']}, 상태: {st})")
        else:
            print(f"  - [{svc:9}] ⚠️ 미연결")
    return channels


if __name__ == "__main__":
    main()
