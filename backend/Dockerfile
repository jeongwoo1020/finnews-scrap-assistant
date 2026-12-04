# ────────────────────────────────────────────────────
# FastAPI 백엔드 컨테이너 빌드 설정
# ────────────────────────────────────────────────────

# Python 3.11 slim (경량 이미지)
FROM python:3.11-slim

# 작업 디렉토리
WORKDIR /app

# 의존성 먼저 복사 → Docker 레이어 캐시 활용 (코드 변경 시 재설치 방지)
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

# 소스코드 복사
COPY . .

# FastAPI 서버 실행 (uvicorn)
#   - host 0.0.0.0: 컨테이너 외부(EC2)에서도 접근 가능
#   - reload=False: 프로덕션 환경
CMD ["uvicorn", "main:app", "--host", "0.0.0.0", "--port", "8000", "--proxy-headers", "--forwarded-allow-ips", "*"]
