# finnews-scrap-assistant

## 1. Project Overview (프로젝트 개요)

*   **배경 및 문제 정의:** 
    경제 신문 스크랩 과정에서 '기사 내용을 파악하고 구조화'하는 시간보다 **'적절한 경제 신문을 서치하고 고르는' 데 불필요한 시간과 노력이 더 많이 소모**됨. 원하는 기업의 최근 뉴스를 찾기 위해 직접 검색하고 수많은 양산형 기사 중 하나를 골라내야 하는 피로도가 존재함.
*   **프로젝트 목적:** 
    *   원하는 기업/이슈를 키워드로 입력하면 가장 관련성 높은 경제 신문을 즉시 서치해 주는 서비스
    *   원하는 키워드가 없더라도, 사용자의 **기존 스크랩 내역(Vector DB)을 기반으로 맞춤형 기사를 추천**해 주는 서비스

---

## 2. System Requirements

### 🔍 뉴스 탐색 및 검색
*   **키워드 검색:** 사용자는 관심 있는 기업명이나 특정 키워드를 입력하여 관련 뉴스를 조회할 수 있다.
*   **개인화 추천:** 검색어 입력이 없어도, 기존에 스크랩했던 기사들의 문맥을 분석하여 맞춤형 뉴스를 추천받을 수 있다.
*   **중복/어뷰징 제거:** 제목이 거의 유사한 양산형 기사는 대표 1건만 캐시에 등록하여 필터링하며, 이전 검색 시점 이후의 새로운 기사들만 확인할 수 있다.

### 📝 기사 스크랩 및 핵심 요약 
*   **선택적 스크랩:** 검색된 여러 기사 헤드라인 중, 본인이 자세히 읽고 싶은 특정 기사만 선택하여 스크랩 보관함에 저장할 수 있다.
*   **AI 구조화 요약:** 사용자는 LLM API가 정해진 양식에 따라 자동 생성해 준 핵심 요약본을 통해 복잡한 경제 기사 내용을 쉽게 구조화하고 파악할 수 있다.

---

## 3. Technology Stack (기술 스택)

| 분야 | 기술 스택 | 세부 역할 |
| :--- | :--- | :--- |
| **Frontend** | HTML / JS | UI 렌더링 및 API 통신 (S3 + CloudFront 정적 호스팅) |
| **Backend** | FastAPI (Python) | 메인 비즈니스 로직 및 실시간 검색/추천 API (EC2) |
| **Data Pipeline** | EventBridge + Lambda | 1시간 간격 Google 뉴스 RSS 자동화 수집 (서버리스) |
| **Database** | PostgreSQL + pgvector | 스크랩 기사 영구 저장 및 벡터 유사도(코사인) 실시간 검색 (RDS) |
| **Cache Memory** | Redis (Docker) | 오늘자 최신 기사 임시 적재 및 빠른 조회 (EC2 내 컨테이너) |
| **AI / LLM** | OpenAI API 등 | 선택된 스크랩 기사의 본문 요약 및 텍스트 임베딩(Vector) 추출 |

---

## 4. System Architecture

```mermaid
flowchart TD
    Client([사용자 브라우저])
    LLM[외부 LLM API]
    News[Google 뉴스 RSS API]

    subgraph AWS_Cloud [AWS 클라우드 환경]
        
        subgraph Frontend [정적 웹 호스팅]
            CF(Amazon CloudFront) -.- S3(Amazon S3 : HTML/JS)
        end
        
        subgraph Serverless_Pipeline [서버리스 데이터 수집]
            EB((EventBridge)) -->|1시간 주기 트리거| Lambda(AWS Lambda : RSS 수집)
        end
        
        subgraph EC2_Server [EC2 인스턴스]
            API(FastAPI 백엔드)
            Redis[(Redis 컨테이너)]
        end
        
        RDS[(RDS : PostgreSQL + pgvector)]
        
    end

    Client -->|웹 화면 요청| CF
    Client -->|키워드 검색 및 스크랩| API
    
    Lambda -->|최신 기사 수집| News
    Lambda -->|수집 결과 임시 저장| Redis
    
    API <-->|뉴스 목록 즉시 조회| Redis
    API <-->|기사 요약 및 임베딩| LLM
    API -->|스크랩 확정 기사 영구 저장| RDS
```
## 5. Dev Docs
본 프로젝트는 단순한 기능 구현을 넘어, 비즈니스 리스크와 서버 안정성을 꼼꼼하게 고려한 아키텍처 설계와 효율적인 데이터 수집 방식의 자동화 엔지니어링에 중점을 두었습니다.

### 💡 1. 비용 효율적인 단일 EC2 컨테이너 운용
설계 구조: 메인 백엔드(FastAPI)와 캐시 서버(Redis)를 분리하지 않고 하나의 EC2 인스턴스 내에서 2개의 Docker 컨테이너로 각각 독립 실행함.

기대 효과: 네트워크 통신 지연(Latency)을 최소화하고, FastAPI 서버에 크래시가 발생하더라도 Redis 캐시 데이터는 소실되지 않고 독립적으로 생존할 수 있는 안전한 구조 확보.

### 💡 2. 서버 안정성을 위한 2중 메모리 방어선 (OOM 방지)
EC2 프리티어 인스턴스의 제한적인 메모리(RAM 1GB) 환경에서 크롤링 데이터가 무한 적재되어 리눅스 커널이 프로세스를 강제 종료(OOM Killer)하는 현상을 방지하기 위해 2단계 방어 구조를 적용함.

- 1차 방어선 (TTL - Time-To-Live 자동 폭파):
람다(Lambda)가 데이터를 Redis에 적재할 때 86400초(24시간)의 TTL을 강제 부여. 기한이 만료된 어제의 뉴스는 Redis 엔진이 자체적으로 삭제하여 데이터 비대화를 원천 차단함.

- 2차 방어선 (maxmemory-policy LRU):
트래픽 급증으로 인해 24시간 내에 허용치 이상의 기사가 수집될 경우를 대비하여, Redis 구동 시 상한선(maxmemory 200mb)을 부여. 한계 도달 시 가장 오랫동안 조회되지 않은 데이터부터 밀어내는 allkeys-lru 정책을 적용하여 서버 다운 리스크 완벽 제거.

### 💡 3. 파이프라인 리스크를 제거한 자동화 수집 로직
- 설계 구조: 웹 스크래핑(HTML Parsing) 시 발생하는 사이트 구조 변경 및 IP 차단 리스크를 방지하기 위해 Google 뉴스 RSS (XML) 데이터를 타깃으로 설정.

- 기대 효과: AWS EventBridge 스케줄러와 Lambda를 결합하여 1시간 주기로 동작하는 견고한 서버리스 수집 파이프라인 완성. 예외 처리와 모니터링이 용이한 자동화 시스템 구축.

---

## v2.0 변경 사항 (2026-09-06)

### 🔄 아키텍처 축소 및 변경

프로젝트의 핵심 가치인 **"키워드 검색 + LLM 요약"** 에 집중하기 위해 불필요한 구성 요소를 제거하고 아키텍처를 단순화함.

#### ❌ 제거된 기능
- 사용자 로그인 / 인증
- 스크랩 보관함
- 개인화 맞춤 추천
- RDS (PostgreSQL + pgvector) — VectorDB 불필요

#### ✅ 유지 및 강화된 기능
- Google 뉴스 RSS 자동 수집 (EventBridge + Lambda)
- Redis → **S3 + 서버 메모리** 캐시로 전환
- 키워드 검색 (제목 텍스트 매칭으로 개선)
- LLM API 기사 요약 (`POST /summarize`) 강화

### 💡 4. Redis → S3 + 서버 메모리 캐시 전환

**변경 이유:**
- 수집 기사 수 ~250건, 총 데이터 크기 ~125KB — Redis 컨테이너 운용의 오버스펙 판단
- Redis가 진가를 발휘하는 영역: 수십만 건 고속 조회, 멀티 서버 공유 — 현재 규모와 불일치

**새 구조:**
```
Lambda → S3(latest.json) → FastAPI(시작 시 S3 로드, 1시간 자동 갱신) → 메모리에서 즉시 반환
```

**장점:**
- Redis 컨테이너 제거 → docker-compose 단순화 (컨테이너 1개)
- Lambda가 EC2 IP 없이 IAM 권한만으로 S3에 기록 (디커플링 강화)
- EC2 재시작 시 S3에서 즉시 복구
- 기사 검색 응답 속도: 메모리 직접 조회 (~0ms)

**Trade-off:**
- EC2 다중 인스턴스(수평 확장) 환경에서는 서버별 캐시 불일치 발생 가능
  → 해당 시점에 Redis 또는 ElastiCache로 재전환 필요 (현재 단일 EC2이므로 무관)

### 💡 5. 키워드 검색 방식 개선

**v1.0:** Redis 키 prefix 매칭 (`news:경제:*`) — 수집 카테고리와 정확히 일치해야만 검색 가능

**v2.0:** 전체 캐시에서 기사 제목(title) 텍스트 포함 여부로 필터링
- "삼성전자", "애플", "연준" 등 구체적 검색어 동작
- Lambda 수집 키워드: 광범위한 카테고리 5개 (경제/주식/금리/환율/부동산)

### 💡 6. LLM 요약 API (`POST /summarize`)

기사 제목·출처·발행일을 OpenAI API에 전달하여 **What / Why / Next** 3단 구조 요약 반환.

```json
{
  "what": "핵심 상황 설명",
  "why":  "발생 배경 및 원인",
  "next": "시사점 및 전망"
}
```

> **TODO:** 향후 기사 본문 크롤링 연동 시 프롬프트에 원문 추가하여 요약 정확도 향상 예정.

### v2.0 기술 스택

| 분야 | 기술 스택 | 세부 역할 |
| :--- | :--- | :--- |
| **Frontend** | HTML / JS (Tailwind) | 검색 UI, API 통신 (S3 + CloudFront 정적 호스팅) |
| **Backend** | FastAPI (Python) | 뉴스 검색 + LLM 요약 API (EC2) |
| **Data Pipeline** | EventBridge + Lambda | 1시간 간격 RSS 수집 → S3 저장 |
| **Cache** | S3 + 서버 메모리 | latest.json을 FastAPI가 메모리에 로드 (Redis 대체) |
| **AI / LLM** | OpenAI API (gpt-4o-mini) | 기사 제목 기반 What/Why/Next 구조 요약 |

---

## v3.0 변경 사항 (2026-12-03)

### 🚀 주요 신규 기능
- **자체 회원가입 / 로그인 (`users` DB + bcrypt + JWT)**: 사용자별 계정 생성 및 인증 지원
- **개인별 RSS 검색 키워드 DB (`user_keywords`)**: 기존 하드코딩 키워드 제거, UI에서 계정별 키워드 편집 가능
  - **익일 적용 정책:** 오늘 키워드를 추가/수정/삭제하면 **다음날 오전 06:00(KST) 스케줄러부터** 수집에 반영됨 (`effective_from = tomorrow_kst`)
- **스크랩 보관함 (`scraps` DB)**: 수집된 기사에서 클릭 한 번으로 URL 및 메모 영구 저장, 중복 스크랩 방지, AI 요약 자동 연동
- **LLM API 4단계 요약 파이프라인 (`POST /summarize`)**:
  1. `article_summaries` DB 캐시 우선 조회 (`url_hash` SHA-256)
  2. 경량 본문 추출 시도 (`httpx` + `HTMLParser`) + 메타데이터 Fallback
  3. System/User 역할 분리 프롬프트 + JSON Schema (`one_line`, `what`, `why`, `next`, `key_points`, `sentiment`, `tags`)
  4. 토큰·지연시간·분석 근거(`basis`) 메타데이터 반환 및 스크랩 자동 연결

### 🏗️ 인프라 단순화 (ALB + Public EC2)
- Private Subnet의 RDS 및 Read Replica 구성을 생략하고, **Public Subnet 단일 EC2 내 Docker Compose (`FastAPI` + `PostgreSQL 16`) + 앞단 `ALB`** 구조로 통합
- 자세한 AWS 세팅 절차 및 LLM API 설계 설명은 [AWS_SETUP_AND_LLM_DESIGN.md](docs/AWS_SETUP_AND_LLM_DESIGN.md) 참고