import base64
import io
import json
import os
import subprocess
import sys
import threading
import urllib.error
import urllib.request

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import ym_auto_updater as Y  # noqa: E402


def cfg_from(text, path=""):
    return Y.Config(Y.parse_env(text), path)


# ---------------------------------------------------------------- .env
def test_parse_env():
    env = Y.parse_env("""
# 주석
export A=1
B="hello # not comment"
C='x'
D=value # comment
E=
F=a=b
""")
    assert env == {"A": "1", "B": "hello # not comment", "C": "x", "D": "value", "E": "", "F": "a=b"}


def test_env_example_loads():
    here = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    cfg = Y.Config(Y.parse_env(open(os.path.join(here, "env.example"), encoding="utf-8").read()), os.path.join(here, ".env"))
    assert cfg.title == "YM HUB"
    assert set(cfg.hosts) == {"zelits1", "zelits3"}
    assert cfg.hosts["zelits1"].remote is False
    assert cfg.hosts["zelits3"].remote and len(cfg.hosts["zelits3"].cron_extra) == 2
    assert cfg.apps["ymplayer"].host.id == "zelits3"   # HOST 에 IP
    assert cfg.apps["ymplayer"].remote_version_regex == '__version__ = "([^"]+)"'


def test_config_errors():
    with pytest.raises(ValueError):
        cfg_from("YAU_APPS=a\nYAU_APP_a_TYPE=git")          # DIR 없음
    with pytest.raises(ValueError):
        cfg_from("YAU_APPS=a\nYAU_APP_a_TYPE=cmd")          # UPDATE_CMD 없음
    with pytest.raises(ValueError):
        cfg_from("YAU_APPS=a\nYAU_APP_a_DIR=/x\nYAU_APP_a_HOST=nope")
    with pytest.raises(ValueError):
        cfg_from("YAU_APPS=a-b")


# ---------------------------------------------------------------- 버전
@pytest.mark.parametrize("text,regex,want", [
    ("1.4.2\n", "", "1.4.2"),
    ('__version__ = "2.3.1"\n', "", "2.3.1"),
    ('{"name": "x", "version": "0.9.0"}', "", "0.9.0"),
    ('[project]\nversion = "3.0"\n', "", "3.0"),
    ("APP v7.1 build", r"v([\d.]+)", "7.1"),
    ("", "", ""),
])
def test_extract_version(text, regex, want):
    assert Y.extract_version(text, regex) == want


def test_vkey():
    assert Y.vkey("1.4.10") > Y.vkey("1.4.9")
    assert Y.vkey("v2.0") > Y.vkey("1.99")
    assert Y.vkey("0.3.0-beta.14") < Y.vkey("0.3.0")
    assert Y.vkey("0.3.0-beta.14") > Y.vkey("0.3.0-beta.2")


def test_sections():
    assert Y.sections("junk\n@@A@@\n1\n2\n@@B@@\n\n") == {"A": "1\n2", "B": ""}


# ---------------------------------------------------------------- 크론
def test_replace_and_read_block():
    base = "0 1 * * * keep\n"
    t = Y.replace_block(base, "auto", ["5 4 * * * run"])
    assert "0 1 * * * keep" in t and Y.read_block(t, "auto") == ["5 4 * * * run"]
    t2 = Y.replace_block(t, "auto", ["6 4 * * * run2"])
    assert t2.count("ym_auto_updater auto >>>") == 1 and Y.read_block(t2, "auto") == ["6 4 * * * run2"]
    t3 = Y.replace_block(t2, "auto", [])
    assert t3 == base and Y.read_block(t3, "auto") is None
    assert Y.replace_block("", "x", []) == ""


CRON_ENV = """
YAU_HOSTS=a,b
YAU_HOST_a_ADDR=10.0.0.1
YAU_HOST_a_CRON=1 2 * * *
YAU_HOST_a_CRON_EXTRA=0 0 * * * echo a
YAU_HOST_b_ADDR=10.0.0.2
YAU_HOST_b_SSH=u@10.0.0.2
YAU_HOST_b_CRON=3 4 * * *
YAU_HOST_b_CRON_EXTRA=0 1 * * * echo b1 || 0 2 * * * echo b2
"""


def test_cron_plan():
    cfg = cfg_from(CRON_ENV, "/srv/yau/.env")
    plan = {p["tag"]: p for p in Y.cron_plan(cfg)}
    auto = [x for x in plan["auto"]["lines"] if not x.startswith("#")]
    assert len(auto) == 2 and "auto --host a" in auto[0] and auto[0].startswith("1 2 * * * ")
    assert "--env /srv/yau/.env" in auto[0] and "auto --host b" in auto[1]
    assert plan["host:a"]["target"].id == "local"
    assert plan["host:b"]["target"].id == "b"
    assert plan["host:b"]["lines"][1:] == ["0 1 * * * echo b1", "0 2 * * * echo b2"]


def test_cron_apply(monkeypatch):
    cfg = cfg_from(CRON_ENV)
    tabs = {"local": "MAILTO=x\n", "b": ""}
    monkeypatch.setattr(Y, "crontab_get", lambda h: tabs[h.id if h.remote else "local"])
    monkeypatch.setattr(Y, "crontab_put", lambda h, t: tabs.__setitem__(h.id if h.remote else "local", t))
    Y.cron_apply(cfg)
    assert tabs["local"].startswith("MAILTO=x\n")
    assert Y.read_block(tabs["local"], "auto") and Y.read_block(tabs["local"], "host:a")
    assert Y.read_block(tabs["b"], "host:b")[1] == "0 1 * * * echo b1"
    st = {x["tag"]: x for x in Y.cron_status(cfg)}
    assert all(x["same"] for x in st.values())
    # b 서버만 지우기 - 다른 줄은 그대로
    Y.cron_apply(cfg, host="b", remove=True)
    assert Y.read_block(tabs["b"], "host:b") is None
    assert Y.read_block(tabs["local"], "host:a")


# ---------------------------------------------------------------- git (임시 저장소)
def sh(cwd, *cmd):
    subprocess.run(cmd, cwd=cwd, check=True, capture_output=True)


@pytest.fixture
def gitapp(tmp_path):
    up, work, other = tmp_path / "up.git", tmp_path / "work", tmp_path / "other"
    sh(tmp_path, "git", "init", "-q", "--bare", "-b", "main", str(up))
    sh(tmp_path, "git", "clone", "-q", str(up), str(other))
    for d in (other,):
        sh(d, "git", "config", "user.email", "t@t"); sh(d, "git", "config", "user.name", "t")
    (other / "VERSION").write_text("1.0.0\n")
    sh(other, "git", "add", "."); sh(other, "git", "commit", "-qm", "v1"); sh(other, "git", "push", "-q", "origin", "main")
    sh(tmp_path, "git", "clone", "-q", str(up), str(work))
    env = Y.parse_env(f"YAU_APPS=g\nYAU_APP_g_TYPE=git\nYAU_APP_g_DIR={work}\nYAU_APP_g_VERSION_FILE=VERSION\n"
                      f"YAU_APP_g_POST=echo restarted > restarted.txt\nYAU_LOG_DIR={tmp_path / 'logs'}\n")
    cfg = Y.Config(env, str(tmp_path / ".env"))
    return cfg, work, other


def test_git_check_and_update(gitapp):
    cfg, work, other = gitapp
    app = cfg.apps["g"]
    st = Y.check_app(app)
    assert st["ok"] and st["state"] == "latest" and st["current"] == "1.0.0"

    (other / "VERSION").write_text("1.1.0\n")
    sh(other, "git", "commit", "-qam", "v1.1"); sh(other, "git", "push", "-q", "origin", "main")
    st = Y.check_app(app)
    assert st["state"] == "update" and st["latest"] == "1.1.0" and st["behind"] == 1

    # 로컬 수정 → 멈춤
    (work / "VERSION").write_text("local\n")
    assert Y.check_app(app)["state"] == "dirty"
    jobs = Y.Jobs(cfg)
    job, _ = jobs.start(app, wait=True)
    assert job["ok"] is False and any("로컬 수정" in x for x in job["log"])

    sh(work, "git", "checkout", "--", "VERSION")
    job, _ = jobs.start(app, wait=True)
    assert job["ok"], job["log"]
    assert job["before"] == "1.0.0" and job["after"] == "1.1.0"
    assert (work / "restarted.txt").exists()
    assert Y.check_app(app)["state"] == "latest"
    assert os.path.exists(os.path.join(cfg.log_dir, "updates.log"))


def test_auto_update_only_auto(gitapp, monkeypatch):
    cfg, work, other = gitapp
    (other / "VERSION").write_text("2.0.0\n")
    sh(other, "git", "commit", "-qam", "v2"); sh(other, "git", "push", "-q", "origin", "main")
    jobs = Y.Jobs(cfg)
    assert Y.auto_update(cfg, jobs) == []                 # AUTO 꺼져 있음
    cfg.apps["g"].auto = True
    assert Y.auto_update(cfg, jobs, dry=True)[0]["would_update"]
    res = Y.auto_update(cfg, jobs)
    assert res[0]["ok"] and res[0]["after"] == "2.0.0"


def test_cmd_app(tmp_path):
    vf = tmp_path / "v"
    vf.write_text("1.0\n")
    cfg = cfg_from(f"YAU_APPS=c\nYAU_APP_c_TYPE=cmd\nYAU_APP_c_VERSION_CMD=cat {vf}\n"
                   f"YAU_APP_c_REMOTE_VERSION_CMD=echo 1.2\nYAU_APP_c_UPDATE_CMD=echo 1.2 > {vf}\n")
    st = Y.check_app(cfg.apps["c"])
    assert st["state"] == "update" and st["current"] == "1.0" and st["latest"] == "1.2"
    job, _ = Y.Jobs(cfg).start(cfg.apps["c"], wait=True)
    assert job["ok"] and job["after"] == "1.2"


def test_check_error_dir(tmp_path):
    cfg = cfg_from(f"YAU_APPS=g\nYAU_APP_g_DIR={tmp_path / 'nope'}")
    st = Y.check_app(cfg.apps["g"])
    assert st["state"] == "error" and not st["ok"]


def test_argv_ssh():
    h = Y.Host("x", {"YAU_HOST_x_SSH": "u@1.2.3.4", "YAU_HOST_x_SSH_PORT": "2222", "YAU_HOST_x_SSH_KEY": "/k"})
    argv = Y.argv_for(h, "echo 'hi'")
    assert argv[0] == "ssh" and "2222" in argv and "/k" in argv and argv[-2] == "u@1.2.3.4"
    assert argv[-1].startswith("bash -lc ")
    assert Y.argv_for(Y.LOCAL, "echo") == ["bash", "-lc", "echo"]


# ---------------------------------------------------------------- MCP
def test_mcp(monkeypatch):
    cfg = cfg_from("YAU_HOSTS=a\nYAU_HOST_a_ADDR=1.1.1.1")
    jobs = Y.Jobs(cfg)
    r = Y.mcp_handle(cfg, jobs, {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-06-18"}})
    assert r["result"]["serverInfo"]["name"] == "ym_auto_updater"
    assert Y.mcp_handle(cfg, jobs, {"jsonrpc": "2.0", "method": "notifications/initialized"}) is None
    names = [t["name"] for t in Y.mcp_handle(cfg, jobs, {"jsonrpc": "2.0", "id": 2, "method": "tools/list"})["result"]["tools"]]
    assert "list_apps" in names and "update_app" not in names
    r = Y.mcp_handle(cfg, jobs, {"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "update_app", "arguments": {"app": "x"}}})
    assert r["result"]["isError"] and "YAU_MCP_ALLOW_UPDATE" in r["result"]["content"][0]["text"]
    r = Y.mcp_handle(cfg, jobs, {"jsonrpc": "2.0", "id": 4, "method": "tools/call", "params": {"name": "list_hosts"}})
    assert json.loads(r["result"]["content"][0]["text"])[0]["addr"] == "1.1.1.1"
    assert Y.mcp_handle(cfg, jobs, {"jsonrpc": "2.0", "id": 5, "method": "nope"})["error"]["code"] == -32601

    cfg.mcp_allow_update = True
    names = [t["name"] for t in Y.mcp_tools(cfg)]
    assert "update_app" in names and "cron_install" in names


def test_mcp_stdio():
    cfg = cfg_from("")
    inp = io.StringIO('{"jsonrpc":"2.0","id":1,"method":"ping"}\nnot json\n{"jsonrpc":"2.0","method":"notifications/initialized"}\n')
    out = io.StringIO()
    Y.mcp_stdio(cfg, Y.Jobs(cfg), inp, out)
    lines = [json.loads(x) for x in out.getvalue().splitlines()]
    assert lines[0] == {"jsonrpc": "2.0", "id": 1, "result": {}}
    assert lines[1]["error"]["code"] == -32700 and len(lines) == 2


# ---------------------------------------------------------------- HTTP
@pytest.fixture
def server():
    cfg = cfg_from("YAU_PASSWORD=pw\nYAU_MCP_TOKEN=tok\nYAU_HOSTS=a\nYAU_HOST_a_ADDR=1.1.1.1")
    srv = Y.ThreadingHTTPServer(("127.0.0.1", 0), Y.make_handler(cfg, Y.Jobs(cfg)))
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{srv.server_address[1]}"
    srv.shutdown()


def req(url, data=None, headers=None, method=None):
    r = urllib.request.Request(url, data=json.dumps(data).encode() if data is not None else None, headers=headers or {}, method=method)
    try:
        with urllib.request.urlopen(r, timeout=10) as resp:
            return resp.status, resp.read().decode()
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode()


BASIC = {"Authorization": "Basic " + base64.b64encode(b"admin:pw").decode()}


def test_http(server):
    assert req(server + "/healthz")[0] == 200
    code, body = req(server + "/")            # 로그인 안 했으면 로그인 화면으로
    assert code == 200 and 'id="loginForm"' in body
    assert req(server + "/api/apps")[0] == 401
    code, body = req(server + "/", headers=BASIC)
    assert code == 200 and "YM HUB" in body and 'id="nav"' in body
    code, body = req(server + "/api/apps", headers=BASIC)
    assert code == 200 and json.loads(body)["apps"] == []
    # X-YAU 없으면 거부
    assert req(server + "/api/update", {"app": "x"}, {**BASIC, "Content-Type": "application/json"})[0] == 403
    code, body = req(server + "/api/update", {"app": "x"}, {**BASIC, "X-YAU": "1"})
    assert code == 400
    # MCP: 토큰
    ping = {"jsonrpc": "2.0", "id": 1, "method": "ping"}
    assert req(server + "/mcp", ping, BASIC)[0] == 401
    code, body = req(server + "/mcp", ping, {"Authorization": "Bearer tok"})
    assert code == 200 and json.loads(body)["result"] == {}
    assert req(server + "/mcp", {"jsonrpc": "2.0", "method": "notifications/initialized"}, {"Authorization": "Bearer tok"})[0] == 202


def test_serve_refuses_open_without_password(tmp_path, capsys):
    envp = tmp_path / ".env"
    envp.write_text("YAU_BIND=0.0.0.0\n")
    assert Y.main(["--env", str(envp), "serve"]) == 2


# ---------------------------------------------------------------- 자동 수집 · 북오아시스 플러그인 · 그룹
def test_extract_bo_version():
    assert Y.extract_version('{"plugin version": "2.56.0"}') == "2.56.0"
    assert Y.extract_version('"plugin version": "0.1.3"') == "0.1.3"
    assert Y.extract_version("name: x\nversion: 1.2.3\n") == "1.2.3"


def test_parse_remote():
    assert Y.parse_remote("https://tok@github.com/yume-script/tgup.git") == (
        "yume-script/tgup", "https://github.com/yume-script/tgup", "https://github.com/yume-script/tgup.git")
    assert Y.parse_remote("git@github.com:yume-script/ym_player.git")[:2] == ("yume-script/ym_player", "https://github.com/yume-script/ym_player")


def make_plugin_zip(path, version, extra=b"print('v2')\n"):
    import zipfile
    with zipfile.ZipFile(path, "w") as z:
        z.writestr("myplug-main/VERSION", '{"plugin version": "%s"}' % version)
        z.writestr("myplug-main/myplug.py", extra)
        z.writestr("myplug-main/tests/test_x.py", "x")
        z.writestr("myplug-main/.github/workflows/a.yml", "x")


@pytest.fixture
def world(tmp_path):
    """서버 하나: /srv 아래 git 저장소 둘 + BookOasis plugins (플러그인 둘, 하나는 github.txt 기록)"""
    srv, bo = tmp_path / "srv", tmp_path / "bo" / "plugins"
    remote = tmp_path / "remote"
    remote.mkdir()
    for name in ("alpha", "beta"):
        up = remote / f"{name}.git"
        sh(tmp_path, "git", "init", "-q", "--bare", "-b", "main", str(up))
        w = tmp_path / f"w_{name}"
        sh(tmp_path, "git", "clone", "-q", str(up), str(w))
        sh(w, "git", "config", "user.email", "t@t"); sh(w, "git", "config", "user.name", "t")
        (w / "VERSION").write_text("1.0.0\n")
        sh(w, "git", "add", "."); sh(w, "git", "commit", "-qm", "v1"); sh(w, "git", "push", "-q", "origin", "main")
        sh(tmp_path, "git", "clone", "-q", str(up), str(srv / name))
        sh(srv / name, "git", "remote", "set-url", "origin", f"https://github.com/yume-script/{name}.git")
        sh(srv / name, "git", "config", f"url.{up}.insteadOf", f"https://github.com/yume-script/{name}.git")
    (srv / "node_modules" / "junk").mkdir(parents=True)
    sh(srv / "node_modules" / "junk", "git", "init", "-q")
    meta = bo / "metadata"
    for name, ver in (("myplug", "1.0.0"), ("other", "3.0.0")):
        (meta / name).mkdir(parents=True)
        (meta / name / "VERSION").write_text('{"plugin version": "%s"}' % ver)
        (meta / name / f"{name}.py").write_text("print('v1')\n")
        (meta / name / "keep.json").write_text("{}")
    (meta / "__pycache__").mkdir()
    (bo / "data" / "plugin_board").mkdir(parents=True)
    (bo / "data" / "plugin_board" / "github.txt").write_text("myplug\thttps://github.com/yume-script/myplug\n")
    files = tmp_path / "files"
    files.mkdir()
    (files / "yume-script" / "myplug").mkdir(parents=True)
    (files / "yume-script" / "myplug" / "VERSION").write_text('{"plugin version": "1.2.0"}')
    make_plugin_zip(files / "myplug.zip", "1.2.0")
    marker = tmp_path / "restarts.txt"
    env = f"""
YAU_GROUP_boplugin_AUTO=0
YAU_HOSTS=h1
YAU_HOST_h1_ADDR=10.0.0.1
YAU_HOST_h1_SCAN={srv}
YAU_HOST_h1_BO_PLUGINS={bo}
YAU_BO_VERSION_URL=file://{files}/{{repo}}/VERSION
YAU_BO_ZIP_URL=file://{files}/{{name}}.zip
YAU_GROUP_boplugin_POST=echo restart >> {marker}
YAU_APP_beta_NAME=Beta App
YAU_APP_bo_other_SKIP=1
YAU_LOG_DIR={tmp_path / 'logs'}
"""
    cfg = Y.Config(Y.parse_env(env), str(tmp_path / ".env"))
    return cfg, tmp_path, marker


def test_discover(world):
    cfg, tmp, _ = world
    found = cfg.discover(force=True)
    assert not cfg.scan_errors
    ids = sorted(cfg.apps)
    assert ids == ["alpha", "beta", "bo_myplug"]          # node_modules 제외, bo_other SKIP
    a = cfg.apps["alpha"]
    assert a.type == "git" and a.group == "app" and a.repo == "yume-script/alpha" and a.url == "https://github.com/yume-script/alpha"
    assert cfg.apps["beta"].name == "Beta App"            # .env 로 덮어쓰기
    p = cfg.apps["bo_myplug"]
    assert p.type == "boplugin" and p.group == "boplugin" and p.repo == "yume-script/myplug"
    assert len(found) == 4 and cfg.app("bo_myplug") is p


def test_bo_check_and_batch_update(world):
    cfg, tmp, marker = world
    rows = {r["id"]: r for r in Y.status_all(cfg, force=True)}
    assert rows["alpha"]["state"] == "latest" and rows["alpha"]["current"] == "1.0.0"
    r = rows["bo_myplug"]
    assert r["state"] == "update" and r["current"] == "1.0.0" and r["latest"] == "1.2.0", r
    jobs = Y.Jobs(cfg)
    started = Y.update_group(cfg, jobs, "boplugin", wait=True)
    assert len(started) == 1
    job = started[0]
    assert job["ok"], job["log"]
    d = tmp / "bo" / "plugins" / "metadata" / "myplug"
    assert '"1.2.0"' in (d / "VERSION").read_text()
    assert (d / "myplug.py").read_text() == "print('v2')\n"
    assert (d / "keep.json").exists()                     # 원래 있던 파일은 남김
    assert not (d / "tests").exists() and not (d / ".github").exists()
    backups = list((tmp / "bo" / "plugins" / "data" / "ym_auto_updater" / "backup").glob("myplug-*.tar.gz"))
    assert len(backups) == 1
    assert marker.read_text().count("restart") == 1       # 마무리 명령은 한 번
    assert job["results"][0]["after"] == "1.2.0"
    assert Y.status_all(cfg, force=True) and Y.CACHE.get(cfg, cfg.apps["bo_myplug"], force=True)["state"] == "latest"


def test_single_bo_update_runs_group_post(world):
    cfg, tmp, marker = world
    cfg.discover(force=True)
    job, _ = Y.Jobs(cfg).start(cfg.apps["bo_myplug"], wait=True)
    assert job["ok"], job["log"]
    assert marker.read_text().count("restart") == 1


def test_bo_zip_rejects_non_plugin(tmp_path):
    import zipfile
    zp = io.BytesIO()
    with zipfile.ZipFile(zp, "w") as z:
        z.writestr("x-main/README.md", "hi")
    with pytest.raises(RuntimeError):
        Y.zip_to_tar(zp.getvalue(), "x")


def test_auto_update_batches(world):
    cfg, tmp, marker = world
    cfg.groups["boplugin"]["auto"] = True
    cfg.discover(force=True)
    assert cfg.apps["bo_myplug"].auto is True and cfg.apps["alpha"].auto is False
    res = Y.auto_update(cfg, Y.Jobs(cfg))
    assert res == [{"app": "bo_myplug", "ok": True, "before": "1.0.0", "after": "1.2.0"}]
    assert marker.read_text().count("restart") == 1


def test_mcp_list_apps_group(world):
    cfg, tmp, _ = world
    r = Y.mcp_call(cfg, Y.Jobs(cfg), "list_apps", {"group": "boplugin", "refresh": True})
    assert [x["id"] for x in r] == ["bo_myplug"] and r[0]["state"] == "update"


# ---------------------------------------------------------------- systemd (스탠드얼론) / docker (BookOasis)
@pytest.fixture
def fake_systemctl(tmp_path, monkeypatch):
    bin_ = tmp_path / "fakebin"
    bin_.mkdir()
    log = tmp_path / "systemctl.log"
    (bin_ / "systemctl").write_text(f"""#!/bin/bash
echo "$@" >> {log}
case "$1" in
  cat) [ "$2" = "alpha.service" ] || [ "$2" = "my-unit.service" ] ;;
  is-active) [ "$2" = "--quiet" ] && exit 0; echo active ;;
  restart) exit 0 ;;
esac
""")
    (bin_ / "systemctl").chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin_}:{os.environ['PATH']}")
    return log


def test_systemd_units():
    cfg = cfg_from("YAU_APPS=a,b,c,d\nYAU_APP_a_DIR=/opt/ym_bo_chat\nYAU_APP_b_DIR=/x\nYAU_APP_b_SYSTEMD=foo.service\n"
                   "YAU_APP_c_DIR=/x\nYAU_APP_c_SYSTEMD=off\nYAU_APP_d_TYPE=cmd\nYAU_APP_d_UPDATE_CMD=true\n")
    assert Y.systemd_units(cfg.apps["a"]) == ["ym_bo_chat", "ym-bo-chat", "a"]      # 그룹 app 기본 auto
    assert Y.systemd_units(cfg.apps["b"]) == ["foo"]
    assert Y.systemd_units(cfg.apps["c"]) == [] and Y.systemd_units(cfg.apps["d"]) == []


def test_git_update_restarts_systemd(world, fake_systemctl):
    cfg, tmp, marker = world
    cfg.discover(force=True)
    rows = {r["id"]: r for r in Y.status_all(cfg, force=True)}
    assert rows["alpha"]["service"] == "alpha" and rows["alpha"]["service_state"] == "active"
    assert "service" not in rows["beta"]                                            # 서비스 없음
    w = tmp / "w_alpha"
    (w / "VERSION").write_text("1.1.0\n")
    sh(w, "git", "commit", "-qam", "v1.1"); sh(w, "git", "push", "-q", "origin", "main")
    job, _ = Y.Jobs(cfg).start(cfg.apps["alpha"], wait=True)
    assert job["ok"], job["log"]
    assert "restart alpha" in fake_systemctl.read_text()
    assert not marker.exists()                                                       # 플러그인 그룹 마무리(docker)는 안 돎
    # 서비스가 없는 앱은 재시작 없이 성공
    w = tmp / "w_beta"
    (w / "VERSION").write_text("1.1.0\n")
    sh(w, "git", "commit", "-qam", "v1.1"); sh(w, "git", "push", "-q", "origin", "main")
    job, _ = Y.Jobs(cfg).start(cfg.apps["beta"], wait=True)
    assert job["ok"] and any("재시작하지 않습니다" in x for x in job["log"])


def test_explicit_unit_missing_fails(gitapp, fake_systemctl):
    cfg, work, other = gitapp
    app = cfg.apps["g"]
    app.systemd = "nope"
    (other / "VERSION").write_text("1.1.0\n")
    sh(other, "git", "commit", "-qam", "v"); sh(other, "git", "push", "-q", "origin", "main")
    job, _ = Y.Jobs(cfg).start(app, wait=True)
    assert job["ok"] is False and any("찾지 못했습니다" in x for x in job["log"])


def test_crontab_ignores_login_shell_noise(tmp_path, monkeypatch):
    """bash -l 이 .bash_profile 에서 찍는 글(인사말 등)이 crontab 으로 섞여 들어가 'bad minute' 로 거절되던 문제"""
    home, bin_, tab = tmp_path / "home", tmp_path / "bin", tmp_path / "tab"
    home.mkdir(); bin_.mkdir()
    (home / ".bash_profile").write_text(f'export PATH="{bin_}:$PATH"\necho "Welcome to plex01 - 마지막 로그인"\n')
    fake = bin_ / "crontab"
    fake.write_text(f'#!/bin/sh\nT="{tab}"\nif [ "$1" = "-l" ]; then [ -f "$T" ] && cat "$T" || {{ echo "no crontab for root" >&2; exit 1; }}; exit 0; fi\n'
                    'if [ "$1" = "-" ]; then cat > "$T.new"; if grep -v "^#" "$T.new" | grep -qv "^[0-9*@]"; then grep -v "^#" "$T.new" | grep -v "^$" | grep -qv "^[0-9*@]" '
                    '&& { echo "\\"-\\":1: bad minute" >&2; echo "errors in crontab file, can\'t install." >&2; exit 1; }; fi; mv "$T.new" "$T"; exit 0; fi\n')
    fake.chmod(0o755)
    monkeypatch.setenv("HOME", str(home))
    cfg = cfg_from("YAU_HOSTS=etc\nYAU_HOST_etc_ADDR=192.168.0.26\nYAU_HOST_etc_CRON=17 4 * * *\n"
                   "YAU_HOST_etc_CRON_EXTRA=0 5 * * 0 echo hi", str(tmp_path / ".env"))
    assert Y.crontab_get(Y.LOCAL) == ""                                  # 인사말은 빼고, crontab 이 없으면 빈 글
    done = Y.cron_apply(cfg)
    assert all(d["changed"] for d in done)
    text = tab.read_text()
    assert "Welcome" not in text and Y.read_block(text, "auto") and Y.read_block(text, "host:etc")[-1] == "0 5 * * 0 echo hi"
    assert Y.crontab_get(Y.LOCAL) == text
    mtime = tab.stat().st_mtime_ns
    done = Y.cron_apply(cfg)                                             # 같으면 다시 쓰지 않음
    assert not any(d["changed"] for d in done) and tab.stat().st_mtime_ns == mtime
    assert all(x["same"] for x in Y.cron_status(cfg))
    Y.cron_apply(cfg, remove=True)
    assert Y.read_block(tab.read_text(), "auto") is None
