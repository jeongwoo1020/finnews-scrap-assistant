"""
main.py
───────
finnews-scrap-assistant FastAPI 백엔드 (v3.0)

주요 기능:
    1. 자체 회원가입 / 로그인 (users 테이블 + bcrypt + JWT)
    2. 사용자별 일일 RSS 키워드 관리 (수정 시 다음날 06:00 KST 스케줄러부터 적용)
    3. DB 기반 일일 RSS 수집 스케줄러 (APScheduler + Lambda 내부 연동 API)
    4. 수집 뉴스 조회, URL 기반 기사 스크랩 보관함 (scraps 테이블)
    5. LLM API(OpenAI) 구조화 요약 + DB 캐싱 + 메타데이터 제공
"""

from contextlib import asynccontextmanager
from datetime import date
import logging
from pathlib import Path
from typing import Optional

from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.cron import CronTrigger
from fastapi import Depends, FastAPI, Header, HTTPException, Query, status
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field
from sqlalchemy import desc, text
from sqlalchemy.orm import Session

from auth import create_access_token, get_current_user, hash_password, verify_password
from config import (
    COLLECT_HOUR_KST,
    COLLECT_MINUTE_KST,
    CORS_ORIGINS,
    DEFAULT_STARTER_KEYWORDS,
    ENABLE_SCHEDULER,
    INTERNAL_API_TOKEN,
    KST,
    OPENAI_API_KEY,
    OPENAI_MODEL,
)
from database import SessionLocal, get_db, init_db
from models import (
    Article,
    ArticleSummary,
    CollectionRun,
    Scrap,
    User,
    UserArticle,
    UserKeyword,
    hash_url,
)
from services.llm_summarizer import serialize_summary, summarize_article
from services.rss_collector import (
    collect_news_for_date,
    ingest_external_articles,
    today_kst,
    tomorrow_kst,
)

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

_scheduler: Optional[AsyncIOScheduler] = None


def _run_scheduled_collection() -> None:
    """Daily scheduled job executed at COLLECT_HOUR_KST:COLLECT_MINUTE_KST."""
    db = SessionLocal()
    try:
        result = collect_news_for_date(
            db,
            target_date=today_kst(),
            triggered_by="scheduler",
            include_pending=False,
        )
        logger.info("일일 스케줄러 수집 완료: %s", result)
    except Exception as exc:
        logger.error("일일 스케줄러 수집 실패: %s", exc, exc_info=True)
    finally:
        db.close()


@asynccontextmanager
async def lifespan(app: FastAPI):
    global _scheduler
    init_db()
    logger.info("DB 초기화 완료")

    if ENABLE_SCHEDULER:
        _scheduler = AsyncIOScheduler(timezone=KST)
        _scheduler.add_job(
            _run_scheduled_collection,
            trigger=CronTrigger(hour=COLLECT_HOUR_KST, minute=COLLECT_MINUTE_KST, timezone=KST),
            id="daily_rss_collection",
            replace_existing=True,
        )
        _scheduler.start()
        logger.info(
            "일일 RSS 수집 스케줄러 시작 (매일 %02d:%02d KST)",
            COLLECT_HOUR_KST,
            COLLECT_MINUTE_KST,
        )

    yield

    if _scheduler and _scheduler.running:
        _scheduler.shutdown(wait=False)
        logger.info("일일 RSS 수집 스케줄러 종료")


app = FastAPI(
    title="finnews-scrap-assistant API",
    description="사용자 맞춤형 RSS 키워드 수집 · 스크랩 · LLM 요약 서비스 (v3.0)",
    version="3.0.0",
    lifespan=lifespan,
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=CORS_ORIGINS or ["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


# ── Pydantic Schemas ─────────────────────────────────────────────

class RegisterRequest(BaseModel):
    username: str = Field(..., min_length=3, max_length=50)
    password: str = Field(..., min_length=4, max_length=128)
    display_name: Optional[str] = Field(default=None, max_length=80)
    keywords: Optional[list[str]] = None


class LoginRequest(BaseModel):
    username: str = Field(..., min_length=1, max_length=50)
    password: str = Field(..., min_length=1, max_length=128)


class KeywordCreateRequest(BaseModel):
    keyword: str = Field(..., min_length=1, max_length=100)


class KeywordBulkUpdateRequest(BaseModel):
    keywords: list[str] = Field(default_factory=list)


class SummarizeRequest(BaseModel):
    title: str = Field(..., min_length=1)
    link: str = Field(..., min_length=1)
    source: str = "Google News"
    published: str = ""
    force_refresh: bool = False


class ScrapCreateRequest(BaseModel):
    article_url: str = Field(..., min_length=1)
    title: str = Field(..., min_length=1)
    source: str = "Google News"
    published: str = ""
    keyword: str = ""
    memo: str = ""


class ExternalArticleItem(BaseModel):
    title: str
    link: str
    source: str = "Google News"
    published: str = ""
    keyword: str


class ExternalArticlesIngestRequest(BaseModel):
    target_date: Optional[date] = None
    articles: list[ExternalArticleItem] = Field(default_factory=list)


# ── Helpers ──────────────────────────────────────────────────────

def _verify_internal_token(x_internal_token: Optional[str] = Header(default=None)) -> None:
    if not INTERNAL_API_TOKEN:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="INTERNAL_API_TOKEN이 서버에 설정되지 않았습니다.",
        )
    if x_internal_token != INTERNAL_API_TOKEN:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="유효하지 않은 내부 호출 토큰입니다.",
        )


def _normalize_keywords(raw_keywords: list[str]) -> list[str]:
    seen: set[str] = set()
    cleaned: list[str] = []
    for item in raw_keywords:
        kw = item.strip()
        if kw and kw not in seen:
            seen.add(kw)
            cleaned.append(kw[:100])
    return cleaned


def _serialize_user(user: User) -> dict:
    return {
        "id": user.id,
        "username": user.username,
        "display_name": user.display_name or user.username,
        "created_at": user.created_at.isoformat() if user.created_at else None,
    }


def _resolve_frontend_path() -> Optional[Path]:
    candidates = [
        Path("/app/frontend/index.html"),
        Path(__file__).resolve().parent.parent / "index.html",
    ]
    for path in candidates:
        if path.is_file():
            return path
    return None


# ── Frontend & Health ────────────────────────────────────────────

@app.get("/", include_in_schema=False)
def serve_frontend():
    frontend_file = _resolve_frontend_path()
    if frontend_file:
        return FileResponse(frontend_file)
    return {"service": "finnews-scrap-assistant API", "version": "3.0.0", "docs": "/docs"}


@app.get("/health", tags=["System"])
def health_check(db: Session = Depends(get_db)):
    """ALB Target Group 헬스체크 및 DB/스케줄러/LLM 상태 조회."""
    db_ok = False
    try:
        db.execute(text("SELECT 1"))
        db_ok = True
    except Exception as exc:
        logger.error("DB 헬스체크 실패: %s", exc)
        raise HTTPException(status_code=503, detail="Database unavailable")

    last_run = db.query(CollectionRun).order_by(desc(CollectionRun.id)).first()
    return {
        "status": "ok" if db_ok else "error",
        "version": "3.0.0",
        "database": "connected",
        "today_kst": today_kst().isoformat(),
        "scheduler": {
            "enabled": ENABLE_SCHEDULER,
            "daily_time_kst": f"{COLLECT_HOUR_KST:02d}:{COLLECT_MINUTE_KST:02d}",
            "last_run": {
                "run_date": last_run.run_date.isoformat(),
                "triggered_by": last_run.triggered_by,
                "status": last_run.status,
                "articles_collected": last_run.articles_collected,
                "message": last_run.message,
            }
            if last_run
            else None,
        },
        "llm": {
            "ready": bool(OPENAI_API_KEY),
            "model": OPENAI_MODEL,
        },
    }


# ── Auth Endpoints ───────────────────────────────────────────────

@app.post("/auth/register", status_code=status.HTTP_201_CREATED, tags=["Auth"])
def register(req: RegisterRequest, db: Session = Depends(get_db)):
    username = req.username.strip()
    if not username:
        raise HTTPException(status_code=400, detail="아이디를 입력해주세요.")

    exists = db.query(User).filter(User.username == username).first()
    if exists:
        raise HTTPException(status_code=409, detail="이미 사용 중인 아이디입니다.")

    user = User(
        username=username,
        display_name=(req.display_name or "").strip() or username,
        password_hash=hash_password(req.password),
    )
    db.add(user)
    db.flush()

    initial_keywords = _normalize_keywords(
        req.keywords if req.keywords is not None else DEFAULT_STARTER_KEYWORDS
    )
    effective_date = tomorrow_kst()
    for kw in initial_keywords:
        db.add(
            UserKeyword(
                user_id=user.id,
                keyword=kw,
                is_active=True,
                effective_from=effective_date,
            )
        )

    db.commit()
    db.refresh(user)

    token = create_access_token(user)
    return {
        "access_token": token,
        "token_type": "bearer",
        "user": _serialize_user(user),
        "keywords_effective_from": effective_date.isoformat(),
    }


@app.post("/auth/login", tags=["Auth"])
def login(req: LoginRequest, db: Session = Depends(get_db)):
    username = req.username.strip()
    user = db.query(User).filter(User.username == username).first()
    if not user or not verify_password(req.password, user.password_hash):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="아이디 또는 비밀번호가 올바르지 않습니다.",
        )

    token = create_access_token(user)
    return {
        "access_token": token,
        "token_type": "bearer",
        "user": _serialize_user(user),
    }


@app.get("/auth/me", tags=["Auth"])
def get_me(current_user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    keyword_count = (
        db.query(UserKeyword)
        .filter(UserKeyword.user_id == current_user.id, UserKeyword.is_active.is_(True))
        .count()
    )
    scrap_count = db.query(Scrap).filter(Scrap.user_id == current_user.id).count()
    return {
        "user": _serialize_user(current_user),
        "keyword_count": keyword_count,
        "scrap_count": scrap_count,
    }


# ── User Keywords Endpoints ──────────────────────────────────────

@app.get("/keywords", tags=["Keywords"])
def list_keywords(
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    today = today_kst()
    rows = (
        db.query(UserKeyword)
        .filter(UserKeyword.user_id == current_user.id, UserKeyword.is_active.is_(True))
        .order_by(UserKeyword.id.asc())
        .all()
    )

    items = []
    for row in rows:
        is_applied_today = row.effective_from <= today
        items.append(
            {
                "id": row.id,
                "keyword": row.keyword,
                "effective_from": row.effective_from.isoformat(),
                "status": "active_today" if is_applied_today else "scheduled_tomorrow",
                "updated_at": row.updated_at.isoformat() if row.updated_at else None,
            }
        )

    return {
        "today_kst": today.isoformat(),
        "next_collection_date": tomorrow_kst().isoformat(),
        "schedule_time_kst": f"{COLLECT_HOUR_KST:02d}:{COLLECT_MINUTE_KST:02d}",
        "keywords": items,
    }


@app.post("/keywords", status_code=status.HTTP_201_CREATED, tags=["Keywords"])
def add_keyword(
    req: KeywordCreateRequest,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    kw = req.keyword.strip()
    if not kw:
        raise HTTPException(status_code=400, detail="키워드를 입력해주세요.")

    existing = (
        db.query(UserKeyword)
        .filter(UserKeyword.user_id == current_user.id, UserKeyword.keyword == kw)
        .first()
    )
    if existing:
        raise HTTPException(status_code=409, detail="이미 등록된 키워드입니다.")

    effective_date = tomorrow_kst()
    row = UserKeyword(
        user_id=current_user.id,
        keyword=kw,
        is_active=True,
        effective_from=effective_date,
    )
    db.add(row)
    db.commit()
    db.refresh(row)

    return {
        "id": row.id,
        "keyword": row.keyword,
        "effective_from": row.effective_from.isoformat(),
        "status": "scheduled_tomorrow",
        "message": f"'{kw}' 키워드가 등록되었습니다. 내일({effective_date.isoformat()}) 수집 스케줄러부터 적용됩니다.",
    }


@app.put("/keywords", tags=["Keywords"])
def replace_keywords(
    req: KeywordBulkUpdateRequest,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """
    Replace the user's keyword list.
    - Unchanged keywords retain their existing `effective_from`.
    - Newly added keywords receive `effective_from = tomorrow_kst()`.
    - Removed keywords are deleted so they are excluded from tomorrow's collection onward.
    """
    desired = _normalize_keywords(req.keywords)
    desired_set = set(desired)
    today = today_kst()
    tomorrow = tomorrow_kst()

    existing_rows = (
        db.query(UserKeyword)
        .filter(UserKeyword.user_id == current_user.id)
        .all()
    )
    existing_by_kw = {row.keyword: row for row in existing_rows}

    for row in existing_rows:
        if row.keyword not in desired_set:
            db.delete(row)

    for kw in desired:
        if kw not in existing_by_kw:
            db.add(
                UserKeyword(
                    user_id=current_user.id,
                    keyword=kw,
                    is_active=True,
                    effective_from=tomorrow,
                )
            )

    db.commit()

    updated_rows = (
        db.query(UserKeyword)
        .filter(UserKeyword.user_id == current_user.id, UserKeyword.is_active.is_(True))
        .order_by(UserKeyword.id.asc())
        .all()
    )

    return {
        "today_kst": today.isoformat(),
        "next_collection_date": tomorrow.isoformat(),
        "keywords": [
            {
                "id": r.id,
                "keyword": r.keyword,
                "effective_from": r.effective_from.isoformat(),
                "status": "active_today" if r.effective_from <= today else "scheduled_tomorrow",
            }
            for r in updated_rows
        ],
        "message": f"키워드가 저장되었습니다. 변경 사항은 내일({tomorrow.isoformat()}) 기사 수집 스케줄러부터 반영됩니다.",
    }


@app.delete("/keywords/{keyword_id}", tags=["Keywords"])
def delete_keyword(
    keyword_id: int,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    row = (
        db.query(UserKeyword)
        .filter(UserKeyword.id == keyword_id, UserKeyword.user_id == current_user.id)
        .first()
    )
    if not row:
        raise HTTPException(status_code=404, detail="키워드를 찾을 수 없습니다.")

    kw_name = row.keyword
    db.delete(row)
    db.commit()
    return {
        "status": "deleted",
        "keyword": kw_name,
        "message": f"'{kw_name}' 키워드가 삭제되었습니다. 내일 수집 스케줄러부터 제외됩니다.",
    }


# ── News Feed & Manual Test Collection ───────────────────────────

@app.get("/news", tags=["News"])
def get_my_news(
    keyword: Optional[str] = Query(default=None, description="수집 키워드 또는 제목 검색어"),
    target_date: Optional[date] = Query(default=None, description="조회할 수집 날짜 (YYYY-MM-DD)"),
    limit: int = Query(default=50, ge=1, le=200),
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """현재 로그인한 사용자의 DB 기반 수집 기사 목록을 반환한다."""
    today = today_kst()

    available_dates_rows = (
        db.query(UserArticle.collected_date)
        .filter(UserArticle.user_id == current_user.id)
        .distinct()
        .order_by(desc(UserArticle.collected_date))
        .limit(14)
        .all()
    )
    available_dates = [row[0].isoformat() for row in available_dates_rows]

    effective_date = target_date
    if effective_date is None:
        effective_date = available_dates_rows[0][0] if available_dates_rows else today

    query = (
        db.query(UserArticle, Article)
        .join(Article, UserArticle.article_id == Article.id)
        .filter(
            UserArticle.user_id == current_user.id,
            UserArticle.collected_date == effective_date,
        )
    )

    if keyword and keyword.strip():
        kw_term = keyword.strip().lower()
        rows = query.order_by(desc(UserArticle.id)).all()
        filtered = [
            (ua, art)
            for ua, art in rows
            if kw_term in ua.keyword.lower() or kw_term in art.title.lower()
        ][:limit]
    else:
        filtered = query.order_by(desc(UserArticle.id)).limit(limit).all()

    # Check user's scraps & cached summaries for quick UI badges
    url_hashes = [art.url_hash for _, art in filtered]
    scrap_map: dict[str, int] = {}
    summary_set: set[str] = set()

    if url_hashes:
        scraps = (
            db.query(Scrap)
            .filter(Scrap.user_id == current_user.id, Scrap.url_hash.in_(url_hashes))
            .all()
        )
        scrap_map = {s.url_hash: s.id for s in scraps}

        summaries = (
            db.query(ArticleSummary.url_hash)
            .filter(ArticleSummary.url_hash.in_(url_hashes))
            .all()
        )
        summary_set = {row[0] for row in summaries}

    user_kws = (
        db.query(UserKeyword)
        .filter(UserKeyword.user_id == current_user.id, UserKeyword.is_active.is_(True))
        .all()
    )

    articles_payload = [
        {
            "id": art.id,
            "title": art.title,
            "link": art.url,
            "source": art.source,
            "published": art.published,
            "keyword": ua.keyword,
            "collected_date": ua.collected_date.isoformat(),
            "is_scrapped": art.url_hash in scrap_map,
            "scrap_id": scrap_map.get(art.url_hash),
            "has_summary": art.url_hash in summary_set,
        }
        for ua, art in filtered
    ]

    return {
        "collected_date": effective_date.isoformat(),
        "available_dates": available_dates,
        "active_keywords": [k.keyword for k in user_kws if k.effective_from <= today],
        "pending_keywords": [k.keyword for k in user_kws if k.effective_from > today],
        "count": len(articles_payload),
        "news": articles_payload,
    }


@app.post("/news/collect-now", tags=["News"])
def collect_now_for_user(
    include_pending: bool = Query(
        default=True,
        description="테스트용: 내일 적용 예정 키워드까지 포함해 지금 즉시 수집할지 여부",
    ),
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """
    테스트/데모용 즉시 수집 엔드포인트.
    정규 스케줄러는 내일부터 적용되지만, 사용자가 즉시 결과를 확인하고 싶을 때 호출한다.
    """
    result = collect_news_for_date(
        db,
        target_date=today_kst(),
        triggered_by="manual",
        include_pending=include_pending,
        target_user_id=current_user.id,
    )
    return result


# ── LLM Summarization ────────────────────────────────────────────

@app.post("/summarize", tags=["AI Summary"])
async def summarize(
    req: SummarizeRequest,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """
    기사 정보를 LLM API(OpenAI)에 전달하여 구조화 요약을 생성한다.
    동일 URL 요약이 DB에 캐시되어 있으면 API 재호출 없이 즉시 반환한다.
    """
    try:
        return await summarize_article(
            db,
            title=req.title,
            link=req.link,
            source=req.source,
            published=req.published,
            user_id=current_user.id,
            force_refresh=req.force_refresh,
        )
    except RuntimeError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    except Exception as exc:
        logger.error("LLM 요약 실패: %s", exc, exc_info=True)
        raise HTTPException(status_code=500, detail=f"LLM 요약 중 오류 발생: {exc}") from exc


# ── Scrap Bookmarks Endpoints ────────────────────────────────────

@app.get("/scraps", tags=["Scraps"])
def list_scraps(
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    rows = (
        db.query(Scrap)
        .filter(Scrap.user_id == current_user.id)
        .order_by(desc(Scrap.created_at), desc(Scrap.id))
        .all()
    )

    url_hashes = [r.url_hash for r in rows]
    summary_by_hash: dict[str, ArticleSummary] = {}
    if url_hashes:
        summaries = (
            db.query(ArticleSummary)
            .filter(ArticleSummary.url_hash.in_(url_hashes))
            .all()
        )
        summary_by_hash = {s.url_hash: s for s in summaries}

    items = []
    for s in rows:
        summary_obj = s.summary or summary_by_hash.get(s.url_hash)
        items.append(
            {
                "id": s.id,
                "article_url": s.article_url,
                "title": s.title,
                "source": s.source,
                "published": s.published,
                "keyword": s.keyword,
                "memo": s.memo,
                "created_at": s.created_at.isoformat() if s.created_at else None,
                "summary": (
                    serialize_summary(summary_obj, cache_hit=True)
                    if summary_obj
                    else None
                ),
            }
        )

    return {"count": len(items), "scraps": items}


@app.post("/scraps", status_code=status.HTTP_201_CREATED, tags=["Scraps"])
def create_scrap(
    req: ScrapCreateRequest,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    url = req.article_url.strip()
    u_hash = hash_url(url)

    existing = (
        db.query(Scrap)
        .filter(Scrap.user_id == current_user.id, Scrap.url_hash == u_hash)
        .first()
    )
    summary_obj = db.query(ArticleSummary).filter(ArticleSummary.url_hash == u_hash).first()

    if existing:
        if req.memo:
            existing.memo = req.memo.strip()
        if summary_obj and existing.summary_id is None:
            existing.summary_id = summary_obj.id
        db.commit()
        db.refresh(existing)
        return {
            "id": existing.id,
            "article_url": existing.article_url,
            "already_scrapped": True,
            "has_summary": summary_obj is not None,
            "message": "이미 스크랩된 기사입니다.",
        }

    scrap = Scrap(
        user_id=current_user.id,
        article_url=url,
        url_hash=u_hash,
        title=req.title.strip(),
        source=req.source.strip(),
        published=req.published.strip(),
        keyword=req.keyword.strip(),
        memo=req.memo.strip(),
        summary_id=summary_obj.id if summary_obj else None,
    )
    db.add(scrap)
    db.commit()
    db.refresh(scrap)

    return {
        "id": scrap.id,
        "article_url": scrap.article_url,
        "already_scrapped": False,
        "has_summary": summary_obj is not None,
        "message": "스크랩에 저장되었습니다.",
    }


@app.delete("/scraps/{scrap_id}", tags=["Scraps"])
def delete_scrap(
    scrap_id: int,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    scrap = (
        db.query(Scrap)
        .filter(Scrap.id == scrap_id, Scrap.user_id == current_user.id)
        .first()
    )
    if not scrap:
        raise HTTPException(status_code=404, detail="스크랩을 찾을 수 없습니다.")

    db.delete(scrap)
    db.commit()
    return {"status": "deleted", "id": scrap_id}


# ── Internal Endpoints (for AWS EventBridge + Lambda) ────────────

@app.get("/internal/keywords", tags=["Internal"], dependencies=[Depends(_verify_internal_token)])
def internal_get_active_keywords(
    target_date: Optional[date] = Query(default=None),
    db: Session = Depends(get_db),
):
    """Lambda가 DB에 등록된 오늘자 수집 대상 키워드 목록을 조회한다."""
    run_date = target_date or today_kst()
    rows = (
        db.query(UserKeyword.keyword)
        .filter(
            UserKeyword.is_active.is_(True),
            UserKeyword.effective_from <= run_date,
        )
        .distinct()
        .all()
    )
    keywords = sorted({r[0].strip() for r in rows if r[0] and r[0].strip()})
    return {
        "target_date": run_date.isoformat(),
        "count": len(keywords),
        "keywords": keywords,
    }


@app.post("/internal/articles", tags=["Internal"], dependencies=[Depends(_verify_internal_token)])
def internal_ingest_articles(
    req: ExternalArticlesIngestRequest,
    db: Session = Depends(get_db),
):
    """Lambda가 수집한 RSS 기사 목록을 EC2 DB에 적재한다."""
    items = [item.model_dump() for item in req.articles]
    return ingest_external_articles(
        db,
        items=items,
        target_date=req.target_date or today_kst(),
        triggered_by="lambda",
    )


@app.post("/internal/collect", tags=["Internal"], dependencies=[Depends(_verify_internal_token)])
def internal_trigger_collect(
    target_date: Optional[date] = Query(default=None),
    include_pending: bool = Query(default=False),
    db: Session = Depends(get_db),
):
    """EventBridge/Lambda가 EC2 전체 일일 수집을 트리거할 때 사용한다."""
    return collect_news_for_date(
        db,
        target_date=target_date or today_kst(),
        triggered_by="lambda",
        include_pending=include_pending,
    )
