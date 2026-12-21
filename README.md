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
- **Quick door opens**: the panel reports a door or window opened and shut within
  about 30 s as one "Opened/Closed" event after the close, and ADT's zone state never
  shows it open. Such a zone shows **open for 1 second** when that event arrives, so a
  "door opened" automation still fires, though late and too briefly for a `for:` delay.
- **Opened / Closed from push win**: ADT's zone state can lag its own push by up to
  about 20 s. A door or window shows what the push said until a read catches up (at
  most 60 s).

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
- Open (`2`) has been seen live on a door; active (`4`, motion) follows Alarm.com's
  numbering and has not yet been seen. Each zone shows its raw `adt_state` attribute so
  this can be checked.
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
