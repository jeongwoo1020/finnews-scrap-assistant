"""
main.py
───────
finnews-scrap-assistant FastAPI 백엔드

엔드포인트:
    GET /health          - 헬스체크 (Redis 연결 상태 포함)
    GET /news            - Redis에서 최신 뉴스 목록 조회
                          ?keyword=경제  (기본값: 전체)
    GET /news/{item_key} - 특정 뉴스 상세 조회
"""

import json
import redis as redis_lib

from fastapi import FastAPI, HTTPException, Query
from fastapi.middleware.cors import CORSMiddleware
from typing import Optional

from redis_client import redis_client

# ── 앱 초기화 ──────────────────────────────────────────────────
app = FastAPI(
    title="finnews-scrap-assistant API",
    description="Google 뉴스 RSS 기반 경제 뉴스 검색 및 스크랩 지원 서비스",
    version="0.1.0",
)

# CORS 설정 (S3+CloudFront 정적 호스팅 프론트엔드 허용)
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],   # 배포 시 CloudFront 도메인으로 교체
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


# ── 헬스체크 ────────────────────────────────────────────────────
@app.get("/health", tags=["System"])
def health_check():
    """
    서버 및 Redis 연결 상태를 반환한다.
    Redis에 PING이 실패할 경우 503을 반환하여 로드밸런서/모니터링 시스템이
    비정상 상태를 즉시 인지할 수 있게 한다.
    """
    try:
        redis_client.ping()
        redis_status = "ok"
    except redis_lib.ConnectionError:
        raise HTTPException(
            status_code=503,
            detail="Redis 연결 실패 - 컨테이너 상태를 확인하세요."
        )

    return {
        "status": "ok",
        "redis": redis_status,
    }


# ── 뉴스 목록 조회 ──────────────────────────────────────────────
@app.get("/news", tags=["News"])
def get_news(
    keyword: Optional[str] = Query(
        default=None,
        description="검색 키워드 (예: '경제', '삼성전자'). 미입력 시 전체 조회.",
        example="경제",
    ),
    limit: int = Query(
        default=50,
        ge=1,
        le=200,
        description="반환할 최대 기사 수 (1~200)",
    ),
):
    """
    Redis에 캐싱된 최신 뉴스를 조회한다.

    Lambda가 Google 뉴스 RSS를 수집하여 `news:<keyword>:<url>` 형태의 키로
    저장한다. keyword 파라미터로 특정 키워드 기사만 필터링 가능.

    - keyword 미입력: `news:*` 전체 조회
    - keyword 입력: `news:<keyword>:*` 패턴으로 필터링
    """
    try:
        if keyword:
            # 특정 키워드 기사만 조회
            pattern = f"news:{keyword}:*"
        else:
            # 전체 뉴스 조회
            pattern = "news:*"

        # SCAN으로 키 목록 조회 (KEYS 대신 SCAN - 프로덕션 안전)
        keys = list(redis_client.scan_iter(match=pattern, count=200))

        if not keys:
            return {"keyword": keyword, "count": 0, "news": []}

        # 파이프라인으로 배치 조회 (N번 왕복 → 1번 왕복)
        pipe = redis_client.pipeline()
        for key in keys[:limit]:
            pipe.get(key)
        raw_values = pipe.execute()

        news_list = []
        for key, raw in zip(keys[:limit], raw_values):
            if raw is None:
                # TTL 만료로 키는 있지만 값이 없는 경우 스킵
                continue
            try:
                item = json.loads(raw)
                item["_redis_key"] = key  # 상세 조회용 키 노출
                news_list.append(item)
            except json.JSONDecodeError:
                continue

        # 발행일 기준 내림차순 정렬 (최신순)
        news_list.sort(key=lambda x: x.get("published", ""), reverse=True)

        return {
            "keyword": keyword,
            "count": len(news_list),
            "news": news_list,
        }

    except redis_lib.RedisError as e:
        raise HTTPException(status_code=503, detail=f"Redis 오류: {str(e)}")


# ── 뉴스 상세 조회 ──────────────────────────────────────────────
@app.get("/news/detail", tags=["News"])
def get_news_detail(
    redis_key: str = Query(..., description="조회할 Redis 키 (news:keyword:url 형식)")
):
    """
    Redis 키로 특정 뉴스 1건의 상세 정보를 조회한다.
    목록 조회(/news)에서 반환된 `_redis_key` 값을 그대로 사용.
    """
    try:
        raw = redis_client.get(redis_key)
    except redis_lib.RedisError as e:
        raise HTTPException(status_code=503, detail=f"Redis 오류: {str(e)}")

    if raw is None:
        raise HTTPException(
            status_code=404,
            detail="해당 기사를 찾을 수 없습니다. TTL이 만료되었거나 존재하지 않는 키입니다.",
        )

    item = json.loads(raw)
    ttl = redis_client.ttl(redis_key)  # 남은 TTL(초) 반환
    item["_ttl_remaining_seconds"] = ttl

    return item
