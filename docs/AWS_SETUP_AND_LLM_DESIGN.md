# FinNews v3.0 아키텍처, LLM API 설계 및 AWS 세팅 가이드

## 1. v3.0 시스템 아키텍처

Private Subnet의 RDS(및 Read Replica) 구성을 생략하고, **ALB + Public Subnet 단일 EC2(FastAPI + PostgreSQL 컨테이너)** 구조로 단순화하면서도 계정 기반 인증, 사용자별 키워드 관리(익일 스케줄러 반영), 스크랩 보관함, LLM 요약 캐싱을 모두 지원하도록 설계했습니다.

```mermaid
flowchart LR
    User([사용자 브라우저])
    RSS[Google News RSS]
    LLM[OpenAI LLM API]

    subgraph AWS_VPC [AWS VPC]
        subgraph Public_Subnets [Public Subnets - 2개 AZ]
            ALB[Application Load Balancer\nHTTP:80 / HTTPS:443]
            subgraph EC2 [EC2 Instance - Docker Compose]
                API[FastAPI Backend :8000\n+ APScheduler 매일 06:00 KST\n+ 정적 UI 서빙 /]
                DB[(PostgreSQL 16\nDocker Volume: pgdata)]
            end
        end
    end

    User -->|HTTP/HTTPS| ALB
    ALB -->|Target Group :8000\nHealth Check /health| API
    API <-->|SQLAlchemy ORM| DB
    API -->|매일 06:00 KST RSS 수집| RSS
    API -->|요약 요청 HTTPS Outbound| LLM
```

### 핵심 DB 테이블 구성 (`EC2 PostgreSQL`)
| 테이블 | 역할 | 핵심 컬럼 / 정책 |
| :--- | :--- | :--- |
| `users` | 자체 로그인 계정 | `username`(unique), `password_hash`(bcrypt), `display_name` |
| `user_keywords` | 사용자별 RSS 검색 키워드 | `user_id`, `keyword`, **`effective_from` (수정 시 익일 KST 날짜 설정)** |
| `articles` | 수집된 기사 마스터 | `url`, `url_hash`(SHA-256 unique), `title`, `source`, `published` |
| `user_articles` | 날짜별·사용자별 수집 매핑 | `user_id`, `article_id`, `keyword`, `collected_date` |
| `scraps` | 사용자 스크랩 보관함 | `user_id`, `article_url`, `url_hash`, `memo`, `summary_id`(FK) |
| `article_summaries` | LLM 요약 캐시 | `url_hash`(unique), `one_line`, `what`, `why`, `next`, `key_points_json`, `sentiment`, `tags_json`, 토큰/모델 메타 |
| `collection_runs` | 수집 스케줄러 실행 이력 | `run_date`, `triggered_by`, `status`, `keywords_count`, `articles_collected` |

---

## 2. LLM API 호출 설계 (설명/발표 포인트)

`backend/services/llm_summarizer.py` 는 단순한 API 래퍼가 아니라 **비용 절감 · 응답 속도 · 정확도 · 장애 내성**을 고려한 4단계 파이프라인으로 설계되었습니다.

```mermaid
flowchart TD
    Req[POST /summarize 요청] --> Cache{1. DB 캐시 조회\narticle_summaries}
    Cache -->|Hit| ReturnCached[즉시 반환 ~5ms\nOpenAI 비용 0원]
    Cache -->|Miss| Extract[2. 경량 본문 발췌\nhttpx + HTMLParser, 4초 타임아웃]
    Extract -->|본문 확보 >= 100자| PromptBody[basis = article_body\n최대 2,400자 발췌 포함]
    Extract -->|차단/리다이렉트 실패| PromptTitle[basis = title_metadata\n제목+출처+발행일로 Fallback]
    PromptBody --> OpenAI[3. OpenAI API 호출\nSystem/User 분리 + JSON Object Mode]
    PromptTitle --> OpenAI
    OpenAI --> Save[4. DB 저장 및 스크랩 연결\n토큰·지연시간 메타데이터 반환]
```

### 설계 포인트 4가지
1. **DB 기반 응답 캐싱 (비용 & 지연시간 최적화)**
   - 기사 URL의 SHA-256 해시(`url_hash`)를 키로 `article_summaries` 테이블을 먼저 조회합니다.
   - 여러 사용자가 같은 기사를 요약 요청하거나, 본인이 스크랩함에서 다시 조회할 때 **OpenAI API를 재호출하지 않고 DB에서 즉시 반환**합니다 (`cache_hit: true`).
2. **경량 본문 추출 + Graceful Fallback (안정성)**
   - Google News RSS는 제목과 링크만 제공하므로, `httpx` + 파이썬 표준 `html.parser`로 `<meta description>`과 `<p>` 본문 발췌를 시도합니다(4초 타임아웃, 최대 2,400자 제한으로 입력 토큰 폭증 방지).
   - 언론사가 크롤링을 차단하거나 JS 리다이렉트 페이지인 경우에도 에러를 내지 않고 제목·출처·발행일 기반 분석으로 자동 전환(Fallback)하며, 응답의 `meta.basis`(`article_body` vs `title_metadata`)로 분석 근거를 UI에 투명하게 표시합니다.
3. **역할 분리 프롬프트 + JSON 스키마 강제 (출력 일관성)**
   - `System Prompt`에 애널리스트 페르소나와 *"확인되지 않은 수치를 지어내지 말 것"*이라는 환각 억제 규칙을 명시하고, `temperature=0.2`와 `response_format={"type": "json_object"}`를 적용해 프론트엔드 파싱 실패를 방지합니다.
   - 출력 필드를 `one_line`, `what`, `why`, `next`, `key_points`, `sentiment(긍정/중립/부정)`, `tags`로 구조화했습니다.
4. **보안 및 관측 가능성 (Security & Observability)**
   - `OPENAI_API_KEY`는 브라우저가 아닌 EC2 백엔드(`.env`)에만 보관하여 키 유출을 차단합니다.
   - Public Subnet EC2가 Internet Gateway(IGW)를 통해 직접 `api.openai.com:443`에 통신하므로 별도 NAT Gateway 비용이 들지 않습니다.
   - 응답 `meta`에 `model`, `basis`, `cache_hit`, `latency_ms`, `prompt_tokens`, `completion_tokens`를 포함해 비용·성능 모니터링이 가능합니다.

---

## 3. 키워드 "다음날 스케줄러부터 적용" 동작 원리

- 사용자가 오늘(`2026-12-03` KST) 키워드를 추가하거나 수정하면 `user_keywords.effective_from`이 **내일 날짜(`2026-12-04`)** 로 저장됩니다.
- 매일 `06:00 KST`에 실행되는 `APScheduler` 작업(또는 EventBridge+Lambda)은 `effective_from <= 실행일(KST)` 조건으로 키워드를 조회하므로, 오늘 바꾼 키워드는 **내일 스케줄러부터** 수집에 반영됩니다.
- 여러 사용자가 같은 키워드(예: `AI`)를 구독해도 수집기(`rss_collector.py`)가 **고유 키워드당 RSS를 1회만 호출**하고 `user_articles`로 매핑해 외부 요청량을 최소화합니다.
- 개발/발표 시 즉시 확인이 필요한 경우 UI의 **`⚡ 지금 즉시 수집(테스트)`** 버튼(`POST /news/collect-now?include_pending=true`)으로 내일 예정 키워드까지 즉시 테스트할 수 있습니다.

---

## 4. AWS 세팅 방법 (ALB + Public Subnet EC2)

> 기존 계획의 Private Subnet, NAT Gateway, RDS, Read Replica는 **모두 생략**하고 아래 순서대로 구성합니다.

### Step 1. VPC & Public Subnet 2개 확인 (ALB 필수 조건)
ALB는 최소 **2개 이상의 가용 영역(AZ)** 에 있는 서브넷이 필요합니다.
1. AWS 콘솔 → **VPC** → 기본 VPC 사용 또는 새 VPC 생성 (`10.0.0.0/16`).
2. **서브넷 2개**를 서로 다른 AZ에 생성 (예: `ap-northeast-2a` = `10.0.1.0/24`, `ap-northeast-2c` = `10.0.2.0/24`).
3. 각 서브넷 설정 → **퍼블릭 IPv4 주소 자동 할당 활성화**.
4. **인터넷 게이트웨이(IGW)** 생성 후 VPC에 연결.
5. **라우팅 테이블**에 `0.0.0.0/0` → `Internet Gateway` 경로 추가 후 위 2개 서브넷과 연결.

### Step 2. 보안 그룹(Security Group) 2개 생성
1. **`sg-finnews-alb`** (ALB용)
   - 인바운드: `HTTP (80)` / 소스 `0.0.0.0/0` (HTTPS 적용 시 `443` 추가)
   - 아웃바운드: 모든 트래픽 허용 (또는 대상 `sg-finnews-ec2` 포트 `8000`)
2. **`sg-finnews-ec2`** (EC2용)
   - 인바운드 1: 사용자 지정 TCP **`8000`** / 소스 **`sg-finnews-alb`** (ALB를 통해서만 백엔드 접근 허용!)
   - 인바운드 2: `SSH (22)` / 소스 `내 IP`
   - 아웃바운드: 모든 트래픽 `0.0.0.0/0` 허용 (EC2에서 Google RSS, OpenAI API, Docker Hub 통신 필수)
   - *참고: PostgreSQL(5432)은 EC2 내부 Docker 네트워크로만 통신하므로 인바운드에 열지 않습니다.*

### Step 3. EC2 인스턴스 생성 및 Docker 실행
1. **EC2 → 인스턴스 시작**:
   - AMI: `Ubuntu 24.04 LTS` 또는 `Amazon Linux 2023`
   - 인스턴스 유형: `t3.small` 권장 (`t3.micro`/`t2.micro`도 가능하지만 Docker 빌드 시 스왑 메모리 1~2GB 설정 권장)
   - 네트워크: 위에서 만든 **Public Subnet (예: `ap-northeast-2a`)**, **퍼블릭 IP 자동 할당 활성화**, 보안 그룹 **`sg-finnews-ec2`** 선택
   - 스토리지: `gp3 20GB`
2. **SSH 접속 후 Docker 설치**:
   ```bash
   # Ubuntu 기준
   sudo apt-get update && sudo apt-get install -y docker.io docker-compose-v2 git
   sudo usermod -aG docker $USER
   # 재접속 후 docker compose version 확인
   ```
   *(t2.micro/t3.micro 1GB RAM 환경이면 빌드 OOM 방지를 위해 2GB swap 추가 권장)*
   ```bash
   sudo fallocate -l 2G /swapfile && sudo chmod 600 /swapfile
   sudo mkswap /swapfile && sudo swapon /swapfile
   ```
3. **코드 배포 및 환경변수 설정**:
   ```bash
   git clone <YOUR_REPO_URL>
   cd finnews-scrap-assistant
   cp .env.example .env
   nano .env   # OPENAI_API_KEY, JWT_SECRET_KEY, POSTGRES_PASSWORD, INTERNAL_API_TOKEN 입력
   docker compose up -d --build
   ```
4. **EC2 내부 동작 확인**:
   ```bash
   curl http://localhost:8000/health
   # {"status":"ok","version":"3.0.0","database":"connected",...}
   ```

### Step 4. 대상 그룹(Target Group) 및 ALB 연결
1. **EC2 → 대상 그룹(Target Groups) → 대상 그룹 생성**:
   - 대상 유형: **인스턴스**
   - 이름: `tg-finnews-backend`
   - 프로토콜 / 포트: `HTTP` / **`8000`**
   - 상태 검사(Health check) 경로: **`/health`** (성공 코드 `200`)
   - 대상 등록: 생성한 EC2 인스턴스 선택 → `아래에 보류 중인 것으로 포함` → 생성
2. **EC2 → 로드 밸런서(Load Balancers) → ALB 생성**:
   - 체계: **인터넷 경계(Internet-facing)**
   - 네트워크 매핑: VPC 선택 + **Public Subnet 2개(`2a`, `2c`) 모두 선택**
   - 보안 그룹: **`sg-finnews-alb`** 선택
   - 리스너 및 라우팅: `HTTP:80` → **`tg-finnews-backend`** 전달
3. 대상 그룹 상태가 **`Healthy`** 가 되면 ALB의 DNS 이름(`http://finnews-alb-xxxx.ap-northeast-2.elb.amazonaws.com`)으로 브라우저에서 바로 접속합니다!

### (선택) AWS EventBridge + Lambda를 스케줄러로 계속 쓰고 싶은 경우
EC2 내부 `APScheduler`가 이미 매일 `06:00 KST`에 동작하므로 Lambda 없이도 동작합니다.
만약 아키텍처 상 **EventBridge + Lambda** 를 유지하고 싶다면:
1. EC2 `.env`에서 `ENABLE_SCHEDULER=false`로 두고, `INTERNAL_API_TOKEN`을 임의의 긴 시크릿으로 설정합니다.
2. Lambda(`lambda/handler.py`) 환경변수에 `BACKEND_INTERNAL_URL=http://<ALB-DNS>`, `INTERNAL_API_TOKEN=<동일값>`을 입력합니다.
3. EventBridge 규칙을 `cron(0 21 * * ? *)` (UTC 21:00 = 매일 KST 06:00)으로 설정해 Lambda를 트리거하면 Lambda가 DB 키워드를 조회해 수집 후 적재합니다.
