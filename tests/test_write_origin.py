"""Writes are accepted only from the app's own pages (spec AC 1-16)."""

from __future__ import annotations

import pytest

from .flow_helpers import ESPRESSO_SATS, START_SATS, run_app

ADMIN = ("boss", "s3cret")
MATCHING = [("Origin", "http://test")]
FOREIGN = [("Origin", "http://evil.example")]
NEW_CARD = "CARD-NEW"
WRITES = ["assign", "drinks", "onboard", "buy", "gift"]


@pytest.fixture
def run(monkeypatch, tmp_path, fake_ln):
    return lambda scenario, **kw: run_app(
        monkeypatch, tmp_path, fake_ln, scenario, **kw)


def _login(env):
    env.state.admin_auth_username, env.state.admin_auth_password = ADMIN


def _snapshot(env):
    with env.state.db.connect() as conn:
        dump = list(conn.iterdump())
    return (
        dump,
        {k: repr(w) for k, w in env.ln.wallets.items()},
        dict(env.ln.invoices),
        dict(env.ln.payments),
        list(env.ln.calls),
        env.relay.entered,
        repr(env.state.session_or_none()),
        env.screen(),
    )


async def _prepare(env, write):
    """Set up the state a write needs; return (path, request kwargs)."""
    if write == "assign":
        _login(env)
        user = await env.member("Ann")
        return (f"/admin/users/{user.id}/assign-nfc",
                {"data": {"nfc_uid": NEW_CARD}, "auth": ADMIN})
    if write == "drinks":
        return ("/admin/drinks",
                {"data": {"name": "Test Brew", "price_usd": "0.5"}})
    if write == "onboard":
        return ("/onboard", {"data": {"name": "Cat", "nfc_uid": NEW_CARD}})
    await env.member("Ann")
    if write == "gift":
        await env.member("Bob")
    await env.tap("Ann")
    assert env.state.session_or_none() is not None
    if write == "buy":
        return "/api/buy/espresso", {}
    return f"/api/gift/{env.users['Bob'].id}/espresso", {}


def _assert_took_effect(env, write, r):
    if write == "assign":
        assert r.status_code == 303, r.text
        assert r.headers["location"] == "/admin"
        user = env.state.db.get_user_by_nfc(NEW_CARD)
        assert user is not None and user.id == env.users["Ann"].id
    elif write == "drinks":
        assert r.status_code == 200, r.text
        assert env.state.db.get_drink("test_brew") is not None
    elif write == "onboard":
        assert r.status_code == 303, r.text
        user = env.state.db.get_user_by_nfc(NEW_CARD)
        assert user is not None and user.name == "Cat"
        assert r.headers["location"] == f"/topup/{user.id}"
    elif write == "buy":
        assert r.status_code == 200, r.text
        assert env.wallet("Ann").balance_sats == START_SATS - ESPRESSO_SATS
        assert env.relay.entered == 1
    else:
        assert r.status_code == 200, r.text
        assert env.wallet("Ann").balance_sats == START_SATS - ESPRESSO_SATS
        assert env.wallet("Bob").balance_sats == START_SATS + ESPRESSO_SATS
        assert env.relay.entered == 0


def _assert_refused(r):
    assert r.status_code == 403, r.text
    assert r.headers["content-type"].startswith("text/plain")
    assert r.text == "Request refused.\n"
    assert "www-authenticate" not in r.headers


# AC 1-4 -------------------------------------------------------------------
@pytest.mark.parametrize("write", WRITES)
@pytest.mark.parametrize("headers", [
    FOREIGN,
    [("Origin", "null")],
    [("Sec-Fetch-Site", "cross-site")],
    [("Sec-Fetch-Site", "same-site")],
], ids=["foreign", "null", "cross-site", "same-site"])
def test_refused_write_changes_nothing(run, write, headers):
    async def scenario(env):
        path, kwargs = await _prepare(env, write)
        before = _snapshot(env)
        r = await env.client.post(path, headers=headers, **kwargs)
        _assert_refused(r)
        assert _snapshot(env) == before

    run(scenario)


# AC 5-7 -------------------------------------------------------------------
@pytest.mark.parametrize("write", WRITES)
@pytest.mark.parametrize("headers", [
    MATCHING,
    [],
    MATCHING + [("Sec-Fetch-Site", "same-origin")],
    [("Sec-Fetch-Site", "same-origin")],
    [("Sec-Fetch-Site", "none")],
], ids=["origin", "neither", "origin+same-origin", "same-origin", "none"])
def test_own_or_headerless_write_works(run, write, headers):
    async def scenario(env):
        path, kwargs = await _prepare(env, write)
        r = await env.client.post(path, headers=headers, **kwargs)
        _assert_took_effect(env, write, r)

    run(scenario)


# AC 8-12 ------------------------------------------------------------------
def _tap(env, headers):
    return env.client.post("/api/nfc/tap", json={"uid": "NOBODY"},
                           headers=headers)


@pytest.mark.parametrize("origin,host", [
    ("http://host", "host:80"),
    ("http://host:80", "host"),
    ("https://host", "host:443"),
    ("https://host", "host"),
    ("http://HOST:8080", "host:8080"),
    ("http://host:8080", "HOST:8080"),
    ("http://[::1]:8080", "[::1]:8080"),
    ("HTTP://host", "host"),
    ("HttpS://host", "host:443"),
    ("http://host:080", "host:80"),
    ("http://192.168.1.5:8000", "192.168.1.5:8000"),
    ("http://my_host-1.local", "my_host-1.local"),
    ("https://coffee.example", "coffee.example"),
    ("http://host:65535", "host:65535"),
])
def test_matching_pairs_accepted(run, origin, host):
    async def scenario(env):
        r = await _tap(env, [("Origin", origin), ("Host", host)])
        assert r.status_code == 200, r.text

    run(scenario)


@pytest.mark.parametrize("origin,host", [
    ("http://host:8080", "host:8081"),
    ("http://host", "host:8080"),
    ("https://host", "host:80"),
    ("http://host", "host:443"),
    ("https://coffee.example", "coffee.example:80"),
    ("http://host.evil.example", "host"),
    ("http://evil-host", "host"),
    ("http://[::1]", "[::2]"),
    # malformed Host values
    ("http://host", ""),
    ("http://host", "host:"),
    ("http://host", "host:abc"),
    ("http://host", "host:99999"),
    ("http://host", "host:000080"),
    ("http://host", "host/"),
    ("http://host", "user@host"),
    ("http://host", "host, host"),
])
def test_mismatched_pairs_refused(run, origin, host):
    async def scenario(env):
        _assert_refused(await _tap(env, [("Origin", origin), ("Host", host)]))

    run(scenario)


@pytest.mark.parametrize("origin", [
    "", "null", "host", "//host", "http://", "http://host/",
    "http://host/path", "http://host?q=1", "http://host#f",
    "http://user@host", "http://host:", "http://host:abc",
    "http://host:99999", "http://host:65536", "http://host:000080",
    "http://host:-1", "http://host http://host", "http://host, http://host",
    "http://host ", " http://host", "http://ho\tst", "ftp://host",
    "ws://host", "chrome-extension://host", "http:/host", "http://[::1",
    "http://::1", b"http://h\xf6st", b"http://host:\xb2",
])
def test_bad_origin_refused(run, origin):
    async def scenario(env):
        value = origin if isinstance(origin, bytes) else origin.encode()
        _assert_refused(await _tap(env, [(b"Origin", value),
                                         (b"Host", b"host")]))

    run(scenario)


@pytest.mark.parametrize("second", ["http://test", "http://evil.example"])
def test_two_origins_refused(run, second):
    async def scenario(env):
        _assert_refused(await _tap(
            env, [("Origin", "http://test"), ("Origin", second)]))

    run(scenario)


@pytest.mark.parametrize("hosts", [[], ["test", "test"], ["test", "evil"]],
                         ids=["missing", "repeated", "conflicting"])
@pytest.mark.parametrize("with_origin", [True, False])
def test_host_count(run, hosts, with_origin):
    async def scenario(env):
        request = env.client.build_request(
            "POST", "/api/nfc/tap", json={"uid": "NOBODY"})
        items = [(k, v) for k, v in request.headers.multi_items()
                 if k.lower() != "host"]
        items += [("host", h) for h in hosts]
        if with_origin:
            items.append(("origin", "http://test"))
        request.headers = type(request.headers)(items)
        assert request.headers.get_list("host") == hosts
        r = await env.client.send(request)
        # Host is only looked at when there is an Origin.
        if with_origin:
            _assert_refused(r)
        else:
            assert r.status_code == 200, r.text

    run(scenario)


@pytest.mark.parametrize("headers", [
    [("Sec-Fetch-Site", "bogus")],
    [("Sec-Fetch-Site", "")],
    [("Sec-Fetch-Site", "Same-Origin")],
    [("Sec-Fetch-Site", "NONE")],
    [("Sec-Fetch-Site", "same-origin, cross-site")],
    [("Sec-Fetch-Site", "same-origin"), ("Sec-Fetch-Site", "cross-site")],
    [("Sec-Fetch-Site", "cross-site"), ("Sec-Fetch-Site", "same-origin")],
    FOREIGN + [("Sec-Fetch-Site", "same-origin")],
    FOREIGN + [("Sec-Fetch-Site", "none")],
    MATCHING + [("Sec-Fetch-Site", "cross-site")],
])
def test_bad_fetch_site_refused(run, headers):
    async def scenario(env):
        _assert_refused(await _tap(env, headers))

    run(scenario)


# AC 13 and behaviour 10 ---------------------------------------------------
def test_refusal_comes_before_the_admin_login(run):
    async def scenario(env):
        _login(env)
        form = {"name": "Test Brew", "price_usd": "0.5"}
        for auth in (None, ADMIN, (ADMIN[0], "wrong")):
            kw = {"auth": auth} if auth else {}
            _assert_refused(await env.client.post(
                "/admin/drinks", data=form, headers=FOREIGN, **kw))
        for headers in (MATCHING, []):
            r = await env.client.post("/admin/drinks", data=form,
                                      headers=headers)
            assert r.status_code == 401
            assert r.headers["www-authenticate"].startswith("Basic")
        assert env.state.db.get_drink("test_brew") is None

    run(scenario)


# AC 14 and behaviour 1 ----------------------------------------------------
@pytest.mark.parametrize("method",
                         ["POST", "PUT", "PATCH", "DELETE", "TRACE", "BREW"])
@pytest.mark.parametrize("path", ["/admin/drinks/espresso", "/no/such/path",
                                  "/healthz"])
def test_every_other_method_is_checked(run, method, path):
    async def scenario(env):
        _assert_refused(await env.client.request(method, path,
                                                 headers=FOREIGN))
        r = await env.client.request(method, path, headers=MATCHING)
        assert r.status_code != 403, r.text

    run(scenario)


# AC 15 --------------------------------------------------------------------
@pytest.mark.parametrize("method", ["GET", "HEAD", "OPTIONS"])
@pytest.mark.parametrize("path,auth", [
    ("/menu", None), ("/healthz", None), ("/admin", None), ("/admin", ADMIN),
])
def test_reads_ignore_the_headers(run, method, path, auth):
    async def scenario(env):
        _login(env)
        kw = {"auth": auth} if auth else {}
        plain = await env.client.request(method, path, **kw)
        foreign = await env.client.request(
            method, path,
            headers=FOREIGN + [("Sec-Fetch-Site", "cross-site")], **kw)
        assert foreign.status_code == plain.status_code
        assert foreign.status_code != 403

    run(scenario)


# AC 16 --------------------------------------------------------------------
def test_headerless_tap_starts_a_session(run):
    async def scenario(env):
        await env.member("Ann")
        await env.tap("Ann")
        assert env.state.session_or_none() is not None

    run(scenario)


# Behaviour 11: a refused request's body is never read ---------------------
def test_refused_body_is_not_read(run):
    async def scenario(env):
        from main import app

        received, sent = [], []

        async def receive():
            received.append(1)
            return {"type": "http.request", "body": b"name=x",
                    "more_body": False}

        async def send(message):
            sent.append(message)

        scope = {
            "type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1",
            "method": "POST", "scheme": "http", "path": "/onboard",
            "raw_path": b"/onboard", "query_string": b"", "root_path": "",
            "headers": [(b"host", b"test"),
                        (b"origin", b"http://evil.example"),
                        (b"content-type",
                         b"application/x-www-form-urlencoded"),
                        (b"content-length", b"6")],
            "client": ("127.0.0.1", 1), "server": ("test", 80),
        }
        await app(scope, receive, send)
        assert sent[0]["status"] == 403
        assert received == []

    run(scenario)
