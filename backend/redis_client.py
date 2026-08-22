"""
redis_client.py
───────────────
Redis 연결 싱글톤 유틸리티.

Docker Compose 환경에서 REDIS_HOST는 서비스명 'redis' (내부 DNS 자동 해석),
로컬 개발 환경에서는 'localhost' 로 .env 파일에서 오버라이드.
"""

import os
import redis
from dotenv import load_dotenv

load_dotenv()

REDIS_HOST = os.getenv("REDIS_HOST", "redis")
REDIS_PORT = int(os.getenv("REDIS_PORT", 6379))


def get_redis() -> redis.Redis:
    """Redis 클라이언트 인스턴스를 반환한다."""
    return redis.Redis(
        host=REDIS_HOST,
        port=REDIS_PORT,
        db=0,
        decode_responses=True,  # bytes → str 자동 디코딩
        socket_connect_timeout=5,
        socket_timeout=5,
    )


# 모듈 로드 시 공유 클라이언트 생성 (FastAPI 라이프사이클 내에서 재사용)
redis_client = get_redis()
