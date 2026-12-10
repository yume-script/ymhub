"""웹에서 설정 고치기(.env 쓰기·검사·접속/버전 확인)와 로그인 화면"""
import http.client
import json
import os
import sys
import threading

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import ym_auto_updater as Y  # noqa: E402


# ---------------------------------------------------------------- .env 쓰기
def test_env_quote_roundtrip():
    for v in ["plain", "a b", "has # hash", 'say "hi"', "it's", " lead", "trail ", "'q", '"q', "x=y", "",
              'docker exec ym python -c "import x;print(x.__version__)"', '__version__ = "([^"]+)"']:
        line = "K=" + Y.env_quote(v)
        assert Y.parse_env(line)["K"] == v, (v, line)
    with pytest.raises(ValueError):
        Y.env_quote("a\nb")


def test_env_apply_keeps_comments_and_order():
    text = "# 머리 주석\nYAU_TITLE=Old\n\n# 서버\nexport YAU_HOSTS=a\nYAU_TITLE=dup\nYAU_X=1 # 끝 주석\n"
    out = Y.env_apply(text, {"YAU_TITLE": "New Title", "YAU_X": None, "YAU_NEW": "v # x"})
    assert out.startswith("# 머리 주석\nYAU_TITLE=New Title\n\n# 서버\nexport YAU_HOSTS=a\n")
    assert out.count("YAU_TITLE") == 1 and "YAU_X" not in out
    env = Y.parse_env(out)
    assert env["YAU_NEW"] == "v # x" and env["YAU_HOSTS"] == "a"
    with pytest.raises(ValueError):
        Y.env_apply("", {"BAD KEY": "1"})


@pytest.mark.parametrize("expr,ok", [("17 4 * * *", True), ("*/5 0-6 1,15 jan-mar mon", True), ("@daily", True),
                                     ("60 * * * *", False), ("* * * *", False), ("@sometimes", False), ("a * * * *", False)])
def test_cron_check(expr, ok):
    assert (Y.cron_check(expr) == "") == ok


def test_validate_env():
    errs, warns = Y.validate_env({"YAU_PORT": "abc", "YAU_SCAN_MATCH": "(", "YAU_HOSTS": "a", "YAU_HOST_a_CRON": "1 2 3",
                                  "YAU_HOST_a_CRON_EXTRA": "0 5 * * 0", "YAU_HOST_b_NAME": "x"})
    text = "\n".join(errs)
    assert "YAU_PORT" in text and "YAU_SCAN_MATCH" in text and "YAU_HOST_a_CRON:" in text and "YAU_HOST_a_CRON_EXTRA" in text
    errs, warns = Y.validate_env({"YAU_HOSTS": "a", "YAU_HOST_b_NAME": "x", "YAU_APPS": "z", "YAU_APP_z_TYPE": "cmd", "YAU_APP_z_UPDATE_CMD": "true",
                                  "YAU_PASSWORD": "pw"})
    assert errs == [] and any("YAU_HOST_b_NAME" in w for w in warns)
    errs, _ = Y.validate_env({"YAU_APPS": "z", "YAU_APP_z_TYPE": "git", "YAU_APP_z_HOST": "nope"})
    assert errs and "nope" in errs[0]
    errs, _ = Y.validate_env({"YAU_BIND": "0.0.0.0"})
    assert errs and "비밀번호" in errs[0]


def test_config_changes():
    cfg = Y.Config(Y.parse_env("YAU_HOSTS=a\nYAU_APPS=x\nYAU_APP_x_TYPE=cmd\nYAU_APP_x_UPDATE_CMD=true\nYAU_APP_x_HOST=a"), "")
    assert Y.config_changes(cfg, {"op": "host", "id": "b", "values": {"NAME": "B", "SSH": ""}}) == \
        {"YAU_HOST_b_NAME": "B", "YAU_HOST_b_SSH": None, "YAU_HOSTS": "a,b"}
    with pytest.raises(ValueError):
        Y.config_changes(cfg, {"op": "host_delete", "id": "a"})      # 앱이 쓰는 서버
    with pytest.raises(ValueError):
        Y.config_changes(cfg, {"op": "host", "id": "a-b", "values": {}})
    with pytest.raises(ValueError):
        Y.config_changes(cfg, {"op": "host", "id": "a", "values": {"NOPE": "1"}})
    ch = Y.config_changes(cfg, {"op": "app", "id": "found1", "values": {"NAME": "F"}, "discovered": True})
    assert ch == {"YAU_APP_found1_NAME": "F"}                         # 자동으로 찾은 앱은 YAU_APPS 에 안 넣음
    ch = Y.config_changes(cfg, {"op": "app_delete", "id": "x"})
    assert ch["YAU_APPS"] is None and ch["YAU_APP_x_TYPE"] is None
    with pytest.raises(ValueError):
        Y.config_changes(cfg, {"op": "group_delete", "id": "app"})
    with pytest.raises(ValueError):
        Y.config_changes(cfg, {"op": "general", "values": {"YAU_APPS": "z"}})


def test_check_password_and_session():
    h = Y.hash_password("secret-pw")
    cfg = Y.Config({"YAU_USER": "boss", "YAU_PASSWORD_HASH": h}, "")
    assert Y.check_password(cfg, "boss", "secret-pw") and not Y.check_password(cfg, "boss", "x") and not Y.check_password(cfg, "x", "secret-pw")
    tok = Y.make_session(cfg, "k" * 32, 1)
    assert Y.read_session(cfg, "k" * 32, tok) == "boss"
    assert Y.read_session(cfg, "j" * 32, tok) is None
    cfg.password_hash = Y.hash_password("other")                        # 비밀번호를 바꾸면 예전 쿠키는 풀림
    assert Y.read_session(cfg, "k" * 32, tok) is None
    legacy = Y.Config({"YAU_PASSWORD": "plain"}, "")
    assert Y.check_password(legacy, "admin", "plain")


def test_client_ip_and_throttle():
    assert Y.client_ip("203.0.113.5", "1.1.1.1", "127.0.0.1") == "203.0.113.5"
    assert Y.client_ip("127.0.0.1", "9.9.9.9, 198.51.100.7", "127.0.0.1,::1") == "198.51.100.7"
    assert Y.client_ip("127.0.0.1", "", "127.0.0.1") == "127.0.0.1"
    t = Y.Throttle()
    for _ in range(Y.Throttle.LIMIT):
        t.fail("k")
    assert t.blocked("k") and not t.blocked("j")
    t.clear("k")
    assert not t.blocked("k")


# ---------------------------------------------------------------- HTTP (로그인 · 설정)
@pytest.fixture
def web(tmp_path, monkeypatch):
    for k in list(os.environ):
        if k.startswith("YAU_"):
            monkeypatch.delenv(k)
    envp = tmp_path / ".env"
    envp.write_text("# 내 설정\nYAU_TITLE=테스트 허브\n", encoding="utf-8")
    cfg = Y.Config(Y.load_env(str(envp)), str(envp))
    jobs = Y.Jobs(cfg)
    srv = Y.ThreadingHTTPServer(("127.0.0.1", 0), Y.make_handler(cfg, jobs))
    threading.Thread(target=srv.serve_forever, daemon=True).start()

    class W:
        port = srv.server_address[1]
        path = envp
        cookie = ""

        def call(self, method, url, body=None, headers=None, cookie=True):
            c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=30)
            h = {"X-YAU": "1", "Content-Type": "application/json"} if method == "POST" else {}
            if cookie and self.cookie:
                h["Cookie"] = self.cookie
            h.update(headers or {})
            c.request(method, url, json.dumps(body).encode() if body is not None else None, h)
            r = c.getresponse()
            raw = r.read()
            sc = r.getheader("Set-Cookie")
            if sc and sc.startswith(Y.COOKIE + "="):
                self.cookie = sc.split(";")[0] if "Max-Age=0" not in sc else ""
            try:
                return r.status, json.loads(raw), r
            except ValueError:
                return r.status, raw.decode("utf-8", "replace"), r
    w = W()
    w.jobs = jobs
    yield w
    srv.shutdown()


def test_login_flow(web):
    st, d, _ = web.call("GET", "/api/auth/state")
    assert d["setup"] is True and d["user"] is None and d["title"] == "테스트 허브"
    st, _, r = web.call("GET", "/")
    assert st == 302 and r.getheader("Location") == "login"
    st, body, _ = web.call("GET", "/static/app.js")
    assert st == 200 and "PAGES" in body
    assert web.call("GET", "/static/../ym_auto_updater.py")[0] != 200
    assert web.call("GET", "/api/apps")[0] == 401
    # 처음: 관리자 계정 만들기
    assert web.call("POST", "/api/auth/setup", {"username": "boss", "password": "short"})[0] == 400
    assert web.call("POST", "/api/auth/setup", {"username": "boss", "password": "long-enough"}, headers={"X-YAU": ""})[0] == 403
    st, d, _ = web.call("POST", "/api/auth/setup", {"username": "boss", "password": "long-enough"})
    assert st == 200 and web.cookie
    text = web.path.read_text(encoding="utf-8")
    assert text.startswith("# 내 설정\nYAU_TITLE=테스트 허브\n") and "YAU_USER=boss" in text and "YAU_PASSWORD_HASH=pbkdf2_sha256$" in text
    assert "YAU_SESSION_SECRET=" in text and oct(os.stat(web.path).st_mode & 0o777) == "0o600"
    assert web.call("POST", "/api/auth/setup", {"username": "x", "password": "long-enough"})[0] == 403   # 두 번째는 안 됨
    st, d, _ = web.call("GET", "/api/info")
    assert st == 200 and d["user"] == "boss"
    st, body, _ = web.call("GET", "/")
    assert st == 200 and "테스트 허브" in body and 'id="nav"' in body
    # 로그아웃 → 다시 로그인
    web.call("POST", "/api/auth/logout", {})
    assert web.cookie == "" and web.call("GET", "/api/info")[0] == 401
    assert web.call("POST", "/api/auth/login", {"username": "boss", "password": "nope"})[0] == 401
    st, _, _ = web.call("POST", "/api/auth/login", {"username": "boss", "password": "long-enough", "remember": False})
    assert st == 200 and web.call("GET", "/api/info")[0] == 200
    # 계정 바꾸기: 지금 비밀번호가 맞아야, 바꾸면 예전 쿠키는 풀림
    old = web.cookie
    assert web.call("POST", "/api/auth/account", {"current": "x", "username": "boss", "new": "new-password"})[0] == 400
    st, _, _ = web.call("POST", "/api/auth/account", {"current": "long-enough", "username": "chief", "new": "new-password"})
    assert st == 200 and web.cookie != old
    assert web.call("GET", "/api/info", headers={"Cookie": old}, cookie=False)[0] == 401
    st, d, _ = web.call("GET", "/api/info")
    assert d["user"] == "chief"


def test_login_throttle_and_legacy_password(web):
    web.path.write_text("YAU_PASSWORD=plain-old\n", encoding="utf-8")
    web.jobs.cfg = Y.Config(Y.load_env(str(web.path)), str(web.path))
    for _ in range(Y.Throttle.LIMIT):
        assert web.call("POST", "/api/auth/login", {"username": "admin", "password": "x"}, headers={"X-Forwarded-For": "198.51.100.1"})[0] == 401
    assert web.call("POST", "/api/auth/login", {"username": "admin", "password": "plain-old"}, headers={"X-Forwarded-For": "198.51.100.1"})[0] == 429
    st, _, _ = web.call("POST", "/api/auth/login", {"username": "admin", "password": "plain-old"}, headers={"X-Forwarded-For": "198.51.100.2"})
    assert st == 200
    text = web.path.read_text(encoding="utf-8")   # 예전 평문 비밀번호는 해시로 바뀜
    assert "YAU_PASSWORD=" not in text and "YAU_PASSWORD_HASH=" in text


def _login(web):
    web.call("POST", "/api/auth/setup", {"username": "boss", "password": "long-enough"})


def test_config_save_check_and_reload(web, tmp_path):
    _login(web)
    st, d, _ = web.call("GET", "/api/config")
    assert st == 200 and d["general"]["YAU_TITLE"] == "테스트 허브" and d["writable"] and "YAU_PASSWORD_HASH" not in json.dumps(d["general"])
    # 검사만 (dry): 파일 그대로
    before = web.path.read_text(encoding="utf-8")
    st, r, _ = web.call("POST", "/api/config/save", {"op": "general", "values": {"YAU_PORT": "abc"}, "dry": True})
    assert r["ok"] is False and "YAU_PORT" in r["errors"][0] and web.path.read_text(encoding="utf-8") == before
    st, r, _ = web.call("POST", "/api/config/save", {"op": "general", "values": {"YAU_TITLE": "새 이름 # 허브", "YAU_PORT": "9000"}, "dry": True})
    assert r["ok"] and r["saved"] is False and r["restart"] == ["YAU_PORT"]
    # 저장: .env 에 쓰고 바로 다시 읽음 (.env.bak 남김)
    st, r, _ = web.call("POST", "/api/config/save", {"op": "general", "values": {"YAU_TITLE": "새 이름 # 허브", "YAU_NOTIFY_TELEGRAM_TOKEN": "123:abc"}})
    assert r["ok"] and r["saved"]
    assert web.jobs.cfg.title == "새 이름 # 허브" and web.jobs.cfg.notify_tg_token == "123:abc"
    assert os.path.exists(str(web.path) + ".bak")
    st, d, _ = web.call("GET", "/api/config")
    assert "YAU_NOTIFY_TELEGRAM_TOKEN" in d["secret_set"] and "123:abc" not in json.dumps(d)
    # 서버 더하기 → 앱 더하기 → 서버 지우기는 거절
    scan = tmp_path / "apps"
    scan.mkdir()
    st, r, _ = web.call("POST", "/api/config/save", {"op": "host", "id": "h1", "values": {"NAME": "첫 서버", "CRON": "61 4 * * *"}})
    assert r["ok"] is False and "CRON" in r["errors"][0]
    st, r, _ = web.call("POST", "/api/config/save", {"op": "host", "id": "h1", "values": {"NAME": "첫 서버", "CRON": "17 4 * * *", "SCAN": str(scan)}})
    assert r["ok"] and "h1" in web.jobs.cfg.hosts and web.jobs.cfg.hosts["h1"].cron == "17 4 * * *"
    st, r, _ = web.call("POST", "/api/config/save", {"op": "app", "id": "tool", "values": {"TYPE": "cmd", "HOST": "h1", "UPDATE_CMD": "true",
                                                                                           "VERSION_CMD": "echo 1.0"}})
    assert r["ok"] and web.jobs.cfg.static_apps["tool"].host.id == "h1"
    assert web.call("POST", "/api/config/save", {"op": "host_delete", "id": "h1"})[0] == 400
    # 고친 줄만 바뀌고 주석은 그대로
    text = web.path.read_text(encoding="utf-8")
    assert text.startswith("# 내 설정\n") and "YAU_APPS=tool" in text and "YAU_HOSTS=h1" in text
    # 앱 지우기
    st, r, _ = web.call("POST", "/api/config/save", {"op": "app_delete", "id": "tool"})
    assert r["ok"] and "tool" not in web.jobs.cfg.apps and "YAU_APP_tool_" not in web.path.read_text(encoding="utf-8")


def test_config_raw_and_locked(web, monkeypatch):
    _login(web)
    st, d, _ = web.call("GET", "/api/config/raw")
    assert st == 200 and "YAU_TITLE=테스트 허브" in d["text"]
    before = web.path.read_text(encoding="utf-8")
    st, r, _ = web.call("POST", "/api/config/save", {"op": "raw", "text": before + "YAU_APPS=x\nYAU_APP_x_TYPE=nope\n"})
    assert r["ok"] is False and "TYPE" in r["errors"][0] and web.path.read_text(encoding="utf-8") == before
    st, r, _ = web.call("POST", "/api/config/save", {"op": "raw", "text": before.replace("테스트 허브", "원문 허브")})
    assert r["ok"] and r["saved"] and web.jobs.cfg.title == "원문 허브"
    monkeypatch.setenv("YAU_TITLE", "환경 변수")
    st, r, _ = web.call("POST", "/api/config/save", {"op": "general", "values": {"YAU_TITLE": "또"}})
    assert r["ok"] is False and "환경 변수" in r["errors"][0]


def test_check_host_and_app(web, tmp_path):
    _login(web)
    d1 = tmp_path / "scan1"
    d1.mkdir()
    st, r, _ = web.call("POST", "/api/check/host", {"id": "loc", "values": {"SCAN": f"{d1},{tmp_path}/none"}})
    assert st == 200 and r["ok"] and r["dirs"][str(d1)] == "ok" and r["dirs"][f"{tmp_path}/none"] == "없음" and r["warnings"]
    st, r, _ = web.call("POST", "/api/check/host", {"id": "loc", "values": {"CRON": "x"}})
    assert r["ok"] is False and "CRON" in r["errors"][0]
    st, r, _ = web.call("POST", "/api/check/app", {"id": "c1", "values": {"TYPE": "cmd", "VERSION_CMD": "echo 1.0", "REMOTE_VERSION_CMD": "echo 1.1",
                                                                           "UPDATE_CMD": "true"}})
    assert st == 200 and r["ok"] and r["result"]["current"] == "1.0" and r["result"]["latest"] == "1.1" and r["result"]["state"] == "update"
    st, r, _ = web.call("POST", "/api/check/app", {"id": "c1", "values": {"TYPE": "cmd"}})
    assert r["ok"] is False and "UPDATE_CMD" in r["errors"][0]
    assert "YAU_APP_c1_" not in web.path.read_text(encoding="utf-8")        # 확인은 저장하지 않음
    st, r, _ = web.call("POST", "/api/check/notify", {})
    assert st == 400
