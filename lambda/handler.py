"""
handler.py (v3.0)
─────────────────
AWS Lambda 핸들러 - EC2 DB 기반 사용자 키워드 조회 → Google 뉴스 RSS 수집 → 백엔드 적재

변경 사항 (v3.0):
    - 기존 하드코딩 KEYWORDS 제거
    - 백엔드 내부 API(GET /internal/keywords)에서 오늘 수집 대상 키워드 동적 조회
    - Google 뉴스 RSS 수집 후 백엔드(POST /internal/articles)에 저장 (옵션: S3 백업)
    - 또는 BACKEND_INTERNAL_URL만 설정하고 EC2 자체 수집 트리거(POST /internal/collect)도 지원

환경변수:
    BACKEND_INTERNAL_URL - ALB 또는 EC2 백엔드 URL (예: http://my-alb-xxx.ap-northeast-2.elb.amazonaws.com)
    INTERNAL_API_TOKEN   - 백엔드 .env의 INTERNAL_API_TOKEN과 동일한 시크릿 값
    S3_BUCKET_NAME       - (선택) 수집 원본 백업용 S3 버킷 이름
    AWS_REGION           - 리전 (기본값: ap-northeast-2)
"""

import json
import logging
import os
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone

import boto3
import feedparser

logger = logging.getLogger()
logger.setLevel(logging.INFO)

KST = timezone(timedelta(hours=9))
BACKEND_INTERNAL_URL = os.environ.get("BACKEND_INTERNAL_URL", "").rstrip("/")
INTERNAL_API_TOKEN = os.environ.get("INTERNAL_API_TOKEN", "")
S3_BUCKET_NAME = os.environ.get("S3_BUCKET_NAME", "")
AWS_REGION = os.environ.get("AWS_REGION", "ap-northeast-2")
MAX_ARTICLES_PER_KEYWORD = int(os.environ.get("MAX_ARTICLES_PER_KEYWORD", "25"))


def _http_json(method: str, path: str, payload: dict | None = None) -> dict:
    if not BACKEND_INTERNAL_URL or not INTERNAL_API_TOKEN:
        raise RuntimeError("BACKEND_INTERNAL_URL 및 INTERNAL_API_TOKEN 환경변수가 필요합니다.")

    url = f"{BACKEND_INTERNAL_URL}{path}"
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8") if payload is not None else None
    headers = {
        "X-Internal-Token": INTERNAL_API_TOKEN,
        "Content-Type": "application/json; charset=utf-8",
    }
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    with urllib.request.urlopen(req, timeout=30) as resp:
        return json.loads(resp.read().decode("utf-8"))


def fetch_active_keywords() -> list[str]:
    """백엔드 DB에서 오늘 수집해야 할 사용자 키워드 목록을 가져온다."""
    res = _http_json("GET", "/internal/keywords")
    keywords = res.get("keywords", [])
    logger.info("DB에서 조회한 활성 키워드 %d개: %s", len(keywords), keywords)
    return keywords


def build_rss_url(keyword: str) -> str:
    encoded = urllib.parse.quote(keyword)
    return f"https://news.google.com/rss/search?q={encoded}&hl=ko&gl=KR&ceid=KR:ko"


def fetch_keyword_news(keyword: str) -> list[dict]:
    feed = feedparser.parse(build_rss_url(keyword))
    if not getattr(feed, "entries", None):
        return []

    articles = []
    for entry in feed.entries[:MAX_ARTICLES_PER_KEYWORD]:
        link = (entry.get("link") or "").strip()
        if not link:
            continue
        articles.append(
            {
                "title": (entry.get("title") or "제목 없음").strip(),
                "link": link,
                "published": (entry.get("published") or "").strip(),
                "source": entry.source.title if hasattr(entry, "source") else "Google News",
                "keyword": keyword,
            }
        )
    return articles


def save_backup_to_s3(articles: list[dict], today_str: str) -> bool:
    if not S3_BUCKET_NAME:
        return False
    try:
        s3 = boto3.client("s3", region_name=AWS_REGION)
        key = f"news/daily/{today_str}.json"
        payload = {
            "collected_date": today_str,
            "collected_at": datetime.now(timezone.utc).isoformat(),
            "count": len(articles),
            "articles": articles,
        }
        s3.put_object(
            Bucket=S3_BUCKET_NAME,
            Key=key,
            Body=json.dumps(payload, ensure_ascii=False),
            ContentType="application/json; charset=utf-8",
        )
        return True
    except Exception as exc:
        logger.warning("S3 백업 실패 (무시됨): %s", exc)
        return False


def lambda_handler(event: dict, context) -> dict:
    """AWS EventBridge 일일 스케줄러(예: 매일 06:00 KST) 진입점."""
    today_str = datetime.now(KST).date().isoformat()
    keywords = fetch_active_keywords()
    if not keywords:
        return {
            "statusCode": 200,
            "body": json.dumps({"status": "empty", "message": "수집 대상 키워드 없음"}, ensure_ascii=False),
        }

    collected: list[dict] = []
    for kw in keywords:
        try:
            collected.extend(fetch_keyword_news(kw))
        except Exception as exc:
            logger.error("[%s] RSS 파싱 오류: %s", kw, exc)

    ingest_res = _http_json(
        "POST",
        "/internal/articles",
        {"target_date": today_str, "articles": collected},
    )
    s3_saved = save_backup_to_s3(collected, today_str)

    return {
        "statusCode": 200,
        "body": json.dumps(
            {
                "date": today_str,
                "keywords": keywords,
                "parsed_count": len(collected),
                "ingest_result": ingest_res,
                "s3_saved": s3_saved,
            },
            ensure_ascii=False,
        ),
    }
