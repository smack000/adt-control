# ADT Control for Home Assistant

Custom integration for **ADT Control** (the `control.adt.com` portal and app, used with
ADT Command panels). ADT publishes no API; this talks to the same JSON endpoints the
portal's web app calls. Notes on every endpoint, and how each was found, are in
[`docs/api.md`](docs/api.md).

## What you get

- An **alarm panel** per partition: disarm, arm stay (Home), arm away. Shows Triggered
  during an alarm.
- A **binary sensor per zone**: doors and windows, motion, smoke, heat, CO, glass break.
  Key fobs, keypads and image sensors are left out.
- A **battery sensor** for every zone that reports a battery level.
- **Push updates**: the integration listens on ADT Control's websocket
  (`webskt.alarm.com`) and reads the changed state at once. It also polls every 60 s.
  A diagnostic **Push connection** sensor shows whether push is up.

If a read from ADT Control fails, the zones go **unavailable** and the alarm panel shows
**unknown** until the next good read: a state that may be out of date is worse than none.
The panel itself stays usable, so an automation that arms it still runs and reports an
error if it fails. An arm or disarm only succeeds in Home Assistant when ADT Control's
reply shows the panel took it; otherwise the service call fails and HA checks the panel
again at 5, 30 and 90 s.

## Setup

Settings → Devices & services → Add integration → **ADT Control**. Enter the username and
password you use at adt.com/control-login. ADT Control then sends a **one-time code** by
text (or email); enter it, and Home Assistant becomes a trusted device called
"Home Assistant" in ADT Control, so the code isn't asked again.

If the password changes or the trusted device is removed, Home Assistant asks you to
log in again and sends a new code.

## Caveats

- Unofficial. ADT can change the portal and break this at any time.
- Open/active sensor states (`2`, `4`) follow Alarm.com's numbering and have not yet
  been seen live; each zone shows its raw `adt_state` attribute so this can be checked.
  A value the integration doesn't know shows as unknown (and is logged once), never as
  closed or clear.
- What ADT Control answers to a **wrong password** has not been recorded. Any login that
  doesn't end the way a good one does is treated as refused, and that password is not
  sent again until you re-enter it, so a retry loop can't lock the account.
- `armStay` has not been sent to a real panel yet; `disarm` and `armAway` have.
- **No code** is asked to arm or disarm: anyone who can use the panel entity in Home
  Assistant disarms the real alarm.
- A 429 or a bot-check page at login is also treated as a refused password: the
  integration stops and asks you to log in again rather than risk locking the account.

## Development

```
wsl -e bash -lc 'cd /mnt/j/dev/adt-control && ~/venvs/leak-defense/bin/python -m pytest -q'
```

Tests run against a local fake of control.adt.com (`tests/fake_adt.py`).
`tools/probe_login.py` checks the login and 2FA steps against the real service.
