#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""ym_auto_updater (YM HUB) - 여러 서버의 앱(Git / Docker Compose / 직접 명령)을 한 화면에서 버전 확인·원클릭 업데이트.

- 설정은 모두 .env (env.example 참고): 서버(IP·ssh·크론)와 앱(종류·경로·버전 읽는 곳·업데이트 뒤 명령)
- 웹 대시보드:   python3 ym_auto_updater.py serve         (업데이트 관리 / 서버별 크론 / 실행 기록, /mcp)
- 명령줄:        python3 ym_auto_updater.py status | update <앱> | auto [--host 서버] | cron show|install|remove
- MCP (stdio):   python3 ym_auto_updater.py mcp           (AI 클라이언트에서 버전 조회·업데이트·크론)
- 다른 서버는 ssh(키 인증, BatchMode)로 명령을 보낸다. ssh를 비우면 이 서버에서 바로.
- 표준 라이브러리만 쓴다 (설치할 패키지 없음, Python 3.8+).
"""
from __future__ import annotations

import argparse
import base64
import hmac
import json
import os
import re
import shlex
import subprocess
import sys
import threading
import time
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

__version__ = "1.0.0"
HERE = os.path.dirname(os.path.abspath(__file__))
ID_RE = re.compile(r"^[A-Za-z0-9_]+$")


# ---------------------------------------------------------------------------
# .env 읽기
# ---------------------------------------------------------------------------
def parse_env(text):
    """KEY=VALUE 줄들 → dict. # 주석, 따옴표, export 접두어, 값 뒤의 ' #' 주석(따옴표 밖) 처리"""
    out = {}
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        if line.startswith("export "):
            line = line[7:].lstrip()
        key, val = line.split("=", 1)
        key, val = key.strip(), val.strip()
        if val[:1] in ("'", '"') and val[1:].find(val[0]) >= 0:
            val = val[1:1 + val[1:].find(val[0])]
        else:
            m = re.search(r"\s+#", val)
            if m:
                val = val[:m.start()].rstrip()
        out[key] = val
    return out


def load_env(path):
    """파일 값 위에 실제 환경 변수(YAU_*)를 덮는다"""
    env = {}
    if path and os.path.exists(path):
        with open(path, encoding="utf-8") as f:
            env = parse_env(f.read())
    env.update({k: v for k, v in os.environ.items() if k.startswith("YAU_")})
    return env


def _ids(v):
    return [x.strip() for x in (v or "").replace(" ", ",").split(",") if x.strip()]


def _on(v, default=False):
    if v is None or str(v).strip() == "":
        return default
    return str(v).strip().lower() not in ("0", "false", "no", "off", "n")


# ---------------------------------------------------------------------------
# 설정: 서버(Host)와 앱(App)
# ---------------------------------------------------------------------------
class Host:
    def __init__(self, hid, env):
        g = lambda k, d="": env.get(f"YAU_HOST_{hid}_{k}", d).strip()
        self.id = hid
        self.name = g("NAME", hid)
        self.addr = g("ADDR")                     # IP (화면 표시·크론 구분·ssh 기본 대상)
        self.ssh = g("SSH")                       # user@ip - 비우면 이 서버에서 실행. "local"도 이 서버
        if self.ssh.lower() == "local":
            self.ssh = ""
        self.port = int(g("SSH_PORT", "22") or 22)
        self.key = g("SSH_KEY")
        self.cron = g("CRON")                     # 이 서버 앱 자동 업데이트 시각 (크론 5칸) - 비우면 자동 안 함
        self.cron_extra = [x.strip() for x in g("CRON_EXTRA").split("||") if x.strip()]   # 그 서버 crontab에 넣을 줄들

    @property
    def remote(self):
        return bool(self.ssh)

    def label(self):
        return f"{self.name} ({self.addr})" if self.addr else self.name

    def as_dict(self):
        return {"id": self.id, "name": self.name, "addr": self.addr, "ssh": self.ssh, "remote": self.remote,
                "cron": self.cron, "cron_extra": self.cron_extra}


class App:
    TYPES = ("git", "compose", "cmd")

    def __init__(self, aid, env, hosts):
        g = lambda k, d="": env.get(f"YAU_APP_{aid}_{k}", d).strip()
        self.id = aid
        self.name = g("NAME", aid)
        self.type = g("TYPE", "git").lower()
        if self.type == "docker":
            self.type = "compose"
        if self.type not in self.TYPES:
            raise ValueError(f"앱 {aid}: TYPE은 git / compose / cmd 중 하나 ({self.type})")
        hid = g("HOST")
        self.host = hosts.get(hid) or next((h for h in hosts.values() if hid and h.addr == hid), None)
        if hid and not self.host:
            raise ValueError(f"앱 {aid}: 서버 {hid}가 YAU_HOSTS에 없습니다")
        if not self.host:
            self.host = Host("local", {})
        self.dir = g("DIR")
        self.branch = g("BRANCH")
        self.remote_name = g("REMOTE", "origin")
        self.version_file = g("VERSION_FILE")
        self.version_regex = g("VERSION_REGEX")
        self.service = g("SERVICE")               # compose 서비스 (비우면 전체)
        self.container = g("CONTAINER")
        self.label = g("VERSION_LABEL", "org.opencontainers.image.version")
        self.check_pull = g("CHECK_PULL")
        self.version_cmd = g("VERSION_CMD")
        self.remote_version_cmd = g("REMOTE_VERSION_CMD")
        self.remote_version_url = g("REMOTE_VERSION_URL")
        self.remote_version_regex = g("REMOTE_VERSION_REGEX")
        self.update_cmd = g("UPDATE_CMD")
        self.pre = g("PRE")
        self.post = g("POST")
        self.health_url = g("HEALTH_URL")
        self.url = g("URL")
        self.auto = _on(g("AUTO"), False)
        self.timeout = int(g("TIMEOUT", "1800") or 1800)
        if self.type in ("git", "compose") and not self.dir and not self.update_cmd:
            raise ValueError(f"앱 {aid}: DIR이 필요합니다")
        if self.type == "cmd" and not self.update_cmd:
            raise ValueError(f"앱 {aid}: TYPE=cmd는 UPDATE_CMD가 필요합니다")

    def as_dict(self):
        return {"id": self.id, "name": self.name, "type": self.type, "host": self.host.id, "host_label": self.host.label(),
                "url": self.url, "auto": self.auto}


class Config:
    def __init__(self, env, env_path=""):
        self.env, self.env_path = env, env_path
        g = lambda k, d="": env.get(k, d).strip()
        self.title = g("YAU_TITLE", "YM HUB")
        self.subtitle = g("YAU_SUBTITLE", "서버 앱 버전 확인 · Git / Docker 원클릭 업데이트")
        self.bind = g("YAU_BIND", "127.0.0.1")
        self.port = int(g("YAU_PORT", "8790") or 8790)
        self.user = g("YAU_USER", "admin")
        self.password = g("YAU_PASSWORD")
        self.allow_noauth = _on(g("YAU_ALLOW_NOAUTH"), False)
        self.cache_sec = int(g("YAU_CACHE_SEC", "180") or 180)
        self.status_cache_sec = int(g("YAU_STATUS_CACHE_SEC", "35") or 35)
        self.log_dir = os.path.abspath(os.path.join(os.path.dirname(env_path or HERE + "/x"), g("YAU_LOG_DIR", "logs")))
        self.python = g("YAU_PYTHON", sys.executable or "python3")
        self.mcp_token = g("YAU_MCP_TOKEN")
        self.mcp_allow_update = _on(g("YAU_MCP_ALLOW_UPDATE"), False)
        self.notify_discord = g("YAU_NOTIFY_DISCORD_WEBHOOK")
        self.notify_tg_token = g("YAU_NOTIFY_TELEGRAM_TOKEN")
        self.notify_tg_chat = g("YAU_NOTIFY_TELEGRAM_CHAT")
        self.hosts = {}
        for hid in _ids(g("YAU_HOSTS")):
            if not ID_RE.match(hid):
                raise ValueError(f"서버 이름은 영문·숫자·_ 만: {hid}")
            self.hosts[hid] = Host(hid, env)
        self.apps = {}
        for aid in _ids(g("YAU_APPS")):
            if not ID_RE.match(aid):
                raise ValueError(f"앱 이름은 영문·숫자·_ 만: {aid}")
            self.apps[aid] = App(aid, env, self.hosts)

    def app(self, aid):
        a = self.apps.get(aid) or next((x for x in self.apps.values() if x.name == aid), None)
        if not a:
            raise KeyError(f"앱 {aid}가 없습니다 (있는 앱: {', '.join(self.apps) or '없음'})")
        return a

    def host(self, hid):
        h = self.hosts.get(hid) or next((x for x in self.hosts.values() if x.addr == hid), None)
        if not h:
            raise KeyError(f"서버 {hid}가 없습니다 (있는 서버: {', '.join(self.hosts) or '없음'})")
        return h


# ---------------------------------------------------------------------------
# 명령 실행 (이 서버 또는 ssh)
# ---------------------------------------------------------------------------
def argv_for(host, cmd):
    if host and host.remote:
        argv = ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=8", "-o", "StrictHostKeyChecking=accept-new", "-p", str(host.port)]
        if host.key:
            argv += ["-i", host.key]
        return argv + [host.ssh, "bash -lc " + shlex.quote(cmd)]
    return ["bash", "-lc", cmd]


def run(host, cmd, timeout=120, stdin=None):
    """→ (종료 코드, 표준 출력, 표준 오류)"""
    try:
        p = subprocess.run(argv_for(host, cmd), input=stdin, capture_output=True, text=True, timeout=timeout)
        return p.returncode, p.stdout, p.stderr
    except subprocess.TimeoutExpired:
        return 124, "", f"시간 초과 ({timeout}초)"
    except FileNotFoundError as e:
        return 127, "", str(e)


def run_stream(host, cmd, on_line, timeout=1800):
    """한 줄씩 on_line으로 (업데이트 기록). → 종료 코드"""
    try:
        p = subprocess.Popen(argv_for(host, cmd), stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, bufsize=1)
    except FileNotFoundError as e:
        on_line(str(e))
        return 127
    timer = threading.Timer(timeout, p.kill)
    timer.start()
    try:
        for line in p.stdout:
            on_line(line.rstrip("\n"))
        return p.wait()
    finally:
        timer.cancel()


def sections(text):
    """'@@KEY' 줄로 나뉜 출력 → {KEY: 내용}"""
    out, key, buf = {}, None, []
    for line in text.splitlines():
        m = re.match(r"^@@([A-Z_]+)@@$", line)
        if m:
            if key:
                out[key] = "\n".join(buf).strip()
            key, buf = m.group(1), []
        elif key:
            buf.append(line)
    if key:
        out[key] = "\n".join(buf).strip()
    return out


# ---------------------------------------------------------------------------
# 버전 읽기
# ---------------------------------------------------------------------------
def extract_version(text, regex=""):
    """VERSION 파일·__init__.py·package.json·pyproject 등에서 버전 문자열"""
    text = (text or "").strip()
    if not text:
        return ""
    if regex:
        m = re.search(regex, text, re.M)
        return (m.group(1) if m and m.groups() else m.group(0) if m else "").strip()
    try:
        data = json.loads(text)
        if isinstance(data, dict):
            for k, v in data.items():
                if "version" in k.lower() and isinstance(v, (str, int, float)):
                    return str(v).strip()
        elif isinstance(data, (str, int, float)):
            return str(data)
    except ValueError:
        pass
    m = re.search(r"""^\s*(?:__version__|version|VERSION)\s*[:=]\s*["']([^"']+)["']""", text, re.M)
    if m:
        return m.group(1).strip()
    first = text.splitlines()[0].strip()
    return first if len(first) <= 40 else ""


def vkey(v):
    """비교용: 1.4.10 > 1.4.9, 0.3.0-beta.14 < 0.3.0"""
    v = (v or "").strip().lstrip("vV")
    main, _, pre = v.partition("-")
    nums = tuple(int(x) if x.isdigit() else 0 for x in re.split(r"[.+]", main) if x != "")
    pre_key = tuple((0, int(x)) if x.isdigit() else (1, x) for x in re.split(r"[.]", pre)) if pre else ((2, ""),)
    return nums, pre_key


def http_get(url, timeout=15):
    req = urllib.request.Request(url, headers={"User-Agent": f"ym_auto_updater/{__version__}"})
    with urllib.request.urlopen(req, timeout=timeout) as r:   # noqa: S310 (관리자가 .env에 적은 주소)
        return r.read(512 * 1024).decode("utf-8", "replace")


def _q(s):
    return shlex.quote(s)


# ---------------------------------------------------------------------------
# 확인 (현재 / 원격)
# ---------------------------------------------------------------------------
def check_git(app, force_fetch=True):
    up = f"{app.remote_name}/{app.branch}" if app.branch else "@{u}"
    vf = app.version_file
    cmd = (f"cd {_q(app.dir)} || exit 2\n"
           + (f"git fetch -q {_q(app.remote_name)} 2>&1 | tail -3\n" if force_fetch else "")
           + "echo @@HEAD@@; git rev-parse --short HEAD\n"
           + f"echo @@UP@@; git rev-parse --short {_q(up)} 2>/dev/null\n"
           + "echo @@BRANCH@@; git rev-parse --abbrev-ref HEAD\n"
           + "echo @@DIRTY@@; git status --porcelain --untracked-files=no | head -20\n"
           + f"echo @@BEHIND@@; git rev-list --count HEAD..{_q(up)} 2>/dev/null\n"
           + (f"echo @@LV@@; cat {_q(vf)} 2>/dev/null\necho @@RV@@; git show {_q(up + ':' + vf)} 2>/dev/null\n" if vf else "")
           + (f"echo @@LVC@@; {app.version_cmd}\n" if app.version_cmd else ""))
    rc, out, err = run(app.host, cmd, timeout=90)
    s = sections(out)
    if rc == 2 or "HEAD" not in s:
        return {"ok": False, "error": (err or out or f"종료 코드 {rc}").strip()[-400:] or f"{app.dir}을 열 수 없습니다"}
    head, upc = s.get("HEAD", ""), s.get("UP", "")
    cur_v = extract_version(s.get("LVC") or s.get("LV", ""), app.version_regex)
    new_v = extract_version(s.get("RV", ""), app.version_regex)
    if app.remote_version_url or app.remote_version_cmd:
        new_v = remote_version(app) or new_v
    dirty = [x for x in s.get("DIRTY", "").splitlines() if x.strip()]
    behind = int(s.get("BEHIND") or 0) if (s.get("BEHIND") or "").isdigit() else 0
    note = f"Git {head or '?'} / {upc or '?'}"
    res = {"ok": True, "current": cur_v or head, "latest": new_v or upc or "?", "current_patch": head, "latest_patch": upc,
           "update": bool(upc and head != upc and behind > 0), "behind": behind, "dirty": dirty, "branch": s.get("BRANCH", ""),
           "note": note}
    if not upc:
        res.update(ok=False, error="원격 추적 브랜치가 없습니다 (YAU_APP_<앱>_BRANCH를 적어 주세요)")
    return res


def check_compose(app):
    svc = app.service
    cid = (f"docker inspect -f '{{{{.Id}}}}' {_q(app.container)} 2>/dev/null" if app.container
           else f"cd {_q(app.dir)} && docker compose ps -q {_q(svc) if svc else ''} 2>/dev/null | head -1")
    lab = app.label.replace("'", "")
    cmd = (f"CID=$({cid})\n"
           "[ -n \"$CID\" ] || { echo @@ERR@@; echo '실행 중인 컨테이너를 찾지 못했습니다'; exit 3; }\n"
           "echo @@IMG@@; docker inspect -f '{{.Config.Image}}' \"$CID\"\n"
           "echo @@IMGID@@; docker inspect -f '{{.Image}}' \"$CID\"\n"
           f"echo @@LABEL@@; docker inspect -f '{{{{index .Config.Labels \"{lab}\"}}}}' \"$CID\" 2>/dev/null\n"
           + (f"echo @@LVC@@; {app.version_cmd}\n" if app.version_cmd else ""))
    rc, out, err = run(app.host, cmd, timeout=60)
    s = sections(out)
    if rc != 0 or "IMG" not in s:
        return {"ok": False, "error": (s.get("ERR") or err or out or f"종료 코드 {rc}").strip()[-400:]}
    img, imgid = s.get("IMG", ""), s.get("IMGID", "")
    label = s.get("LABEL", "")
    cur_v = extract_version(s.get("LVC", ""), app.version_regex) or ("" if label in ("<no value>",) else label)
    res = {"ok": True, "current": cur_v or imgid[7:19], "latest": "?", "current_patch": imgid[7:15], "latest_patch": "",
           "update": False, "image": img, "note": "실행 중인 Docker 컨테이너 기준"}
    use_pull = _on(app.check_pull, default=not (app.remote_version_url or app.remote_version_cmd))
    if app.remote_version_url or app.remote_version_cmd:
        new_v = remote_version(app)
        res["latest"] = new_v or "?"
        if new_v and cur_v:
            res["update"] = vkey(new_v) > vkey(cur_v)
        elif not new_v:
            res.update(ok=False, error="원격 버전을 읽지 못했습니다 (REMOTE_VERSION_URL / REGEX 확인)")
    if use_pull and img:
        rc2, out2, err2 = run(app.host, f"docker pull -q {_q(img)} >/dev/null && docker image inspect -f '{{{{.Id}}}}' {_q(img)}", timeout=600)
        rid = out2.strip().splitlines()[-1] if rc2 == 0 and out2.strip() else ""
        if rid:
            res["latest_patch"] = rid[7:15]
            same = rid == imgid
            res["image_same"] = same
            res["note"] = "현재 이미지와 원격 이미지가 같습니다" if same else "원격에 새 이미지가 있습니다"
            if res["latest"] == "?":
                res["latest"] = res["current"] if same else rid[7:19]
            res["update"] = res["update"] or not same
        elif not (app.remote_version_url or app.remote_version_cmd):
            res.update(ok=False, error=f"원격 이미지를 받지 못했습니다: {(err2 or out2).strip()[-300:]}")
    return res


def check_cmd(app):
    cur = ""
    if app.version_cmd:
        rc, out, err = run(app.host, app.version_cmd, timeout=60)
        if rc != 0:
            return {"ok": False, "error": (err or out or f"종료 코드 {rc}").strip()[-400:]}
        cur = extract_version(out, app.version_regex)
    new = remote_version(app)
    res = {"ok": True, "current": cur or "?", "latest": new or "?", "current_patch": "", "latest_patch": "", "note": "명령으로 확인"}
    res["update"] = bool(cur and new and vkey(new) > vkey(cur))
    if not new:
        res["note"] = "원격 버전을 모름 - [업데이트]는 언제나 누를 수 있음"
    return res


def remote_version(app):
    try:
        if app.remote_version_cmd:
            rc, out, _err = run(app.host, app.remote_version_cmd, timeout=60)
            return extract_version(out, app.remote_version_regex) if rc == 0 else ""
        if app.remote_version_url:
            return extract_version(http_get(app.remote_version_url), app.remote_version_regex)
    except Exception:
        return ""
    return ""


def check_app(app, fetch=True):
    t0 = time.time()
    try:
        if app.type == "git":
            res = check_git(app, fetch)
        elif app.type == "compose":
            res = check_compose(app)
        else:
            res = check_cmd(app)
    except Exception as e:   # 한 앱이 실패해도 나머지는 보인다
        res = {"ok": False, "error": f"{type(e).__name__}: {e}"}
    res.update(app.as_dict())
    res["checked_at"] = time.time()
    res["took"] = round(time.time() - t0, 2)
    res["state"] = ("error" if not res.get("ok") else "dirty" if res.get("dirty") else "update" if res.get("update") else "latest")
    return res


# ---------------------------------------------------------------------------
# 업데이트
# ---------------------------------------------------------------------------
def update_script(app, force=False):
    """앱을 업데이트하는 셸 명령 (한 덩어리로 그 서버에서)"""
    parts = ["set -e"]
    if app.pre:
        parts.append(app.pre)
    if app.update_cmd:
        parts.append((f"cd {_q(app.dir)}\n" if app.dir else "") + app.update_cmd)
    elif app.type == "git":
        parts.append(f"cd {_q(app.dir)}")
        if not force:
            parts.append('if [ -n "$(git status --porcelain --untracked-files=no)" ]; then '
                         'echo "로컬 수정이 있어 멈춥니다 (git status 확인, 강제로 하려면 --force)"; exit 3; fi')
        parts.append("echo \"이전 커밋: $(git rev-parse --short HEAD)\"")
        parts.append(f"git fetch {_q(app.remote_name)}")
        if app.branch:
            parts.append(f"git checkout -q {_q(app.branch)}")
            parts.append(f"git merge --ff-only {_q(app.remote_name + '/' + app.branch)}")
        else:
            parts.append("git pull --ff-only")
        parts.append("echo \"지금 커밋: $(git rev-parse --short HEAD)\"")
    elif app.type == "compose":
        svc = _q(app.service) if app.service else ""
        parts.append(f"cd {_q(app.dir)}")
        parts.append(f"docker compose pull {svc}".rstrip())
        parts.append(f"docker compose up -d {svc}".rstrip())
    if app.post:
        parts.append((f"cd {_q(app.dir)}\n" if app.dir else "") + app.post)
    return "\n".join(parts)


def wait_health(url, seconds=90):
    end = time.time() + seconds
    last = ""
    while time.time() < end:
        try:
            http_get(url, timeout=8)
            return True, "응답 있음"
        except Exception as e:
            last = str(e)
        time.sleep(3)
    return False, last


class Jobs:
    """업데이트 작업 (뒤에서 돌고 기록은 logs/에도)"""

    def __init__(self, cfg):
        self.cfg = cfg
        self.lock = threading.Lock()
        self.items = []     # 최근 것부터
        self.running = {}   # app id → job
        self.seq = 0

    def start(self, app, by="web", force=False, wait=False):
        with self.lock:
            if app.id in self.running:
                return self.running[app.id], False
            self.seq += 1
            job = {"id": f"{int(time.time())}-{self.seq}", "app": app.id, "name": app.name, "host": app.host.label(), "by": by,
                   "state": "running", "started": time.time(), "ended": None, "log": [], "before": "", "after": "", "ok": None}
            self.items.insert(0, job)
            del self.items[50:]
            self.running[app.id] = job
        t = threading.Thread(target=self._run, args=(app, job, force), daemon=True)
        t.start()
        if wait:
            t.join()
        return job, True

    def _run(self, app, job, force):
        def log(line):
            job["log"].append(f"[{datetime.now():%H:%M:%S}] {line}")
            del job["log"][:-400]
        try:
            before = check_app(app, fetch=False)
            job["before"] = before.get("current", "")
            log(f"{app.name} 업데이트 시작 · {app.host.label()} · 지금 {job['before'] or '?'}")
            rc = run_stream(app.host, update_script(app, force), log, timeout=app.timeout)
            if rc != 0:
                raise RuntimeError(f"업데이트 명령 실패 (종료 코드 {rc})")
            if app.health_url:
                ok, why = wait_health(app.health_url)
                log(f"상태 확인 {app.health_url}: {'정상' if ok else '응답 없음 - ' + why}")
                if not ok:
                    raise RuntimeError("업데이트 뒤 응답이 없습니다")
            after = check_app(app, fetch=False)
            job["after"] = after.get("current", "")
            job["ok"] = True
            log(f"완료: {job['before'] or '?'} → {job['after'] or '?'}")
        except Exception as e:
            job["ok"] = False
            log(f"실패: {e}")
        finally:
            job["state"] = "done" if job["ok"] else "failed"
            job["ended"] = time.time()
            with self.lock:
                self.running.pop(app.id, None)
            self._save(job)
            notify(self.cfg, f"{'✅' if job['ok'] else '⚠️'} {app.name} 업데이트 {'완료' if job['ok'] else '실패'} "
                             f"({app.host.label()}) {job['before'] or '?'} → {job['after'] or '?'}"
                             + ("" if job["ok"] else "\n" + "\n".join(job["log"][-5:])))
            CACHE.drop(app.id)

    def _save(self, job):
        try:
            os.makedirs(self.cfg.log_dir, exist_ok=True)
            with open(os.path.join(self.cfg.log_dir, "updates.log"), "a", encoding="utf-8") as f:
                f.write(json.dumps({k: job[k] for k in ("id", "app", "host", "by", "state", "started", "ended", "before", "after")},
                                   ensure_ascii=False) + "\n")
                f.write("\n".join("    " + x for x in job["log"]) + "\n")
        except OSError:
            pass

    def list(self):
        return self.items[:30]


def notify(cfg, text):
    """디스코드 웹훅 / 텔레그램 봇 (설정했을 때만, 실패해도 무시)"""
    try:
        if cfg.notify_discord:
            req = urllib.request.Request(cfg.notify_discord, data=json.dumps({"content": text[:1900]}).encode(),
                                         headers={"Content-Type": "application/json", "User-Agent": "ym_auto_updater"})
            urllib.request.urlopen(req, timeout=10).read()   # noqa: S310
        if cfg.notify_tg_token and cfg.notify_tg_chat:
            data = json.dumps({"chat_id": cfg.notify_tg_chat, "text": text[:3900]}).encode()
            req = urllib.request.Request(f"https://api.telegram.org/bot{cfg.notify_tg_token}/sendMessage", data=data,
                                         headers={"Content-Type": "application/json"})
            urllib.request.urlopen(req, timeout=10).read()   # noqa: S310
    except Exception:
        pass


# ---------------------------------------------------------------------------
# 확인 결과 캐시 (원격 버전은 YAU_CACHE_SEC, 화면 새로고침은 YAU_STATUS_CACHE_SEC)
# ---------------------------------------------------------------------------
class Cache:
    def __init__(self):
        self.lock = threading.Lock()
        self.data = {}

    def get(self, cfg, app, force=False):
        with self.lock:
            hit = self.data.get(app.id)
        if hit and not force and time.time() - hit["checked_at"] < cfg.cache_sec:
            return hit
        res = check_app(app)
        with self.lock:
            self.data[app.id] = res
        return res

    def drop(self, aid):
        with self.lock:
            self.data.pop(aid, None)


CACHE = Cache()


def status_all(cfg, force=False, host=None):
    apps = [a for a in cfg.apps.values() if not host or a.host.id == host]
    if not apps:
        return []
    with ThreadPoolExecutor(max_workers=min(8, len(apps))) as ex:
        return list(ex.map(lambda a: CACHE.get(cfg, a, force), apps))


def auto_update(cfg, jobs, host=None, dry=False):
    """크론에서: 그 서버(없으면 전부)의 AUTO=1 앱 중 새 버전이 있는 것만 업데이트"""
    done = []
    for st in status_all(cfg, force=True, host=host):
        app = cfg.apps[st["id"]]
        if not app.auto:
            continue
        if st["state"] == "update":
            if dry:
                done.append({"app": app.id, "would_update": True, "current": st.get("current"), "latest": st.get("latest")})
                continue
            job, _ = jobs.start(app, by="cron", wait=True)
            done.append({"app": app.id, "ok": job["ok"], "before": job["before"], "after": job["after"]})
        elif st["state"] in ("error", "dirty"):
            done.append({"app": app.id, "skipped": st["state"], "error": st.get("error") or "로컬 수정 있음"})
    return done


# ---------------------------------------------------------------------------
# 크론 (서버 = IP별)
#  - 자동 업데이트 줄: 이 관리 서버의 crontab에 서버마다 한 줄 (YAU_HOST_<서버>_CRON 시각에 auto --host <서버>)
#  - 서버별 추가 줄 (YAU_HOST_<서버>_CRON_EXTRA): 그 서버의 crontab에 (ssh면 그 서버, 아니면 이 서버)
#  crontab의 다른 줄은 건드리지 않고 표시(# >>> ym_auto_updater ...) 사이만 바꾼다
# ---------------------------------------------------------------------------
LOCAL = Host("local", {})


def marker(tag):
    return f"# >>> ym_auto_updater {tag} >>>", f"# <<< ym_auto_updater {tag} <<<"


def central_lines(cfg):
    script = os.path.abspath(__file__)
    envp = os.path.abspath(cfg.env_path) if cfg.env_path else ""
    out = []
    for h in cfg.hosts.values():
        if h.cron:
            out.append(f"# {h.label()} 자동 업데이트")
            out.append(f"{h.cron} {_q(cfg.python)} {_q(script)}" + (f" --env {_q(envp)}" if envp else "")
                       + f" auto --host {h.id} >> {_q(os.path.join(cfg.log_dir, 'cron-' + h.id + '.log'))} 2>&1")
    return out


def cron_plan(cfg):
    """[{target: Host, tag, lines}] - 어느 crontab에 어떤 줄을"""
    plan = [{"target": LOCAL, "tag": "auto", "title": "자동 업데이트 (이 관리 서버)", "lines": central_lines(cfg)}]
    for h in cfg.hosts.values():
        plan.append({"target": h if h.remote else LOCAL, "tag": f"host:{h.id}", "title": f"{h.label()} 서버 crontab",
                     "lines": [f"# {h.label()}"] + h.cron_extra if h.cron_extra else []})
    return plan


def replace_block(crontab, tag, lines):
    """crontab 글에서 tag 묶음을 lines로 바꾼다 (lines가 비면 묶음을 지운다)"""
    start, end = marker(tag)
    out, skip = [], False
    for line in crontab.splitlines():
        if line.strip() == start:
            skip = True
            continue
        if skip and line.strip() == end:
            skip = False
            continue
        if not skip:
            out.append(line)
    while out and not out[-1].strip():
        out.pop()
    if lines:
        out += ([""] if out else []) + [start] + list(lines) + [end]
    return "\n".join(out) + "\n" if out else ""


def read_block(crontab, tag):
    start, end = marker(tag)
    got, on = [], False
    for line in crontab.splitlines():
        if line.strip() == start:
            on = True
            continue
        if on and line.strip() == end:
            return got
        if on:
            got.append(line)
    return None


def crontab_get(host):
    rc, out, err = run(host, "crontab -l 2>/dev/null; true", timeout=30)
    if rc != 0:
        raise RuntimeError((err or out).strip() or f"crontab을 읽지 못했습니다 ({rc})")
    return out


def crontab_put(host, text):
    rc, out, err = run(host, "crontab -", timeout=30, stdin=text)
    if rc != 0:
        raise RuntimeError((err or out).strip() or f"crontab을 쓰지 못했습니다 ({rc})")


def cron_status(cfg):
    res = []
    cache = {}
    for p in cron_plan(cfg):
        t = p["target"]
        key = t.id if t.remote else "local"
        item = {"tag": p["tag"], "title": p["title"], "target": t.label() if t.remote else "이 관리 서버", "lines": p["lines"]}
        try:
            if key not in cache:
                cache[key] = crontab_get(t)
            cur = read_block(cache[key], p["tag"])
            item["installed"] = cur
            item["same"] = (cur or []) == p["lines"]
        except Exception as e:
            item["error"] = str(e)
        res.append(item)
    return res


def cron_apply(cfg, host=None, remove=False):
    """host: 그 서버 것만 (자동 업데이트 줄은 늘 이 관리 서버 crontab - host를 주면 그 서버 줄만 고쳐 넣는다)"""
    done = []
    groups = {}
    for p in cron_plan(cfg):
        if host and p["tag"] not in (f"host:{host}", "auto"):
            continue
        groups.setdefault(p["target"].id if p["target"].remote else "local", (p["target"], []))[1].append(p)
    for _key, (target, plans) in groups.items():
        text = crontab_get(target)
        for p in plans:
            lines = [] if remove else p["lines"]
            text = replace_block(text, p["tag"], lines)
            done.append({"tag": p["tag"], "target": target.label() if target.remote else "이 관리 서버", "lines": len(lines)})
        crontab_put(target, text)
    return done


# ---------------------------------------------------------------------------
# MCP (stdio / HTTP 같은 처리) - JSON-RPC 2.0
# ---------------------------------------------------------------------------
MCP_PROTOCOL = "2025-06-18"


def mcp_tools(cfg):
    tools = [
        {"name": "list_apps", "description": "관리하는 앱들의 현재 버전·최신 버전·상태(latest/update/dirty/error)를 본다. refresh=true면 캐시 없이 다시 확인",
         "inputSchema": {"type": "object", "properties": {"host": {"type": "string", "description": "서버 이름 또는 IP (비우면 전부)"},
                                                            "refresh": {"type": "boolean"}}}},
        {"name": "check_app", "description": "앱 하나의 버전을 지금 다시 확인한다",
         "inputSchema": {"type": "object", "properties": {"app": {"type": "string"}}, "required": ["app"]}},
        {"name": "list_hosts", "description": "서버(IP) 목록과 서버별 크론 설정",
         "inputSchema": {"type": "object", "properties": {}}},
        {"name": "cron_status", "description": "서버별 crontab에 ym_auto_updater 줄이 설정대로 들어가 있는지",
         "inputSchema": {"type": "object", "properties": {}}},
        {"name": "job_log", "description": "최근 업데이트 작업과 기록",
         "inputSchema": {"type": "object", "properties": {"limit": {"type": "integer"}}}},
    ]
    if cfg.mcp_allow_update:
        tools += [
            {"name": "update_app", "description": "앱을 업데이트한다 (git pull / docker compose pull+up / 직접 명령). 끝날 때까지 기다려 결과를 돌려준다",
             "inputSchema": {"type": "object", "properties": {"app": {"type": "string"}, "force": {"type": "boolean", "description": "로컬 수정이 있어도 (git)"}},
                             "required": ["app"]}},
            {"name": "cron_install", "description": "서버별 크론 줄을 .env 설정대로 crontab에 넣는다 (host를 주면 그 서버만)",
             "inputSchema": {"type": "object", "properties": {"host": {"type": "string"}}}},
        ]
    return tools


def mcp_call(cfg, jobs, name, args):
    args = args or {}
    if name == "list_apps":
        host = cfg.host(args["host"]).id if args.get("host") else None
        rows = status_all(cfg, force=bool(args.get("refresh")), host=host)
        return [{k: r.get(k) for k in ("id", "name", "host_label", "type", "state", "current", "latest", "current_patch",
                                       "latest_patch", "note", "error", "url")} for r in rows]
    if name == "check_app":
        return CACHE.get(cfg, cfg.app(args["app"]), force=True)
    if name == "list_hosts":
        return [h.as_dict() for h in cfg.hosts.values()]
    if name == "cron_status":
        return cron_status(cfg)
    if name == "job_log":
        return jobs.list()[:max(1, min(30, int(args.get("limit") or 10)))]
    if name in ("update_app", "cron_install"):
        if not cfg.mcp_allow_update:
            raise PermissionError("MCP로 바꾸는 도구는 꺼져 있습니다 (YAU_MCP_ALLOW_UPDATE=1)")
        if name == "update_app":
            job, _new = jobs.start(cfg.app(args["app"]), by="mcp", force=bool(args.get("force")), wait=True)
            return {k: job[k] for k in ("app", "state", "ok", "before", "after", "log")}
        return cron_apply(cfg, host=cfg.host(args["host"]).id if args.get("host") else None)
    raise KeyError(f"없는 도구: {name}")


def mcp_handle(cfg, jobs, msg):
    """JSON-RPC 메시지 하나 → 응답 dict (알림이면 None)"""
    mid, method, params = msg.get("id"), msg.get("method", ""), msg.get("params") or {}
    if mid is None:
        return None   # notifications/initialized 등
    def ok(result):
        return {"jsonrpc": "2.0", "id": mid, "result": result}
    if method == "initialize":
        return ok({"protocolVersion": params.get("protocolVersion") or MCP_PROTOCOL, "capabilities": {"tools": {"listChanged": False}},
                   "serverInfo": {"name": "ym_auto_updater", "version": __version__},
                   "instructions": "서버 앱들의 버전 확인·업데이트·서버별 크론. 바꾸는 도구(update_app, cron_install)는 YAU_MCP_ALLOW_UPDATE=1일 때만."})
    if method == "ping":
        return ok({})
    if method == "tools/list":
        return ok({"tools": mcp_tools(cfg)})
    if method == "tools/call":
        try:
            data = mcp_call(cfg, jobs, params.get("name", ""), params.get("arguments"))
            return ok({"content": [{"type": "text", "text": json.dumps(data, ensure_ascii=False, indent=1, default=str)}], "isError": False})
        except Exception as e:
            return ok({"content": [{"type": "text", "text": f"{type(e).__name__}: {e}"}], "isError": True})
    return {"jsonrpc": "2.0", "id": mid, "error": {"code": -32601, "message": f"없는 메서드: {method}"}}


def mcp_stdio(cfg, jobs, inp=sys.stdin, outp=sys.stdout):
    for line in inp:
        line = line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except ValueError:
            outp.write(json.dumps({"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "JSON이 아닙니다"}}) + "\n")
            outp.flush()
            continue
        for m in (msg if isinstance(msg, list) else [msg]):
            res = mcp_handle(cfg, jobs, m)
            if res is not None:
                outp.write(json.dumps(res, ensure_ascii=False) + "\n")
                outp.flush()


# ---------------------------------------------------------------------------
# 웹 (대시보드 + JSON API + /mcp)
# ---------------------------------------------------------------------------
def make_handler(cfg, jobs):
    class H(BaseHTTPRequestHandler):
        server_version = f"ym_auto_updater/{__version__}"

        def log_message(self, fmt, *a):   # 조용히
            pass

        def _send(self, code, body, ctype="application/json; charset=utf-8", extra=None):
            data = body if isinstance(body, bytes) else (body if isinstance(body, str) else json.dumps(body, ensure_ascii=False, default=str)).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("X-Frame-Options", "DENY")
            for k, v in (extra or {}).items():
                self.send_header(k, v)
            self.end_headers()
            self.wfile.write(data)

        def _auth(self):
            if not cfg.password:
                return True
            h = self.headers.get("Authorization", "")
            if h.startswith("Basic "):
                try:
                    u, _, p = base64.b64decode(h[6:]).decode("utf-8").partition(":")
                except Exception:
                    u, p = "", ""
                if hmac.compare_digest(u, cfg.user) and hmac.compare_digest(p, cfg.password):
                    return True
            self._send(401, {"error": "로그인이 필요합니다"}, extra={"WWW-Authenticate": 'Basic realm="ym_auto_updater", charset="UTF-8"'})
            return False

        def _mcp_auth(self):
            tok = cfg.mcp_token
            h = self.headers.get("Authorization", "")
            if tok and h.startswith("Bearer ") and hmac.compare_digest(h[7:].strip(), tok):
                return True
            if not tok and not cfg.password:
                return True
            if not tok:
                return self._auth()
            self._send(401, {"error": "Bearer 토큰이 필요합니다 (YAU_MCP_TOKEN)"})
            return False

        def _body(self):
            n = int(self.headers.get("Content-Length") or 0)
            if n > 1_000_000:
                raise ValueError("너무 큽니다")
            raw = self.rfile.read(n) if n else b""
            return json.loads(raw.decode("utf-8") or "{}")

        def do_GET(self):
            path = self.path.split("?", 1)[0]
            qs = self.path.split("?", 1)[1] if "?" in self.path else ""
            if path == "/healthz":
                return self._send(200, {"ok": True, "version": __version__})
            if not self._auth():
                return
            if path in ("/", "/index.html"):
                return self._send(200, PAGE.replace("__TITLE__", _html(cfg.title)).replace("__SUBTITLE__", _html(cfg.subtitle)),
                                  "text/html; charset=utf-8")
            if path == "/api/apps":
                force = "force=1" in qs
                rows = status_all(cfg, force=force)
                return self._send(200, {"apps": rows, "now": time.time(), "cache_sec": cfg.cache_sec,
                                        "status_cache_sec": cfg.status_cache_sec, "running": list(jobs.running)})
            if path == "/api/jobs":
                return self._send(200, {"jobs": jobs.list()})
            if path == "/api/cron":
                return self._send(200, {"hosts": [h.as_dict() for h in cfg.hosts.values()], "plan": cron_status(cfg)})
            return self._send(404, {"error": "없는 주소"})

        def do_POST(self):
            path = self.path.split("?", 1)[0]
            if path == "/mcp":
                if not self._mcp_auth():
                    return
                try:
                    msg = self._body()
                except ValueError:
                    return self._send(400, {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "JSON이 아닙니다"}})
                outs = [r for r in (mcp_handle(cfg, jobs, m) for m in (msg if isinstance(msg, list) else [msg])) if r is not None]
                if not outs:
                    return self._send(202, b"", "text/plain")
                return self._send(200, outs if isinstance(msg, list) else outs[0])
            if not self._auth():
                return
            if self.headers.get("X-YAU") != "1":   # 다른 사이트의 폼 전송 막기 (화면의 fetch만 붙인다)
                return self._send(403, {"error": "잘못된 요청"})
            try:
                body = self._body()
                if path == "/api/update":
                    app = cfg.app(str(body.get("app", "")))
                    job, new = jobs.start(app, by="web", force=bool(body.get("force")))
                    return self._send(200, {"ok": True, "job": job["id"], "already": not new})
                if path == "/api/cron/install":
                    host = cfg.host(body["host"]).id if body.get("host") else None
                    return self._send(200, {"ok": True, "done": cron_apply(cfg, host=host, remove=bool(body.get("remove")))})
            except (KeyError, ValueError) as e:
                return self._send(400, {"ok": False, "error": str(e).strip("'\"")})
            except Exception as e:
                return self._send(500, {"ok": False, "error": f"{type(e).__name__}: {e}"})
            return self._send(404, {"error": "없는 주소"})

        def do_DELETE(self):   # MCP 세션 끝 (상태가 없어 할 일 없음)
            self._send(405 if self.path != "/mcp" else 200, b"", "text/plain")

    return H


def _html(s):
    return (s or "").replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;").replace('"', "&quot;")


PAGE = r"""<!doctype html>
<html lang="ko"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>__TITLE__</title>
<style>
:root{--bg:#0f1729;--card:#1b2740;--card2:#131d33;--line:#2c3b5c;--text:#e8edf7;--muted:#9fb0cc;--accent:#3b82f6;--ok:#22c55e;--warn:#f59e0b;--bad:#ef4444}
*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--text);font:15px/1.5 system-ui,-apple-system,"Segoe UI","Noto Sans KR",sans-serif}
.wrap{max-width:1280px;margin:0 auto;padding:22px 20px 60px}h1{margin:0 0 6px;font-size:30px}.sub{color:var(--muted);margin:0 0 18px}
.tabs{display:flex;gap:8px;flex-wrap:wrap;margin-bottom:14px}.tab{border:1px solid var(--line);background:var(--card);color:var(--text);padding:10px 18px;border-radius:10px;cursor:pointer;font:inherit;font-weight:600}
.tab.on{background:var(--accent);border-color:var(--accent);color:#fff}
.bar{display:flex;align-items:center;gap:10px;flex-wrap:wrap;margin-bottom:16px;font-size:13px;color:var(--muted)}
.btn{border:1px solid var(--line);background:var(--card);color:var(--text);padding:7px 12px;border-radius:8px;cursor:pointer;font:inherit;font-size:13px;font-weight:600;text-decoration:none;display:inline-flex;align-items:center;gap:4px}
.btn:hover{border-color:#4b6190}.btn.pri{background:var(--accent);border-color:var(--accent);color:#fff}.btn:disabled{opacity:.55;cursor:default}
.okmark{color:var(--ok);font-weight:700}
.grid{display:grid;grid-template-columns:repeat(auto-fill,minmax(440px,1fr));gap:16px}
.card{background:var(--card);border:1px solid var(--line);border-radius:14px;padding:18px}
.ch{display:flex;justify-content:space-between;align-items:flex-start;gap:10px}.ch h2{margin:0;font-size:21px}.host{color:var(--muted);margin:4px 0 14px}
.badge{font-size:12px;padding:4px 10px;border-radius:999px;white-space:nowrap;font-weight:600}
.b-latest{background:rgba(34,197,94,.18);color:#86efac}.b-update{background:rgba(245,158,11,.2);color:#fcd34d}.b-error{background:rgba(239,68,68,.2);color:#fca5a5}.b-dirty{background:rgba(239,68,68,.15);color:#fdba74}.b-run{background:rgba(59,130,246,.22);color:#93c5fd}
.vs{display:grid;grid-template-columns:1fr 1fr;gap:12px}.v{background:var(--card2);border-radius:10px;padding:12px 14px}.v small{color:var(--muted)}.v b{display:block;font-size:17px;margin-top:4px;word-break:break-all}
.note{font-size:13px;color:var(--muted);margin:12px 0 10px;word-break:break-all}.note.err{color:#fca5a5}.acts{display:flex;gap:8px;flex-wrap:wrap}
pre{background:#0a1120;border:1px solid var(--line);border-radius:10px;padding:10px;font-size:12px;white-space:pre-wrap;word-break:break-all;max-height:320px;overflow:auto;margin:10px 0 0}
table{width:100%;border-collapse:collapse;font-size:13px}td,th{border-bottom:1px solid var(--line);padding:8px;text-align:left;vertical-align:top}
.hidden{display:none}.muted{color:var(--muted)}code{font-size:12px}
@media(max-width:560px){.wrap{padding:16px 12px 40px}.grid{grid-template-columns:1fr}.card{padding:14px}.v{padding:10px 12px}.v b{font-size:15px}h1{font-size:24px}}
</style></head><body><div class="wrap">
<h1>__TITLE__</h1><p class="sub">__SUBTITLE__</p>
<div class="tabs"><button class="tab on" data-t="apps">업데이트 관리</button><button class="tab" data-t="cron">서버별 크론</button><button class="tab" data-t="jobs">실행 기록</button></div>
<div class="bar"><button class="btn" id="refresh">↻ 현재 탭 새로고침</button><span id="stat"></span></div>
<div id="v-apps" class="grid"></div>
<div id="v-cron" class="hidden"></div>
<div id="v-jobs" class="hidden"></div>
</div>
<script>
const $=s=>document.querySelector(s);let tab='apps',timer=null,running=[];
const esc=s=>String(s==null?'':s).replace(/[&<>"]/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[c]));
const fmt=t=>t?new Date(t*1000).toLocaleTimeString('ko-KR',{hour12:false}):'';
async function api(p,body){const r=await fetch(p,body?{method:'POST',headers:{'Content-Type':'application/json','X-YAU':'1'},body:JSON.stringify(body)}:{});
  const d=await r.json().catch(()=>({}));if(!r.ok)throw new Error(d.error||r.status);return d}
const BADGE={latest:['b-latest','최신 버전'],update:['b-update','업데이트 가능'],error:['b-error','확인 실패'],dirty:['b-dirty','로컬 수정 있음'],run:['b-run','업데이트 중...']};
function card(a){const st=running.includes(a.id)?'run':a.state,[cls,txt]=BADGE[st]||BADGE.error;
  const patch=a.current_patch||a.latest_patch?`현재 패치 ${esc(a.current_patch||'?')} · 원격 패치 ${esc(a.latest_patch||'?')} · ${esc(a.host_label)}`:'';
  const note=a.ok?[a.type==='git'?`${esc(a.name)} · ${esc(a.note)} · ${esc(a.host_label)}`:patch||esc(a.host_label),a.type!=='git'?esc(a.note):'',
    a.dirty&&a.dirty.length?'로컬 수정: '+esc(a.dirty.join(', ')):''].filter(Boolean).join('<br>'):esc(a.error);
  const can=st==='update'||st==='dirty'||(a.ok&&a.type==='cmd'&&st!=='run'&&(!a.latest||a.latest==='?'));
  return `<div class="card"><div class="ch"><h2>${esc(a.name)}</h2><span class="badge ${cls}">${txt}</span></div>
  <div class="host">서버 · ${esc(a.host_label)}</div>
  <div class="vs"><div class="v"><small>현재 버전</small><b>${esc(a.current||'?')}</b></div><div class="v"><small>최신 버전 / 원격</small><b>${esc(a.latest||'?')}</b></div></div>
  <div class="note ${a.ok?'':'err'}">${note}</div>
  <div class="acts">${st==='run'?'<button class="btn" disabled>업데이트 중...</button>':can?`<button class="btn pri" data-up="${esc(a.id)}" data-force="${st==='dirty'?1:0}">${st==='dirty'?'강제 업데이트':'업데이트'}</button>`:`<button class="btn" disabled>${a.ok?'최신 버전입니다':'확인 실패'}</button>`}
  ${a.url?`<a class="btn" href="${esc(a.url)}" target="_blank" rel="noopener">${esc(a.name.split(' (')[0])} 열기 ↗</a>`:''}</div></div>`}
async function loadApps(force){$('#stat').textContent='조회 중...';
  try{const d=await api('/api/apps'+(force?'?force=1':''));running=d.running||[];
    $('#v-apps').innerHTML=d.apps.length?d.apps.map(card).join(''):'<p class="muted">.env의 YAU_APPS에 앱을 적어 주세요.</p>';
    $('#stat').innerHTML=`<span class="okmark">✓ 조회 완료</span> 최근 조회: ${fmt(d.now)} · 서버 상태 ${d.status_cache_sec}초 / 업데이트 버전 ${Math.round(d.cache_sec/60)}분 캐시`;
    if(running.length)poll();}catch(e){$('#stat').textContent='조회 실패: '+e.message}}
function poll(){clearTimeout(timer);timer=setTimeout(async()=>{const d=await api('/api/jobs').catch(()=>null);if(!d)return poll();
  const now=d.jobs.filter(j=>j.state==='running').map(j=>j.app);if(now.length)return poll();loadApps(false);if(tab==='jobs')loadJobs()},2500)}
document.addEventListener('click',async e=>{const b=e.target.closest('[data-up]');if(!b)return;const id=b.dataset.up,force=b.dataset.force==='1';
  if(!confirm(`${id} 을(를) ${force?'로컬 수정을 무시하고 ':''}업데이트할까요?`))return;
  try{await api('/api/update',{app:id,force});running.push(id);loadApps(false);poll()}catch(err){alert('업데이트 실패: '+err.message)}});
async function loadCron(){$('#stat').textContent='crontab 읽는 중...';
  try{const d=await api('/api/cron');
    const hosts=d.hosts.map(h=>`<tr><td><b>${esc(h.name)}</b></td><td>${esc(h.addr)}</td><td>${h.remote?esc(h.ssh):'이 관리 서버'}</td><td><code>${esc(h.cron||'-')}</code></td><td>${h.cron_extra.length}줄</td>
      <td><button class="btn" data-cron="${esc(h.id)}">이 서버 크론 넣기</button></td></tr>`).join('');
    const plan=d.plan.map(p=>`<div class="card" style="margin-top:12px"><div class="ch"><h2 style="font-size:17px">${esc(p.title)}</h2>
      <span class="badge ${p.error?'b-error':p.same?'b-latest':'b-update'}">${p.error?'읽기 실패':p.same?'설정과 같음':'다름 - 넣기 필요'}</span></div>
      <div class="host">crontab: ${esc(p.target)}</div>${p.error?`<div class="note err">${esc(p.error)}</div>`:''}
      <small class="muted">.env 설정</small><pre>${esc(p.lines.join('\n')||'(없음)')}</pre>
      ${p.same||p.error?'':`<small class="muted">지금 crontab</small><pre>${esc((p.installed||['(없음)']).join('\n'))}</pre>`}</div>`).join('');
    $('#v-cron').innerHTML=`<div class="card"><div class="ch"><h2 style="font-size:19px">서버 (IP별)</h2><button class="btn pri" data-cron="">모든 서버 크론 넣기</button></div>
      <table><tr><th>서버</th><th>IP</th><th>접속</th><th>자동 업데이트 시각</th><th>그 서버 추가 줄</th><th></th></tr>${hosts}</table></div>${plan}`;
    $('#stat').innerHTML=`<span class="okmark">✓ 조회 완료</span> 최근 조회: ${fmt(Date.now()/1000)}`}catch(e){$('#stat').textContent='조회 실패: '+e.message}}
document.addEventListener('click',async e=>{const b=e.target.closest('[data-cron]');if(!b)return;const h=b.dataset.cron;
  if(!confirm((h?h+' 서버의':'모든 서버의')+' crontab에 .env 설정대로 넣을까요? (ym_auto_updater 표시 사이만 바뀝니다)'))return;
  try{const d=await api('/api/cron/install',{host:h||null});alert('넣었습니다: '+d.done.map(x=>x.target+' '+x.tag).join(', '));loadCron()}catch(err){alert('실패: '+err.message)}});
async function loadJobs(){try{const d=await api('/api/jobs');
  $('#v-jobs').innerHTML=d.jobs.length?d.jobs.map(j=>`<div class="card" style="margin-bottom:12px"><div class="ch"><h2 style="font-size:17px">${esc(j.name)} <span class="muted" style="font-size:13px">${esc(j.host)} · ${esc(j.by)}</span></h2>
    <span class="badge ${j.state==='running'?'b-run':j.ok?'b-latest':'b-error'}">${j.state==='running'?'진행 중':j.ok?'완료':'실패'}</span></div>
    <div class="host">${fmt(j.started)}${j.ended?' ~ '+fmt(j.ended):''} · ${esc(j.before||'?')} → ${esc(j.after||'?')}</div><pre>${esc(j.log.join('\n'))}</pre></div>`).join(''):'<p class="muted">아직 업데이트 기록이 없습니다.</p>';
  $('#stat').innerHTML=`<span class="okmark">✓ 조회 완료</span> 최근 조회: ${fmt(Date.now()/1000)}`;if(d.jobs.some(j=>j.state==='running'))poll()}catch(e){$('#stat').textContent='조회 실패: '+e.message}}
function show(t){tab=t;document.querySelectorAll('.tab').forEach(b=>b.classList.toggle('on',b.dataset.t===t));
  ['apps','cron','jobs'].forEach(x=>$('#v-'+x).classList.toggle('hidden',x!==t));(t==='apps'?loadApps:t==='cron'?loadCron:loadJobs)(false)}
document.querySelectorAll('.tab').forEach(b=>b.onclick=()=>show(b.dataset.t));
$('#refresh').onclick=()=>tab==='apps'?loadApps(true):tab==='cron'?loadCron():loadJobs();
loadApps(false);
</script></body></html>"""


# ---------------------------------------------------------------------------
# 명령줄
# ---------------------------------------------------------------------------
def _print_status(rows):
    for r in rows:
        mark = {"latest": "✓ 최신", "update": "↑ 업데이트 가능", "dirty": "! 로컬 수정", "error": "✗ 확인 실패"}[r["state"]]
        print(f"{r['id']:<14} {r['host_label']:<26} {str(r.get('current') or '?'):<16} → {str(r.get('latest') or '?'):<16} {mark}"
              + (f"  ({r.get('error')})" if r.get("error") else ""))


def main(argv=None):
    ap = argparse.ArgumentParser(prog="ym_auto_updater", description="서버 앱 버전 확인·원클릭 업데이트 (.env 설정)")
    ap.add_argument("--env", default=os.environ.get("YAU_ENV") or os.path.join(HERE, ".env"), help=".env 경로")
    sub = ap.add_subparsers(dest="cmd")
    sub.add_parser("serve", help="웹 대시보드 (+ /mcp)")
    p = sub.add_parser("status", help="모든 앱 버전")
    p.add_argument("--host")
    p.add_argument("--json", action="store_true")
    p = sub.add_parser("update", help="앱 업데이트")
    p.add_argument("app")
    p.add_argument("--force", action="store_true", help="로컬 수정이 있어도 (git)")
    p = sub.add_parser("auto", help="AUTO=1 앱 중 새 버전만 업데이트 (크론용)")
    p.add_argument("--host")
    p.add_argument("--dry-run", action="store_true")
    p = sub.add_parser("cron", help="서버(IP)별 crontab")
    p.add_argument("action", choices=["show", "install", "remove"])
    p.add_argument("--host")
    sub.add_parser("mcp", help="MCP 서버 (stdio)")
    a = ap.parse_args(argv)
    cfg = Config(load_env(a.env), a.env)
    jobs = Jobs(cfg)

    if a.cmd == "status":
        rows = status_all(cfg, force=True, host=cfg.host(a.host).id if a.host else None)
        print(json.dumps(rows, ensure_ascii=False, indent=1, default=str)) if a.json else _print_status(rows)
        return 0
    if a.cmd == "update":
        job, _ = jobs.start(cfg.app(a.app), by="cli", force=a.force, wait=True)
        print("\n".join(job["log"]))
        return 0 if job["ok"] else 1
    if a.cmd == "auto":
        res = auto_update(cfg, jobs, host=cfg.host(a.host).id if a.host else None, dry=a.dry_run)
        print(f"[{datetime.now():%Y-%m-%d %H:%M:%S}] auto {a.host or '전체'}: " + json.dumps(res, ensure_ascii=False))
        return 0 if all(x.get("ok", True) for x in res) else 1
    if a.cmd == "cron":
        if a.action == "show":
            for p in cron_plan(cfg):
                if a.host and p["tag"] not in ("auto", f"host:{a.host}"):
                    continue
                t = p["target"]
                print(f"## {p['title']}  →  crontab: {t.label() if t.remote else '이 관리 서버'}")
                start, end = marker(p["tag"])
                print("\n".join([start] + p["lines"] + [end]) if p["lines"] else "(없음)")
                print()
            return 0
        for d in cron_apply(cfg, host=cfg.host(a.host).id if a.host else None, remove=a.action == "remove"):
            print(f"{d['target']}: {d['tag']} {d['lines']}줄")
        return 0
    if a.cmd == "mcp":
        mcp_stdio(cfg, jobs)
        return 0
    if a.cmd == "serve":
        if not cfg.password and cfg.bind not in ("127.0.0.1", "localhost", "::1") and not cfg.allow_noauth:
            print("YAU_PASSWORD 없이 바깥(YAU_BIND)에 열 수 없습니다. 비밀번호를 정하거나 YAU_ALLOW_NOAUTH=1", file=sys.stderr)
            return 2
        os.makedirs(cfg.log_dir, exist_ok=True)
        srv = ThreadingHTTPServer((cfg.bind, cfg.port), make_handler(cfg, jobs))
        print(f"ym_auto_updater {__version__}: http://{cfg.bind}:{cfg.port}/  (앱 {len(cfg.apps)}개, 서버 {len(cfg.hosts)}개, MCP: /mcp)")
        try:
            srv.serve_forever()
        except KeyboardInterrupt:
            pass
        return 0
    ap.print_help()
    return 0


if __name__ == "__main__":
    sys.exit(main())
