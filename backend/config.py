"""Application configuration loaded from environment variables."""

import os
from datetime import timedelta, timezone
from dotenv import load_dotenv

load_dotenv()

KST = timezone(timedelta(hours=9))

DATABASE_URL = os.getenv("DATABASE_URL", "sqlite:///./data/finnews.db")
JWT_SECRET_KEY = os.getenv("JWT_SECRET_KEY", "dev-secret-change-in-production")
JWT_ALGORITHM = "HS256"
JWT_EXPIRE_HOURS = int(os.getenv("JWT_EXPIRE_HOURS", "24"))

OPENAI_API_KEY = os.getenv("OPENAI_API_KEY", "")
OPENAI_MODEL = os.getenv("OPENAI_MODEL", "gpt-4o-mini")
OPENAI_TIMEOUT_SECONDS = float(os.getenv("OPENAI_TIMEOUT_SECONDS", "25"))

COLLECT_HOUR_KST = int(os.getenv("COLLECT_HOUR_KST", "6"))
COLLECT_MINUTE_KST = int(os.getenv("COLLECT_MINUTE_KST", "0"))
MAX_ARTICLES_PER_KEYWORD = int(os.getenv("MAX_ARTICLES_PER_KEYWORD", "25"))
ENABLE_SCHEDULER = os.getenv("ENABLE_SCHEDULER", "true").lower() == "true"

INTERNAL_API_TOKEN = os.getenv("INTERNAL_API_TOKEN", "")
CORS_ORIGINS = [
    origin.strip()
    for origin in os.getenv("CORS_ORIGINS", "*").split(",")
    if origin.strip()
]

S3_BUCKET_NAME = os.getenv("S3_BUCKET_NAME", "")
AWS_REGION = os.getenv("AWS_REGION", "ap-northeast-2")

DEFAULT_STARTER_KEYWORDS = ["AI", "경제", "금리", "반도체", "주식"]
