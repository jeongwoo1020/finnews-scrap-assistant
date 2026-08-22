"""
handler.py
──────────
AWS Lambda 핸들러 - Google 뉴스 RSS 수집 → Redis 적재

트리거: AWS EventBridge 스케줄러 (1시간 주기)
역할:
    1. 지정된 키워드 목록으로 Google 뉴스 RSS 피드를 수집
    2. 중복 필터링 후 Redis에 파이프라인 배치 적재
    3. TTL 86400초(24시간) 강제 부여 (1차 메모리 방어선)

환경변수 (Lambda 콘솔에서 설정):
    REDIS_HOST - EC2 프라이빗 IP (예: 10.0.1.23) 또는 퍼블릭 IP
    REDIS_PORT - Redis 포트 (기본값: 6379)

로컬 테스트:
    REDIS_HOST=localhost python handler.py
"""

import json
import logging
import os
import feedparser
import redis

# ── 로거 설정 ──────────────────────────────────────────────────
logger = logging.getLogger()
logger.setLevel(logging.INFO)

# ── 환경변수 ────────────────────────────────────────────────────
REDIS_HOST = os.environ.get("REDIS_HOST", "localhost")
REDIS_PORT = int(os.environ.get("REDIS_PORT", 6379))

# 수집 TTL: 24시간 (1차 메모리 방어선)
NEWS_TTL_SECONDS = 86400

# 수집 대상 키워드 목록
# 필요에 따라 추가/수정 가능
KEYWORDS = [
    "AI",
    "IT"
]

# 키워드당 최대 수집 기사 수
MAX_ARTICLES_PER_KEYWORD = 50

def build_rss_url(keyword: str) -> str:
    """Google 뉴스 RSS URL을 키워드별로 생성한다."""
    import urllib.parse
    encoded = urllib.parse.quote(keyword)
    return f"https://news.google.com/rss/search?q={encoded}&hl=ko&gl=KR&ceid=KR:ko"


def fetch_keyword_news(keyword: str) -> list[dict]:
    """
    단일 키워드에 대해 Google 뉴스 RSS를 파싱하여 기사 목록을 반환한다.

    Returns:
        list of dict: 기사 정보 딕셔너리 목록
        [
            {
                "title": str,
                "link": str,
                "published": str,
                "source": str,
                "keyword": str,
            },
            ...
        ]
    """
    rss_url = build_rss_url(keyword)
    feed = feedparser.parse(rss_url)

    if not feed.entries:
        logger.warning(f"[{keyword}] RSS 피드에 기사 없음 - URL: {rss_url}")
        return []

    articles = []
    for entry in feed.entries[:MAX_ARTICLES_PER_KEYWORD]:
        articles.append({
            "title": entry.get("title", "제목 없음"),
            "link": entry.get("link", ""),
            "published": entry.get("published", ""),
            "source": entry.source.title if hasattr(entry, "source") else "Google News",
            "keyword": keyword,
        })

    logger.info(f"[{keyword}] {len(articles)}개 기사 파싱 완료")
    return articles


def store_to_redis(redis_client: redis.Redis, articles: list[dict]) -> int:
    """
    기사 목록을 Redis에 파이프라인으로 배치 적재한다.

    키 구조: news:{keyword}:{article_link}
        - keyword : 검색 키워드 (FastAPI에서 키워드별 필터링에 활용)
        - link    : 기사 URL (고유 식별자)

    TTL: NEWS_TTL_SECONDS (86400초 = 24시간)
        → Redis가 만료 기사를 자동 삭제하여 메모리 비대화 방지

    Returns:
        int: 실제 적재된 기사 수
    """
    if not articles:
        return 0

    pipe = redis_client.pipeline()
    for article in articles:
        link = article.get("link", "")
        if not link:
            continue  # 링크 없는 기사는 스킵

        keyword = article.get("keyword", "unknown")
        redis_key = f"news:{keyword}:{link}"

        # SETEX: 값을 설정하면서 TTL을 동시에 부여
        # 이미 존재하는 키도 덮어씀 → 최신 발행일 유지
        pipe.setex(redis_key, NEWS_TTL_SECONDS, json.dumps(article, ensure_ascii=False))

    results = pipe.execute()

    # SETEX 성공 여부 카운트 (True = 신규 저장, 1 = 성공)
    stored_count = sum(1 for r in results if r)
    return stored_count


def lambda_handler(event: dict, context) -> dict:
    """
    AWS Lambda 진입점.

    EventBridge에 의해 1시간 주기로 호출되며,
    KEYWORDS 목록의 모든 키워드에 대해 뉴스를 수집하고 Redis에 적재한다.

    Args:
        event   : EventBridge 스케줄 이벤트 (사용 안 함)
        context : Lambda 런타임 컨텍스트 (사용 안 함)

    Returns:
        dict: Lambda 응답 (statusCode, body)
    """
    logger.info("=== finnews Lambda 핸들러 시작 ===")
    logger.info(f"Redis 연결: {REDIS_HOST}:{REDIS_PORT}")

    # Redis 연결
    try:
        redis_client = redis.Redis(
            host=REDIS_HOST,
            port=REDIS_PORT,
            db=0,
            decode_responses=True,
            socket_connect_timeout=10,
            socket_timeout=10,
        )
        redis_client.ping()
        logger.info("✅ Redis 연결 성공")
    except redis.ConnectionError as e:
        logger.error(f"❌ Redis 연결 실패: {e}")
        return {
            "statusCode": 500,
            "body": json.dumps({"error": f"Redis 연결 실패: {str(e)}"}, ensure_ascii=False),
        }

    # 키워드별 수집 및 적재
    total_fetched = 0
    total_stored = 0
    summary = []

    for keyword in KEYWORDS:
        try:
            articles = fetch_keyword_news(keyword)
            stored = store_to_redis(redis_client, articles)

            total_fetched += len(articles)
            total_stored += stored
            summary.append({
                "keyword": keyword,
                "fetched": len(articles),
                "stored": stored,
            })
            logger.info(f"[{keyword}] 수집: {len(articles)}건 / 적재: {stored}건")

        except Exception as e:
            logger.error(f"[{keyword}] 처리 중 오류 발생: {e}", exc_info=True)
            summary.append({
                "keyword": keyword,
                "error": str(e),
            })

    result = {
        "total_fetched": total_fetched,
        "total_stored": total_stored,
        "summary": summary,
    }

    logger.info(f"=== 완료: 총 {total_fetched}건 수집, {total_stored}건 적재 ===")

    return {
        "statusCode": 200,
        "body": json.dumps(result, ensure_ascii=False),
    }


# ── 로컬 테스트 진입점 ─────────────────────────────────────────
if __name__ == "__main__":
    import sys

    # 로컬 테스트 시 콘솔 로깅 활성화
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(message)s",
        stream=sys.stdout,
    )

    print("로컬 테스트 모드 실행")
    print(f"Redis: {REDIS_HOST}:{REDIS_PORT}")
    print("-" * 50)

    response = lambda_handler({}, None)
    print("\n=== Lambda 응답 ===")
    print(json.dumps(json.loads(response["body"]), ensure_ascii=False, indent=2))
