"""
LLM Summarization Service
─────────────────────────
4-Stage pipeline designed for cost-efficiency, reliability, and explainability:
  1. DB Cache Lookup    - Avoids duplicate OpenAI API calls for the same article URL.
  2. Context Extraction - Attempts lightweight HTML text extraction with graceful fallback.
  3. Structured Prompt  - Enforces JSON schema (one_line, what, why, next, key_points, sentiment, tags).
  4. Persistence & Meta - Stores summary in DB, links user scraps, and returns token/latency metadata.
"""

from html.parser import HTMLParser
import json
import logging
import re
import time
from typing import Any, Optional

import httpx
from openai import AsyncOpenAI
from sqlalchemy.orm import Session

from config import OPENAI_API_KEY, OPENAI_MODEL, OPENAI_TIMEOUT_SECONDS
from models import ArticleSummary, Scrap, hash_url

logger = logging.getLogger(__name__)

_openai_client = (
    AsyncOpenAI(api_key=OPENAI_API_KEY, timeout=OPENAI_TIMEOUT_SECONDS)
    if OPENAI_API_KEY
    else None
)

SYSTEM_PROMPT = """당신은 한국 경제·금융·IT 산업 전문 애널리스트입니다.
사용자가 제공한 뉴스 기사 정보(제목, 출처, 발행일, 그리고 확보된 경우 본문 발췌)를 바탕으로
핵심 내용을 정확하고 간결하게 구조화하여 분석하세요.

규칙:
1. 반드시 유효한 JSON 객체만 출력하세요.
2. 확인되지 않은 수치나 사실을 지어내지 마세요. 본문이 없고 제목만 제공된 경우 제목과 맥락에서 합리적으로 도출 가능한 배경·시사점을 설명하세요.
3. 한국어로 명확하고 읽기 쉽게 작성하세요."""


class _ArticleTextParser(HTMLParser):
    """Lightweight HTML parser that extracts meta descriptions and visible paragraph text."""

    def __init__(self) -> None:
        super().__init__()
        self.meta_descriptions: list[str] = []
        self.paragraphs: list[str] = []
        self._in_p = False
        self._skip_depth = 0
        self._current_p: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, Optional[str]]]) -> None:
        tag_l = tag.lower()
        if tag_l in ("script", "style", "noscript", "header", "footer", "nav"):
            self._skip_depth += 1
        elif tag_l == "meta":
            attr_map = {k.lower(): (v or "") for k, v in attrs}
            name = attr_map.get("name", "").lower()
            prop = attr_map.get("property", "").lower()
            if name in ("description", "twitter:description") or prop == "og:description":
                content = attr_map.get("content", "").strip()
                if content:
                    self.meta_descriptions.append(content)
        elif tag_l == "p" and self._skip_depth == 0:
            self._in_p = True
            self._current_p = []

    def handle_endtag(self, tag: str) -> None:
        tag_l = tag.lower()
        if tag_l in ("script", "style", "noscript", "header", "footer", "nav"):
            if self._skip_depth > 0:
                self._skip_depth -= 1
        elif tag_l == "p" and self._in_p:
            self._in_p = False
            text = re.sub(r"\s+", " ", "".join(self._current_p)).strip()
            if len(text) >= 25:
                self.paragraphs.append(text)
            self._current_p = []

    def handle_data(self, data: str) -> None:
        if self._in_p and self._skip_depth == 0:
            self._current_p.append(data)


async def fetch_article_excerpt(url: str) -> tuple[str, str]:
    """
    Best-effort lightweight fetch of article excerpt text.

    Returns:
        (excerpt_text, basis) where basis is 'article_body' or 'title_metadata'.
    """
    if not url or not url.startswith(("http://", "https://")):
        return "", "title_metadata"

    headers = {
        "User-Agent": (
            "Mozilla/5.0 (compatible; FinNewsAssistant/3.0; +https://news.google.com)"
        )
    }
    try:
        async with httpx.AsyncClient(follow_redirects=True, timeout=4.0) as client:
            resp = await client.get(url, headers=headers)
            content_type = resp.headers.get("content-type", "").lower()
            if resp.status_code >= 400 or "html" not in content_type:
                return "", "title_metadata"

            parser = _ArticleTextParser()
            parser.feed(resp.text[:150_000])

            chunks: list[str] = []
            if parser.meta_descriptions:
                chunks.append(parser.meta_descriptions[0])
            for p in parser.paragraphs[:8]:
                if p not in chunks:
                    chunks.append(p)

            combined = "\n".join(chunks).strip()
            # Ignore generic Google News wrapper boilerplate
            if len(combined) >= 100 and "Google News" not in combined[:40]:
                return combined[:2400], "article_body"
    except Exception as exc:
        logger.debug("본문 추출 생략 (%s): %s", url, exc)

    return "", "title_metadata"


def serialize_summary(summary: ArticleSummary, *, cache_hit: bool, latency_ms: int = 0) -> dict[str, Any]:
    """Convert an ArticleSummary ORM record into API response structure."""
    try:
        key_points = json.loads(summary.key_points_json or "[]")
    except json.JSONDecodeError:
        key_points = []
    try:
        tags = json.loads(summary.tags_json or "[]")
    except json.JSONDecodeError:
        tags = []

    return {
        "id": summary.id,
        "title": summary.title,
        "link": summary.article_url,
        "one_line": summary.one_line,
        "what": summary.what,
        "why": summary.why,
        "next": summary.next,
        "key_points": key_points,
        "sentiment": summary.sentiment,
        "tags": tags,
        "meta": {
            "model": summary.model,
            "basis": summary.basis,
            "cache_hit": cache_hit,
            "latency_ms": latency_ms,
            "prompt_tokens": summary.prompt_tokens,
            "completion_tokens": summary.completion_tokens,
            "cached_at": summary.created_at.isoformat() if summary.created_at else None,
        },
    }


def _build_user_prompt(title: str, source: str, published: str, excerpt: str) -> str:
    body_section = f"\n기사 본문 발췌:\n{excerpt}\n" if excerpt else "\n(본문 추출 불가: 제목과 출처 메타데이터 기반 분석)\n"
    return f"""아래 경제/산업 뉴스 기사를 분석해 JSON 형식으로 응답하세요.

기사 제목: {title}
출처: {source}
발행일: {published}
{body_section}
반드시 아래 JSON 스키마를 정확히 따르세요:
{{
  "one_line": "기사 핵심을 한 문장으로 요약",
  "what": "핵심 사실과 상황을 1~2문장으로 설명",
  "why": "이 사건/이슈의 발생 배경과 원인을 1~2문장으로 설명",
  "next": "시장·산업·투자자 관점의 시사점과 향후 전망을 1~2문장으로 설명",
  "key_points": ["핵심 포인트 1", "핵심 포인트 2", "핵심 포인트 3"],
  "sentiment": "긍정 또는 중립 또는 부정 중 하나",
  "tags": ["관련키워드1", "관련키워드2", "관련키워드3"]
}}"""


def _link_user_scrap_if_exists(db: Session, user_id: Optional[int], url_hash: str, summary_id: int) -> None:
    if user_id is None:
        return
    scrap = (
        db.query(Scrap)
        .filter(Scrap.user_id == user_id, Scrap.url_hash == url_hash)
        .first()
    )
    if scrap and scrap.summary_id != summary_id:
        scrap.summary_id = summary_id
        db.commit()


async def summarize_article(
    db: Session,
    *,
    title: str,
    link: str,
    source: str,
    published: str,
    user_id: Optional[int] = None,
    force_refresh: bool = False,
    llm_client: Optional[AsyncOpenAI] = None,
    excerpt_fetcher=fetch_article_excerpt,
) -> dict[str, Any]:
    """
    Summarize an article using DB caching + optional HTML excerpt + OpenAI Structured JSON output.
    """
    started = time.perf_counter()
    u_hash = hash_url(link or title)

    # 1. Cache lookup
    if not force_refresh:
        cached = db.query(ArticleSummary).filter(ArticleSummary.url_hash == u_hash).first()
        if cached:
            _link_user_scrap_if_exists(db, user_id, u_hash, cached.id)
            elapsed_ms = int((time.perf_counter() - started) * 1000)
            logger.info("LLM 요약 캐시 히트: %s (%dms)", title[:40], elapsed_ms)
            return serialize_summary(cached, cache_hit=True, latency_ms=elapsed_ms)

    client = llm_client or _openai_client
    if client is None:
        raise RuntimeError("OPENAI_API_KEY가 설정되지 않았습니다.")

    # 2. Best-effort article excerpt extraction
    excerpt, basis = await excerpt_fetcher(link)

    # 3. Call LLM API
    prompt = _build_user_prompt(title=title, source=source, published=published, excerpt=excerpt)
    response = await client.chat.completions.create(
        model=OPENAI_MODEL,
        messages=[
            {"role": "system", "content": SYSTEM_PROMPT},
            {"role": "user", "content": prompt},
        ],
        response_format={"type": "json_object"},
        temperature=0.2,
        max_tokens=700,
    )

    content = response.choices[0].message.content or "{}"
    parsed = json.loads(content)

    usage = getattr(response, "usage", None)
    prompt_tokens = int(getattr(usage, "prompt_tokens", 0) or 0)
    completion_tokens = int(getattr(usage, "completion_tokens", 0) or 0)

    key_points = parsed.get("key_points")
    if not isinstance(key_points, list):
        key_points = []
    key_points = [str(p).strip() for p in key_points if str(p).strip()][:5]

    tags = parsed.get("tags")
    if not isinstance(tags, list):
        tags = []
    tags = [str(t).strip() for t in tags if str(t).strip()][:5]

    sentiment = str(parsed.get("sentiment", "중립")).strip()
    if sentiment not in ("긍정", "중립", "부정"):
        sentiment = "중립"

    # 4. Persist / upsert summary
    summary = db.query(ArticleSummary).filter(ArticleSummary.url_hash == u_hash).first()
    if summary is None:
        summary = ArticleSummary(
            article_url=link,
            url_hash=u_hash,
            title=title,
            one_line=str(parsed.get("one_line") or parsed.get("what") or title).strip(),
            what=str(parsed.get("what", "")).strip(),
            why=str(parsed.get("why", "")).strip(),
            next=str(parsed.get("next", "")).strip(),
            key_points_json=json.dumps(key_points, ensure_ascii=False),
            sentiment=sentiment,
            tags_json=json.dumps(tags, ensure_ascii=False),
            model=OPENAI_MODEL,
            basis=basis,
            prompt_tokens=prompt_tokens,
            completion_tokens=completion_tokens,
        )
        db.add(summary)
    else:
        summary.title = title
        summary.one_line = str(parsed.get("one_line") or parsed.get("what") or title).strip()
        summary.what = str(parsed.get("what", "")).strip()
        summary.why = str(parsed.get("why", "")).strip()
        summary.next = str(parsed.get("next", "")).strip()
        summary.key_points_json = json.dumps(key_points, ensure_ascii=False)
        summary.sentiment = sentiment
        summary.tags_json = json.dumps(tags, ensure_ascii=False)
        summary.model = OPENAI_MODEL
        summary.basis = basis
        summary.prompt_tokens = prompt_tokens
        summary.completion_tokens = completion_tokens

    db.commit()
    db.refresh(summary)

    _link_user_scrap_if_exists(db, user_id, u_hash, summary.id)

    elapsed_ms = int((time.perf_counter() - started) * 1000)
    logger.info(
        "LLM 요약 완료: model=%s basis=%s tokens=%d+%d latency=%dms",
        OPENAI_MODEL,
        basis,
        prompt_tokens,
        completion_tokens,
        elapsed_ms,
    )
    return serialize_summary(summary, cache_hit=False, latency_ms=elapsed_ms)
