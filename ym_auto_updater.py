#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""ym_auto_updater (YM HUB) - 여러 서버의 앱(Git / Docker Compose / 직접 명령)을 한 화면에서 버전 확인·원클릭 업데이트.

- 설정은 모두 .env (env.example 참고): 서버(IP·ssh·크론)와 앱(종류·경로·버전 읽는 곳·업데이트 뒤 명령)
- 웹 화면:       python3 ym_auto_updater.py serve         (로그인 → 업데이트 관리 / 실행 기록 / 서버별 크론,
                 설정: 서버 / 앱 / 그룹 / 일반 / .env 직접 - 웹에서 고치고 검사·접속 확인·버전 확인 뒤 저장, /mcp)
- 명령줄:        python3 ym_auto_updater.py status | update <앱> | auto [--host 서버] | cron show|install|remove
- MCP (stdio):   python3 ym_auto_updater.py mcp           (AI 클라이언트에서 버전 조회·업데이트·크론)
- 다른 서버는 ssh(키 인증, BatchMode)로 명령을 보낸다. ssh를 비우면 이 서버에서 바로.
- 표준 라이브러리만 쓴다 (설치할 패키지 없음, Python 3.8+).
"""
from __future__ import annotations

import argparse
import base64
import hashlib
import hmac
import io
import ipaddress
import json
import os
import re
import secrets
import shlex
import shutil
import subprocess
import sys
import tarfile
import threading
import time
import urllib.error
import urllib.request
import zipfile
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

__version__ = "1.3.1"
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
        self.scan = [x.strip() for x in g("SCAN").split(",") if x.strip()]   # 이 폴더들 아래 git 저장소를 자동으로 모음
        self.scan_auto = _on(g("SCAN_AUTO"), False)  # 자동으로 모은 앱의 AUTO 기본값
        self.bo_plugins = [x.strip() for x in g("BO_PLUGINS").split(",") if x.strip()]   # BookOasis plugins 폴더 (플러그인 자동 수집)

    @property
    def remote(self):
        return bool(self.ssh)

    def label(self):
        return f"{self.name} ({self.addr})" if self.addr else self.name

    def as_dict(self):
        return {"id": self.id, "name": self.name, "addr": self.addr, "ssh": self.ssh, "remote": self.remote,
                "cron": self.cron, "cron_extra": self.cron_extra, "scan": self.scan,
                "bo_plugins": self.bo_plugins}


class App:
    TYPES = ("git", "compose", "cmd", "boplugin")

    def __init__(self, aid, env, hosts):
        g = lambda k, d="": env.get(f"YAU_APP_{aid}_{k}", d).strip()
        self.id = aid
        self.name = g("NAME", aid)
        self.type = g("TYPE", "git").lower()
        if self.type == "docker":
            self.type = "compose"
        if self.type not in self.TYPES:
            raise ValueError(f"앱 {aid}: TYPE은 git / compose / cmd / boplugin 중 하나 ({self.type})")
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
        self.repo = g("REPO")                      # owner/name (자동으로 모은 저장소)
        self.discovered = _on(g("DISCOVERED"), False)
        self.group = g("GROUP", "boplugin" if self.type == "boplugin" else "app")
        self.systemd = g("SYSTEMD")                 # 유닛 이름 / auto (저장소 이름과 같은 서비스) / off - 비우면 그룹 설정
        self.seed = {}                              # 자동 수집으로 찾은 값 (Config.discover)
        if self.type in ("git", "compose", "boplugin") and not self.dir and not self.update_cmd:
            raise ValueError(f"앱 {aid}: DIR이 필요합니다")
        if self.type == "cmd" and not self.update_cmd:
            raise ValueError(f"앱 {aid}: TYPE=cmd는 UPDATE_CMD가 필요합니다")

    def as_dict(self):
        return {"id": self.id, "name": self.name, "type": self.type, "host": self.host.id, "host_label": self.host.label(),
                "url": self.url, "auto": self.auto, "dir": self.dir, "repo": self.repo, "discovered": self.discovered,
                "group": self.group, "systemd": self.systemd}


class Config:
    def __init__(self, env, env_path=""):
        self.env, self.env_path = env, env_path
        g = lambda k, d="": env.get(k, d).strip()
        self.title = g("YAU_TITLE", "YM HUB")
        self.subtitle = g("YAU_SUBTITLE", "서버 앱 버전 확인 · Git / Docker 원클릭 업데이트")
        self.bind = g("YAU_BIND", "127.0.0.1")
        self.port = int(g("YAU_PORT", "8790") or 8790)
        self.user = g("YAU_USER", "admin")
        self.password = g("YAU_PASSWORD")             # (예전 방식: 평문) - 웹에서 로그인하면 해시로 바꿔 적는다
        self.password_hash = g("YAU_PASSWORD_HASH")   # pbkdf2_sha256$반복$소금$해시 (웹 [계정]에서 정함)
        self.session_secret = g("YAU_SESSION_SECRET")
        self.trusted_proxies = g("YAU_TRUSTED_PROXIES", "127.0.0.1,::1")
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
        self.scan_depth = int(g("YAU_SCAN_DEPTH", "4") or 4)
        self.scan_match = g("YAU_SCAN_MATCH", r"github\.com")
        self.scan_exclude = g("YAU_SCAN_EXCLUDE", r"/(node_modules|\.cache|site-packages|\.venv|venv|\.local|\.cargo|go/pkg)/")
        self.scan_sec = int(g("YAU_SCAN_SEC", "600") or 600)
        self.version_files = _ids(g("YAU_VERSION_FILES", "VERSION,version.txt,{name}/__init__.py,{name}/version.py,src/{name}/__init__.py,"
                                                         "package.json,pyproject.toml,info.yaml,plugin.json,manifest.json,setup.py,__init__.py"))
        self.github_token = g("YAU_GITHUB_TOKEN")
        self.bo_owner = g("YAU_BO_OWNER")
        self.bo_version_url = g("YAU_BO_VERSION_URL", "https://raw.githubusercontent.com/{repo}/HEAD/VERSION")
        self.bo_zip_url = g("YAU_BO_ZIP_URL", "")
        default_names = {"app": "스탠드얼론", "boplugin": "북오아시스 플러그인"}
        self.groups = {}
        for gid in _ids(g("YAU_GROUPS", "app,boplugin")) + ["app", "boplugin"]:
            if gid in self.groups:
                continue
            if not ID_RE.match(gid):
                raise ValueError(f"그룹 이름은 영문·숫자·_ 만: {gid}")
            self.groups[gid] = {"id": gid, "name": g(f"YAU_GROUP_{gid}_NAME", default_names.get(gid, gid)),
                                "post": g(f"YAU_GROUP_{gid}_POST"), "auto": _on(g(f"YAU_GROUP_{gid}_AUTO"), False),
                                "systemd": g(f"YAU_GROUP_{gid}_SYSTEMD", "auto" if gid == "app" else "")}
        self.static_apps = {}
        for aid in _ids(g("YAU_APPS")):
            if not ID_RE.match(aid):
                raise ValueError(f"앱 이름은 영문·숫자·_ 만: {aid}")
            self.static_apps[aid] = App(aid, env, self.hosts)
        for a in self.static_apps.values():
            if a.group not in self.groups:
                self.groups[a.group] = {"id": a.group, "name": a.group, "post": "", "auto": False, "systemd": ""}
            self._fill(a)
        self.apps = dict(self.static_apps)
        self.found, self.scan_errors, self._scan_at = [], {}, 0.0
        self.skipped = {}           # SKIP=1 로 숨긴 자동 수집 앱 (id → 찾은 값)
        self._scan_lock = threading.Lock()

    @property
    def has_login(self):
        return bool(self.password_hash or self.password)

    def _fill(self, a):
        """그룹 기본값 (SYSTEMD) - 직접 쓰는 명령(UPDATE_CMD)이 있는 앱은 건드리지 않음"""
        if not a.systemd and not (a.type == "cmd" and a.update_cmd):
            a.systemd = self.groups.get(a.group, {}).get("systemd", "")
        return a

    def discover(self, force=False):
        """YAU_HOST_<서버>_SCAN 폴더 아래 git 저장소를 찾아 앱으로 더한다 (YAU_SCAN_SEC 동안 다시 안 찾음)"""
        hosts = [h for h in self.hosts.values() if h.scan or h.bo_plugins]
        if not hosts:
            return []
        with self._scan_lock:
            if not force and self._scan_at and time.time() - self._scan_at < self.scan_sec:
                return self.found
            found, errs = [], {}
            self.skipped = {}
            with ThreadPoolExecutor(max_workers=min(8, len(hosts))) as ex:
                for h, res in zip(hosts, ex.map(lambda h: _try(scan_all, self, h), hosts)):
                    if isinstance(res, Exception):
                        errs[h.id] = str(res)
                    else:
                        found += res
            taken = {(a.host.id, os.path.normpath(a.dir)) for a in self.static_apps.values() if a.dir}
            names = {}
            for r in found:
                names[r["base"]] = names.get(r["base"], 0) + 1
            new = {}
            for r in found:
                if (r["host"], os.path.normpath(r["dir"])) in taken:
                    r["id"] = next(a.id for a in self.static_apps.values() if a.dir and a.host.id == r["host"]
                                   and os.path.normpath(a.dir) == os.path.normpath(r["dir"]))
                    continue
                aid = r["base"] if names[r["base"]] == 1 and r["base"] not in self.static_apps else f"{r['host']}_{r['base']}"
                n = 2
                while aid in new or aid in self.static_apps:
                    aid, n = f"{r['host']}_{r['base']}_{n}", n + 1
                r["id"] = aid
                pre = f"YAU_APP_{aid}_"
                grp = self.groups.get(r["group"], {})
                seed = {pre + "TYPE": r["type"], pre + "GROUP": r["group"], pre + "HOST": r["host"], pre + "DIR": r["dir"],
                        pre + "NAME": r["name"], pre + "URL": r["web"], pre + "REPO": r["repo"], pre + "DISCOVERED": "1",
                        pre + "AUTO": "1" if (self.hosts[r["host"]].scan_auto or grp.get("auto")) else "0"}
                env = dict(seed)
                env.update({k: v for k, v in self.env.items() if k.startswith(pre)})   # .env 의 YAU_APP_<id>_* 로 덮어쓰기
                if _on(env.get(pre + "SKIP"), False):
                    r["skipped"] = True
                    self.skipped[aid] = seed
                    continue
                try:
                    new[aid] = self._fill(App(aid, env, self.hosts))
                    new[aid].seed = seed        # 찾은 그대로의 값 (웹 설정에서 덮어쓰기 확인용)
                except ValueError as e:
                    errs[f"{r['host']}:{r['dir']}"] = str(e)
            self.apps = {**self.static_apps, **new}
            self.found, self.scan_errors, self._scan_at = found, errs, time.time()
            return found

    def app(self, aid):
        a = self.apps.get(aid) or next((x for x in self.apps.values() if x.name == aid), None)
        if not a and any(h.scan or h.bo_plugins for h in self.hosts.values()):
            self.discover()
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
        argv = ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=8", "-o", "StrictHostKeyChecking=accept-new",
                "-o", "ControlMaster=auto", "-o", "ControlPath=/tmp/yau-ssh-%C", "-o", "ControlPersist=60", "-p", str(host.port)]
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


def run_bytes(host, cmd, data, timeout=300):
    """stdin 으로 바이트(tar 등)를 넘긴다 → (종료 코드, 출력)"""
    try:
        p = subprocess.run(argv_for(host, cmd), input=data, capture_output=True, timeout=timeout)
        return p.returncode, (p.stdout + p.stderr).decode("utf-8", "replace")
    except subprocess.TimeoutExpired:
        return 124, f"시간 초과 ({timeout}초)"
    except FileNotFoundError as e:
        return 127, str(e)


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
        if text.startswith('"'):
            try:
                data = json.loads("{" + text.rstrip(",") + "}")
                for k, v in data.items():
                    if "version" in k.lower() and isinstance(v, (str, int, float)):
                        return str(v).strip()
            except ValueError:
                pass
    m = re.search(r"""^\s*(?:__version__|version|VERSION)\s*[:=]\s*["']([^"']+)["']""", text, re.M)
    if m:
        return m.group(1).strip()
    m = re.search(r"^\s*(?:__version__|version|VERSION)\s*[:=]\s*v?([0-9][\w.+-]*)\s*$", text, re.M)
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


def http_get(url, timeout=15, token="", raw=False, limit=512 * 1024):
    headers = {"User-Agent": f"ym_auto_updater/{__version__}"}
    if token and re.match(r"^https://(api\.github\.com|raw\.githubusercontent\.com|codeload\.github\.com)/", url):
        headers["Authorization"] = f"token {token}"
    req = urllib.request.Request(url, headers=headers)
    with urllib.request.urlopen(req, timeout=timeout) as r:   # noqa: S310 (관리자가 .env에 적은 주소)
        data = r.read(limit + 1)
    if len(data) > limit:
        raise ValueError(f"응답이 너무 큽니다 ({limit // 1024}KB 넘음)")
    return data if raw else data.decode("utf-8", "replace")


def _q(s):
    return shlex.quote(s)


def _try(fn, *a):
    try:
        return fn(*a)
    except Exception as e:
        return e


# 다른 사용자 소유 저장소도 읽게 (git 2.35.2+ 의 dubious ownership). 옛 git은 무시한다
GIT_ENV = "export GIT_CONFIG_COUNT=1 GIT_CONFIG_KEY_0=safe.directory GIT_CONFIG_VALUE_0='*' GIT_TERMINAL_PROMPT=0\n"


def parse_remote(url):
    """git 원격 주소 → (owner/name, 웹 주소, 표시용 주소 - 토큰 제거)"""
    clean = re.sub(r"(//)[^@/]+@", r"\1", url.strip())
    m = re.search(r"[/:]([^/:]+)/([^/]+?)(?:\.git)?/?$", clean)
    repo = f"{m.group(1)}/{m.group(2)}" if m else ""
    host = re.search(r"(?:@|//)([^/:@]+)[:/]", clean)
    web = f"https://{host.group(1)}/{repo}" if repo and host and "." in host.group(1) else ""
    return repo, web, clean


def scan_host(cfg, h):
    """그 서버의 SCAN 폴더 아래 git 저장소 → [{host, dir, url, repo, name, web, base}]"""
    roots = " ".join(_q(x) for x in h.scan)
    cmd = (GIT_ENV + f"find {roots} -maxdepth {int(cfg.scan_depth)} -name .git -prune 2>/dev/null | sort | while read -r g; do "
           'd="${g%/.git}"; u=$(git -C "$d" config --get remote.origin.url 2>/dev/null); '
           'printf "%s\t%s\n" "$d" "$u"; done')
    rc, out, err = run(h, cmd, timeout=120)
    if rc != 0 and not out.strip():
        raise RuntimeError((err or f"종료 코드 {rc}").strip()[-300:])
    res = []
    for line in out.splitlines():
        d, _, url = line.partition("\t")
        if not d or not url.strip():
            continue
        if cfg.scan_match and not re.search(cfg.scan_match, url):
            continue
        if cfg.scan_exclude and re.search(cfg.scan_exclude, d + "/"):
            continue
        repo, web, clean = parse_remote(url)
        name = repo.split("/")[-1] if repo else os.path.basename(d)
        res.append({"host": h.id, "dir": d, "url": clean, "repo": repo, "name": name, "web": web, "type": "git", "group": "app",
                    "base": re.sub(r"\W", "_", name) or "repo"})
    return res


def scan_bo(cfg, h):
    """BookOasis plugins 폴더 → 설치된 플러그인 [{...type: boplugin}]
    plugins/metadata/<폴더>/ 에 VERSION 또는 <폴더>.py 가 있으면 플러그인.
    원격 저장소: plugins/data/plugin_board/github.txt (plugin_board 설치 기록) → 없으면 YAU_BO_OWNER/<폴더>"""
    cmd = ""
    for root in h.bo_plugins:
        cmd += (f'R={_q(root.rstrip("/"))}; M="$R"; [ -d "$R/metadata" ] && M="$R/metadata"\n'
                'echo "@@ROOT@@ $M"\n'
                'REG="$(dirname "$M")/data/plugin_board/github.txt"; [ -f "$REG" ] && sed "s/^/@@REG@@ /" "$REG"\n'
                'for d in "$M"/*/; do d="${d%/}"; n="${d##*/}"; case "$n" in _*|.*|__pycache__) continue;; esac; '
                'if [ -f "$d/VERSION" ] || [ -f "$d/$n.py" ]; then echo "@@PLUGIN@@ $d"; fi; done\n')
    rc, out, err = run(h, cmd, timeout=60)
    if rc != 0 and "@@" not in out:
        raise RuntimeError((err or f"종료 코드 {rc}").strip()[-300:])
    reg, dirs, roots = {}, [], []
    for line in out.splitlines():
        if line.startswith("@@ROOT@@ "):
            roots.append(line[9:].strip())
        elif line.startswith("@@REG@@ "):
            pid, _, url = line[8:].strip().partition("\t")
            if url.strip():
                reg[pid.strip()] = url.strip()
            elif re.match(r"^(https?://|git@)", pid):
                r_, _w, _c = parse_remote(pid)
                if r_:
                    reg.setdefault(r_.split("/")[-1], pid)
        elif line.startswith("@@PLUGIN@@ "):
            dirs.append(line[11:].strip())
    res = []
    for d in dirs:
        folder = os.path.basename(d)
        url = reg.get(folder, "")
        repo, web, clean = parse_remote(url) if url else ("", "", "")
        if not repo and cfg.bo_owner:
            repo, web, clean = f"{cfg.bo_owner}/{folder}", f"https://github.com/{cfg.bo_owner}/{folder}", ""
        res.append({"host": h.id, "dir": d, "url": clean, "repo": repo, "name": folder, "web": web, "type": "boplugin",
                    "group": "boplugin", "base": "bo_" + (re.sub(r"\W", "_", folder) or "plugin"), "roots": roots})
    return res


def scan_all(cfg, h):
    bo = scan_bo(cfg, h) if h.bo_plugins else []
    roots = {r.rstrip("/") + "/" for x in bo for r in x["roots"]} | {p.rstrip("/") + "/" for p in h.bo_plugins}
    git = [r for r in (scan_host(cfg, h) if h.scan else []) if not any((r["dir"] + "/").startswith(x) for x in roots)]
    return git + bo


# ---------------------------------------------------------------------------
# 확인 (현재 / 원격)
# ---------------------------------------------------------------------------
SUDO_SH = 'if [ "$(id -u)" = 0 ]; then SUDO=""; else SUDO="sudo -n"; fi\n'


def systemd_units(app):
    """재시작할 systemd 유닛 후보 (SYSTEMD=auto 면 저장소 이름·폴더 이름에서)"""
    v = (app.systemd or "").strip()
    if not v or v.lower() in ("0", "off", "no", "false", "none"):
        return []
    if v.lower() not in ("auto", "1", "on", "yes", "true"):
        return [re.sub(r"\.service$", "", v)]
    out = []
    for n in (app.repo.split("/")[-1] if app.repo else "", os.path.basename(app.dir.rstrip("/")) if app.dir else "", app.id):
        for x in (n, n.replace("_", "-")):
            if x and re.match(r"^[\w@.-]+$", x) and x not in out:
                out.append(x)
    return out


def unit_sh(app):
    units = " ".join(_q(u) for u in systemd_units(app))
    return f'U=""; for u in {units}; do if systemctl cat "$u.service" >/dev/null 2>&1; then U="$u"; break; fi; done\n'


def restart_cmd(app):
    units = systemd_units(app)
    auto = (app.systemd or "").strip().lower() in ("auto", "1", "on", "yes", "true")
    miss = (f'echo "systemd 서비스가 없어 재시작하지 않습니다 (찾은 이름: {", ".join(units)})"; exit 0' if auto
            else f'echo "systemd 서비스 {units[0]} 를 찾지 못했습니다"; exit 1')
    return (unit_sh(app) + f'if [ -z "$U" ]; then {miss}; fi\n' + SUDO_SH
            + 'echo "재시작: systemctl restart $U"\n$SUDO systemctl restart "$U"\nsleep 2\n'
            + 'S=$(systemctl is-active "$U"); echo "상태: $S"; [ "$S" = active ]')


def version_candidates(app, cfg_files=None):
    if app.version_file:
        return [app.version_file]
    names = []
    for n in (app.repo.split("/")[-1] if app.repo else "", os.path.basename(app.dir.rstrip("/")), app.name):
        n = (n or "").strip()
        for v in (n, n.replace("-", "_")):
            if v and re.match(r"^[\w.-]+$", v) and v not in names:
                names.append(v)
    out = []
    for f in cfg_files or DEFAULT_VERSION_FILES:
        for c in ([f.replace("{name}", n) for n in names] if "{name}" in f else [f]):
            if c not in out:
                out.append(c)
    return out


DEFAULT_VERSION_FILES = ["VERSION", "version.txt", "{name}/__init__.py", "{name}/version.py", "src/{name}/__init__.py",
                         "package.json", "pyproject.toml", "info.yaml", "plugin.json", "manifest.json", "setup.py", "__init__.py"]


def check_git(app, force_fetch=True, version_files=None):
    up = f"{app.remote_name}/{app.branch}" if app.branch else "@{u}"
    cands = " ".join(_q(c) for c in version_candidates(app, version_files))
    vcmd = (f'VF=""; for f in {cands}; do if [ -f "$f" ]; then VF="$f"; break; fi; done\n'
            'echo @@VF@@; echo "$VF"\n'
            f'if [ -n "$VF" ]; then echo @@LV@@; head -c 65536 "$VF"; echo; echo @@RV@@; git show {_q(up)}:"$VF" 2>/dev/null | head -c 65536; echo; fi\n')
    cmd = (GIT_ENV + f"cd {_q(app.dir)} || exit 2\n"
           + (f"git fetch -q {_q(app.remote_name)} 2>&1 | tail -3\n" if force_fetch else "")
           + "echo @@HEAD@@; git rev-parse --short HEAD\n"
           + f"echo @@UP@@; git rev-parse --short {_q(up)} 2>/dev/null\n"
           + "echo @@BRANCH@@; git rev-parse --abbrev-ref HEAD\n"
           + "echo @@DIRTY@@; git status --porcelain --untracked-files=no | head -20\n"
           + f"echo @@BEHIND@@; git rev-list --count HEAD..{_q(up)} 2>/dev/null\n"
           + vcmd
           + (f"echo @@LVC@@; {app.version_cmd}\n" if app.version_cmd else "")
           + (unit_sh(app) + 'echo @@SVC@@; [ -n "$U" ] && echo "$U $(systemctl is-active "$U" 2>/dev/null)"\n' if systemd_units(app) else ""))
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
    note = f"Git {head or '?'} / {upc or '?'}" + (f" · {behind}커밋 뒤" if behind else "") + (f" · {s['VF']}" if s.get("VF") else "")
    res = {"ok": True, "current": cur_v or head, "latest": new_v or upc or "?", "current_patch": head, "latest_patch": upc,
           "update": bool(upc and head != upc and behind > 0), "behind": behind, "dirty": dirty, "branch": s.get("BRANCH", ""),
           "note": note}
    if s.get("SVC"):
        res["service"], _, res["service_state"] = s["SVC"].partition(" ")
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


def bo_version_url(cfg, app):
    return (cfg.bo_version_url if cfg else "https://raw.githubusercontent.com/{repo}/HEAD/VERSION").format(
        repo=app.repo, name=app.repo.split("/")[-1], folder=os.path.basename(app.dir))


def bo_zip_url(cfg, app):
    tpl = cfg.bo_zip_url if cfg and cfg.bo_zip_url else (
        "https://api.github.com/repos/{repo}/zipball" if cfg and cfg.github_token else "https://codeload.github.com/{repo}/zip/HEAD")
    return tpl.format(repo=app.repo, name=app.repo.split("/")[-1], folder=os.path.basename(app.dir))


def check_boplugin(app, cfg=None):
    vf = app.dir.rstrip("/") + "/VERSION"
    rc, out, err = run(app.host, f"[ -d {_q(app.dir)} ] || exit 2; cat {_q(vf)} 2>/dev/null; true", timeout=30)
    if rc != 0:
        return {"ok": False, "error": (err or "").strip()[-300:] or f"플러그인 폴더가 없습니다: {app.dir}"}
    cur = extract_version(out, app.version_regex)
    res = {"ok": True, "current": cur or "?", "latest": "?", "current_patch": "", "latest_patch": "", "update": False,
           "note": f"VERSION · {app.repo}" if app.repo else "VERSION"}
    if not app.repo:
        res["note"] = f"원격 저장소를 모릅니다 (YAU_APP_{app.id}_REPO=owner/이름 또는 YAU_BO_OWNER)"
        return res
    try:
        if app.remote_version_url or app.remote_version_cmd:
            new = remote_version(app)
        else:
            new = extract_version(http_get(bo_version_url(cfg, app), token=cfg.github_token if cfg else ""), app.version_regex)
    except Exception as e:
        return {**res, "ok": False, "error": f"원격 VERSION을 읽지 못했습니다 ({app.repo}): {e}"}
    res["latest"] = new or "?"
    res["update"] = bool(cur and new and vkey(new) > vkey(cur))
    return res


def check_app(app, fetch=True, cfg=None):
    t0 = time.time()
    version_files = cfg.version_files if cfg else None
    try:
        if app.type == "git":
            res = check_git(app, fetch, version_files)
        elif app.type == "boplugin":
            res = check_boplugin(app, cfg)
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
    parts = [GIT_ENV.strip(), "set -e"]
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


BO_SKIP = re.compile(r"(^|/)(\.git|\.github|tests?|__pycache__)(/|$)|\.pyc$|^\.gitignore$")


def zip_to_tar(data, folder=""):
    """GitHub zip → 맨 위 폴더를 뺀 tar.gz 바이트. 플러그인 소스가 아니면 오류"""
    zf = zipfile.ZipFile(io.BytesIO(data))
    names = [n for n in zf.namelist() if not n.endswith("/")]
    tops = {n.split("/", 1)[0] for n in zf.namelist()}
    strip = (tops.pop() + "/") if len(tops) == 1 and all("/" in n for n in names) else ""
    files = []
    for n in names:
        rel = n[len(strip):]
        parts = rel.split("/")
        if not rel or rel.startswith("/") or ".." in parts or BO_SKIP.search(rel):
            continue
        files.append((n, rel))
    rels = {r for _n, r in files}
    if "VERSION" not in rels and not (folder and f"{folder}.py" in rels) and not any("/" not in r and r.endswith(".py") for r in rels):
        raise RuntimeError("받은 소스에 VERSION 이나 .py 가 없어 BookOasis 플러그인으로 보이지 않습니다")
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tf:
        for n, rel in files:
            body = zf.read(n)
            ti = tarfile.TarInfo(rel)
            ti.size = len(body)
            ti.mtime = int(time.time())
            ti.mode = 0o755 if (zf.getinfo(n).external_attr >> 16) & 0o111 else 0o644
            tf.addfile(ti, io.BytesIO(body))
    return buf.getvalue(), len(files)


def bo_update(app, cfg, log):
    """BookOasis 플러그인: GitHub zip 을 받아 → 그 서버에서 폴더를 백업하고 → 덮어쓴다 (지워진 파일은 남겨 둔다)"""
    if not app.repo:
        raise RuntimeError(f"원격 저장소를 모릅니다 (YAU_APP_{app.id}_REPO=owner/이름)")
    url = bo_zip_url(cfg, app)
    log(f"받는 중: {url}")
    try:
        data = http_get(url, timeout=180, token=cfg.github_token, raw=True, limit=200 * 1024 * 1024)
    except urllib.error.HTTPError as e:
        hint = (" - 비공개 저장소면 YAU_GITHUB_TOKEN 을 넣어 주세요" if e.code in (401, 403, 404) and not cfg.github_token
                else " - 토큰 권한(contents:read)과 저장소 이름을 확인해 주세요" if e.code in (401, 403, 404) else "")
        raise RuntimeError(f"소스를 받지 못했습니다 (HTTP {e.code}){hint}") from None
    folder = os.path.basename(app.dir.rstrip("/"))
    tarb, n = zip_to_tar(data, folder)
    log(f"소스 {n}개 파일 ({len(data) // 1024}KB)")
    parent = os.path.dirname(app.dir.rstrip("/"))
    bdir = os.path.join(os.path.dirname(parent), "data", "ym_auto_updater", "backup")
    bfile = f"{bdir}/{folder}-{datetime.now():%Y%m%d-%H%M%S}.tar.gz"
    cmd = (f"set -e\n[ -d {_q(app.dir)} ] || {{ echo '플러그인 폴더가 없습니다'; exit 2; }}\n"
           f"mkdir -p {_q(bdir)}\ntar -czf {_q(bfile)} -C {_q(parent)} {_q(folder)}\necho '백업: {bfile}'\n"
           f"ls -1t {_q(bdir)}/{_q(folder)}-*.tar.gz 2>/dev/null | tail -n +6 | xargs -r rm -f\n"
           f"tar -xzf - --no-same-owner -C {_q(app.dir)}\necho '새 파일로 덮어썼습니다'")
    rc, out = run_bytes(app.host, cmd, tarb, timeout=app.timeout)
    for line in out.splitlines():
        log(line)
    if rc != 0:
        raise RuntimeError(f"플러그인 파일을 바꾸지 못했습니다 (종료 코드 {rc})")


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

    def _new(self, apps, name, host, by):
        self.seq += 1
        job = {"id": f"{int(time.time())}-{self.seq}", "app": ",".join(a.id for a in apps), "apps": [a.id for a in apps],
               "name": name, "host": host.label(), "by": by, "state": "running", "started": time.time(), "ended": None,
               "log": [], "before": "", "after": "", "ok": None, "results": []}
        self.items.insert(0, job)
        del self.items[50:]
        for a in apps:
            self.running[a.id] = job
        return job

    def _go(self, target, args, job, wait):
        t = threading.Thread(target=target, args=args, daemon=True)
        t.start()
        if wait:
            t.join()
        return job, True

    def start(self, app, by="web", force=False, wait=False):
        with self.lock:
            if app.id in self.running:
                return self.running[app.id], False
            job = self._new([app], app.name, app.host, by)
        return self._go(self._run, (app, job, force), job, wait)

    def start_batch(self, apps, by="web", wait=False):
        """같은 서버·같은 그룹 앱들을 차례로 업데이트하고 그룹 마무리 명령(YAU_GROUP_<그룹>_POST)은 끝에 한 번만"""
        with self.lock:
            apps = [a for a in apps if a.id not in self.running]
            if not apps:
                return None, False
            g = self.cfg.groups.get(apps[0].group, {"name": apps[0].group})
            job = self._new(apps, f"{g['name']} 일괄 업데이트 ({len(apps)}개)", apps[0].host, by)
        return self._go(self._run_batch, (apps, job), job, wait)

    def _logger(self, job):
        def log(line):
            job["log"].append(f"[{datetime.now():%H:%M:%S}] {line}")
            del job["log"][:-600]
        return log

    def _group_post(self, group, host, log):
        cmd = self.cfg.groups.get(group, {}).get("post")
        if not cmd:
            return
        log(f"마무리 명령 ({self.cfg.groups[group]['name']}): {cmd}")
        rc = run_stream(host, cmd, log, timeout=900)
        if rc != 0:
            raise RuntimeError(f"마무리 명령 실패 (종료 코드 {rc})")

    def _health(self, app, log):
        if app.health_url:
            ok, why = wait_health(app.health_url)
            log(f"상태 확인 {app.health_url}: {'정상' if ok else '응답 없음 - ' + why}")
            if not ok:
                raise RuntimeError("업데이트 뒤 응답이 없습니다")

    def _update_one(self, app, log, force=False, group_post=True):
        before = check_app(app, fetch=False, cfg=self.cfg).get("current", "")
        log(f"{app.name} 업데이트 시작 · {app.host.label()} · 지금 {before or '?'}")
        if app.type == "boplugin" and not app.update_cmd:
            if app.pre and run_stream(app.host, f"set -e\ncd {_q(app.dir)}\n{app.pre}", log, timeout=600) != 0:
                raise RuntimeError("PRE 명령 실패")
            bo_update(app, self.cfg, log)
            if app.post and run_stream(app.host, f"set -e\ncd {_q(app.dir)}\n{app.post}", log, timeout=900) != 0:
                raise RuntimeError("POST 명령 실패")
        else:
            rc = run_stream(app.host, update_script(app, force), log, timeout=app.timeout)
            if rc != 0:
                raise RuntimeError(f"업데이트 명령 실패 (종료 코드 {rc})")
        if systemd_units(app) and app.type != "boplugin":
            if run_stream(app.host, restart_cmd(app), log, timeout=300) != 0:
                raise RuntimeError("systemd 재시작 실패 (systemctl status / journalctl -u 로 확인)")
        if group_post:
            self._group_post(app.group, app.host, log)
            self._health(app, log)
        after = check_app(app, fetch=False, cfg=self.cfg).get("current", "")
        log(f"완료: {before or '?'} → {after or '?'}")
        return before, after

    def _run(self, app, job, force):
        log = self._logger(job)
        try:
            job["before"], job["after"] = self._update_one(app, log, force)
            job["ok"] = True
        except Exception as e:
            job["ok"] = False
            log(f"실패: {e}")
        finally:
            self._finish(job, [app])
            notify(self.cfg, f"{'✅' if job['ok'] else '⚠️'} {app.name} 업데이트 {'완료' if job['ok'] else '실패'} "
                             f"({app.host.label()}) {job['before'] or '?'} → {job['after'] or '?'}"
                             + ("" if job["ok"] else "\n" + "\n".join(job["log"][-5:])))

    def _run_batch(self, apps, job):
        log = self._logger(job)
        done = []
        try:
            for app in apps:
                try:
                    b, a = self._update_one(app, log, group_post=False)
                    job["results"].append({"app": app.id, "name": app.name, "ok": True, "before": b, "after": a})
                    done.append(app)
                except Exception as e:
                    log(f"{app.name} 실패: {e}")
                    job["results"].append({"app": app.id, "name": app.name, "ok": False, "error": str(e)})
            if done:
                self._group_post(apps[0].group, apps[0].host, log)
                for app in done:
                    self._health(app, log)
            job["ok"] = all(r["ok"] for r in job["results"])
        except Exception as e:
            job["ok"] = False
            log(f"실패: {e}")
        finally:
            ok_n = sum(1 for r in job["results"] if r["ok"])
            job["before"] = f"{len(apps)}개"
            job["after"] = f"성공 {ok_n} / 실패 {len(apps) - ok_n}"
            log(f"끝: {job['after']}")
            self._finish(job, apps)
            notify(self.cfg, f"{'✅' if job['ok'] else '⚠️'} {job['name']} ({apps[0].host.label()}) {job['after']}\n"
                             + "\n".join(f"- {r['name']}: " + (f"{r.get('before') or '?'} → {r.get('after') or '?'}" if r["ok"] else "실패")
                                         for r in job["results"]))

    def _finish(self, job, apps):
        job["state"] = "done" if job["ok"] else "failed"
        job["ended"] = time.time()
        with self.lock:
            for a in apps:
                self.running.pop(a.id, None)
        self._save(job)
        for a in apps:
            CACHE.drop(a.id)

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


def notify(cfg, text, strict=False):
    """디스코드 웹훅 / 텔레그램 봇 (설정했을 때만). strict=False면 실패해도 무시, True면 {채널: 결과} (웹의 [알림 시험])"""
    res = {}
    targets = []
    if cfg.notify_discord:
        targets.append(("디스코드", lambda: urllib.request.Request(
            cfg.notify_discord, data=json.dumps({"content": text[:1900]}).encode(),
            headers={"Content-Type": "application/json", "User-Agent": "ym_auto_updater"})))
    if cfg.notify_tg_token and cfg.notify_tg_chat:
        targets.append(("텔레그램", lambda: urllib.request.Request(
            f"https://api.telegram.org/bot{cfg.notify_tg_token}/sendMessage",
            data=json.dumps({"chat_id": cfg.notify_tg_chat, "text": text[:3900]}).encode(), headers={"Content-Type": "application/json"})))
    for name, mk in targets:
        try:
            urllib.request.urlopen(mk(), timeout=10).read()   # noqa: S310
            res[name] = "보냄"
        except Exception as e:
            res[name] = redact(f"실패: {e}", cfg.notify_tg_token, cfg.notify_discord)
    return res if strict else None


def redact(text, *secrets_):
    """오류 문장에서 봇 토큰·웹훅 주소를 가린다"""
    text = str(text)
    for s_ in secrets_:
        if s_ and len(s_) >= 6:
            text = text.replace(s_, "***")
    text = re.sub(r"(/bot)\d+:[A-Za-z0-9_-]+", r"\1***", text)
    return re.sub(r"(/api(?:/v\d+)?/webhooks/\d+/)[A-Za-z0-9_.-]+", r"\1***", text)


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
        res = check_app(app, cfg=cfg)
        with self.lock:
            self.data[app.id] = res
        return res

    def drop(self, aid):
        with self.lock:
            self.data.pop(aid, None)


CACHE = Cache()


def status_all(cfg, force=False, host=None):
    cfg.discover(force)
    apps = [a for a in cfg.apps.values() if not host or a.host.id == host]
    if not apps:
        return []
    with ThreadPoolExecutor(max_workers=min(12, len(apps))) as ex:
        return list(ex.map(lambda a: CACHE.get(cfg, a, force), apps))


def _batches(apps):
    """(그룹, 서버)별로 묶는다"""
    out = {}
    for a in apps:
        out.setdefault((a.group, a.host.id), []).append(a)
    return list(out.values())


def update_group(cfg, jobs, group, host=None, by="web", wait=False, force_check=False):
    """그룹에서 '업데이트 가능'인 앱 모두 → 서버마다 일괄 작업 하나"""
    if group not in cfg.groups:
        raise KeyError(f"그룹 {group}가 없습니다 (있는 그룹: {', '.join(cfg.groups)})")
    rows = status_all(cfg, force=force_check, host=host)
    apps = [cfg.apps[r["id"]] for r in rows if r["state"] == "update" and cfg.apps[r["id"]].group == group]
    started = []
    for batch in _batches(apps):
        job, new = jobs.start_batch(batch, by=by, wait=wait)
        if new:
            started.append(job)
    return started


def auto_update(cfg, jobs, host=None, dry=False):
    """크론에서: 그 서버(없으면 전부)의 AUTO=1 앱 중 새 버전이 있는 것만 업데이트 (그룹 마무리 명령은 묶어서 한 번)"""
    done, todo = [], []
    for st in status_all(cfg, force=True, host=host):
        app = cfg.apps[st["id"]]
        if not app.auto:
            continue
        if st["state"] == "update":
            if dry:
                done.append({"app": app.id, "would_update": True, "current": st.get("current"), "latest": st.get("latest")})
            else:
                todo.append(app)
        elif st["state"] in ("error", "dirty"):
            done.append({"app": app.id, "skipped": st["state"], "error": st.get("error") or "로컬 수정 있음"})
    for batch in _batches(todo):
        job, _ = jobs.start_batch(batch, by="cron", wait=True)
        if job:
            for r in job["results"]:
                done.append({"app": r["app"], "ok": r["ok"], "before": r.get("before", ""), "after": r.get("after", ""),
                             **({"error": r["error"]} if not r["ok"] else {})})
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
    """지금 crontab 글. 명령은 bash -l 로 돌아 .bashrc·.profile·motd 가 찍는 글이 섞일 수 있어 표시 사이만 쓴다
    (섞인 글을 crontab 으로 다시 넣으면 'bad minute' 로 거절된다)"""
    rc, out, err = run(host, 'printf "%s\\n" "@@YAU_CRONTAB@@"; crontab -l 2>/dev/null; printf "\\n%s\\n" "@@YAU_END@@"', timeout=30)
    if rc != 0 or "@@YAU_CRONTAB@@\n" not in out or "\n@@YAU_END@@" not in out:
        raise RuntimeError((err or out).strip()[-500:] or f"crontab을 읽지 못했습니다 ({rc})")
    body = out.split("@@YAU_CRONTAB@@\n", 1)[1].rsplit("\n@@YAU_END@@", 1)[0]
    return body


def crontab_put(host, text):
    rc, out, err = run(host, "crontab -", timeout=30, stdin=text)
    if rc != 0:
        why = (err or out).strip() or f"종료 코드 {rc}"
        first = next((ln for ln in text.splitlines() if ln.strip() and not ln.lstrip().startswith("#")), "")
        raise RuntimeError(f"crontab을 쓰지 못했습니다: {why}" + (f" (첫 줄: {first[:120]})" if "bad" in why and first else ""))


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
        old = crontab_get(target)
        text = old
        for p in plans:
            lines = [] if remove else p["lines"]
            for ln in lines:
                f = ln.split()
                if ln.strip() and not ln.lstrip().startswith("#") and cron_check(" ".join(f[:1] if f[0].startswith("@") else f[:5])):
                    raise ValueError(f"{p['title']}: 크론 줄이 잘못되었습니다 - {ln}")
            text = replace_block(text, p["tag"], lines)
            done.append({"tag": p["tag"], "target": target.label() if target.remote else "이 관리 서버", "lines": len(lines)})
        changed = text.strip() != old.strip()
        for d in done[-len(plans):]:
            d["changed"] = changed
        if changed:   # 바뀐 것이 없으면 crontab 을 건드리지 않는다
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
                                                            "group": {"type": "string", "description": "app(스탠드얼론) / boplugin(북오아시스 플러그인)"},
                                                            "state": {"type": "string", "description": "latest / update / dirty / error 만"},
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
            {"name": "update_group", "description": "그룹(app=스탠드얼론, boplugin=북오아시스 플러그인)에서 업데이트 가능한 앱을 모두 업데이트한다. "
                                                    "서버마다 차례로 하고 그룹 마무리 명령(예: BookOasis 재시작)은 끝에 한 번만",
             "inputSchema": {"type": "object", "properties": {"group": {"type": "string"}, "host": {"type": "string"}}, "required": ["group"]}},
            {"name": "cron_install", "description": "서버별 크론 줄을 .env 설정대로 crontab에 넣는다 (host를 주면 그 서버만)",
             "inputSchema": {"type": "object", "properties": {"host": {"type": "string"}}}},
        ]
    return tools


def mcp_call(cfg, jobs, name, args):
    args = args or {}
    if name == "list_apps":
        host = cfg.host(args["host"]).id if args.get("host") else None
        rows = status_all(cfg, force=bool(args.get("refresh")), host=host)
        rows = [r for r in rows if (not args.get("group") or r.get("group") == args["group"])
                and (not args.get("state") or r.get("state") == args["state"])]
        return [{k: r.get(k) for k in ("id", "name", "group", "host_label", "type", "dir", "repo", "state", "current", "latest",
                                       "current_patch", "latest_patch", "note", "error", "url")} for r in rows]
    if name == "check_app":
        return CACHE.get(cfg, cfg.app(args["app"]), force=True)
    if name == "list_hosts":
        return [h.as_dict() for h in cfg.hosts.values()]
    if name == "cron_status":
        return cron_status(cfg)
    if name == "job_log":
        return jobs.list()[:max(1, min(30, int(args.get("limit") or 10)))]
    if name in ("update_app", "update_group", "cron_install"):
        if not cfg.mcp_allow_update:
            raise PermissionError("MCP로 바꾸는 도구는 꺼져 있습니다 (YAU_MCP_ALLOW_UPDATE=1)")
        if name == "update_app":
            job, _new = jobs.start(cfg.app(args["app"]), by="mcp", force=bool(args.get("force")), wait=True)
            return {k: job[k] for k in ("app", "state", "ok", "before", "after", "log")}
        if name == "update_group":
            jl = update_group(cfg, jobs, args["group"], host=cfg.host(args["host"]).id if args.get("host") else None,
                              by="mcp", wait=True, force_check=True)
            return [{k: j[k] for k in ("name", "host", "ok", "after", "results", "log")} for j in jl] or "업데이트할 앱이 없습니다"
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
# 웹에서 설정 고치기 (.env 읽고 쓰기 · 검사 · 확인)
#  - 주석·순서는 그대로 두고 바뀐 줄만 고친다 (새 키는 끝에). 쓰기 전에 검사하고, 쓰기는 임시 파일 → fsync → .env.bak → 바꿔 끼우기
#  - 실제 환경 변수(YAU_*)로 정해진 값은 .env보다 먼저라 웹에서 바꿀 수 없다 (잠김)
# ---------------------------------------------------------------------------
KEY_RE = re.compile(r"^YAU_[A-Za-z0-9_]+$")
USER_RE = re.compile(r"^[A-Za-z0-9_.@-]{1,64}$")
SECRET_KEYS = {"YAU_PASSWORD", "YAU_PASSWORD_HASH", "YAU_SESSION_SECRET", "YAU_MCP_TOKEN", "YAU_GITHUB_TOKEN",
               "YAU_NOTIFY_DISCORD_WEBHOOK", "YAU_NOTIFY_TELEGRAM_TOKEN"}
RESTART_KEYS = ("YAU_BIND", "YAU_PORT")
ENV_LOCK = threading.RLock()


def _f(k, label, kind="text", help="", **kw):
    return {"k": k, "label": label, "kind": kind, "help": help, **kw}


GENERAL_SCHEMA = [
    {"title": "화면", "fields": [
        _f("YAU_TITLE", "제목", ph="YM HUB"),
        _f("YAU_SUBTITLE", "부제", ph="서버 앱 버전 확인 · Git / Docker 원클릭 업데이트")]},
    {"title": "웹 서버", "note": "여는 주소·포트는 다시 시작해야 바뀝니다 (sudo systemctl restart ym-auto-updater)", "fields": [
        _f("YAU_BIND", "여는 주소", help="127.0.0.1 = 이 서버 안에서만 (nginx 등을 앞에 두기) · 0.0.0.0 = 바깥에서도", ph="127.0.0.1", restart=True),
        _f("YAU_PORT", "포트", "int", ph="8790", restart=True, min=1, max=65535),
        _f("YAU_TRUSTED_PROXIES", "믿는 프록시", help="이 주소(쉼표, CIDR 가능)에서 온 X-Forwarded-For 로 손님 IP를 가려 로그인 실패를 셉니다",
           ph="127.0.0.1,::1")]},
    {"title": "확인 · 기록", "fields": [
        _f("YAU_CACHE_SEC", "원격 버전 캐시 (초)", "int", ph="180", min=0),
        _f("YAU_STATUS_CACHE_SEC", "화면에 보일 서버 상태 캐시 (초)", "int", ph="35", min=0),
        _f("YAU_LOG_DIR", "기록 폴더", help=".env 기준 상대 경로 또는 절대 경로", ph="logs"),
        _f("YAU_PYTHON", "크론 줄에 쓸 파이썬", help="비우면 지금 실행한 파이썬", ph=sys.executable or "python3")]},
    {"title": "자동 수집 (서버의 GitHub 저장소 · 북오아시스 플러그인)", "fields": [
        _f("YAU_SCAN_MATCH", "원격 주소 정규식", "regex", help="SCAN 폴더에서 찾은 git 저장소 중 원격 주소가 이것에 맞는 것만", ph=r"github\.com"),
        _f("YAU_SCAN_EXCLUDE", "제외 경로 정규식", "regex", ph=r"/(node_modules|\.cache|site-packages|\.venv|venv|\.local|\.cargo|go/pkg)/"),
        _f("YAU_SCAN_DEPTH", "찾을 깊이", "int", ph="4", min=1, max=10),
        _f("YAU_SCAN_SEC", "다시 찾는 간격 (초)", "int", ph="600", min=0),
        _f("YAU_VERSION_FILES", "버전 파일 후보", help="쉼표로 구분, {name} = 저장소 이름",
           ph="VERSION,version.txt,{name}/__init__.py,package.json,pyproject.toml ..."),
        _f("YAU_GITHUB_TOKEN", "GitHub 토큰", "secret", help="비공개 저장소의 VERSION·zip 을 받을 때 (contents:read 만)"),
        _f("YAU_BO_OWNER", "북오아시스 플러그인 기본 계정", help="plugin_board 설치 기록에 없는 플러그인은 이 계정의 같은 이름 저장소로 봄"),
        _f("YAU_BO_VERSION_URL", "플러그인 VERSION 주소", ph="https://raw.githubusercontent.com/{repo}/HEAD/VERSION"),
        _f("YAU_BO_ZIP_URL", "플러그인 zip 주소", help="비우면 GitHub 기본 (codeload)")]},
    {"title": "알림", "fields": [
        _f("YAU_NOTIFY_DISCORD_WEBHOOK", "디스코드 웹훅 주소", "secret"),
        _f("YAU_NOTIFY_TELEGRAM_TOKEN", "텔레그램 봇 토큰", "secret"),
        _f("YAU_NOTIFY_TELEGRAM_CHAT", "텔레그램 채팅 ID")]},
    {"title": "MCP (AI 클라이언트)", "fields": [
        _f("YAU_MCP_TOKEN", "HTTP /mcp 토큰", "secret", gen=True, help="Authorization: Bearer <토큰> - 비우면 웹 아이디·비밀번호(Basic)로"),
        _f("YAU_MCP_ALLOW_UPDATE", "바꾸는 도구 허용", "bool", help="켜면 MCP에서 update_app · update_group · cron_install 을 쓸 수 있음", ph="0")]},
]
HOST_SCHEMA = [
    _f("NAME", "화면 이름"),
    _f("ADDR", "IP", help="표시·구분용 (앱의 서버 칸에 IP를 써도 됨)"),
    _f("SSH", "ssh 접속", help="user@ip - 비우거나 local 이면 이 서버에서 바로 실행 (비밀번호 없이 키로 들어갈 수 있어야 함)"),
    _f("SSH_PORT", "ssh 포트", "int", ph="22", min=1, max=65535),
    _f("SSH_KEY", "개인 키 경로", help="비우면 ~/.ssh 기본"),
    _f("CRON", "자동 업데이트 시각", "cron", help="크론 5칸 (예: 17 4 * * *) - 이 서버 앱 중 자동(AUTO)인 것만. 비우면 자동 안 함"),
    _f("CRON_EXTRA", "그 서버 crontab에 넣을 줄", "lines", sep="||", help="한 줄에 하나 (크론 5칸 + 명령)"),
    _f("SCAN", "저장소 찾을 폴더", "lines", sep=",", help="한 줄에 하나 - 아래의 git 저장소를 스탠드얼론 앱으로 자동 등록"),
    _f("SCAN_AUTO", "찾은 앱도 자동 업데이트", "bool", ph="0"),
    _f("BO_PLUGINS", "BookOasis plugins 폴더", "lines", sep=",", help="호스트 경로 (metadata/ 의 부모) - 설치된 플러그인 자동 등록"),
]
ALL = ("git", "compose", "cmd", "boplugin")
APP_SCHEMA = [
    _f("NAME", "화면 이름"),
    _f("TYPE", "종류", "select", options=[["git", "git (저장소)"], ["compose", "compose (도커)"], ["cmd", "cmd (직접 명령)"],
                                          ["boplugin", "boplugin (북오아시스 플러그인)"]], ph="git"),
    _f("HOST", "서버", "host", help="비우면 이 서버"),
    _f("GROUP", "그룹", "group", help="비우면 종류에 따라 (boplugin → 북오아시스 플러그인, 나머지 → 스탠드얼론)"),
    _f("DIR", "폴더", help="git 저장소 / compose 폴더 / plugins/metadata/<플러그인>", types=("git", "compose", "boplugin")),
    _f("URL", "열기 주소", help="카드의 [열기 ↗]"),
    _f("AUTO", "자동 업데이트", "bool", help="서버의 자동 업데이트 시각에 새 버전이면 업데이트", ph="0"),
    _f("SYSTEMD", "systemd 서비스", help="업데이트 뒤 재시작할 서비스 · auto (저장소 이름과 같은 서비스) · off - 비우면 그룹 설정"),
    _f("BRANCH", "브랜치", help="비우면 추적 브랜치", types=("git",)),
    _f("REMOTE", "원격 이름", ph="origin", types=("git",)),
    _f("VERSION_FILE", "버전 파일", help="저장소 안 경로 - 비우면 VERSION 등 자동, 없으면 커밋", types=("git",)),
    _f("VERSION_REGEX", "버전 정규식", "regex", help="그룹 1 = 버전", types=("git",)),
    _f("SERVICE", "compose 서비스", help="비우면 전체", types=("compose",)),
    _f("CONTAINER", "컨테이너", help="버전을 읽을 컨테이너 (비우면 서비스에서 찾음)", types=("compose",)),
    _f("VERSION_LABEL", "버전 라벨", ph="org.opencontainers.image.version", types=("compose",)),
    _f("CHECK_PULL", "docker pull 로 비교", "bool", ph="0", types=("compose",)),
    _f("VERSION_CMD", "현재 버전 명령", types=("compose", "cmd")),
    _f("REMOTE_VERSION_URL", "최신 버전 주소", types=("compose", "cmd")),
    _f("REMOTE_VERSION_REGEX", "최신 버전 정규식", "regex", help="그룹 1 = 버전", types=("compose", "cmd")),
    _f("REMOTE_VERSION_CMD", "최신 버전 명령", types=("cmd",)),
    _f("REPO", "GitHub 저장소", help="owner/이름", types=("git", "boplugin")),
    _f("UPDATE_CMD", "업데이트 명령", help="주면 기본 업데이트(git pull / compose pull+up) 대신 이 명령 (cmd 는 꼭)"),
    _f("PRE", "업데이트 전 명령", help="폴더 안에서"),
    _f("POST", "업데이트 뒤 명령", help="폴더 안에서"),
    _f("HEALTH_URL", "상태 확인 주소", help="업데이트 뒤 응답이 올 때까지 확인"),
    _f("TIMEOUT", "시간 제한 (초)", "int", ph="1800", min=10),
    _f("SKIP", "숨기기", "bool", help="자동으로 찾은 앱을 목록에서 숨김", ph="0", discovered_only=True),
]
GROUP_SCHEMA = [
    _f("NAME", "화면 이름"),
    _f("SYSTEMD", "systemd 기본", help="이 그룹 앱의 SYSTEMD 기본값 (auto / off / 서비스 이름)"),
    _f("POST", "마무리 명령", help="이 그룹 앱을 업데이트한 뒤 서버마다 한 번 (예: docker restart bookoasis)"),
    _f("AUTO", "찾은 앱 자동 업데이트 기본", "bool", ph="0"),
]
for _s in APP_SCHEMA:
    _s.setdefault("types", ALL)
APP_FIELDS = [x["k"] for x in APP_SCHEMA]
HOST_FIELDS = [x["k"] for x in HOST_SCHEMA]
GROUP_FIELDS = [x["k"] for x in GROUP_SCHEMA]
GENERAL_KEYS = [f["k"] for sec in GENERAL_SCHEMA for f in sec["fields"]]
_KIND = {**{f["k"]: f for sec in GENERAL_SCHEMA for f in sec["fields"]}}


def env_quote(v):
    """값 → .env 에 적을 글 (parse_env 로 다시 읽으면 같은 값)"""
    v = "" if v is None else str(v)
    if "\n" in v or "\r" in v:
        raise ValueError("값에 줄바꿈을 넣을 수 없습니다")
    if v == v.strip() and not re.search(r"\s#", v) and v[:1] not in ("'", '"'):
        return v
    if "'" not in v:
        return "'" + v + "'"
    if '"' not in v:
        return '"' + v + '"'
    raise ValueError("값에 ' 와 \" 를 함께 쓰면서 앞뒤 공백이나 ' #' 를 둘 수 없습니다")


def env_apply(text, changes):
    """changes {KEY: 값 또는 None(지우기)} 를 .env 글에 반영 - 주석·순서 그대로, 같은 키가 여러 줄이면 하나로, 새 키는 끝에"""
    for k in changes:
        if not KEY_RE.match(k):
            raise ValueError(f"설정 이름은 YAU_ 로 시작하는 영문·숫자·_ 만: {k}")
    out, seen = [], set()
    for raw in (text or "").splitlines():
        s_ = raw.strip()
        body = s_[7:].lstrip() if s_.startswith("export ") else s_
        key = body.split("=", 1)[0].strip() if ("=" in body and not s_.startswith("#")) else None
        if key in changes:
            if key not in seen and changes[key] is not None:
                out.append(f"{key}={env_quote(changes[key])}")
            seen.add(key)
            continue
        out.append(raw)
    new = [k for k, v in changes.items() if v is not None and k not in seen]
    if new:
        while out and not out[-1].strip():
            out.pop()
        out.append("")
        out += [f"{k}={env_quote(changes[k])}" for k in new]
    return "\n".join(out) + "\n" if out else ""


def read_env_text(path):
    try:
        with open(path, encoding="utf-8") as f:
            return f.read()
    except FileNotFoundError:
        return ""


def write_env_text(path, text):
    """임시 파일 → fsync → 지금 것을 .env.bak 으로 → 바꿔 끼우기 (권한 600)"""
    path = os.path.abspath(path)
    tmp = f"{path}.tmp.{os.getpid()}.{threading.get_ident()}"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(text)
            f.flush()
            os.fsync(f.fileno())
        if os.path.exists(path):
            st = os.stat(path)
            try:
                os.chown(tmp, st.st_uid, st.st_gid)
            except OSError:
                pass
            shutil.copyfile(path, path + ".bak")
            os.chmod(path + ".bak", 0o600)
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            os.remove(tmp)


def locked_keys():
    """실제 환경 변수로 정해져 있어 .env 를 고쳐도 안 바뀌는 키"""
    return sorted(k for k in os.environ if k.startswith("YAU_"))


CRON_RANGES = [(0, 59), (0, 23), (1, 31), (1, 12), (0, 7)]
CRON_NAMES = {3: "jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec", 4: "sun|mon|tue|wed|thu|fri|sat"}
CRON_MACROS = ("@reboot", "@yearly", "@annually", "@monthly", "@weekly", "@daily", "@midnight", "@hourly")


def cron_check(expr):
    """크론 시각 (5칸 또는 @daily 등) → 문제 설명 (괜찮으면 "")"""
    parts = (expr or "").split()
    if len(parts) == 1 and parts[0].startswith("@"):
        return "" if parts[0] in CRON_MACROS else f"모르는 크론 단축어: {parts[0]}"
    if len(parts) != 5:
        return f"크론 시각은 5칸이어야 합니다 (분 시 일 월 요일): {expr!r}"
    for i, (part, (lo, hi)) in enumerate(zip(parts, CRON_RANGES)):
        names = CRON_NAMES.get(i)
        for item in part.split(","):
            base, _, step = item.partition("/")
            if step and not step.isdigit():
                return f"{i + 1}번째 칸 간격이 숫자가 아닙니다: {item}"
            if base == "*":
                continue
            for v in base.split("-", 1):
                if v.isdigit():
                    if not lo <= int(v) <= hi:
                        return f"{i + 1}번째 칸은 {lo}~{hi}: {item}"
                elif not (names and re.fullmatch(names, v.lower())):
                    return f"{i + 1}번째 칸을 읽을 수 없습니다: {item}"
    return ""


def validate_env(env, env_path=""):
    """.env 내용 검사 → (오류, 주의) - 오류가 있으면 저장하지 않는다"""
    errs, warns = [], []
    g = lambda k: (env.get(k) or "").strip()
    for k, v in env.items():
        if not v:
            continue
        kind = _KIND.get(k, {}).get("kind")
        suffix = k.rsplit("_", 1)[-1]
        if kind == "int" or re.match(r"^YAU_(HOST_.+_SSH_PORT|APP_.+_TIMEOUT)$", k):
            if not re.fullmatch(r"\d+", v.strip()):
                errs.append(f"{k}: 숫자여야 합니다 ({v})")
                continue
            f = _KIND.get(k) or {}
            n = int(v)
            if (f.get("min") is not None and n < f["min"]) or (f.get("max") is not None and n > f["max"]) \
                    or (k.endswith("_SSH_PORT") and not 1 <= n <= 65535):
                errs.append(f"{k}: 범위를 벗어났습니다 ({v})")
        if kind == "regex" or re.match(r"^YAU_APP_.+_(VERSION_REGEX|REMOTE_VERSION_REGEX)$", k):
            try:
                re.compile(v)
            except re.error as e:
                errs.append(f"{k}: 정규식 오류 - {e}")
        if re.match(r"^YAU_HOST_.+_CRON$", k):
            why = cron_check(v)
            if why:
                errs.append(f"{k}: {why}")
        if re.match(r"^YAU_HOST_.+_CRON_EXTRA$", k):
            for line in [x.strip() for x in v.split("||") if x.strip()]:
                p = line.split()
                head = " ".join(p[:1] if p and p[0].startswith("@") else p[:5])
                if (p and p[0].startswith("@") and len(p) < 2) or (not p[0].startswith("@") and len(p) < 6):
                    errs.append(f"{k}: 시각 다음에 명령이 있어야 합니다: {line}")
                elif cron_check(head):
                    errs.append(f"{k}: {cron_check(head)}")
        if suffix in ("SSH",) and k.startswith("YAU_HOST_") and v.lower() != "local" and re.search(r"\s", v):
            errs.append(f"{k}: user@ip 모양이어야 합니다 ({v})")
    if g("YAU_USER") and not USER_RE.match(g("YAU_USER")):
        errs.append("YAU_USER: 아이디는 영문·숫자·_.@- 만 (64자까지)")
    for part in _ids(g("YAU_TRUSTED_PROXIES")):
        try:
            ipaddress.ip_network(part, strict=False)
        except ValueError:
            errs.append(f"YAU_TRUSTED_PROXIES: IP나 CIDR이 아닙니다 ({part})")
    if not errs:
        try:
            cfg = Config(env, env_path)
        except (ValueError, KeyError) as e:
            errs.append(str(e).strip("'\""))
            cfg = None
        if cfg:
            hosts = set(cfg.hosts)
            for k in env:
                m = re.match(r"^YAU_HOST_(.+)_(%s)$" % "|".join(sorted(HOST_FIELDS, key=len, reverse=True)), k)
                if m and m.group(1) not in hosts:
                    warns.append(f"{k}: YAU_HOSTS 에 없는 서버 {m.group(1)} 의 설정이라 쓰이지 않습니다")
            for h in cfg.hosts.values():
                if h.key and not h.remote and not os.path.exists(h.key):
                    warns.append(f"서버 {h.id}: 개인 키 {h.key} 가 없습니다")
            for a in cfg.static_apps.values():
                if a.dir and not a.dir.startswith("/"):
                    warns.append(f"앱 {a.id}: 폴더는 절대 경로로 적어 주세요 ({a.dir})")
            if not cfg.hosts and not cfg.static_apps:
                warns.append("서버도 앱도 없습니다 - [서버] 또는 [앱]에서 더해 주세요")
            if cfg.bind not in ("127.0.0.1", "localhost", "::1") and not cfg.has_login and not cfg.allow_noauth:
                errs.append("바깥(YAU_BIND)에 열려면 로그인 비밀번호가 있어야 합니다")
    return errs, warns


def config_summary(cfg):
    return {"hosts": len(cfg.hosts), "apps": len(cfg.static_apps), "groups": len(cfg.groups),
            "scan_hosts": sum(1 for h in cfg.hosts.values() if h.scan or h.bo_plugins)}


def save_env_changes(jobs, changes=None, raw=None, dry=False, check=True):
    """.env 에 바뀐 값을 쓰고 설정을 다시 읽는다 (dry=True면 검사만). → {ok, errors, warnings, ...}"""
    cfg = jobs.cfg
    path = cfg.env_path
    if not path:
        raise ValueError(".env 경로를 모릅니다 (--env)")
    with ENV_LOCK:
        old_text = read_env_text(path)
        new_text = raw if raw is not None else env_apply(old_text, changes or {})
        if raw is not None:
            new_text = new_text.replace("\r\n", "\n")
            if new_text and not new_text.endswith("\n"):
                new_text += "\n"
        file_env, old_env = parse_env(new_text), parse_env(old_text)
        env = {**file_env, **{k: v for k, v in os.environ.items() if k.startswith("YAU_")}}
        touched = set(changes or {}) if raw is None else {k for k in set(file_env) | set(old_env) if file_env.get(k) != old_env.get(k)}
        locked = sorted(set(locked_keys()) & touched)
        errs, warns = validate_env(env, path) if check else ([], [])
        if locked:
            errs.insert(0, "실제 환경 변수로 정해져 있어 .env 로는 바꿀 수 없습니다: " + ", ".join(locked))
        res = {"ok": not errs, "errors": errs, "warnings": warns, "changed": sorted(touched),
               "restart": [k for k in RESTART_KEYS if k in touched]}
        if errs or dry:
            if not errs:
                res["summary"] = config_summary(Config(env, path))
            res["saved"] = False
            return res
        if new_text == old_text:
            res["saved"] = False
            return res
        write_env_text(path, new_text)
        try:
            new_cfg = Config(env, path)
        except (ValueError, KeyError):
            if check:
                raise
            new_cfg = None   # (검사 없이 쓴 로그인 정보: 나머지 설정에 오류가 있으면 지금 것에 그 값만)
        if new_cfg is None:
            for k, attr in (("YAU_USER", "user"), ("YAU_PASSWORD", "password"), ("YAU_PASSWORD_HASH", "password_hash"),
                            ("YAU_SESSION_SECRET", "session_secret")):
                setattr(cfg, attr, (env.get(k) or ("admin" if k == "YAU_USER" else "")).strip())
            cfg.env = env
        else:
            jobs.cfg = new_cfg
            with CACHE.lock:
                CACHE.data.clear()
        res.update(saved=True, summary=config_summary(jobs.cfg))
        return res


def _vals(values, fields, prefix):
    """화면에서 온 {FIELD: 값} → {YAU_..._FIELD: 값 또는 None(비우면 지우기)}"""
    out = {}
    for k, v in (values or {}).items():
        if k not in fields:
            raise ValueError(f"모르는 칸: {k}")
        v = "" if v is None else str(v).strip()
        out[prefix + k] = v if v != "" else None
    return out


def _list_set(env, key, item, add=True):
    cur = _ids(env.get(key, ""))
    if add and item not in cur:
        cur.append(item)
    if not add:
        cur = [x for x in cur if x != item]
    return {key: ",".join(cur) or None}


def config_changes(cfg, body):
    """화면의 저장 요청 → .env 바꿀 값들"""
    op = body.get("op")
    env = cfg.env
    if op == "general":
        vals = body.get("values") or {}
        bad = [k for k in vals if k not in GENERAL_KEYS]
        if bad:
            raise ValueError("모르는 설정: " + ", ".join(bad))
        return {k: (str(v).strip() or None) if v is not None else None for k, v in vals.items()}
    oid = str(body.get("id") or "").strip()
    if op in ("host", "host_delete", "app", "app_delete", "group", "group_delete") and not ID_RE.match(oid):
        raise ValueError("이름(id)은 영문·숫자·_ 만 씁니다")
    if op == "host":
        ch = _vals(body.get("values"), HOST_FIELDS, f"YAU_HOST_{oid}_")
        if oid not in cfg.hosts:
            ch.update(_list_set(env, "YAU_HOSTS", oid))
        return ch
    if op == "host_delete":
        users = [a.id for a in cfg.static_apps.values() if a.host.id == oid]
        if users:
            raise ValueError(f"이 서버를 쓰는 앱이 있습니다: {', '.join(users)} - 앱의 서버를 먼저 바꾸거나 지워 주세요")
        ch = {f"YAU_HOST_{oid}_{k}": None for k in HOST_FIELDS}
        ch.update(_list_set(env, "YAU_HOSTS", oid, add=False))
        return ch
    if op == "app":
        ch = _vals(body.get("values"), APP_FIELDS, f"YAU_APP_{oid}_")
        if not body.get("discovered") and oid not in _ids(env.get("YAU_APPS")):
            ch.update(_list_set(env, "YAU_APPS", oid))
        return ch
    if op == "app_delete":
        ch = {f"YAU_APP_{oid}_{k}": None for k in APP_FIELDS}
        if oid in _ids(env.get("YAU_APPS")):
            ch.update(_list_set(env, "YAU_APPS", oid, add=False))
        return ch
    if op == "group":
        ch = _vals(body.get("values"), GROUP_FIELDS, f"YAU_GROUP_{oid}_")
        if oid not in ("app", "boplugin") and oid not in _ids(env.get("YAU_GROUPS")):
            ch.update(_list_set(env, "YAU_GROUPS", oid))
        return ch
    if op == "group_delete":
        if oid in ("app", "boplugin"):
            raise ValueError("기본 그룹은 지울 수 없습니다 (설정만 비울 수 있음)")
        users = [a.id for a in cfg.apps.values() if a.group == oid]
        if users:
            raise ValueError(f"이 그룹을 쓰는 앱이 있습니다: {', '.join(users)}")
        ch = {f"YAU_GROUP_{oid}_{k}": None for k in GROUP_FIELDS}
        ch.update(_list_set(env, "YAU_GROUPS", oid, add=False))
        return ch
    raise ValueError(f"모르는 저장 종류: {op}")


def _pick(env, prefix, fields):
    out = {}
    for k in fields:
        v = env.get(prefix + k)
        if v is not None and v != "":
            out[k] = v
    return out


def config_view(cfg):
    """설정 화면에 보낼 값 (비밀 값은 '있음'만)"""
    env = cfg.env
    locked = set(locked_keys())
    general, secret_set = {}, []
    for k in GENERAL_KEYS:
        if k in SECRET_KEYS:
            if env.get(k):
                secret_set.append(k)
        else:
            general[k] = env.get(k, "")
    hosts = [{"id": h.id, "values": _pick(env, f"YAU_HOST_{h.id}_", HOST_FIELDS), "label": h.label()} for h in cfg.hosts.values()]
    try:
        cfg.discover()
    except Exception:   # noqa: BLE001 - 찾기 실패는 scan_errors 로
        pass
    apps, seen = [], set()
    for aid in _ids(env.get("YAU_APPS")):
        a = cfg.static_apps.get(aid)
        apps.append({"id": aid, "kind": "static", "values": _pick(env, f"YAU_APP_{aid}_", APP_FIELDS),
                     "label": a.name if a else aid, "host_label": a.host.label() if a else ""})
        seen.add(aid)
    for a in cfg.apps.values():
        if a.id in seen:
            continue
        seed = {k[len(f"YAU_APP_{a.id}_"):]: v for k, v in a.seed.items() if v}
        apps.append({"id": a.id, "kind": "discovered", "values": _pick(env, f"YAU_APP_{a.id}_", APP_FIELDS), "found": seed,
                     "label": a.name, "host_label": a.host.label()})
        seen.add(a.id)
    for aid, sd in cfg.skipped.items():
        if aid not in seen:
            apps.append({"id": aid, "kind": "discovered", "values": _pick(env, f"YAU_APP_{aid}_", APP_FIELDS), "label": aid,
                         "found": {k[len(f"YAU_APP_{aid}_"):]: v for k, v in sd.items() if v}, "host_label": sd.get(f"YAU_APP_{aid}_HOST", "")})
            seen.add(aid)
    field_re = re.compile(r"^YAU_APP_(.+?)_(%s)$" % "|".join(sorted(APP_FIELDS, key=len, reverse=True)))
    for k in env:   # 자동 수집에서 찾지 못한 앱에 남은 설정
        m = field_re.match(k)
        if m and m.group(1) not in seen:
            seen.add(m.group(1))
            apps.append({"id": m.group(1), "kind": "orphan", "values": _pick(env, f"YAU_APP_{m.group(1)}_", APP_FIELDS), "label": m.group(1)})
    groups = [{"id": g["id"], "builtin": g["id"] in ("app", "boplugin"), "values": _pick(env, f"YAU_GROUP_{g['id']}_", GROUP_FIELDS),
               "label": g["name"]} for g in cfg.groups.values()]
    path = os.path.abspath(cfg.env_path) if cfg.env_path else ""
    writable = bool(path) and (os.access(path, os.W_OK) if os.path.exists(path) else os.access(os.path.dirname(path), os.W_OK))
    return {"schema": {"general": GENERAL_SCHEMA, "host": HOST_SCHEMA, "app": APP_SCHEMA, "group": GROUP_SCHEMA},
            "general": general, "secret_set": secret_set, "hosts": hosts, "apps": apps, "groups": groups,
            "locked": sorted(locked), "env_path": path, "writable": writable, "scan_errors": cfg.scan_errors}


def draft_config(cfg, changes):
    env = dict(cfg.env)
    for k, v in changes.items():
        if v is None:
            env.pop(k, None)
        else:
            env[k] = v
    return Config(env, cfg.env_path)


def check_host_draft(cfg, body):
    """[접속 확인] - 저장 전 값으로 ssh 접속, 쓰는 도구(git·docker·crontab·systemctl), 폴더가 있는지"""
    oid = str(body.get("id") or "").strip()
    if not ID_RE.match(oid):
        raise ValueError("이름(id)은 영문·숫자·_ 만 씁니다")
    ch = _vals(body.get("values"), HOST_FIELDS, f"YAU_HOST_{oid}_")
    env = dict(cfg.env)
    for k, v in ch.items():
        if v is None:
            env.pop(k, None)
        else:
            env[k] = v
    errs = [e for e in validate_env({k: v for k, v in env.items() if k.startswith(f"YAU_HOST_{oid}_")})[0]]
    if errs:
        return {"ok": False, "errors": errs}
    h = Host(oid, env)
    dirs = h.scan + [d.rstrip("/") + "/metadata" for d in h.bo_plugins]
    script = ('echo "@@WHO@@"; echo "$(hostname) · $(id -un)"; echo "@@TOOLS@@"; '
              'for c in git docker crontab systemctl; do if command -v $c >/dev/null 2>&1; then echo "$c:ok"; else echo "$c:없음"; fi; done; '
              'echo "@@DIRS@@"; ' + "".join(f'if [ -d {_q(d)} ]; then echo {_q(d + ":ok")}; else echo {_q(d + ":없음")}; fi; ' for d in dirs))
    t0 = time.time()
    rc, out, err = run(h, script, timeout=25)
    sec = sections(out)
    res = {"ok": rc == 0 and "WHO" in sec, "target": h.ssh or "이 서버", "seconds": round(time.time() - t0, 1)}
    if not res["ok"]:
        res["errors"] = [(err or out).strip()[-800:] or f"종료 코드 {rc}"]
        return res
    res["who"] = sec.get("WHO", "")
    res["tools"] = dict(x.split(":", 1) for x in sec.get("TOOLS", "").splitlines() if ":" in x)
    res["dirs"] = dict(x.rsplit(":", 1) for x in sec.get("DIRS", "").splitlines() if ":" in x)
    res["warnings"] = [f"{d} 폴더가 없습니다" for d, v in res["dirs"].items() if v != "ok"]
    if h.cron:
        res["warnings"] += [] if res["tools"].get("crontab") == "ok" or not h.remote else ["그 서버에 crontab 이 없습니다"]
    return res


def check_app_draft(cfg, body):
    """[버전 확인] - 저장 전 값으로 앱을 만들어 현재·최신 버전을 바로 확인"""
    oid = str(body.get("id") or "").strip()
    if not ID_RE.match(oid):
        raise ValueError("이름(id)은 영문·숫자·_ 만 씁니다")
    ch = _vals(body.get("values"), APP_FIELDS, f"YAU_APP_{oid}_")
    try:
        draft = draft_config(cfg, ch)
        cur = cfg.apps.get(oid)
        if cur is not None and cur.seed:   # 자동으로 찾은 앱: 찾은 값 위에 덮어쓰기
            env = dict(cur.seed)
            env.update({k: v for k, v in draft.env.items() if k.startswith(f"YAU_APP_{oid}_")})
        else:
            env = draft.env
        app = draft._fill(App(oid, env, draft.hosts))
    except (ValueError, KeyError) as e:
        return {"ok": False, "errors": [str(e).strip("'\"")]}
    t0 = time.time()
    r = check_app(app, cfg=draft)
    return {"ok": bool(r.get("ok")), "result": {k: r.get(k) for k in ("state", "current", "latest", "current_patch", "latest_patch",
                                                                       "note", "error", "service", "service_state", "dirty")},
            "seconds": round(time.time() - t0, 1), "errors": [r["error"]] if r.get("error") else []}


# ---------------------------------------------------------------------------
# 로그인 (아이디·비밀번호 → 서명한 쿠키). 비밀번호는 PBKDF2 해시로 .env 의 YAU_PASSWORD_HASH 에
# ---------------------------------------------------------------------------
PBKDF2_ITER = 200_000
COOKIE = "yau_session"


def hash_password(pw, salt=None, it=PBKDF2_ITER):
    salt = salt or secrets.token_hex(16)
    dk = hashlib.pbkdf2_hmac("sha256", pw.encode("utf-8"), salt.encode(), it).hex()
    return f"pbkdf2_sha256${it}${salt}${dk}"


def check_password(cfg, user, pw):
    ok_user = hmac.compare_digest(str(user or ""), cfg.user)
    if cfg.password_hash:
        try:
            algo, it, salt, want = cfg.password_hash.split("$")
            got = hashlib.pbkdf2_hmac("sha256", str(pw or "").encode("utf-8"), salt.encode(), int(it)).hex()
            return ok_user and algo == "pbkdf2_sha256" and hmac.compare_digest(got, want)
        except ValueError:
            return False
    if cfg.password:
        return ok_user and hmac.compare_digest(str(pw or ""), cfg.password)
    return False


def _pw_gen(cfg, secret):
    """비밀번호(또는 아이디)를 바꾸면 이 값이 바뀌어 예전 로그인 쿠키가 모두 풀린다"""
    return hmac.new(secret.encode(), f"{cfg.user}|{cfg.password_hash or cfg.password}".encode(), hashlib.sha256).hexdigest()[:16]


def make_session(cfg, secret, days):
    payload = f"{cfg.user}|{int(time.time() + days * 86400)}|{_pw_gen(cfg, secret)}"
    sig = hmac.new(secret.encode(), payload.encode(), hashlib.sha256).hexdigest()
    return base64.urlsafe_b64encode(payload.encode()).decode().rstrip("=") + "." + sig


def read_session(cfg, secret, token):
    try:
        b64, sig = (token or "").split(".", 1)
        payload = base64.urlsafe_b64decode(b64 + "=" * (-len(b64) % 4)).decode()
        if not hmac.compare_digest(hmac.new(secret.encode(), payload.encode(), hashlib.sha256).hexdigest(), sig):
            return None
        user, exp, gen = payload.split("|")
        if int(exp) < time.time() or user != cfg.user or not hmac.compare_digest(gen, _pw_gen(cfg, secret)):
            return None
        return user
    except (ValueError, UnicodeDecodeError):
        return None


class Throttle:
    """로그인 실패를 IP(또는 계정)마다 센다 - 10분에 10번 넘으면 잠시 막음 (표는 크기 제한)"""
    LIMIT, WINDOW, MAX_KEYS = 10, 600, 5000

    def __init__(self):
        self.lock = threading.Lock()
        self.fails = {}

    def _prune(self, now):
        for k in [k for k, v in self.fails.items() if not v or v[-1] < now - self.WINDOW]:
            del self.fails[k]
        while len(self.fails) > self.MAX_KEYS:
            del self.fails[min(self.fails, key=lambda k: self.fails[k][-1])]

    def blocked(self, key):
        now = time.time()
        with self.lock:
            v = [t for t in self.fails.get(key, []) if t > now - self.WINDOW]
            return len(v) >= self.LIMIT

    def fail(self, key):
        now = time.time()
        with self.lock:
            v = [t for t in self.fails.get(key, []) if t > now - self.WINDOW] + [now]
            self.fails[key] = v[-self.LIMIT:]
            if len(self.fails) > self.MAX_KEYS:
                self._prune(now)

    def clear(self, key):
        with self.lock:
            self.fails.pop(key, None)


def client_ip(peer, forwarded, trusted):
    """믿는 프록시에서 온 요청이면 X-Forwarded-For 의 오른쪽부터 믿지 않는 첫 주소"""
    nets = []
    for part in _ids(trusted):
        try:
            nets.append(ipaddress.ip_network(part, strict=False))
        except ValueError:
            pass

    def inside(ip):
        try:
            a = ipaddress.ip_address(ip)
        except ValueError:
            return False
        if getattr(a, "ipv4_mapped", None):
            a = a.ipv4_mapped
        return any(a in n for n in nets)
    if not inside(peer) or not forwarded:
        return peer
    for ip in reversed([x.strip() for x in forwarded.split(",") if x.strip()]):
        try:
            ipaddress.ip_address(ip)
        except ValueError:
            return peer
        if not inside(ip):
            return ip
    return peer


def session_secret(jobs):
    """로그인 쿠키 서명 키 - 없으면 만들어 .env 에 (못 쓰면 이번 실행 동안만)"""
    cfg = jobs.cfg
    if cfg.session_secret:
        return cfg.session_secret
    with ENV_LOCK:
        if jobs.cfg.session_secret:
            return jobs.cfg.session_secret
        sec = secrets.token_urlsafe(32)
        try:
            save_env_changes(jobs, {"YAU_SESSION_SECRET": sec}, check=False)
        except (OSError, ValueError):
            pass
        jobs.cfg.session_secret = sec
        return sec


# ---------------------------------------------------------------------------
# 웹 (화면 + JSON API + /mcp) - 모든 화면·API는 로그인해야 (healthz, 로그인 화면과 그 정적 파일만 빼고)
# ---------------------------------------------------------------------------
WEB_DIR = os.path.join(HERE, "web")
STATIC = {"theme.css": "text/css", "style.css": "text/css", "app.js": "text/javascript", "login.js": "text/javascript"}


def _web_file(name):
    with open(os.path.join(WEB_DIR, name), "rb") as f:
        return f.read()


def make_handler(cfg, jobs):
    """cfg 는 시작할 때 값 - 웹에서 설정을 고치면 jobs.cfg 가 새 값으로 바뀌고, 요청마다 jobs.cfg 를 쓴다"""
    jobs.cfg = cfg
    throttle = Throttle()

    class H(BaseHTTPRequestHandler):
        server_version = f"ym_auto_updater/{__version__}"
        timeout = 30   # 느린 손님이 연결을 붙잡고 있지 못하게

        def log_message(self, fmt, *a):   # 조용히
            pass

        @property
        def cfg(self):
            return jobs.cfg

        def _send(self, code, body, ctype="application/json; charset=utf-8", extra=None):
            data = body if isinstance(body, bytes) else (body if isinstance(body, str) else json.dumps(body, ensure_ascii=False, default=str)).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("X-Frame-Options", "DENY")
            self.send_header("Referrer-Policy", "same-origin")
            for k, v in (extra or {}).items():
                if isinstance(v, list):
                    for x in v:
                        self.send_header(k, x)
                else:
                    self.send_header(k, v)
            self.end_headers()
            self.wfile.write(data)

        def _redirect(self, to):
            self._send(302, b"", "text/plain", {"Location": to})

        # ── 로그인 ──
        def _ip(self):
            return client_ip(self.client_address[0], self.headers.get("X-Forwarded-For", ""), self.cfg.trusted_proxies)

        def _cookie(self):
            for part in (self.headers.get("Cookie") or "").split(";"):
                k, _, v = part.strip().partition("=")
                if k == COOKIE:
                    return v
            return ""

        def _user(self):
            """로그인한 사용자 (쿠키, 또는 스크립트용 Basic) - 없으면 None"""
            c = self.cfg
            if not c.has_login:
                return None
            tok = self._cookie()
            if tok:
                u = read_session(c, session_secret(jobs), tok)
                if u:
                    return u
            h = self.headers.get("Authorization", "")
            if h.startswith("Basic "):
                ip = self._ip()
                if throttle.blocked(ip):
                    return None
                try:
                    u, _, p = base64.b64decode(h[6:]).decode("utf-8").partition(":")
                except Exception:   # noqa: BLE001
                    u, p = "", ""
                if check_password(c, u, p):
                    return u
                throttle.fail(ip)
            return None

        def _need_login(self, page=False):
            if page:
                self._redirect("login")
            else:
                self._send(401, {"error": "로그인이 필요합니다"})

        def _set_cookie(self, value, days):
            secure = "; Secure" if (self.headers.get("X-Forwarded-Proto", "").lower() == "https") else ""
            age = f"; Max-Age={int(days * 86400)}" if days else ""
            return {"Set-Cookie": f"{COOKIE}={value}; Path=/; HttpOnly; SameSite=Lax{age}{secure}"}

        def _mcp_auth(self):
            tok = self.cfg.mcp_token
            h = self.headers.get("Authorization", "")
            if tok and h.startswith("Bearer ") and hmac.compare_digest(h[7:].strip(), tok):
                return True
            if not tok and self._user():
                return True
            self._send(401, {"error": "Bearer 토큰(YAU_MCP_TOKEN) 또는 웹 아이디·비밀번호(Basic)가 필요합니다"})
            return False

        def _body(self):
            n = int(self.headers.get("Content-Length") or 0)
            if n < 0 or n > 1_000_000:
                raise ValueError("너무 큽니다")
            raw = self.rfile.read(n) if n else b""
            data = json.loads(raw.decode("utf-8") or "{}")
            if not isinstance(data, (dict, list)):
                raise ValueError("JSON 객체가 아닙니다")
            return data

        def do_GET(self):
            path = self.path.split("?", 1)[0]
            qs = self.path.split("?", 1)[1] if "?" in self.path else ""
            c = self.cfg
            if path == "/healthz":
                return self._send(200, {"ok": True, "version": __version__})
            if path.startswith("/static/") and path[8:] in STATIC:
                return self._send(200, _web_file(path[8:]), STATIC[path[8:]] + "; charset=utf-8", {"Cache-Control": "no-cache"})
            if path in ("/login", "/login.html"):
                if self._user():
                    return self._redirect("./")
                return self._send(200, _web_file("login.html"), "text/html; charset=utf-8")
            if path == "/api/auth/state":
                return self._send(200, {"setup": not c.has_login, "user": self._user(), "title": c.title})
            if path in ("/", "/index.html"):
                if not self._user():
                    return self._need_login(page=True)
                return self._send(200, _web_file("index.html").replace(b"__TITLE__", _html(c.title).encode()), "text/html; charset=utf-8")
            user = self._user()
            if not user:
                return self._need_login()
            if path == "/api/info":
                return self._send(200, {"version": __version__, "title": c.title, "subtitle": c.subtitle, "user": user,
                                        "env_path": os.path.abspath(c.env_path) if c.env_path else ""})
            if path == "/api/apps":
                force = "force=1" in qs
                rows = status_all(c, force=force)
                return self._send(200, {"apps": rows, "now": time.time(), "cache_sec": c.cache_sec,
                                        "status_cache_sec": c.status_cache_sec, "running": list(jobs.running),
                                        "groups": [{"id": g["id"], "name": g["name"], "post": bool(g["post"])} for g in c.groups.values()],
                                        "scan_errors": c.scan_errors})
            if path == "/api/jobs":
                return self._send(200, {"jobs": jobs.list()})
            if path == "/api/cron":
                return self._send(200, {"hosts": [h.as_dict() for h in c.hosts.values()], "plan": cron_status(c)})
            if path == "/api/config":
                return self._send(200, config_view(c))
            if path == "/api/config/raw":
                return self._send(200, {"text": read_env_text(c.env_path) if c.env_path else "", "env_path": os.path.abspath(c.env_path or ""),
                                        "locked": locked_keys()})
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
                outs = [r for r in (mcp_handle(self.cfg, jobs, m) for m in (msg if isinstance(msg, list) else [msg])) if r is not None]
                if not outs:
                    return self._send(202, b"", "text/plain")
                return self._send(200, outs if isinstance(msg, list) else outs[0])
            if self.headers.get("X-YAU") != "1":   # 다른 사이트의 폼 전송 막기 (화면의 fetch만 붙인다)
                return self._send(403, {"error": "잘못된 요청"})
            try:
                body = self._body()
                if not isinstance(body, dict):
                    raise ValueError("JSON 객체가 아닙니다")
                if path.startswith("/api/auth/"):
                    return self._auth_api(path, body)
                if not self._user():
                    return self._need_login()
                return self._api(path, body)
            except (KeyError, ValueError) as e:
                return self._send(400, {"ok": False, "error": str(e).strip("'\"")})
            except Exception as e:   # noqa: BLE001
                return self._send(500, {"ok": False, "error": f"{type(e).__name__}: {e}"})

        def _auth_api(self, path, body):
            c = self.cfg
            ip = self._ip()
            if path == "/api/auth/logout":
                return self._send(200, {"ok": True}, extra={"Set-Cookie": f"{COOKIE}=; Path=/; Max-Age=0; HttpOnly; SameSite=Lax"})
            if path == "/api/auth/setup":
                if c.has_login:
                    return self._send(403, {"ok": False, "error": "이미 계정이 있습니다"})
                user, pw = str(body.get("username") or "").strip(), str(body.get("password") or "")
                if not USER_RE.match(user):
                    raise ValueError("아이디는 영문·숫자·_.@- 만 (64자까지)")
                if len(pw) < 8:
                    raise ValueError("비밀번호는 8자 이상으로 정해 주세요")
                res = save_env_changes(jobs, {"YAU_USER": user, "YAU_PASSWORD_HASH": hash_password(pw), "YAU_PASSWORD": None}, check=False)
                if res.get("errors"):
                    raise ValueError(" / ".join(res["errors"]))
                c = self.cfg
                return self._send(200, {"ok": True}, extra=self._set_cookie(make_session(c, session_secret(jobs), 30), 30))
            if path == "/api/auth/login":
                if throttle.blocked(ip):
                    return self._send(429, {"ok": False, "error": "로그인 실패가 많습니다. 10분 뒤에 다시 해 주세요"})
                user, pw = str(body.get("username") or "").strip(), str(body.get("password") or "")
                if not c.has_login or not check_password(c, user, pw):
                    throttle.fail(ip)
                    time.sleep(0.3)
                    return self._send(401, {"ok": False, "error": "아이디 또는 비밀번호가 맞지 않습니다"})
                throttle.clear(ip)
                if c.password and not c.password_hash and "YAU_PASSWORD" not in os.environ:   # 예전 평문 비밀번호 → 해시로
                    try:
                        save_env_changes(jobs, {"YAU_PASSWORD_HASH": hash_password(pw), "YAU_PASSWORD": None}, check=False)
                    except (OSError, ValueError):
                        pass
                days = 30 if body.get("remember", True) else 0.5
                return self._send(200, {"ok": True}, extra=self._set_cookie(make_session(self.cfg, session_secret(jobs), days),
                                                                           days if body.get("remember", True) else 0))
            if path == "/api/auth/account":
                if not self._user():
                    return self._need_login()
                key = "pw:" + c.user
                if throttle.blocked(key):
                    return self._send(429, {"ok": False, "error": "비밀번호 확인 실패가 많습니다. 10분 뒤에 다시 해 주세요"})
                if not check_password(c, c.user, str(body.get("current") or "")):
                    throttle.fail(key)
                    raise ValueError("지금 비밀번호가 맞지 않습니다")
                throttle.clear(key)
                user = str(body.get("username") or c.user).strip()
                new = str(body.get("new") or "")
                if not USER_RE.match(user):
                    raise ValueError("아이디는 영문·숫자·_.@- 만 (64자까지)")
                if new and len(new) < 8:
                    raise ValueError("새 비밀번호는 8자 이상으로 정해 주세요")
                ch = {"YAU_USER": user}
                if new:
                    ch.update({"YAU_PASSWORD_HASH": hash_password(new), "YAU_PASSWORD": None})
                res = save_env_changes(jobs, ch, check=False)
                if res.get("errors"):
                    raise ValueError(" / ".join(res["errors"]))
                return self._send(200, {"ok": True}, extra=self._set_cookie(make_session(self.cfg, session_secret(jobs), 30), 30))
            return self._send(404, {"error": "없는 주소"})

        def _api(self, path, body):
            c = self.cfg
            if path == "/api/update":
                app = c.app(str(body.get("app", "")))
                job, new = jobs.start(app, by="web", force=bool(body.get("force")))
                return self._send(200, {"ok": True, "job": job["id"], "already": not new})
            if path == "/api/update_group":
                host = c.host(body["host"]).id if body.get("host") else None
                started = update_group(c, jobs, str(body.get("group", "")), host=host, by="web")
                return self._send(200, {"ok": True, "jobs": [j["id"] for j in started], "apps": sum(len(j["apps"]) for j in started)})
            if path == "/api/cron/install":
                host = c.host(body["host"]).id if body.get("host") else None
                return self._send(200, {"ok": True, "done": cron_apply(c, host=host, remove=bool(body.get("remove")))})
            if path == "/api/config/save":
                dry = bool(body.get("dry"))
                if body.get("op") == "raw":
                    res = save_env_changes(jobs, raw=str(body.get("text") or ""), dry=dry)
                else:
                    res = save_env_changes(jobs, config_changes(c, body), dry=dry)
                return self._send(200, res)
            if path == "/api/check/host":
                return self._send(200, check_host_draft(c, body))
            if path == "/api/check/app":
                return self._send(200, check_app_draft(c, body))
            if path == "/api/check/notify":
                res = notify(c, f"🔔 {c.title} 알림 시험 ({datetime.now():%Y-%m-%d %H:%M})", strict=True)
                if not res:
                    raise ValueError("알림이 설정되어 있지 않습니다 (디스코드 웹훅 또는 텔레그램 봇 토큰·채팅 ID를 저장해 주세요)")
                return self._send(200, {"ok": all(v == "보냄" for v in res.values()), "result": res})
            return self._send(404, {"error": "없는 주소"})

        def do_DELETE(self):   # MCP 세션 끝 (상태가 없어 할 일 없음)
            self._send(405 if self.path != "/mcp" else 200, b"", "text/plain")

    return H


def _html(s):
    return (s or "").replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;").replace('"', "&quot;")


# ---------------------------------------------------------------------------
# 명령줄
# ---------------------------------------------------------------------------
def _print_status(rows):
    for r in rows:
        mark = {"latest": "✓ 최신", "update": "↑ 업데이트 가능", "dirty": "! 로컬 수정", "error": "✗ 확인 실패"}[r["state"]]
        print(f"{r['id']:<24} {r.get('group', ''):<9} {r['host_label']:<26} {str(r.get('current') or '?'):<16} → {str(r.get('latest') or '?'):<16} {mark}"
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
    p = sub.add_parser("update-group", help="그룹(app / boplugin)에서 업데이트 가능한 앱 모두 (마무리 명령은 한 번)")
    p.add_argument("group")
    p.add_argument("--host")
    sub.add_parser("discover", help="서버에서 자동으로 찾은 저장소·플러그인 목록")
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
    if a.cmd == "update-group":
        jl = update_group(cfg, jobs, a.group, host=cfg.host(a.host).id if a.host else None, by="cli", wait=True, force_check=True)
        for j in jl:
            print("\n".join(j["log"]))
        if not jl:
            print("업데이트할 앱이 없습니다")
        return 0 if all(j["ok"] for j in jl) else 1
    if a.cmd == "discover":
        found = cfg.discover(force=True)
        for r in found:
            print(f"{r.get('id', '-'):<28} {cfg.groups.get(r['group'], {}).get('name', r['group']):<12} {r['host']:<10} {r['dir']:<48} "
                  f"{r['repo'] or '(원격 모름)'}" + ("  [SKIP]" if r.get("skipped") else ""))
        for k, v in cfg.scan_errors.items():
            print(f"! {k}: {v}", file=sys.stderr)
        print(f"{len(found)}개", file=sys.stderr)
        return 0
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
        if not cfg.has_login and cfg.bind not in ("127.0.0.1", "localhost", "::1") and not cfg.allow_noauth:
            print("계정(비밀번호) 없이 바깥(YAU_BIND)에 열 수 없습니다. 먼저 YAU_BIND=127.0.0.1 로 열어 브라우저에서 관리자 계정을 만들거나,\n"
                  "그래도 바깥에서 계정을 만들려면 YAU_ALLOW_NOAUTH=1 (처음 들어온 사람이 관리자가 됩니다)", file=sys.stderr)
            return 2
        os.makedirs(cfg.log_dir, exist_ok=True)
        srv = ThreadingHTTPServer((cfg.bind, cfg.port), make_handler(cfg, jobs))
        auto = sum(1 for h in cfg.hosts.values() if h.scan or h.bo_plugins)
        print(f"ym_auto_updater {__version__}: http://{cfg.bind}:{cfg.port}/  (직접 적은 앱 {len(cfg.static_apps)}개, 서버 {len(cfg.hosts)}개"
              + (f" 중 {auto}개는 자동 수집" if auto else "") + ", MCP: /mcp)")
        if not cfg.has_login:
            print("  아직 계정이 없습니다 - 브라우저로 들어가 관리자 아이디·비밀번호를 만들어 주세요")
        try:
            srv.serve_forever()
        except KeyboardInterrupt:
            pass
        return 0
    ap.print_help()
    return 0


if __name__ == "__main__":
    sys.exit(main())
