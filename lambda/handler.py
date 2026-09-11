"""
handler.py
──────────
AWS Lambda 핸들러 - Google 뉴스 RSS 수집 → S3 저장

트리거: AWS EventBridge 스케줄러 (1시간 주기)
역할:
    1. 광범위한 경제 키워드로 Google 뉴스 RSS 피드를 수집
    2. 기사 전체를 하나의 JSON 파일로 병합, S3에 저장
    3. FastAPI 백엔드가 이 파일을 주기적으로 로드하여 메모리 캐시 갱신

S3 저장 경로: s3://{S3_BUCKET_NAME}/news/latest.json

환경변수 (Lambda 콘솔에서 설정):
    S3_BUCKET_NAME - 저장 대상 S3 버킷 이름
    AWS_REGION     - 리전 (기본값: ap-northeast-2)

로컬 테스트:
    S3_BUCKET_NAME=my-bucket python handler.py
    (→ AWS CLI 자격증명 필요, 또는 IAM 역할 환경에서 실행)
"""

import json
import logging
import os
import urllib.parse
from datetime import datetime, timezone

import boto3
import feedparser

# ── 로거 ────────────────────────────────────────────────────────
logger = logging.getLogger()
logger.setLevel(logging.INFO)

# ── 환경변수 ─────────────────────────────────────────────────────
S3_BUCKET_NAME = os.environ.get("S3_BUCKET_NAME", "")
AWS_REGION     = os.environ.get("AWS_REGION", "ap-northeast-2")
S3_KEY         = "news/latest.json"   # FastAPI가 읽는 고정 경로

# ── 수집 설정 ────────────────────────────────────────────────────
# 넓은 카테고리 키워드로 캐시 풀 확보
# FastAPI는 이 전체 캐시에서 제목(title) 텍스트 매칭으로 필터링
KEYWORDS = ["IT", "AI", "AX", "DX", "디지털", "인공지능", "빅데이터", "클라우드", "핀테크"]
MAX_ARTICLES_PER_KEYWORD = 50


# ── RSS 수집 ─────────────────────────────────────────────────────

def build_rss_url(keyword: str) -> str:
    encoded = urllib.parse.quote(keyword)
    return f"https://news.google.com/rss/search?q={encoded}&hl=ko&gl=KR&ceid=KR:ko"


def fetch_keyword_news(keyword: str) -> list[dict]:
    """단일 키워드 RSS 파싱 → 기사 목록 반환."""
    rss_url = build_rss_url(keyword)
    feed = feedparser.parse(rss_url)

    if not feed.entries:
        logger.warning(f"[{keyword}] RSS 피드 결과 없음")
        return []

    articles = []
    for entry in feed.entries[:MAX_ARTICLES_PER_KEYWORD]:
        articles.append({
            "title":     entry.get("title", "제목 없음"),
            "link":      entry.get("link", ""),
            "published": entry.get("published", ""),
            "source":    entry.source.title if hasattr(entry, "source") else "Google News",
            "keyword":   keyword,   # 수집 카테고리 (참고용)
        })

    logger.info(f"[{keyword}] {len(articles)}건 파싱 완료")
    return articles


def collect_all_news() -> list[dict]:
    """
    전체 키워드 수집 후 URL 기준 중복 제거.
    같은 기사가 여러 키워드에서 잡히더라도 1건만 유지.
    """
    seen_links: set[str] = set()
    all_articles: list[dict] = []

    for keyword in KEYWORDS:
        try:
            articles = fetch_keyword_news(keyword)
            for article in articles:
                link = article.get("link", "")
                if link and link not in seen_links:
                    seen_links.add(link)
                    all_articles.append(article)
        except Exception as e:
            logger.error(f"[{keyword}] 수집 오류: {e}", exc_info=True)

    logger.info(f"총 {len(all_articles)}건 수집 (중복 제거 후)")
    return all_articles


# ── S3 저장 ──────────────────────────────────────────────────────

def save_to_s3(articles: list[dict]) -> bool:
    """
    수집된 기사 전체를 하나의 JSON 파일로 S3에 저장.

    저장 경로: s3://{S3_BUCKET_NAME}/news/latest.json
    FastAPI 백엔드가 이 경로를 주기적으로 읽어 메모리 캐시를 갱신한다.
    """
    if not S3_BUCKET_NAME:
        logger.error("S3_BUCKET_NAME 환경변수가 설정되지 않음")
        return False

    payload = {
        "collected_at": datetime.now(timezone.utc).isoformat(),
        "count": len(articles),
        "articles": articles,
    }

    try:
        s3 = boto3.client("s3", region_name=AWS_REGION)
        s3.put_object(
            Bucket=S3_BUCKET_NAME,
            Key=S3_KEY,
            Body=json.dumps(payload, ensure_ascii=False),
            ContentType="application/json; charset=utf-8",
        )
        logger.info(f"✅ S3 저장 완료: s3://{S3_BUCKET_NAME}/{S3_KEY}")
        return True
    except Exception as e:
        logger.error(f"❌ S3 저장 실패: {e}", exc_info=True)
        return False


# ── Lambda 진입점 ────────────────────────────────────────────────

def lambda_handler(event: dict, context) -> dict:
    """
    AWS Lambda 진입점.
    EventBridge에 의해 1시간마다 호출.
    """
    logger.info("=== finnews Lambda 핸들러 시작 ===")

    articles = collect_all_news()

    if not articles:
        return {
            "statusCode": 500,
            "body": json.dumps({"error": "기사 수집 실패"}, ensure_ascii=False),
        }

    success = save_to_s3(articles)

    result = {
        "collected_at": datetime.now(timezone.utc).isoformat(),
        "total_articles": len(articles),
        "s3_saved": success,
    }

    logger.info(f"=== 완료: {len(articles)}건 수집, S3 저장: {success} ===")

    return {
        "statusCode": 200 if success else 500,
        "body": json.dumps(result, ensure_ascii=False),
    }


# ── 로컬 테스트 ──────────────────────────────────────────────────
if __name__ == "__main__":
    import sys
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(message)s",
        stream=sys.stdout,
    )
    print(f"S3 버킷: {S3_BUCKET_NAME or '(미설정 - S3 저장 건너뜀)'}")
    print("-" * 50)
    response = lambda_handler({}, None)
    print("\n=== Lambda 응답 ===")
    print(json.dumps(json.loads(response["body"]), ensure_ascii=False, indent=2))
