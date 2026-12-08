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
    assert req(server + "/")[0] == 401
    code, body = req(server + "/", headers=BASIC)
    assert code == 200 and "YM HUB" in body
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
