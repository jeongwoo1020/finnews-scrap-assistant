"""Automated tests for FinNews v3.0 backend (auth, next-day keywords, RSS collection, scraps, LLM cache)."""

from datetime import timedelta
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import patch

# Configure isolated SQLite DB and test env BEFORE importing backend modules
_TMP_DIR = tempfile.TemporaryDirectory()
os.environ["DATABASE_URL"] = f"sqlite:///{Path(_TMP_DIR.name) / 'test_finnews.db'}"
os.environ["JWT_SECRET_KEY"] = "test-secret-key-for-unit-tests"
os.environ["ENABLE_SCHEDULER"] = "false"
os.environ["INTERNAL_API_TOKEN"] = "test-internal-token"
os.environ["OPENAI_API_KEY"] = "sk-test-placeholder"

BACKEND_DIR = Path(__file__).resolve().parent.parent / "backend"
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from fastapi.testclient import TestClient  # noqa: E402
import database  # noqa: E402
import main  # noqa: E402
from models import Article, UserKeyword  # noqa: E402
from services import llm_summarizer  # noqa: E402
from services.rss_collector import collect_news_for_date, today_kst, tomorrow_kst  # noqa: E402


class _FakeCompletions:
    def __init__(self) -> None:
        self.calls = 0

    async def create(self, **kwargs):
        self.calls += 1
        payload = {
            "one_line": "한은 금리 동결로 시장 불확실성이 일부 완화됐다.",
            "what": "한국은행이 기준금리를 현 수준으로 동결했다.",
            "why": "물가 안정세와 가계부채·환율 변동성을 동시에 고려한 결정이다.",
            "next": "단기적으로 채권·성장주 투자 심리에 우호적 환경이 예상된다.",
            "key_points": [
                "기준금리 현 수준 유지",
                "환율 및 가계부채 모니터링 지속",
                "향후 인하 시점은 데이터에 따라 결정",
            ],
            "sentiment": "긍정",
            "tags": ["금리", "한국은행", "통화정책"],
        }
        return SimpleNamespace(
            choices=[SimpleNamespace(message=SimpleNamespace(content=json.dumps(payload, ensure_ascii=False)))],
            usage=SimpleNamespace(prompt_tokens=180, completion_tokens=120),
        )


class _FakeOpenAIClient:
    def __init__(self) -> None:
        self.completions = _FakeCompletions()
        self.chat = SimpleNamespace(completions=self.completions)


class FinNewsV3TestCase(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.client_ctx = TestClient(main.app)
        cls.client = cls.client_ctx.__enter__()

    @classmethod
    def tearDownClass(cls) -> None:
        cls.client_ctx.__exit__(None, None, None)
        database.engine.dispose()
        _TMP_DIR.cleanup()

    def setUp(self) -> None:
        database.Base.metadata.drop_all(bind=database.engine)
        database.Base.metadata.create_all(bind=database.engine)

    def _register_user(self, username: str, password: str = "pass1234", keywords: list[str] | None = None) -> dict:
        res = self.client.post(
            "/auth/register",
            json={
                "username": username,
                "password": password,
                "display_name": username.upper(),
                "keywords": keywords if keywords is not None else [],
            },
        )
        self.assertEqual(res.status_code, 201, res.text)
        return res.json()

    def _auth_header(self, token: str) -> dict[str, str]:
        return {"Authorization": f"Bearer {token}"}

    def test_health_and_frontend_route(self) -> None:
        res = self.client.get("/health")
        self.assertEqual(res.status_code, 200)
        body = res.json()
        self.assertEqual(body["status"], "ok")
        self.assertEqual(body["database"], "connected")

        home = self.client.get("/")
        self.assertEqual(home.status_code, 200)
        self.assertIn("FinNews", home.text)

    def test_auth_register_login_and_me(self) -> None:
        reg = self._register_user("alice", "secret123", ["AI"])
        token = reg["access_token"]

        dup = self.client.post(
            "/auth/register",
            json={"username": "alice", "password": "secret123"},
        )
        self.assertEqual(dup.status_code, 409)

        bad_login = self.client.post(
            "/auth/login",
            json={"username": "alice", "password": "wrong"},
        )
        self.assertEqual(bad_login.status_code, 401)

        ok_login = self.client.post(
            "/auth/login",
            json={"username": "alice", "password": "secret123"},
        )
        self.assertEqual(ok_login.status_code, 200)

        unauth_me = self.client.get("/auth/me")
        self.assertEqual(unauth_me.status_code, 401)

        me = self.client.get("/auth/me", headers=self._auth_header(token))
        self.assertEqual(me.status_code, 200)
        self.assertEqual(me.json()["user"]["username"], "alice")
        self.assertEqual(me.json()["keyword_count"], 1)

    def test_keyword_edits_apply_from_next_day_scheduler(self) -> None:
        reg = self._register_user("bob", "secret123", [])
        headers = self._auth_header(reg["access_token"])

        add_res = self.client.post("/keywords", json={"keyword": "반도체"}, headers=headers)
        self.assertEqual(add_res.status_code, 201)
        self.assertEqual(add_res.json()["status"], "scheduled_tomorrow")
        self.assertEqual(add_res.json()["effective_from"], tomorrow_kst().isoformat())

        fetch_calls: list[str] = []

        def fake_fetcher(kw: str, max_articles: int) -> list[dict]:
            fetch_calls.append(kw)
            return [
                {
                    "title": f"{kw} 관련 속보 기사",
                    "link": f"https://example.com/news/{kw}/1",
                    "published": "Thu, 03 Dec 2026 06:00:00 GMT",
                    "source": "테스트경제",
                    "keyword": kw,
                }
            ]

        db = database.SessionLocal()
        try:
            # Today's scheduled run must NOT include newly added keyword
            today_run = collect_news_for_date(
                db, target_date=today_kst(), triggered_by="scheduler", include_pending=False, fetcher=fake_fetcher
            )
            self.assertEqual(today_run["status"], "empty")
            self.assertEqual(fetch_calls, [])

            # Tomorrow's scheduled run MUST pick up the keyword
            tomorrow_run = collect_news_for_date(
                db, target_date=tomorrow_kst(), triggered_by="scheduler", include_pending=False, fetcher=fake_fetcher
            )
            self.assertEqual(tomorrow_run["status"], "success")
            self.assertEqual(fetch_calls, ["반도체"])
        finally:
            db.close()

        news_tomorrow = self.client.get(
            f"/news?target_date={tomorrow_kst().isoformat()}",
            headers=headers,
        )
        self.assertEqual(news_tomorrow.status_code, 200)
        self.assertEqual(news_tomorrow.json()["count"], 1)
        self.assertEqual(news_tomorrow.json()["news"][0]["keyword"], "반도체")

        # PUT /keywords preserves active keyword's effective_from while setting tomorrow on new ones
        db = database.SessionLocal()
        try:
            row = db.query(UserKeyword).filter(UserKeyword.keyword == "반도체").first()
            row.effective_from = today_kst() - timedelta(days=1)
            db.commit()
        finally:
            db.close()

        put_res = self.client.put("/keywords", json={"keywords": ["반도체", "환율"]}, headers=headers)
        self.assertEqual(put_res.status_code, 200)
        kw_statuses = {k["keyword"]: k["status"] for k in put_res.json()["keywords"]}
        self.assertEqual(kw_statuses["반도체"], "active_today")
        self.assertEqual(kw_statuses["환율"], "scheduled_tomorrow")

    def test_multi_user_deduplication_and_scraps(self) -> None:
        user_a = self._register_user("user_a", "pass1234", ["AI"])
        user_b = self._register_user("user_b", "pass1234", ["AI", "환율"])
        headers_a = self._auth_header(user_a["access_token"])
        headers_b = self._auth_header(user_b["access_token"])

        fetched_keywords: list[str] = []

        def fake_fetcher(kw: str, max_articles: int) -> list[dict]:
            fetched_keywords.append(kw)
            return [
                {
                    "title": f"{kw} 메인 리포트",
                    "link": f"https://news.example.com/{kw}/article-1",
                    "published": "Thu, 03 Dec 2026 07:00:00 GMT",
                    "source": "매일경제",
                    "keyword": kw,
                }
            ]

        db = database.SessionLocal()
        try:
            res = collect_news_for_date(
                db,
                target_date=today_kst(),
                triggered_by="scheduler",
                include_pending=True,
                fetcher=fake_fetcher,
            )
            self.assertEqual(res["keywords_count"], 2)
            # "AI" should be fetched only once despite 2 subscribers
            self.assertEqual(sorted(fetched_keywords), ["AI", "환율"])
            self.assertEqual(db.query(Article).count(), 2)
        finally:
            db.close()

        news_a = self.client.get("/news", headers=headers_a).json()
        news_b = self.client.get("/news", headers=headers_b).json()
        self.assertEqual(news_a["count"], 1)
        self.assertEqual(news_b["count"], 2)

        article_a = news_a["news"][0]
        scrap_res = self.client.post(
            "/scraps",
            json={
                "article_url": article_a["link"],
                "title": article_a["title"],
                "source": article_a["source"],
                "published": article_a["published"],
                "keyword": article_a["keyword"],
                "memo": "중요 AI 기사",
            },
            headers=headers_a,
        )
        self.assertEqual(scrap_res.status_code, 201)
        scrap_id = scrap_res.json()["id"]

        # Duplicate scrap is idempotent
        dup_scrap = self.client.post(
            "/scraps",
            json={"article_url": article_a["link"], "title": article_a["title"]},
            headers=headers_a,
        )
        self.assertEqual(dup_scrap.status_code, 201)
        self.assertTrue(dup_scrap.json()["already_scrapped"])

        # User B cannot delete User A's scrap
        forbid_del = self.client.delete(f"/scraps/{scrap_id}", headers=headers_b)
        self.assertEqual(forbid_del.status_code, 404)

        list_a = self.client.get("/scraps", headers=headers_a).json()
        self.assertEqual(list_a["count"], 1)
        self.assertEqual(list_a["scraps"][0]["article_url"], article_a["link"])

        ok_del = self.client.delete(f"/scraps/{scrap_id}", headers=headers_a)
        self.assertEqual(ok_del.status_code, 200)

    def test_llm_summarize_caching_and_scrap_linking(self) -> None:
        user = self._register_user("analyst", "pass1234", ["금리"])
        headers = self._auth_header(user["access_token"])

        fake_client = _FakeOpenAIClient()

        async def fake_excerpt(url: str):
            return ("한국은행 금융통화위원회는 오늘 기준금리를 동결하기로 결정했다. " * 3, "article_body")

        article_payload = {
            "title": "한은 기준금리 동결... 시장 안도",
            "link": "https://news.example.com/rates/100",
            "source": "한국경제",
            "published": "Thu, 03 Dec 2026 09:00:00 GMT",
        }

        with patch.object(llm_summarizer, "_openai_client", fake_client), patch.object(
            llm_summarizer, "fetch_article_excerpt", fake_excerpt
        ):
            # 1st call -> hits mocked OpenAI API
            res1 = self.client.post("/summarize", json=article_payload, headers=headers)
            self.assertEqual(res1.status_code, 200, res1.text)
            body1 = res1.json()
            self.assertFalse(body1["meta"]["cache_hit"])
            self.assertEqual(body1["meta"]["basis"], "article_body")
            self.assertEqual(body1["sentiment"], "긍정")
            self.assertEqual(fake_client.completions.calls, 1)

            # 2nd call -> DB cache hit, OpenAI API not called again
            res2 = self.client.post("/summarize", json=article_payload, headers=headers)
            self.assertEqual(res2.status_code, 200)
            body2 = res2.json()
            self.assertTrue(body2["meta"]["cache_hit"])
            self.assertEqual(fake_client.completions.calls, 1)

        # Scrap after summarize automatically links the summary
        self.client.post(
            "/scraps",
            json={
                "article_url": article_payload["link"],
                "title": article_payload["title"],
                "source": article_payload["source"],
                "published": article_payload["published"],
                "keyword": "금리",
            },
            headers=headers,
        )
        scraps = self.client.get("/scraps", headers=headers).json()
        self.assertEqual(scraps["count"], 1)
        self.assertIsNotNone(scraps["scraps"][0]["summary"])
        self.assertEqual(scraps["scraps"][0]["summary"]["one_line"], "한은 금리 동결로 시장 불확실성이 일부 완화됐다.")

    def test_internal_lambda_endpoints(self) -> None:
        user = self._register_user("lambda_user", "pass1234", [])
        headers = self._auth_header(user["access_token"])
        self.client.post("/keywords", json={"keyword": "핀테크"}, headers=headers)

        # Unauthorized internal call rejected
        unauth = self.client.get("/internal/keywords")
        self.assertEqual(unauth.status_code, 401)

        internal_headers = {"X-Internal-Token": "test-internal-token"}
        tomorrow_str = tomorrow_kst().isoformat()
        kw_res = self.client.get(
            f"/internal/keywords?target_date={tomorrow_str}",
            headers=internal_headers,
        )
        self.assertEqual(kw_res.status_code, 200)
        self.assertIn("핀테크", kw_res.json()["keywords"])

        ingest_res = self.client.post(
            "/internal/articles",
            headers=internal_headers,
            json={
                "target_date": tomorrow_str,
                "articles": [
                    {
                        "title": "핀테크 결제 시장 성장",
                        "link": "https://news.example.com/fintech/1",
                        "source": "전자신문",
                        "published": "Fri, 04 Dec 2026 06:00:00 GMT",
                        "keyword": "핀테크",
                    }
                ],
            },
        )
        self.assertEqual(ingest_res.status_code, 200)
        self.assertEqual(ingest_res.json()["articles_collected"], 1)

        news = self.client.get(f"/news?target_date={tomorrow_str}", headers=headers).json()
        self.assertEqual(news["count"], 1)


if __name__ == "__main__":
    unittest.main(verbosity=2)
