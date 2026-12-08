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
import io
import json
import os
import re
import shlex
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

__version__ = "1.2.0"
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
        self._scan_lock = threading.Lock()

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
                env = {pre + "TYPE": r["type"], pre + "GROUP": r["group"], pre + "HOST": r["host"], pre + "DIR": r["dir"],
                       pre + "NAME": r["name"], pre + "URL": r["web"], pre + "REPO": r["repo"], pre + "DISCOVERED": "1",
                       pre + "AUTO": "1" if (self.hosts[r["host"]].scan_auto or grp.get("auto")) else "0"}
                env.update({k: v for k, v in self.env.items() if k.startswith(pre)})   # .env 의 YAU_APP_<id>_* 로 덮어쓰기
                if _on(env.get(pre + "SKIP"), False):
                    r["skipped"] = True
                    continue
                try:
                    new[aid] = self._fill(App(aid, env, self.hosts))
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
                                        "status_cache_sec": cfg.status_cache_sec, "running": list(jobs.running),
                                        "groups": [{"id": g["id"], "name": g["name"], "post": bool(g["post"])} for g in cfg.groups.values()],
                                        "scan_errors": cfg.scan_errors})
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
                if path == "/api/update_group":
                    host = cfg.host(body["host"]).id if body.get("host") else None
                    started = update_group(cfg, jobs, str(body.get("group", "")), host=host, by="web")
                    return self._send(200, {"ok": True, "jobs": [j["id"] for j in started],
                                            "apps": sum(len(j["apps"]) for j in started)})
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
.hidden{display:none}
.filters{display:flex;gap:8px;flex-wrap:wrap;align-items:center;margin-bottom:14px}.chip{border:1px solid var(--line);background:var(--card2);color:var(--text);padding:6px 12px;border-radius:999px;cursor:pointer;font:inherit;font-size:13px}
.chip.on{border-color:var(--accent);background:rgba(59,130,246,.2)}.chip b{color:#fcd34d;margin-left:4px}
.filters input[type=search]{background:var(--card2);border:1px solid var(--line);color:var(--text);border-radius:8px;padding:7px 10px;font:inherit;font-size:13px;min-width:200px}
.filters label{font-size:13px;color:var(--muted);display:flex;align-items:center;gap:5px}
.sec{margin:0 0 26px}.sech{display:flex;align-items:center;justify-content:space-between;gap:10px;flex-wrap:wrap;margin:0 0 12px;padding-bottom:8px;border-bottom:1px solid var(--line)}
.sech h3{margin:0;font-size:19px}.sech h3 small{font-size:13px;color:var(--muted);font-weight:500;margin-left:6px}
.warn{background:rgba(245,158,11,.12);border:1px solid rgba(245,158,11,.35);color:#fcd34d;border-radius:10px;padding:8px 12px;font-size:13px;margin-bottom:12px}.muted{color:var(--muted)}code{font-size:12px}
@media(max-width:560px){.wrap{padding:16px 12px 40px}.grid{grid-template-columns:1fr}.card{padding:14px}.v{padding:10px 12px}.v b{font-size:15px}h1{font-size:24px}}
</style></head><body><div class="wrap">
<h1>__TITLE__</h1><p class="sub">__SUBTITLE__</p>
<div class="tabs"><button class="tab on" data-t="apps">업데이트 관리</button><button class="tab" data-t="cron">서버별 크론</button><button class="tab" data-t="jobs">실행 기록</button></div>
<div class="bar"><button class="btn" id="refresh">↻ 현재 탭 새로고침</button><span id="stat"></span></div>
<div id="v-apps"><div class="filters" id="filters"></div><div id="scanwarn"></div><div id="secs"></div></div>
<div id="v-cron" class="hidden"></div>
<div id="v-jobs" class="hidden"></div>
</div>
<script>
const $=s=>document.querySelector(s);let tab='apps',timer=null,running=[],APPS=[],GROUPS=[],F={g:'all',q:'',only:false};
const ORDER={update:0,dirty:1,error:2,latest:3};
const esc=s=>String(s==null?'':s).replace(/[&<>"]/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[c]));
const fmt=t=>t?new Date(t*1000).toLocaleTimeString('ko-KR',{hour12:false}):'';
async function api(p,body){const r=await fetch(p,body?{method:'POST',headers:{'Content-Type':'application/json','X-YAU':'1'},body:JSON.stringify(body)}:{});
  const d=await r.json().catch(()=>({}));if(!r.ok)throw new Error(d.error||r.status);return d}
const BADGE={latest:['b-latest','최신 버전'],update:['b-update','업데이트 가능'],error:['b-error','확인 실패'],dirty:['b-dirty','로컬 수정 있음'],run:['b-run','업데이트 중...']};
function card(a){const st=running.includes(a.id)?'run':a.state,[cls,txt]=BADGE[st]||BADGE.error;
  const patch=a.current_patch||a.latest_patch?`현재 패치 ${esc(a.current_patch||'?')} · 원격 패치 ${esc(a.latest_patch||'?')} · ${esc(a.host_label)}`:'';
  const note=a.ok?[a.type==='git'?`${esc(a.name)} · ${esc(a.note)}`:a.type==='boplugin'?esc(a.note):patch||esc(a.host_label),a.type!=='git'&&a.type!=='boplugin'?esc(a.note):'',
    a.dirty&&a.dirty.length?'로컬 수정: '+esc(a.dirty.join(', ')):'',
    a.service?`<span style="color:${a.service_state==='active'?'#86efac':'#fca5a5'}">⚙ systemd ${esc(a.service)}: ${esc(a.service_state||'?')}</span>`:''].filter(Boolean).join('<br>'):esc(a.error);
  const can=st==='update'||st==='dirty'||(a.ok&&a.type==='cmd'&&st!=='run'&&(!a.latest||a.latest==='?'));
  return `<div class="card"><div class="ch"><h2>${esc(a.name)}</h2><span class="badge ${cls}">${txt}</span></div>
  <div class="host">서버 · ${esc(a.host_label)}${a.dir?` · <code>${esc(a.dir)}</code>`:''}</div>
  <div class="vs"><div class="v"><small>현재 버전</small><b>${esc(a.current||'?')}</b></div><div class="v"><small>최신 버전 / 원격</small><b>${esc(a.latest||'?')}</b></div></div>
  <div class="note ${a.ok?'':'err'}">${note}</div>
  <div class="acts">${st==='run'?'<button class="btn" disabled>업데이트 중...</button>':can?`<button class="btn pri" data-up="${esc(a.id)}" data-force="${st==='dirty'?1:0}">${st==='dirty'?'강제 업데이트':'업데이트'}</button>`:`<button class="btn" disabled>${a.ok?'최신 버전입니다':'확인 실패'}</button>`}
  ${a.url?`<a class="btn" href="${esc(a.url)}" target="_blank" rel="noopener">${/github\.com/.test(a.url)?'GitHub':esc(a.name.split(' (')[0])+' 열기'} ↗</a>`:''}</div></div>`}
function render(){const q=F.q.toLowerCase(),cnt=g=>APPS.filter(a=>g==='all'||a.group===g),upd=l=>l.filter(a=>a.state==='update').length;
  $('#filters').innerHTML=[{id:'all',name:'전체'},...GROUPS].filter(g=>g.id==='all'||cnt(g.id).length).map(g=>{const l=cnt(g.id),u=upd(l);
    return `<button class="chip ${F.g===g.id?'on':''}" data-g="${esc(g.id)}">${esc(g.name)} ${l.length}${u?`<b>↑${u}</b>`:''}</button>`}).join('')
    +`<input type="search" id="q" placeholder="이름·경로·저장소 검색" value="${esc(F.q)}"><label><input type="checkbox" id="only" ${F.only?'checked':''}>업데이트 가능만</label>`;
  const secs=GROUPS.filter(g=>F.g==='all'||F.g===g.id).map(g=>{const all=APPS.filter(a=>a.group===g.id);if(!all.length)return'';
    const l=all.filter(a=>(!F.only||a.state==='update')&&(!q||[a.name,a.id,a.dir,a.repo,a.host_label].join(' ').toLowerCase().includes(q)))
      .sort((x,y)=>(ORDER[x.state]??9)-(ORDER[y.state]??9)||x.name.localeCompare(y.name));const u=upd(all);
    return `<div class="sec"><div class="sech"><h3>${esc(g.name)}<small>${all.length}개 · 업데이트 가능 ${u}</small></h3>
      ${u?`<button class="btn pri" data-upg="${esc(g.id)}" data-n="${u}" data-post="${g.post?1:0}">업데이트 가능 ${u}개 모두 업데이트</button>`:''}</div>
      <div class="grid">${l.map(card).join('')||'<p class="muted">조건에 맞는 앱이 없습니다.</p>'}</div></div>`}).join('');
  $('#secs').innerHTML=secs||'<p class="muted">.env의 YAU_APPS 또는 YAU_HOST_&lt;서버&gt;_SCAN / _BO_PLUGINS 를 적어 주세요.</p>';
  const qi=$('#q');qi.oninput=()=>{F.q=qi.value;const p=qi.selectionStart;render();const n=$('#q');n.focus();n.setSelectionRange(p,p)};
  $('#only').onchange=e=>{F.only=e.target.checked;render()}}
document.addEventListener('click',e=>{const c=e.target.closest('[data-g]');if(c){F.g=c.dataset.g;render()}});
document.addEventListener('click',async e=>{const b=e.target.closest('[data-upg]');if(!b)return;const g=b.dataset.upg,gn=(GROUPS.find(x=>x.id===g)||{}).name||g;
  if(!confirm(`${gn}에서 업데이트 가능한 ${b.dataset.n}개를 모두 업데이트할까요?`+(b.dataset.post==='1'?'\n(서버마다 차례로 업데이트한 뒤 마무리 명령을 한 번만 실행합니다)':'')))return;
  try{const d=await api('/api/update_group',{group:g});alert(d.apps?`${d.apps}개 업데이트를 시작했습니다 (실행 기록 탭에서 진행 확인)`:'업데이트할 앱이 없습니다');loadApps(false);poll()}
  catch(err){alert('실패: '+err.message)}});
async function loadApps(force){$('#stat').textContent='조회 중...';
  try{const d=await api('/api/apps'+(force?'?force=1':''));running=d.running||[];APPS=d.apps;GROUPS=d.groups||[];
    const se=Object.entries(d.scan_errors||{});$('#scanwarn').innerHTML=se.length?`<div class="warn">자동 수집 실패: ${se.map(([k,v])=>esc(k)+' - '+esc(v)).join('<br>')}</div>`:'';
    render();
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
        if not cfg.password and cfg.bind not in ("127.0.0.1", "localhost", "::1") and not cfg.allow_noauth:
            print("YAU_PASSWORD 없이 바깥(YAU_BIND)에 열 수 없습니다. 비밀번호를 정하거나 YAU_ALLOW_NOAUTH=1", file=sys.stderr)
            return 2
        os.makedirs(cfg.log_dir, exist_ok=True)
        srv = ThreadingHTTPServer((cfg.bind, cfg.port), make_handler(cfg, jobs))
        auto = sum(1 for h in cfg.hosts.values() if h.scan or h.bo_plugins)
        print(f"ym_auto_updater {__version__}: http://{cfg.bind}:{cfg.port}/  (직접 적은 앱 {len(cfg.static_apps)}개, 서버 {len(cfg.hosts)}개"
              + (f" 중 {auto}개는 자동 수집" if auto else "") + ", MCP: /mcp)")
        try:
            srv.serve_forever()
        except KeyboardInterrupt:
            pass
        return 0
    ap.print_help()
    return 0


if __name__ == "__main__":
    sys.exit(main())
