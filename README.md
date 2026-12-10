# YM HUB (ym_auto_updater)

여러 서버에 흩어진 앱(Git 저장소 / Docker Compose / 직접 명령)의 **현재 버전과 최신 버전을 한 화면에서 보고, 버튼 하나로 업데이트**합니다.
설정은 모두 `.env` 하나 - **웹 화면에서 고치고 검사·접속 확인·버전 확인 뒤 저장**합니다 (터미널에서 `.env` 를 고칠 필요 없음).
**크론은 서버(IP)별로** 관리하고, AI 클라이언트용 **MCP 서버**도 들어 있습니다. 화면은 **아이디·비밀번호로 로그인**해야 보입니다.

- 파이썬 표준 라이브러리만 사용 (Python 3.8+, 설치할 패키지 없음)
- 다른 서버는 `ssh`(키 인증)로 명령을 보냄 - 원격 서버에는 아무것도 설치하지 않아도 됨

## 서버의 GitHub 저장소 자동으로 모으기

`.env` 에 앱을 하나하나 적지 않아도 됩니다. 서버마다 폴더만 알려 주면 그 아래를 찾아 **두 그룹으로 나눠** 보여 줍니다.

| 그룹 | 찾는 곳 | 버전 | 업데이트 |
|---|---|---|---|
| **스탠드얼론** (`app`) | `YAU_HOST_<서버>_SCAN=/opt,...` 아래 git 저장소 (원격이 `YAU_SCAN_MATCH` 에 맞는 것) | `VERSION` · `<이름>/__init__.py` · `package.json` · `pyproject.toml` ... 자동 / 없으면 커밋 | `git pull --ff-only` → **`systemctl restart <서비스>`** |
| **북오아시스 플러그인** (`boplugin`) | `YAU_HOST_<서버>_BO_PLUGINS=<BookOasis 도커 볼륨>/plugins` 의 `metadata/<플러그인>/` (호스트 경로) | 플러그인 `VERSION` (`{"plugin version": ...}`) ↔ GitHub 의 `VERSION` | GitHub zip 을 받아 폴더에 덮어쓰기 (백업 후, 원래 있던 다른 파일은 남김) → **`docker restart bookoasis` 한 번** |

- **systemd**: 스탠드얼론은 `YAU_GROUP_app_SYSTEMD=auto` 로 저장소 이름과 같은 서비스(`ym_bo_chat` → `ym_bo_chat.service` / `ym-bo-chat.service`)를 찾아 재시작하고, 카드에 `⚙ systemd <서비스>: active` 를 보여 줍니다. 서비스 이름이 다르면 `YAU_APP_<id>_SYSTEMD=<서비스>`, 재시작이 필요 없으면 `off`.
- 플러그인의 원격 저장소는 plugin_board 설치 기록(`plugins/data/plugin_board/github.txt`)에서 찾고, 없으면 `YAU_BO_OWNER/<폴더>` 로 봅니다.
- **그룹 마무리 명령** `YAU_GROUP_boplugin_POST=docker restart bookoasis` 는 플러그인을 여러 개 업데이트해도 **서버마다 끝에 한 번만** 실행합니다.
- 화면의 그룹 제목 옆 **[업데이트 가능 n개 모두 업데이트]**, 명령줄 `update-group boplugin`, MCP `update_group` 이 같은 일을 합니다.
- 자동으로 찾은 앱도 `YAU_APP_<id>_POST`, `_AUTO`, `_NAME` 등으로 설정을 더하거나 `_SKIP=1` 로 숨길 수 있습니다. id 는 `python3 ym_auto_updater.py discover` 로 확인합니다.

## 화면

BOA·tgup 과 같은 **위쪽 바 + 왼쪽 사이드 메뉴** 화면입니다 (테마·강조색은 왼쪽 아래 [화면]).

| 메뉴 | 내용 |
|---|---|
| **대시보드 › 업데이트 관리** | 그룹(스탠드얼론 / 북오아시스 플러그인)별 묶음 · 검색 · "업데이트 가능만" · 그룹 일괄 업데이트. 앱 카드: 이름 · 서버(IP) · 현재 버전 · 최신 버전/원격 · 패치(커밋/이미지) · `최신 버전` / `업데이트 가능` / `로컬 수정 있음` / `확인 실패` 배지 · [업데이트] · [열기 ↗] · [설정] |
| **대시보드 › 실행 기록** | 최근 업데이트 작업과 실시간 기록 |
| **대시보드 › 서버별 크론** | 서버(IP) 목록, 서버마다 crontab에 들어갈 줄과 지금 들어 있는 줄 비교, [이 서버 크론 넣기] |
| **설정 › 서버** | 서버 더하기·고치기·지우기 (IP, ssh 접속, 자동 업데이트 시각, 추가 크론 줄, 저장소 찾을 폴더, BookOasis plugins 폴더). **[접속 확인]** = 저장 전 값으로 ssh 접속·git/docker/crontab/systemctl·폴더가 있는지 |
| **설정 › 앱** | 직접 등록한 앱 더하기·고치기·지우기, **자동으로 찾은 앱**은 바꾼 칸만 덮어쓰기(·숨기기). 종류(git/compose/cmd/boplugin)에 따라 필요한 칸만 보입니다. **[버전 확인]** = 저장 전 값으로 현재·최신 버전을 바로 읽어 봄 |
| **설정 › 그룹** | 그룹 이름 · systemd 기본 · 마무리 명령(예: `docker restart bookoasis`) · 자동 기본, 그룹 더하기 |
| **설정 › 일반 설정** | 제목, 웹 서버(주소·포트·믿는 프록시), 캐시, 자동 수집, GitHub 토큰, 알림([알림 시험 보내기]), MCP 토큰([새로 만들기]) |
| **설정 › .env 직접 고치기** | `.env` 원문을 그대로 고치기 (주석 포함) |

**저장 방식**
- 모든 설정 화면에 **[검사]** (저장하지 않고 확인: 숫자·포트 범위, 크론 시각, 정규식, 없는 서버를 쓰는 앱, 종류에 필요한 칸 등)와 **[저장]** 이 있습니다. 오류가 있으면 저장하지 않습니다.
- 저장하면 `.env` 의 **그 줄만** 고치고(주석·순서 그대로, 새 항목은 끝에) 지금 파일은 `.env.bak` 으로 남긴 뒤 **바로 다시 읽어 적용**합니다. 웹 서버 주소·포트만 다시 시작해야 바뀝니다.
- 비밀 값(토큰·웹훅)은 화면에 다시 보내지 않습니다 - "저장되어 있음"으로만 보이고, 바꿀 때만 입력하거나 [지우기].
- 실제 환경 변수(`YAU_*`, systemd `Environment=` 등)로 정해진 값은 `.env` 보다 먼저라 화면에서 잠겨 보입니다.

## 설치

```bash
git clone https://github.com/yume-script/ymhub.git /opt/ym_auto_updater
cd /opt/ym_auto_updater
python3 ym_auto_updater.py serve         # http://127.0.0.1:8790/
```

브라우저로 들어가면 처음 한 번 **관리자 아이디·비밀번호**를 만듭니다 (`.env` 의 `YAU_USER`, `YAU_PASSWORD_HASH` 로 저장).
그다음 **설정 › 서버 / 앱** 에서 서버와 앱을 더하면 됩니다. `.env` 가 없으면 만들고 (`chmod 600`), `env.example` 을 복사해 시작해도 됩니다.

상시 실행은 `ym-auto-updater.service` (systemd) 를 참고하세요.

```bash
sudo cp ym-auto-updater.service /etc/systemd/system/ && sudo systemctl daemon-reload && sudo systemctl enable --now ym-auto-updater
```

`systemctl restart`, `docker restart`, BookOasis 플러그인 폴더(도커 볼륨) 쓰기가 필요하므로 기본 서비스 파일은 `root` 로 실행합니다.
다른 사용자로 돌리려면 그 사용자를 `docker` 그룹에 넣고, `sudo -n systemctl restart ...` 를 비밀번호 없이 쓸 수 있게 sudoers 에 허용해 주세요.
다른 서버를 관리하려면 이 서버에서 `ssh user@ip` 가 **비밀번호 없이** 되도록 키를 등록해 두세요 (`ssh-copy-id`).

## .env

`env.example` 에 모든 항목과 설명이 있습니다. 요약:

```ini
YAU_HOSTS=zelits1,zelits3
YAU_HOST_zelits3_ADDR=10.0.0.13
YAU_HOST_zelits3_SSH=deploy@10.0.0.13      # 비우거나 local = 이 서버
YAU_HOST_zelits3_CRON=47 4 * * *           # 이 서버 앱 자동 업데이트 시각
YAU_HOST_zelits3_CRON_EXTRA=30 3 * * * /opt/backup.sh || 0 */6 * * * ...

YAU_APPS=tgup,ymplayer
YAU_APP_tgup_TYPE=git                       # git | compose | cmd
YAU_APP_tgup_HOST=zelits1                   # 서버 id 또는 IP
YAU_APP_tgup_DIR=/opt/tgup
YAU_APP_tgup_VERSION_FILE=VERSION
YAU_APP_tgup_POST=sudo systemctl restart tgup
YAU_APP_tgup_AUTO=1
```

| 종류 | 현재 버전 | 최신 버전 | 업데이트 |
|---|---|---|---|
| `git` | `VERSION_FILE` (없으면 커밋) | `git fetch` 후 원격 브랜치의 같은 파일 | `git pull --ff-only` (로컬 수정 있으면 멈춤) + `POST` |
| `compose` | 컨테이너 라벨 / `VERSION_CMD` / 이미지 ID | `REMOTE_VERSION_URL`+정규식 또는 `docker pull` 비교 | `docker compose pull && up -d` + `POST` |
| `cmd` | `VERSION_CMD` | `REMOTE_VERSION_URL` / `REMOTE_VERSION_CMD` | `UPDATE_CMD` |
| `boplugin` | 플러그인 폴더의 `VERSION` | GitHub `VERSION` (비공개는 `YAU_GITHUB_TOKEN`) | zip 받아 덮어쓰기 + `POST` + 그룹 마무리 |

`HEALTH_URL` 을 주면 업데이트 뒤 응답이 올 때까지 확인하고, 안 오면 실패로 기록합니다.
디스코드 웹훅 / 텔레그램 봇을 적으면 업데이트 결과를 알려 줍니다.

discord_bot_v2 같은 봇도 `TYPE=git` + `POST=sudo systemctl restart discord_bot_v2` 로 등록만 하면 관리됩니다.

## 명령줄

```bash
python3 ym_auto_updater.py status [--host zelits3] [--json]
python3 ym_auto_updater.py update tgup [--force]
python3 ym_auto_updater.py update-group boplugin [--host zelits1]   # 그룹 일괄 (마무리 명령 한 번)
python3 ym_auto_updater.py discover                              # 자동으로 찾은 저장소·플러그인
python3 ym_auto_updater.py auto [--host zelits3] [--dry-run]   # AUTO=1 앱 중 새 버전만
python3 ym_auto_updater.py cron show|install|remove [--host zelits3]
python3 ym_auto_updater.py mcp                                   # MCP (stdio)
```

## 서버(IP)별 크론

- **자동 업데이트 줄**: 서버마다 `YAU_HOST_<id>_CRON` 시각에 `auto --host <id>` 를 실행하는 줄이 **이 관리 서버**의 crontab에 들어갑니다. 서버마다 다른 시각에 그 서버 앱만 업데이트됩니다.
- **서버별 추가 줄**: `YAU_HOST_<id>_CRON_EXTRA` (`||` 로 구분) 는 **그 서버의 crontab**에 ssh로 들어갑니다.
- crontab의 다른 줄은 건드리지 않고 `# >>> ym_auto_updater <tag> >>>` ~ `# <<< ... <<<` 사이만 바꿉니다.
- `.env` 를 고친 뒤 `cron install` 또는 화면의 [이 서버 크론 넣기] 로 반영합니다. `cron remove` 는 표시된 줄만 지웁니다.

## MCP

도구: `list_apps` (group·state 로 거르기), `check_app`, `list_hosts`, `cron_status`, `job_log`
`YAU_MCP_ALLOW_UPDATE=1` 이면 추가: `update_app`, `update_group`, `cron_install`

**stdio** (Claude Desktop / Claude Code 등):

```json
{
  "mcpServers": {
    "ymhub": {
      "command": "python3",
      "args": ["/opt/ym_auto_updater/ym_auto_updater.py", "--env", "/opt/ym_auto_updater/.env", "mcp"]
    }
  }
}
```

```bash
claude mcp add ymhub -- python3 /opt/ym_auto_updater/ym_auto_updater.py --env /opt/ym_auto_updater/.env mcp
```

**HTTP**: `serve` 중이면 `POST /mcp` (JSON-RPC). `YAU_MCP_TOKEN` 을 정하면 `Authorization: Bearer <토큰>` 으로, 없으면 웹 아이디·비밀번호(Basic). 토큰은 [설정 › 일반 설정 › MCP]에서 만들 수 있습니다.

## 보안

- **로그인**: 화면과 API는 모두 로그인해야 씁니다 (`/healthz`, 로그인 화면만 빼고). 비밀번호는 PBKDF2 해시(`YAU_PASSWORD_HASH`)로 저장하고,
  로그인은 서명한 쿠키(HttpOnly, SameSite=Lax, '로그인 유지'면 30일)입니다. 왼쪽 아래 [계정](열쇠)에서 아이디·비밀번호를 바꾸면 다른 기기의 로그인은 풀립니다.
  예전처럼 `.env` 에 `YAU_PASSWORD=`(평문)를 적어 두었다면 그 비밀번호로 로그인하는 순간 해시로 바뀌어 저장됩니다.
- 로그인 실패는 IP마다 10분에 10번을 넘으면 잠시 막습니다. nginx 등 뒤에 두면 `YAU_TRUSTED_PROXIES`(기본 `127.0.0.1,::1`)에서 온 `X-Forwarded-For` 로 손님 IP를 가립니다.
- 스크립트에서 API를 부를 때는 `Authorization: Basic` (아이디·비밀번호)도 받습니다.
- 기본은 `127.0.0.1` 에만 엽니다. 계정 없이 바깥(`YAU_BIND=0.0.0.0`)에 열면 실행을 거부합니다 - 먼저 127.0.0.1 로 열어 계정을 만드세요
  (`YAU_ALLOW_NOAUTH=1` 이면 바깥에서도 계정 만들기 화면이 열리고, 처음 들어온 사람이 관리자가 됩니다).
- 화면의 POST 요청은 `X-YAU: 1` 헤더가 있어야 받습니다 (다른 사이트의 폼 전송 차단).
- 웹 설정 화면에서 바꾼 명령(`POST`, `UPDATE_CMD` 등)도 그대로 셸에서 실행됩니다. **로그인할 수 있는 사람 = 서버 명령을 실행할 수 있는 사람**이니 비밀번호를 길게 정하세요.
- `.env` 에는 비밀번호·토큰이 들어가므로 `chmod 600`, 저장소에 올리지 마세요 (`.gitignore` 에 있음).
- `.env` 의 명령(`POST`, `UPDATE_CMD` 등)은 그대로 셸에서 실행됩니다. `.env` 를 고칠 수 있는 사람 = 서버 명령을 실행할 수 있는 사람입니다.
- MCP의 바꾸는 도구는 기본으로 꺼져 있습니다.

## 테스트

```bash
python3 -m pytest -q
```
