"""Probe the ADT Control login from a plain HTTP client (no browser).

Run 1 answered: a non-browser login POST works (no Akamai block); an untrusted device
lands on /web/system-install and data calls answer 409 until 2FA is done.

This version can also finish 2FA and check that a trusted device skips it:

    python tools/probe_login.py <username>            # login, report 2FA state
    python tools/probe_login.py <username> --2fa      # + send SMS code, verify, trust
    python tools/probe_login.py <username> --trusted  # re-login with the saved trust cookie

--2fa asks before sending the SMS and names the trusted device "adt-control probe" (it shows
in ADT Control's trusted-device list; remove it there afterwards). The trust cookie is saved
to .secrets/twoFactorAuthenticationId (gitignored) for --trusted to reuse.

Prints status codes, URL paths and cookie NAMES only - never cookie values, never the
password, never the code.
"""

from __future__ import annotations

import getpass
import os
from pathlib import Path
import sys
from urllib.parse import unquote, urljoin, urlsplit

import requests

BASE = "https://control.adt.com"
TFA = f"{BASE}/web/api/engines/twoFactorAuthentication/twoFactorAuthentications"
UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0 Safari/537.36"
)
SECRET = (
    Path(__file__).resolve().parent.parent / ".secrets" / "twoFactorAuthenticationId"
)
TRUST_COOKIE = "twoFactorAuthenticationId"
SMS = 2  # enabledTwoFactorTypes bit for SMS (Alarm.com: 1 app, 2 SMS, 4 email) - unconfirmed


def _path(url: str) -> str:
    p = urlsplit(url)
    return f"{p.netloc}{p.path}" + ("?…" if p.query else "")


def _save_secret(value: str) -> None:
    SECRET.parent.mkdir(exist_ok=True)
    tmp = SECRET.with_suffix(".tmp")
    tmp.write_text(value, encoding="utf-8")
    os.replace(tmp, SECRET)


def login(s: requests.Session, username: str, password: str) -> requests.Response:
    form = {
        "JavaScriptTest": "1",
        "cookieTest": "1",
        "loginFolder": "https://www.adt.com/control-login",
        "login": username,
        "password": password,
        "remember_me": "on",
        "submit_banner_form": "Login",
    }
    headers = {"Origin": "https://www.adt.com", "Referer": "https://www.adt.com/"}
    print("== login POST + redirect chain")
    r = s.post(
        f"{BASE}/login.asp",
        data=form,
        headers=headers,
        allow_redirects=False,
        timeout=30,
    )
    for hop in range(10):
        print(
            f"  [{hop}] {r.status_code} {_path(r.url)}  set-cookie: {sorted(r.cookies.keys()) or '-'}"
        )
        if r.status_code not in (301, 302, 303, 307, 308):
            break
        r = s.get(
            urljoin(r.url, r.headers["Location"]), allow_redirects=False, timeout=30
        )
    return r


def api_headers(s: requests.Session) -> dict[str, str]:
    afg = s.cookies.get("afg", domain="control.adt.com") or s.cookies.get("afg")
    return {
        "Accept": "application/vnd.api+json",
        "Content-Type": "application/json",
        "ajaxrequestuniquekey": unquote(afg or ""),
    }


def main() -> int:
    args = sys.argv[1:]
    if not args or args[0].startswith("-"):
        print(__doc__)
        return 2
    for stream in (sys.stdout, sys.stderr):
        stream.reconfigure(encoding="utf-8")
    username, do_2fa, use_trusted = args[0], "--2fa" in args, "--trusted" in args

    password = getpass.getpass("ADT Control password: ")
    s = requests.Session()
    s.headers.update({"User-Agent": UA})

    if use_trusted:
        if not SECRET.exists():
            print(f"No saved trust cookie at {SECRET} - run with --2fa first.")
            return 1
        s.cookies.set(
            TRUST_COOKIE,
            SECRET.read_text(encoding="utf-8").strip(),
            domain="control.adt.com",
            path="/",
        )
        print("(sending saved twoFactorAuthenticationId)")

    r = login(s, username, password)
    if r.status_code == 403:
        print("\n403 - blocked.")
        return 1
    h = api_headers(s)
    if not h["ajaxrequestuniquekey"]:
        print("No afg cookie - login did not complete.")
        return 1

    r = s.get(f"{BASE}/web/api/identities", headers=h, timeout=30)
    ident_id = r.json()["data"][0]["id"]
    tfa = s.get(f"{TFA}/{ident_id}", headers=h, timeout=30).json()["data"]["attributes"]
    print(
        f"\n== 2FA: enabledTwoFactorTypes={tfa['enabledTwoFactorTypes']} "
        f"isCurrentDeviceTrusted={tfa['isCurrentDeviceTrusted']}"
    )

    r = s.get(f"{BASE}/web/api/systems/availableSystemItems", headers=h, timeout=30)
    print(f"== availableSystemItems before 2FA: {r.status_code}")
    if r.status_code == 200:
        print("Session is fully authorized - no 2FA needed.")
        return 0
    if not do_2fa:
        print("2FA pending. Re-run with --2fa to finish it.")
        return 0

    if not tfa["enabledTwoFactorTypes"] & SMS:
        print(
            f"SMS bit ({SMS}) not set in enabledTwoFactorTypes - stopping; tell Claude the value."
        )
        return 1
    if (
        input("\nSend an SMS code to the phone on the account now? [y/N] ")
        .strip()
        .lower()
        != "y"
    ):
        return 0
    r = s.post(
        f"{TFA}/{ident_id}/sendTwoFactorAuthenticationCodeViaSms",
        json={"isResend": False},
        headers=h,
        timeout=30,
    )
    print(f"== sendTwoFactorAuthenticationCodeViaSms: {r.status_code}")
    if r.status_code != 200:
        print(f"  body: {r.text[:300]}")
        return 1

    code = getpass.getpass("SMS code (hidden): ").strip()
    r = s.post(
        f"{TFA}/{ident_id}/verifyTwoFactorCode",
        json={"code": code, "typeOf2FA": SMS},
        headers=h,
        timeout=30,
    )
    print(
        f"== verifyTwoFactorCode: {r.status_code}  set-cookie: {sorted(r.cookies.keys()) or '-'}"
    )
    if r.status_code != 200:
        print(f"  body: {r.text[:300]}")
        return 1

    r = s.post(
        f"{TFA}/{ident_id}/trustTwoFactorDevice",
        json={"deviceName": "adt-control probe"},
        headers=h,
        timeout=30,
    )
    print(
        f"== trustTwoFactorDevice: {r.status_code}  set-cookie: {sorted(r.cookies.keys()) or '-'}"
    )

    trust = (
        r.cookies.get(TRUST_COOKIE)
        or s.cookies.get(TRUST_COOKIE, domain="control.adt.com")
        or s.cookies.get(TRUST_COOKIE)
    )
    if trust:
        _save_secret(trust)
        print(f"  saved {TRUST_COOKIE} ({len(trust)} chars) to {SECRET}")
    else:
        print(f"  no {TRUST_COOKIE} cookie after trust - tell Claude")

    r = s.get(f"{BASE}/web/api/systems/availableSystemItems", headers=h, timeout=30)
    print(f"== availableSystemItems after 2FA: {r.status_code}")
    if trust:
        print("\nNow run again with --trusted to check the next login skips 2FA.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
