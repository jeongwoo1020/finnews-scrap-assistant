"""
main.py
───────
finnews-scrap-assistant FastAPI 백엔드 (v2.0)

변경 사항 (v2.0):
    - Redis 제거 → S3 + 서버 메모리 캐시로 전환
    - 시작 시 S3에서 latest.json 로드, 이후 1시간마다 자동 갱신
    - /news: 메모리 캐시에서 제목 텍스트 매칭으로 검색
    - POST /summarize: LLM(OpenAI) 호출 → What/Why/Next 구조 요약
    - 로그인/보관함/맞춤추천 제거

엔드포인트:
    GET  /health        - 헬스체크 (S3 연결 상태, 캐시 현황)
    GET  /news          - 기사 목록 조회 (?keyword=삼성전자)
    POST /summarize     - 기사 LLM 요약 (What/Why/Next)
"""

import asyncio
import json
import logging
import os
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from typing import Optional

import boto3
from botocore.exceptions import ClientError
from dotenv import load_dotenv
from fastapi import FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from openai import AsyncOpenAI
from pydantic import BaseModel

load_dotenv()

# ── 로거 ─────────────────────────────────────────────────────────
logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

# ── 환경변수 ─────────────────────────────────────────────────────
S3_BUCKET_NAME = os.getenv("S3_BUCKET_NAME", "")
AWS_REGION     = os.getenv("AWS_REGION", "ap-northeast-2")
S3_KEY         = "news/latest.json"
OPENAI_API_KEY = os.getenv("OPENAI_API_KEY", "")

CACHE_REFRESH_INTERVAL = 21600  # 6시간 (초)

# ── 메모리 캐시 상태 ─────────────────────────────────────────────
# Lambda가 S3에 기록한 latest.json을 FastAPI가 로드해서 메모리에 보관.
# 요청마다 S3 왕복 없이 즉시 반환. EC2 재시작 시 S3에서 복구.
_news_cache: list[dict] = []
_cache_meta: dict = {"collected_at": None, "count": 0}
_cache_lock = asyncio.Lock()


# ── S3 로드 ──────────────────────────────────────────────────────

def _s3_client():
    return boto3.client("s3", region_name=AWS_REGION)


async def refresh_cache_from_s3() -> bool:
    """
    S3의 latest.json을 읽어 메모리 캐시를 갱신한다.
    asyncio 이벤트 루프를 블로킹하지 않도록 run_in_executor 사용.
    """
    global _news_cache, _cache_meta

    if not S3_BUCKET_NAME:
        logger.warning("S3_BUCKET_NAME 미설정 — 캐시 갱신 건너뜀")
        return False

    def _fetch():
        s3 = _s3_client()
        resp = s3.get_object(Bucket=S3_BUCKET_NAME, Key=S3_KEY)
        return json.loads(resp["Body"].read().decode("utf-8"))

    try:
        loop = asyncio.get_event_loop()
        data = await loop.run_in_executor(None, _fetch)

        async with _cache_lock:
            _news_cache = data.get("articles", [])
            _cache_meta = {
                "collected_at": data.get("collected_at"),
                "count": data.get("count", len(_news_cache)),
            }

        logger.info(f"✅ 캐시 갱신 완료: {len(_news_cache)}건 (수집 시각: {_cache_meta['collected_at']})")
        return True

    except ClientError as e:
        code = e.response["Error"]["Code"]
        if code == "NoSuchKey":
            logger.warning("S3에 latest.json 없음 — Lambda가 아직 실행되지 않았을 수 있음")
        else:
            logger.error(f"S3 오류 ({code}): {e}")
        return False
    except Exception as e:
        logger.error(f"캐시 갱신 실패: {e}", exc_info=True)
        return False


async def _periodic_refresh():
    """1시간마다 캐시를 자동 갱신하는 백그라운드 태스크."""
    while True:
        await asyncio.sleep(CACHE_REFRESH_INTERVAL)
        logger.info("⏰ 주기적 캐시 갱신 시작")
        await refresh_cache_from_s3()


# ── FastAPI 라이프사이클 ─────────────────────────────────────────

@asynccontextmanager
async def lifespan(app: FastAPI):
    # 시작 시 S3에서 초기 로드
    logger.info("🚀 서버 시작 — S3에서 초기 캐시 로드")
    await refresh_cache_from_s3()

    # 1시간마다 자동 갱신 태스크 시작
    refresh_task = asyncio.create_task(_periodic_refresh())

    yield  # 서버 실행

    # 종료 시 태스크 정리
    refresh_task.cancel()
    try:
        await refresh_task
    except asyncio.CancelledError:
        pass


# ── 앱 초기화 ────────────────────────────────────────────────────
app = FastAPI(
    title="finnews-scrap-assistant API",
    description="Google 뉴스 RSS 기반 경제 뉴스 키워드 검색 + LLM 요약 서비스",
    version="2.0.0",
    lifespan=lifespan,
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],   # 배포 시 CloudFront 도메인으로 제한
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# ── OpenAI 클라이언트 ─────────────────────────────────────────────
openai_client = AsyncOpenAI(api_key=OPENAI_API_KEY) if OPENAI_API_KEY else None


# ── 헬스체크 ─────────────────────────────────────────────────────
@app.get("/health", tags=["System"])
async def health_check():
    """
    서버 상태 및 캐시 현황을 반환한다.
    배포 환경의 로드밸런서 / 모니터링 도구에서 활용.
    """
    return {
        "status": "ok",
        "cache": {
            "count": len(_news_cache),
            "collected_at": _cache_meta.get("collected_at"),
        },
        "s3_bucket": S3_BUCKET_NAME or "(미설정)",
        "llm_ready": openai_client is not None,
    }


# ── 캐시 수동 갱신 (관리용) ───────────────────────────────────────
@app.post("/cache/refresh", tags=["System"])
async def manual_refresh():
    """S3에서 캐시를 즉시 수동 갱신한다. (관리자용)"""
    success = await refresh_cache_from_s3()
    if not success:
        raise HTTPException(status_code=503, detail="S3 캐시 갱신 실패")
    return {"status": "ok", "count": len(_news_cache)}


# ── 뉴스 목록 조회 ───────────────────────────────────────────────
@app.get("/news", tags=["News"])
async def get_news(
    keyword: Optional[str] = None,
    limit: int = 50,
):
    """
    메모리 캐시에서 뉴스를 검색한다.

    keyword가 주어지면 기사 제목(title)에 keyword가 포함된 기사만 반환.
    수집 카테고리(경제/주식 등)에 상관없이 제목 텍스트 전체를 탐색하므로
    '삼성전자', '애플', '연준' 같은 구체적인 검색어도 동작한다.

    keyword 미입력 시 전체 기사 반환.
    """
    async with _cache_lock:
        articles = list(_news_cache)

    if keyword:
        articles = [
            a for a in articles
            if keyword.lower() in a.get("title", "").lower()
        ]

    # 발행일 기준 최신순 정렬
    articles.sort(key=lambda x: x.get("published", ""), reverse=True)
    articles = articles[:limit]

    return {
        "keyword": keyword,
        "count": len(articles),
        "news": articles,
    }


# ── LLM 요약 ─────────────────────────────────────────────────────

class SummarizeRequest(BaseModel):
    title: str
    link: str
    source: str
    published: str
    # TODO: 향후 기사 본문 크롤링 후 아래 필드 추가 예정
    # body: Optional[str] = None


class SummarizeResponse(BaseModel):
    title: str
    what: str   # 핵심 상황
    why: str    # 발생 이유
    next: str   # 시사점 / 전망


@app.post("/summarize", response_model=SummarizeResponse, tags=["News"])
async def summarize(req: SummarizeRequest):
    """
    기사 제목을 LLM에 전달하여 What / Why / Next 3단 구조 요약을 반환한다.

    현재는 제목 + 출처 정보만으로 LLM에 요청한다.
    TODO: 향후 기사 본문 크롤링 결과를 프롬프트에 추가하여 정확도 향상 예정.
    """
    if not openai_client:
        raise HTTPException(
            status_code=503,
            detail="OPENAI_API_KEY가 설정되지 않았습니다.",
        )

    prompt = f"""당신은 경제·금융 전문 애널리스트입니다.
아래 경제 뉴스 기사 정보를 바탕으로 핵심을 3단 구조로 분석해주세요.
반드시 JSON 형식으로만 응답하세요.

기사 제목: {req.title}
출처: {req.source}
발행일: {req.published}

응답 형식 (JSON):
{{
  "what": "핵심 상황을 1~2문장으로 설명",
  "why": "이 사건/발표의 배경과 원인을 1~2문장으로 설명",
  "next": "투자자/경제 주체 입장에서의 시사점과 전망을 1~2문장으로 설명"
}}"""

    try:
        response = await openai_client.chat.completions.create(
            model="gpt-4o-mini",
            messages=[{"role": "user", "content": prompt}],
            response_format={"type": "json_object"},
            temperature=0.3,
            max_tokens=500,
        )

        content = response.choices[0].message.content
        parsed = json.loads(content)

        return SummarizeResponse(
            title=req.title,
            what=parsed.get("what", ""),
            why=parsed.get("why", ""),
            next=parsed.get("next", ""),
        )

    except json.JSONDecodeError as e:
        raise HTTPException(status_code=500, detail=f"LLM 응답 파싱 오류: {e}")
    except Exception as e:
        logger.error(f"LLM 요약 실패: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail=f"LLM 요약 중 오류 발생: {str(e)}")
