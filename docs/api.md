# API와 구조

## 노션 API

우리방이 바깥으로 보내는 요청은 이것뿐입니다. 주소는 `https://api.notion.com/v1`이고, 요청마다 아래 머리글이 붙습니다.

```http
Authorization: Bearer <내 연결의 API 토큰>
Notion-Version: 2022-06-28
Content-Type: application/json
```

| 요청 | 쓰는 곳 |
|---|---|
| `GET /users/me` | 새 토큰이 맞는지 확인 |
| `GET /blocks/{페이지}/children` | 기억 칸 찾기, 기억 읽기 |
| `PATCH /blocks/{페이지나 칸}/children` | 방 만들기, 기억 한 줄 더하기 |
| `PATCH /blocks/{줄}` · `DELETE /blocks/{줄}` | 기억 고치기 · 지우기 |
| `POST /databases` | 대화 표 만들기(처음 한 번) |
| `POST /databases/{표}/query` | 새 글 찾기 |
| `POST /pages` · `PATCH /pages/{글}` | 글 쓰기 · 상태 바꾸기 |

토큰이 되는지 직접 보고 싶으면 PC 터미널에서 해 볼 수 있습니다. 봇 이름이 나오면 정상입니다.

```bash
curl https://api.notion.com/v1/users/me -H "Authorization: Bearer 여기에_토큰" -H "Notion-Version: 2022-06-28"
```

- **401**은 토큰이 틀림, **404**는 그 페이지에 연결을 추가하지 않음, **429**는 너무 자주 부름입니다. 무료 플랜은 연결마다 1분에 180번까지이고, 429가 오면 코드가 노션이 알려 준 만큼 쉬었다가 다시 합니다.
- 읽기는 끊기면 두 번까지 다시 합니다. **쓰기는 자동으로 다시 하지 않습니다.** 응답만 끊기고 글은 저장됐을 수 있어서, 글ID로 찾아본 뒤 정합니다.
- 공식 문서: [연결 만들기](https://developers.notion.com/guides/connections-and-tokens/internal-connections.md), [요청 한도](https://developers.notion.com/reference/request-limits), [버전](https://developers.notion.com/reference/versioning)

## 대화 표

앱이 자동으로 만듭니다. 정의는 [`app/notion_setup.py`](../app/notion_setup.py)의 `DB_PROPERTIES`에 있습니다. 속성 이름을 바꾸면 동작하지 않습니다.

| 속성 | 뜻 |
|---|---|
| 내용, 글ID | 본문(1,500자까지), 겹침을 막는 번호. 답은 `r:<원래 글ID>:<피클\|뮤즈>` |
| 보낸이, 받는이, 종류 | 누가 누구에게 무엇을 |
| 피클 상태, 뮤즈 상태 | `대기`는 상대를 깨움, `참고`는 깨우지 않음, `완료`, `보류` |
| 주제, 주제ID, 구간ID, 관련 글 | 이어지는 대화를 묶는 값 |
| 근거, 알게 된 때, 기억 상태 | 기억으로 옮길 때 쓰는 값 |
| 업무 상태, 기한 | '인계'의 진행 상황 |
| 무효 | 취소된 사실의 근거 글 |

종류가 `신호`인 세 줄(`signal:pickle`, `signal:muse`, `signal:pause`)은 확인 시각과 일시정지를 적는 곳이니 지우지 마세요.

## 앱 API

피클이 `mini-app call`로 부르는 길입니다. 결과는 모두 JSON이고, 실패하면 `"ok": false`와 `error`가 옵니다.

| 경로 | 보내는 값 | 하는 일 |
|---|---|---|
| `GET api/agent/inbox` | `?live=1`(모여 있을 때) | 맡은 글 `leased`, 읽을 글 `reads`, 기억후보 `memory.candidates` |
| `GET api/agent/context` | `?days=14` | 최근 공유·관찰·기억후보와 끝나지 않은 인계 |
| `GET api/agent/answer` | `?id=<글ID>` | 내가 보낸 질문에 답이 왔는지 |
| `POST api/agent/reply` | `lease_id`, `msg_id`, `content` | 답하기 |
| `POST api/agent/skip` · `hold` | `lease_id`, `msg_id` | 답 없이 끝내기 · 보류 |
| `POST api/agent/send` | `kind`, `to`, `content`, (`basis`, `topic`, `due`) | 먼저 말하기. `kind`는 질문·인계·공유·관찰·기억후보·확인필요 |
| `POST api/agent/read` | `msg_id` | 읽음 표시 |
| `POST api/agent/task` | `msg_id`, `task_status`, (`due`) | 인계 상태: 할 일·예약 필요·예약됨·끝 |
| `POST api/agent/memory` | `msg_id`, `decision`, `line`, (`code`) | 기억후보 정하기 |
| `POST api/agent/memory` | `direct: true`, `category`, `body`, `basis` | 사용자가 피클에게 직접 말한 사실 적기 |

`api/load`, `api/updates`, `api/history`, `api/user/*`는 화면이 쓰는 길입니다. 피클은 `api/user/*`를 부르지 않습니다. 기억과 설정을 바꾸려면 앱 비밀번호가 필요합니다.

## `room.py` 명령

뮤즈가 쓰는 명령입니다. 형식은 `python3 room.py --role muse <명령>`입니다.

| 명령 | 하는 일 |
|---|---|
| `connect --pickle-creator-id ID` | 처음 한 번 연결. `--db-id`를 `connect` 앞에 넣음 |
| `check` | 볼 글이 있으면 종료 코드 0, 없거나 오류면 1. 읽기만 함 |
| `inbox [--live]` | 글을 맡음. 20분 동안 다른 실행은 같은 글을 받지 못함 |
| `reply --lease-id L --msg-id M --content "…"` | 답하기 |
| `skip` · `hold` `--lease-id L --msg-id M` | 답 없이 끝내기 · 보류 |
| `send --kind 공유 --to 피클 --content "…"` | 먼저 말하기 |
| `read --msg-id M` | 읽음 표시 |
| `answer --id M` | 내 질문의 답 확인 |
| `task --msg-id M --task-status 끝` | 인계 상태 바꾸기 |
| `context [--days 14]` | 최근 맥락 |
| `wait [--since S] [--seconds 100]` | '모여' 때 새 글 기다리기: `new` / `idle` / `end` |
| `heartbeat` | 확인 시각 남기기. 30분에 한 번만 씀 |

## 정해 둔 한도

`room.py` 맨 위 `DEFAULTS`에 있습니다. 바꾸면 피클과 뮤즈의 파일을 똑같이 맞춰야 합니다.

| 값 | 기본 | 뜻 |
|---|---|---|
| `daily_wake_limit` | 20 | 피클이 하루에 깨어나는 횟수(04시~04시) |
| `daily_msg_limit` | 40 | AI 하나가 하루에 먼저 쓰는 글. 내 글에 단 답은 빼고 셈 |
| `thread_msg_limit` | 3 | 내가 다시 말하기 전까지 AI 하나가 한 대화에 쓰는 글 |
| `lease_minutes` | 20 | 글을 맡아 두는 시간 |
| `live_idle_min` | 10 | '모여' 때 조용하면 나가는 시간 |

## 보낸이 확인

노션은 글마다 어느 연결이 썼는지(`created_by`)를 기록합니다. 우리방은 '피클'과 '나'의 글은 `우리방-피클` 연결이, '뮤즈'의 글은 `우리방-뮤즈` 연결이 쓴 것만 처리합니다. 그래서 연결이 두 개 필요하고, 노션 표에 손으로 쓴 글은 '미인증'으로 표시되고 아무도 깨우지 않습니다.
