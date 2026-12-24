#!/usr/bin/env python3
"""
Offline test of the Sigen cloud client.

No network. What matters here is the password encryption (wrong and login
fails opaquely), the region routing, and the mode lookup by label -- because
restoring the wrong mode after a release is worse than restoring none.

    python3 test_sigencloud.py
"""

from __future__ import annotations

import base64
import subprocess

import sigencloud
import tempfile
from pathlib import Path

# Android has no /tmp -- Termux puts it at $PREFIX/tmp -- so the whole
# suite refused to run on a phone until this stopped being hardcoded.
_TMP = Path(tempfile.gettempdir())

failures: list[str] = []


def check(label: str, got, want) -> None:
    ok = got == want
    print(f"  {'PASS' if ok else 'FAIL'}  {label:<52} got {got!r}")
    if not ok:
        failures.append(f"{label}: expected {want!r}, got {got!r}")


def main() -> int:
    print("\nPassword encryption must match their web app exactly")
    enc = sigencloud.encrypt_password("hello-world")
    check("base64 output", isinstance(enc, str) and enc.endswith("=="), True)
    back = subprocess.run(
        ["openssl", "enc", "-d", "-aes-128-cbc",
         "-K", sigencloud.PW_KEY.hex(), "-iv", sigencloud.PW_IV.hex(),
         "-base64", "-A"], input=enc.encode(), capture_output=True)
    check("round-trips", back.stdout.decode(), "hello-world")
    check("deterministic (fixed IV, as theirs is)",
          sigencloud.encrypt_password("x") == sigencloud.encrypt_password("x"),
          True)
    check("block-aligned input is still padded",
          len(base64.b64decode(sigencloud.encrypt_password("0123456789abcdef"))),
          32)

    print("\nRegion routing")
    check("eu", sigencloud.SigenCloud("u", "p", "eu").base,
          "https://api-eu.sigencloud.com/")
    check("origin swaps api- for app-",
          sigencloud.SigenCloud("u", "p", "eu")._origin(),
          "https://app-eu.sigencloud.com")
    try:
        sigencloud.SigenCloud("u", "p", "moon")
        raised = False
    except sigencloud.SigenCloudError:
        raised = True
    check("unknown region refused, not defaulted", raised, True)

    print("\nMode lookup: restoring the WRONG mode is worse than none")
    c = sigencloud.SigenCloud("u", "p", "eu")
    c.token, c.station_id = "t", 1
    modes = {"defaultWorkingModes": [
                 {"value": "1", "label": "Sigen AI Mode"},
                 {"value": "0", "label": "Maximum Self-Powered"},
                 {"value": "7", "label": "Remote EMS Mode"}],
             "energyProfileItems": [{"profileId": 9664, "name": "9th Aug 25"}]}
    c._call = lambda *a, **k: {"data": modes}   # type: ignore[method-assign]
    got = c.modes()
    check("AI mode is value 1",
          [m["value"] for m in got["defaultWorkingModes"]
           if m["label"] == "Sigen AI Mode"], ["1"])
    check("custom profiles are listed separately",
          got["energyProfileItems"][0]["profileId"], 9664)

    print("\nHeaders the endpoint insists on")
    h = c._headers("application/json", "", "tok")
    for key in ("sg-v", "sg-ts", "sg-session", "client-server",
                "AUTH-CLIENT-ID", "Origin"):
        check(f"sends {key}", key in h, True)
    check("bearer token attached", h["Authorization"], "Bearer tok")

    print("\nDeadman: a charge selection must not outlive its slot")
    from datetime import datetime, timedelta, timezone
    from pathlib import Path as _P
    sigencloud.CLOUD_STATE = _TMP / ".cloud-mode-test.json"
    sigencloud.clear_cloud_state()

    class FakeCloud:
        def __init__(self, mode): self.mode = mode; self.sets = []
        def current_mode(self): return {"currentMode": self.mode}
        def set_mode_verified(self, m, p=-1):
            r = self.set_mode(m, p)
            if self.current_mode().get("currentMode") != m:
                raise sigencloud.SigenCloudError("mode did not take")
            return r
        def set_mode(self, m, p=-1):
            self.sets.append((m, p)); self.mode = m; return {"code": 0}

    fc = FakeCloud(9)
    check("no state -> nothing to do", sigencloud.deadman(fc), 0)
    check("and no writes", fc.sets, [])

    future = (datetime.now(timezone.utc) + timedelta(minutes=10)).isoformat()
    sigencloud.write_cloud_state({"restore_mode": 1, "restore_profile": -1,
                                  "expires_at": future})
    sigencloud.deadman(fc)
    check("a live selection is left alone", fc.sets, [])
    check("and its state is kept",
          sigencloud.read_cloud_state() is not None, True)

    past = (datetime.now(timezone.utc) - timedelta(minutes=1)).isoformat()
    sigencloud.write_cloud_state({"restore_mode": 1, "restore_profile": -1,
                                  "expires_at": past})
    sigencloud.deadman(fc)
    check("an expired one is restored", fc.sets, [(1, -1)])
    check("state cleared afterwards", sigencloud.read_cloud_state(), None)

    fc2 = FakeCloud(1)
    sigencloud.write_cloud_state({"restore_mode": 1, "restore_profile": -1,
                                  "expires_at": past})
    sigencloud.deadman(fc2)
    check("already in the right mode -> no pointless write", fc2.sets, [])
    check("but the stale state is tidied",
          sigencloud.read_cloud_state(), None)

    print("\nThe deadman keeps its record when the restore does not take")
    class DeafCloud:
        """Accepts the write, changes nothing. The 2026-09-03 failure."""
        def __init__(self, mode): self.mode = mode; self.sets = []
        def current_mode(self): return {"currentMode": self.mode}
        def set_mode(self, m, p=-1):
            self.sets.append((m, p)); return {"code": 0}   # no state change
        def set_mode_verified(self, m, p=-1):
            r = self.set_mode(m, p)
            if self.current_mode().get("currentMode") != m:
                raise sigencloud.SigenCloudError("mode did not take")
            return r

    dc = DeafCloud(9)                       # still on the charge profile
    sigencloud.write_cloud_state({"restore_mode": 1, "restore_profile": -1,
                                  "expires_at": past})
    rc = sigencloud.deadman(dc)
    check("reports failure rather than 0", rc, 1)
    check("it did attempt the restore", dc.sets, [(1, -1)])
    check("but the record is KEPT so the next tick retries",
          sigencloud.read_cloud_state() is not None, True)
    sigencloud.clear_cloud_state()

    print("\nAn expired token re-authenticates instead of killing the agent")
    # 2026-09-03: after ~24 h up, the API answered 424 "user credentials have
    # expired". _call raised, nothing caught it, and the agent died mid-slot
    # having already switched the plant -- the worst possible moment.
    import io, urllib.error, urllib.request

    class Recorder:
        """Answers 424 once, then succeeds. Counts the logins it sees."""
        def __init__(self):
            self.calls, self.logins, self.expired_once = [], 0, False

        def __call__(self, request, timeout=None):
            url = request.full_url
            self.calls.append(url)
            if url.endswith("auth/oauth/token"):
                self.logins += 1
                return _resp({"code": 0, "data": {"access_token": "fresh"}})
            if not self.expired_once:
                self.expired_once = True
                raise urllib.error.HTTPError(
                    url, 424, "Failed Dependency", {},
                    io.BytesIO(b'{"code":1,"msg":"expired"}'))
            return _resp({"code": 0, "data": {"ok": True}})

    class _resp:
        def __init__(self, payload):
            import json
            self._b = json.dumps(payload).encode()
        def read(self): return self._b
        def __enter__(self): return self
        def __exit__(self, *a): return False

    rec = Recorder()
    real_urlopen = urllib.request.urlopen
    urllib.request.urlopen = rec
    try:
        c = sigencloud.SigenCloud("u@example.com", "pw", region="eu")
        c.token = "stale"
        out = c._call("GET", "device/owner/station/home")
    finally:
        urllib.request.urlopen = real_urlopen

    check("the call succeeds rather than raising", out.get("data"), {"ok": True})
    check("it re-authenticated exactly once", rec.logins, 1)
    check("and retried the original path",
          rec.calls[-1].endswith("device/owner/station/home"), True)
    check("the fresh token replaced the stale one", c.token, "fresh")

    print("\nBut a broken credential still fails, rather than looping")
    class AlwaysExpired(Recorder):
        def __call__(self, request, timeout=None):
            url = request.full_url
            self.calls.append(url)
            if url.endswith("auth/oauth/token"):
                self.logins += 1
                return _resp({"code": 0, "data": {"access_token": "fresh"}})
            raise urllib.error.HTTPError(
                url, 424, "Failed Dependency", {},
                io.BytesIO(b'{"code":1,"msg":"expired"}'))

    rec2 = AlwaysExpired()
    urllib.request.urlopen = rec2
    try:
        c2 = sigencloud.SigenCloud("u@example.com", "pw", region="eu")
        c2.token = "stale"
        try:
            c2._call("GET", "device/owner/station/home")
            raised = False
        except sigencloud.SigenCloudError:
            raised = True
    finally:
        urllib.request.urlopen = real_urlopen
    check("raises rather than retrying forever", raised, True)
    check("having tried the login only once", rec2.logins, 1)

    print("\nThe password is the last resort: saved session, refresh, cooldown")
    import json, tempfile, time as _time
    from pathlib import Path as _P

    class Server:
        """Fake token endpoint: records each grant, answers by script."""
        def __init__(self, refresh_ok=True, password_ok=True):
            self.grants, self.refresh_ok, self.password_ok = [], refresh_ok, \
                password_ok
            self.device_ids = []
        def __call__(self, request, timeout=None):
            url = request.full_url
            if url.endswith("auth/oauth/token"):
                form = urllib.parse.parse_qs(request.data.decode())
                grant = form["grant_type"][0]
                self.grants.append(grant)
                if grant == "password":
                    self.device_ids.append(form["userDeviceId"][0])
                ok = self.refresh_ok if grant == "refresh_token" \
                    else self.password_ok
                if not ok:
                    return _resp({"code": 2005, "msg": "mfa verification "
                                  "code sent too frequently", "data": None})
                n = len(self.grants)
                return _resp({"code": 0, "data": {
                    "access_token": f"a{n}", "refresh_token": f"r{n}",
                    "expires_in": 43200}})
            return _resp({"code": 0, "data": {"stationId": 7}})

    import urllib.parse
    tmp = _P(tempfile.mkdtemp())
    path = tmp / "session.json"

    def run(server, fn):
        urllib.request.urlopen = server
        try:
            return fn()
        finally:
            urllib.request.urlopen = real_urlopen

    srv = Server()
    a = sigencloud.SigenCloud("u", "pw", session_path=path)
    run(srv, a.ensure)
    check("a first process signs in with the password", srv.grants,
          ["password"])
    check("and saves the session 0600",
          oct(path.stat().st_mode & 0o777), "0o600")
    b = sigencloud.SigenCloud("u", "pw", session_path=path)
    run(srv, b.ensure)
    check("a second process (or a restart) reuses it: no new sign-in",
          srv.grants, ["password"])
    check("with the same device id", b.user_device_id, a.user_device_id)

    srv = Server()
    data = json.loads(path.read_text())
    data["expires_at"] = _time.time() - 5
    path.write_text(json.dumps(data))
    c = sigencloud.SigenCloud("u", "pw", session_path=path)
    run(srv, c.ensure)
    check("an expired session is renewed with the refresh token",
          srv.grants, ["refresh_token"])

    srv = Server(refresh_ok=False, password_ok=False)
    data = json.loads(path.read_text())
    data["expires_at"] = _time.time() - 5
    path.write_text(json.dumps(data))
    d = sigencloud.SigenCloud("u", "pw", session_path=path)
    try:
        run(srv, d.ensure)
        raised = False
    except sigencloud.SigenCloudError:
        raised = True
    check("refresh refused, then password refused: it raises", raised, True)
    check("having tried each once", srv.grants, ["refresh_token", "password"])
    e = sigencloud.SigenCloud("u", "pw", session_path=path)
    srv.grants = []
    try:
        run(srv, e.ensure)
    except sigencloud.SigenCloudError as exc:
        msg = str(exc)
    check("inside the cooldown no process asks for the password again",
          srv.grants, ["refresh_token"])
    check("and says why", "paused" in msg, True)
    e.urgent = True
    srv.grants = []
    try:
        run(srv, e.ensure)
    except sigencloud.SigenCloudError:
        pass
    check("but an urgent caller (stopping a charge) still tries",
          srv.grants, ["refresh_token", "password"])

    srv = Server()
    f = sigencloud.SigenCloud("u", "pw", session_path=path)
    data = json.loads(path.read_text())
    data.update(access_token="good", expires_at=_time.time() + 3600)
    path.write_text(json.dumps(data))
    run(srv, lambda: f.login(rejected="good"))
    check("a token the server just rejected is not adopted from the file",
          f.token != "good" and srv.grants[0] == "refresh_token", True)
    check("a successful sign-in clears the cooldown",
          json.loads(path.read_text()).get("password_failed_at"), None)
    check("no session file: nothing is written",
          sigencloud.SigenCloud("u", "pw").session_path, None)

    print("\nAn emailed code (MFA, code 2001) is answered once, then refresh")

    class MfaServer:
        """Password -> 2001 challenge; login_mfa with the right code -> tokens."""
        def __init__(self):
            self.forms = []
        def __call__(self, request, timeout=None):
            if request.full_url.endswith("auth/oauth/token"):
                form = {k: v[0] for k, v in
                        urllib.parse.parse_qs(request.data.decode()).items()}
                self.forms.append(form)
                g = form["grant_type"]
                if g == "password":
                    return _resp({"code": 2001, "msg": "mfa required", "data": {
                        "challenge_id": "ch1", "verify_type": "EMAIL_CODE",
                        "masked_target": "x***@example.com", "expires_in": 600}})
                if g == "login_mfa" and form.get("challenge_id") == "ch1" \
                        and form.get("verification_code") == "123456":
                    return _resp({"code": 0, "data": {
                        "access_token": "am", "refresh_token": "rm",
                        "expires_in": 43200}})
                if g == "refresh_token" and form.get("refresh_token") == "rm":
                    return _resp({"code": 0, "data": {
                        "access_token": "ar", "refresh_token": "rm2",
                        "expires_in": 43200}})
                return _resp({"code": 2002, "msg": "bad code", "data": None})
            return _resp({"code": 0, "data": {"stationId": 7}})

    mpath = tmp / "mfa.json"
    ms = MfaServer()
    m = sigencloud.SigenCloud("u", "pw", session_path=mpath)
    try:
        run(ms, m.login)
        raised = None
    except sigencloud.MfaRequired as exc:
        raised = exc
    check("a 2001 reply raises MfaRequired carrying the challenge",
          (raised.challenge_id, raised.masked_target) if raised else None,
          ("ch1", "x***@example.com"))
    check("and is recorded, so other processes do not trigger more emails",
          bool(json.loads(mpath.read_text()).get("password_failed_at")), True)
    run(ms, lambda: m.verify_mfa("ch1", " 123456 "))
    last = ms.forms[-1]
    check("the code is sent as grant_type=login_mfa with the same device id",
          (last["grant_type"], last["verification_code"],
           last["user_device_id"] == ms.forms[0]["user_device_id"]),
          ("login_mfa", "123456", True))
    saved = json.loads(mpath.read_text())
    check("which saves the session and clears the cooldown",
          (saved["refresh_token"], saved.get("password_failed_at")), ("rm", None))
    n = sigencloud.SigenCloud("u", "pw", session_path=mpath)
    n._save_session(expires_at=0)
    run(ms, n.ensure)
    check("once the token expires, the refresh grant renews it: no password, no code",
          [f["grant_type"] for f in ms.forms[2:]], ["refresh_token"])

    print("\n" + "=" * 62)
    if failures:
        print(f"{len(failures)} FAILED:")
        for f in failures:
            print(f"  - {f}")
        return 1
    print("All checks passed.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
