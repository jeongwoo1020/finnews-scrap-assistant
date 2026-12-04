"""DB-driven Google News RSS collector and daily collection orchestrator."""

from collections import defaultdict
from datetime import date, datetime, timedelta, timezone
import json
import logging
from typing import Callable, Optional
import urllib.parse

import feedparser
from sqlalchemy.orm import Session

from config import AWS_REGION, KST, MAX_ARTICLES_PER_KEYWORD, S3_BUCKET_NAME
from models import Article, CollectionRun, UserArticle, UserKeyword, hash_url

logger = logging.getLogger(__name__)


def today_kst() -> date:
    """Return today's calendar date in KST (UTC+9)."""
    return datetime.now(KST).date()


def tomorrow_kst() -> date:
    """Return tomorrow's calendar date in KST (UTC+9)."""
    return today_kst() + timedelta(days=1)


def build_rss_url(keyword: str) -> str:
    """Build Google News RSS search URL for a Korean keyword."""
    encoded = urllib.parse.quote(keyword.strip())
    return f"https://news.google.com/rss/search?q={encoded}&hl=ko&gl=KR&ceid=KR:ko"


def fetch_keyword_news(keyword: str, max_articles: int = MAX_ARTICLES_PER_KEYWORD) -> list[dict]:
    """Fetch and parse Google News RSS entries for a single keyword."""
    rss_url = build_rss_url(keyword)
    feed = feedparser.parse(rss_url)

    if not getattr(feed, "entries", None):
        logger.warning("[%s] RSS 피드 결과 없음", keyword)
        return []

    articles: list[dict] = []
    for entry in feed.entries[:max_articles]:
        link = (entry.get("link") or "").strip()
        if not link:
            continue

        source_obj = entry.get("source")
        if hasattr(source_obj, "title"):
            source_name = source_obj.title
        elif isinstance(source_obj, dict):
            source_name = source_obj.get("title", "Google News")
        else:
            source_name = "Google News"

        articles.append(
            {
                "title": (entry.get("title") or "제목 없음").strip(),
                "link": link,
                "published": (entry.get("published") or "").strip(),
                "source": (source_name or "Google News").strip(),
                "keyword": keyword,
            }
        )

    logger.info("[%s] %d건 RSS 파싱 완료", keyword, len(articles))
    return articles


def _backup_snapshot_to_s3(target_date: date, articles_payload: list[dict]) -> bool:
    """Optionally upload a daily backup snapshot to S3 if configured."""
    if not S3_BUCKET_NAME:
        return False
    try:
        import boto3  # optional in local test environments

        s3 = boto3.client("s3", region_name=AWS_REGION)
        key = f"news/daily/{target_date.isoformat()}.json"
        body = json.dumps(
            {
                "collected_date": target_date.isoformat(),
                "collected_at": datetime.now(timezone.utc).isoformat(),
                "count": len(articles_payload),
                "articles": articles_payload,
            },
            ensure_ascii=False,
        )
        s3.put_object(
            Bucket=S3_BUCKET_NAME,
            Key=key,
            Body=body,
            ContentType="application/json; charset=utf-8",
        )
        logger.info("S3 일일 백업 저장 완료: s3://%s/%s", S3_BUCKET_NAME, key)
        return True
    except Exception as exc:
        logger.warning("S3 일일 백업 건너뜀/실패: %s", exc)
        return False


def collect_news_for_date(
    db: Session,
    target_date: Optional[date] = None,
    triggered_by: str = "scheduler",
    include_pending: bool = False,
    target_user_id: Optional[int] = None,
    fetcher: Callable[[str, int], list[dict]] = fetch_keyword_news,
) -> dict:
    """
    Collect RSS news for all active user keywords applicable on `target_date`.

    Business rule:
        User keyword edits set `effective_from = tomorrow_kst()`.
        Therefore, normal daily runs (`include_pending=False`) only read keywords where
        `effective_from <= target_date`, ensuring edits take effect starting from the
        next day's collection scheduler.
    """
    run_date = target_date or today_kst()

    query = db.query(UserKeyword).filter(UserKeyword.is_active.is_(True))
    if not include_pending:
        query = query.filter(UserKeyword.effective_from <= run_date)
    if target_user_id is not None:
        query = query.filter(UserKeyword.user_id == target_user_id)

    keyword_rows = query.all()
    if not keyword_rows:
        msg = "수집 대상 활성 키워드가 없습니다."
        run = CollectionRun(
            run_date=run_date,
            triggered_by=triggered_by,
            status="empty",
            keywords_count=0,
            articles_collected=0,
            message=msg,
        )
        db.add(run)
        db.commit()
        return {
            "run_date": run_date.isoformat(),
            "triggered_by": triggered_by,
            "status": "empty",
            "keywords_count": 0,
            "articles_collected": 0,
            "user_links_created": 0,
            "message": msg,
        }

    # Map distinct keywords -> list of subscribing user_ids so each keyword is fetched once
    keyword_subscribers: dict[str, list[int]] = defaultdict(list)
    for row in keyword_rows:
        kw = row.keyword.strip()
        if kw and row.user_id not in keyword_subscribers[kw]:
            keyword_subscribers[kw].append(row.user_id)

    total_fetched = 0
    user_links_created = 0
    errors: list[str] = []
    backup_articles: list[dict] = []

    # Cache Article instances by url_hash within this run
    existing_articles: dict[str, Article] = {}

    for kw, user_ids in keyword_subscribers.items():
        try:
            fetched = fetcher(kw, MAX_ARTICLES_PER_KEYWORD)
        except Exception as exc:
            logger.error("[%s] RSS 수집 오류: %s", kw, exc, exc_info=True)
            errors.append(f"{kw}: {exc}")
            continue

        total_fetched += len(fetched)
        for item in fetched:
            url = item.get("link", "").strip()
            if not url:
                continue
            u_hash = hash_url(url)

            article = existing_articles.get(u_hash)
            if article is None:
                article = db.query(Article).filter(Article.url_hash == u_hash).first()
                if article is None:
                    article = Article(
                        url=url,
                        url_hash=u_hash,
                        title=item.get("title", "제목 없음"),
                        source=item.get("source", "Google News"),
                        published=item.get("published", ""),
                    )
                    db.add(article)
                    db.flush()
                existing_articles[u_hash] = article
                backup_articles.append(item)

            for uid in user_ids:
                exists_link = (
                    db.query(UserArticle)
                    .filter(
                        UserArticle.user_id == uid,
                        UserArticle.article_id == article.id,
                        UserArticle.collected_date == run_date,
                    )
                    .first()
                )
                if not exists_link:
                    db.add(
                        UserArticle(
                            user_id=uid,
                            article_id=article.id,
                            keyword=kw,
                            collected_date=run_date,
                        )
                    )
                    user_links_created += 1

    status = "success" if not errors else ("partial" if existing_articles else "failed")
    msg = (
        f"키워드 {len(keyword_subscribers)}개 수집 완료 (신규/매핑 {user_links_created}건)"
        if not errors
        else f"일부 오류 발생: {'; '.join(errors)}"
    )

    run = CollectionRun(
        run_date=run_date,
        triggered_by=triggered_by,
        status=status,
        keywords_count=len(keyword_subscribers),
        articles_collected=len(existing_articles),
        message=msg,
    )
    db.add(run)
    db.commit()

    if backup_articles:
        _backup_snapshot_to_s3(run_date, backup_articles)

    return {
        "run_date": run_date.isoformat(),
        "triggered_by": triggered_by,
        "status": status,
        "keywords_count": len(keyword_subscribers),
        "articles_collected": len(existing_articles),
        "user_links_created": user_links_created,
        "message": msg,
    }


def ingest_external_articles(
    db: Session,
    items: list[dict],
    target_date: Optional[date] = None,
    triggered_by: str = "lambda",
) -> dict:
    """
    Persist articles collected by an external worker (e.g., AWS Lambda) for matching
    active user keywords on `target_date`.
    """
    run_date = target_date or today_kst()
    keyword_rows = (
        db.query(UserKeyword)
        .filter(
            UserKeyword.is_active.is_(True),
            UserKeyword.effective_from <= run_date,
        )
        .all()
    )

    keyword_subscribers: dict[str, list[int]] = defaultdict(list)
    for row in keyword_rows:
        kw = row.keyword.strip()
        if kw and row.user_id not in keyword_subscribers[kw]:
            keyword_subscribers[kw].append(row.user_id)

    user_links_created = 0
    article_ids_seen: set[int] = set()

    for item in items:
        kw = (item.get("keyword") or "").strip()
        url = (item.get("link") or "").strip()
        if not url or kw not in keyword_subscribers:
            continue

        u_hash = hash_url(url)
        article = db.query(Article).filter(Article.url_hash == u_hash).first()
        if article is None:
            article = Article(
                url=url,
                url_hash=u_hash,
                title=(item.get("title") or "제목 없음").strip(),
                source=(item.get("source") or "Google News").strip(),
                published=(item.get("published") or "").strip(),
            )
            db.add(article)
            db.flush()
        article_ids_seen.add(article.id)

        for uid in keyword_subscribers[kw]:
            exists_link = (
                db.query(UserArticle)
                .filter(
                    UserArticle.user_id == uid,
                    UserArticle.article_id == article.id,
                    UserArticle.collected_date == run_date,
                )
                .first()
            )
            if not exists_link:
                db.add(
                    UserArticle(
                        user_id=uid,
                        article_id=article.id,
                        keyword=kw,
                        collected_date=run_date,
                    )
                )
                user_links_created += 1

    run = CollectionRun(
        run_date=run_date,
        triggered_by=triggered_by,
        status="success",
        keywords_count=len(keyword_subscribers),
        articles_collected=len(article_ids_seen),
        message=f"외부 수집 적재 완료 (기사 {len(article_ids_seen)}건, 사용자 매핑 {user_links_created}건)",
    )
    db.add(run)
    db.commit()

    return {
        "run_date": run_date.isoformat(),
        "triggered_by": triggered_by,
        "status": "success",
        "keywords_count": len(keyword_subscribers),
        "articles_collected": len(article_ids_seen),
        "user_links_created": user_links_created,
    }
