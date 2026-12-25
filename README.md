# market-factor

국내외 시장·환율·원자재·보유종목을 매일 자동 수집해 AI가 등락 원인을 분석하고, 아침/장마감 브리핑과 주간·월간 리포트를 Slack으로 보내는 개인용 자동화 시스템입니다.

**GitHub Actions만 사용합니다.** AWS는 쓰지 않고, 데이터는 모두 이 저장소에 커밋됩니다.

## 구성

- `lambda_function.py` — 시세 수집, AI 분석(GPT-6 Luna 우선, Gemini 폴백), 로컬 JSON/HTML 저장, Slack 알림
- `index.html` — 마켓 팩터 웹앱 (대시보드 / 브리핑 / 리포트, `briefings.json` · `reports.json`)
- `briefings.json` — 일별 브리핑 누적 데이터 (Actions가 갱신 후 커밋)
- `reports.json` — 주간·월간 리포트 목록 (대시보드가 읽음)
- `reports/` — 주간·월간 HTML 리포트
- `raw/` · `analysis/` · `evidence/` · `metadata/` — 일자별 상세 데이터
- `.github/workflows/` — 아침 / 장마감 / 주간 / 월간 / 재분석 / 아침 미실행 구조
- `CHANGELOG.md` — 변경 이력

## 스케줄 (Asia/Seoul)

| Workflow | 대상 | 실행 |
|----------|------|------|
| `daily.yml` | 아침 + 장마감 | `--mode auto` (시각으로 세션 판별) |
| `rescue-morning.yml` | 아침 미실행 구조 | `--mode rescue-morning` |
| `weekly.yml` | 토요일 오전 | `--mode weekly --skip-if-done` |
| `monthly.yml` | 매달 1일 오전 | `--mode monthly --skip-if-done` |
| `reanalyze.yml` | 수동 | `--mode reanalyze` |

네 워크플로 모두 **정시 슬롯 하나에 의존하지 않고 창 안에서 여러 번 시도**하며,
이미 완료된 실행은 즉시 종료합니다.

| 대상 | 창 (KST) | 완료 판정 |
|------|----------|-----------|
| 아침 | 토요일 포함 월~토 07:30~12:00 | `metadata/.../morning.json` |
| 장마감 | 월~금 16:00~22:00 | `metadata/.../close.json` |
| 주간 | 토 07:30~12:00 | `reports/YYYY-Www.html` |
| 월간 | 1일 07:30~12:00 | `reports/YYYY-MM-monthly.html` |

주간·월간은 수동 실행 시 `force` 입력을 켜면 이미 만든 리포트도 다시 생성합니다.

### 일간 브리핑이 도는 방식

GitHub `schedule`은 실행이 보장되지 않습니다. 정시 슬롯 하나에 의존하면
그 슬롯이 누락될 때 그날 브리핑이 통째로 빠집니다.
(2026-09-04 관측: 아침이 5시간 지연, 장마감은 3개 슬롯 전부 미발생)

그래서 `daily.yml`은 **창(window) 안에서 약 30분 간격으로** 시도합니다.

| 세션 | 창 (KST) | 요일 | 슬롯 | Slack |
|------|----------|------|------|-------|
| 아침 | 07:30 ~ 12:00 | 월~토 | 10회 (07:33 ~ 11:33) | 발송 |
| 장마감 | 16:00 ~ 22:00 | 월~금 | 12회 (16:04 ~ 21:44) | 미발송 |

슬롯의 분(minute)은 `:00`/`:30`을 피해 흩어 놓았습니다. 매시 정각은 전 세계
워크플로가 몰리는 시간대라 GitHub가 실행을 뒤로 밀거나 통째로 흘립니다.
(2026-09-05~07 관측: 정시 크론이 8분~168분 지연, 절반 이상의 슬롯이 미발생)

크론 요일 필드는 UTC 기준이라 22~23시대 슬롯은 KST로 다음 날이 됩니다.
그래서 요일을 하루 앞당겨(`0-5`) 적었고, 덕분에 일요일과 토요일 장마감처럼
어차피 아무것도 하지 않는 시간대에는 러너가 아예 뜨지 않습니다.

`--mode auto`가 현재 KST 시각으로 세션을 고르고, **그날 이미 성공했으면 즉시 종료**합니다.
따라서 창 안의 슬롯이 몇 개 누락돼도 나머지 하나만 걸리면 그날 실행이 채워지고,
실제 수집·Gemini 호출은 세션당 1회만 일어납니다.

완료 판정 기준은 `metadata/market/YYYY/MM/DD/{morning,close}.json`의 `status == "published"`입니다.
AI가 실패한 날은 metadata가 기록되지 않으므로 남은 슬롯이 자동으로 재시도합니다.

수동 실행(`workflow_dispatch`)은 `session` 입력으로 `auto` / `morning` / `close`를 고를 수 있고,
`morning`·`close`를 직접 지정하면 중복 검사를 무시하고 강제 실행합니다.

### 남아 있는 한계 · 아침 미실행 구조

창을 촘촘하게 깔아도 GitHub `schedule` 자체의 **지연·전면 누락**은 없앨 수 없습니다.
(2026-12-14: Daily Briefing 슬롯이 하루 종일 0회 — Azure/Actions 쪽과 무관하게 schedule 미발화)

그래서 `rescue-morning.yml`을 둡니다.

- 오늘 아침이 아직 `published`가 아니면 Slack에 누락 경고를 보낸 뒤 아침 브리핑을 실행
- 이미 돌았으면 아무 것도 안 함 (중복 알림 없음)
- GitHub schedule 백업 슬롯(09:45 / 12:55 / 15:50 KST)도 있지만 **보장되지 않음**

**권장:** 무료 외부 크론(cron-job.org 등)이 매일 09:00·12:00 KST에
`Rescue Morning`의 `workflow_dispatch`를 호출하게 하세요.
(EventBridge는 운영 부담으로 제거됨 — `CHANGELOG.md` 0.7.0)

```bash
# GitHub fine-grained PAT: Actions=Read and write, Contents=Read
curl -sS -X POST \
  -H "Authorization: Bearer $GH_PAT" \
  -H "Accept: application/vnd.github+json" \
  https://api.github.com/repos/levi-shin/market-factor/actions/workflows/rescue-morning.yml/dispatches \
  -d '{"ref":"main"}'
```

당장 급하면 Actions → **Rescue Morning** 또는 Daily Briefing → Run workflow로 수동 실행하면 됩니다.

## GitHub Secrets

| Secret | 설명 |
|--------|------|
| `GEMINI_API_KEY` | Google Gemini API 키 (AI 실패 시 폴백) |
| `OPENAI_API_KEY` | OpenAI API 키 (일간·주간·월간 AI 기본) |
| `SLACK_WEBHOOK_URL` | Incoming Webhook URL |
| `SITE_BASE_URL` | (선택) 대시보드/리포트 링크 베이스. 비워두면 `CNAME` 값을 사용 |
| `GEMINI_MODEL` | (선택) Gemini 우선 모델명 |
| `OPENAI_MODEL` | (선택) 기본 `gpt-6-luna` |
| `OPENAI_REASONING_EFFORT` | (선택) 기본 `medium` |

## GitHub Pages (대시보드)

1. Settings → Pages → Source: **Deploy from a branch**
2. Branch: `main` / `/ (root)`

Slack 링크에 쓰이는 주소는 다음 순서로 결정됩니다.

1. `SITE_BASE_URL` Secret
2. 저장소의 `CNAME` (커스텀 도메인, 현재 `briefings.1125labs.com`)

커스텀 도메인을 쓰고 있다면 Secret은 설정하지 않아도 됩니다.

## 로컬 실행

```bash
export OPENAI_API_KEY=...          # 일간·주간·월간 (없으면 Gemini)
export GEMINI_API_KEY=...          # 폴백
export SLACK_WEBHOOK_URL=...
export SITE_BASE_URL=https://levi-shin.github.io/market-factor   # 선택

# 현재 KST 시각으로 세션 판별 (Actions가 쓰는 방식)
python lambda_function.py --mode auto

# 세션 직접 지정
python lambda_function.py --mode daily --send-notification true    # 아침
python lambda_function.py --mode daily --send-notification false   # 장마감
python lambda_function.py --mode weekly
python lambda_function.py --mode monthly

# 시세 재수집 없이 그날 AI 분석만 다시 생성
python lambda_function.py --mode reanalyze
```

결과 파일(`briefings.json`, `reports/` 등)은 저장소에 쓰입니다. Actions에서는 실행 후 자동 커밋됩니다.

`DATA_ROOT`를 지정하면 다른 디렉터리에 쓸 수 있어 로컬 테스트에 유용합니다.

## 데이터 안정성

- 모든 파일은 `.tmp` 기록 후 `os.replace`로 교체합니다. 도중에 중단돼도 기존 파일이 깨지지 않습니다.
- AI 분석이 실패해도 수집한 시세는 저장·커밋되며, 워크플로는 실패로 표시되고 Slack 알림이 갑니다.
- 같은 날 이전 실행의 분석이 남아 있으면 빈 값으로 덮어쓰지 않고 보존합니다.
