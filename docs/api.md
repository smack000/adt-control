# ADT Control web API — reverse-engineered notes

Captured 2026-12-07 from a logged-in browser session on `https://control.adt.com/web/system/home`
(the author's system) and from the portal's own JS bundles (`/web/system/assets/chunk.*.js`).
`disarm` and `armAway` were exercised once each on the author's real panel (Jack's OK,
2026-12-07, ~15:35 local) and recorded; the panel was left Armed Away as found.

## What the platform is

ADT Control is Alarm.com's customer site, white-labelled. Same Ember app, same JSON:API
(`application/vnd.api+json`), same model names (`devices/partition`, `devices/sensor`,
`systems/system`). Every REST call stays on **`control.adt.com`**.

**One exception: live push.** `GET /web/api/websockets/token` returns
`{ value: <token>, metaData: { endpoint: "wss://webskt.alarm.com:8443/" } }` — the websocket
is on an `alarm.com` host. A polling-only integration never touches it.

## Auth

**Login form** (on `https://www.adt.com/control-login`) POSTs to
`https://control.adt.com/login.asp` with:

| field | value |
|---|---|
| `JavaScriptTest` | hidden, set by page JS |
| `cookieTest` | hidden |
| `loginFolder` | hidden — the ADT branding folder |
| `login` | username |
| `password` | password |
| `remember_me` | checkbox |
| `submit_banner_form` | submit |

Field values the page sends: `JavaScriptTest=1` and `cookieTest=1` (set by its
`doLoginTimeChecks()` on submit), `loginFolder=https://www.adt.com/control-login`,
`remember_me` checked (the box was ticked on the last login), `submit_banner_form=Login`.

A plain `GET https://control.adt.com/login.asp` 302s to `www.alarm.com` — the login has to be
a POST. `www.adt.com` itself answers 403 to curl (Akamai), but the integration never needs
it: it POSTs straight to `control.adt.com/login.asp`.

**Headless login works** (`tools/probe_login.py`, run by Jack 2026-12-07, Python `requests`,
Chrome User-Agent, `Origin`/`Referer` = `https://www.adt.com`). No bot block. Redirect chain
from an **untrusted** client:

```
302 control.adt.com/login.asp                 sets BIGipServer~…, loginFolder
302 control.adt.com/web/Default.aspx?…        sets ASP.NET_SessionId, afg, auth_CustomerDotNet,
                                              adc_e_loggedInAsSubscriber, cookieTest, fromASP,
                                              loginFolder, twoFactorAuthenticationId
302 control.adt.com/web/DetermineLandingPage.aspx
302 control.adt.com/web/system-install
200 control.adt.com/web/system-install/       sets afg (again)
```

After that, `/web/api/identities` and the 2FA record answer `200`, but **data calls answer
`409`** (`availableSystemItems`) until 2FA is done. The browser, which is trusted, lands on
`/web/system/home` instead.

### 2FA

Record: `GET /web/api/engines/twoFactorAuthentication/twoFactorAuthentications/{identityId}`.
Attributes seen: `enabledTwoFactorTypes` (bitmask; **2** on this account), `selectedTypeOf2FA`
(0), `isCurrentDeviceTrusted`, `currentDeviceName`, `valid2FAPermissions`, `smsMobileNumber`,
`whatsAppNumber`, `email`, `canReset2FA`, `showSuggestedSetup`, `canSkipSuggestedSetup`.

The type bits (`AUTHENTICATOR`, `SMS`, `EMAIL`, `WHATSAPP`) come from server-side
`engineConfig.twoFactorAuthentication…`, not from the bundle. Alarm.com's usual values are
app = 1, **SMS = 2**, email = 4. **SMS = 2 confirmed**: `typeOf2FA: 2` verified an SMS code
(2026-12-07).

Calls (all `POST {record}/{action}`, JSON body), from the bundle:

| action | body |
|---|---|
| `sendTwoFactorAuthenticationCodeViaSms` | `{isResend: bool}` |
| `sendTwoFactorAuthenticationCodeViaEmail` | `{isResend: bool}` |
| `sendTwoFactorAuthenticationCodeViaWhatsApp` | `{phoneNumber, country, isResend}` |
| `verifyTwoFactorCode` | `{code, typeOf2FA}` |
| `trustTwoFactorDevice` | `{deviceName}` |
| `skipTwoFactorSetup` | none |
| `reset2FA` | none |

Expected flow for the integration: login → if `isCurrentDeviceTrusted` false and a data call
answers 409 → send code → user types it in the config flow → verify → trust as
"Home Assistant" → keep the **`twoFactorAuthenticationId`** cookie in the config entry and
send it on every later login.

**Confirmed 2026-12-07** (`probe_login.py --2fa`, then `--trusted`):

- `sendTwoFactorAuthenticationCodeViaSms`, `verifyTwoFactorCode {code, typeOf2FA: 2}` and
  `trustTwoFactorDevice {deviceName}` all answered `200`; data calls went `409` → `200` in the
  same session.
- **Neither verify nor trust sets a cookie.** The `twoFactorAuthenticationId` cookie is the
  one set at login hop [1] (64 chars); trusting marks *that* id as trusted on the server.
  So: keep the value from the login, not from the trust response.
- Next login sending that cookie: `isCurrentDeviceTrusted: true`, landing page
  `/web/system/` (no `system-install` hop), data calls `200` at once. No code needed.
- The trusted login sets `twoFactorAuthenticationId` again at hop [1]. Unknown whether the
  value changes; the integration should store whatever comes back, each login.
- The probe's trusted device shows in ADT Control as "adt-control probe".

**Every API call needs two things:**

1. the session cookies set at login;
2. header **`ajaxrequestuniquekey: <value of the afg cookie, URL-decoded>`**. Without it every
   `/web/api/*` call answers `403 {"errors":[{"detail":"NotAllowed"}]}`.

Plus `Accept: application/vnd.api+json`.

**Session keepalive** (recorded): `POST /web/KeepAlive.aspx?timestamp=<ms epoch>`, no body,
answers `{"status":1}`. Timeout value not yet read.

**Session expiry looks like this**: the first time Disarm was clicked (session idle for a
while) the app redirected to
`https://www.adt.com/control-login?m=logout&ReturnUrl=/web/system/home&customer_id=<systemId>&forceReload=true`
and the command was **not** applied (partition still `state` 3 after re-login). An
integration must treat a command that ends in a login redirect / 401 / 403 as failed,
re-login, and retry once.

That was the **browser's** view (a page redirect). What an expired session answers to a
`/web/api` call has **not been recorded**. What the integration does (after the
2026-12-07 and 2026-12-08 reviews):

- **401, 403 or a redirect** on any call: first `GET /web/api/identities`. If that
  answers, the session works and only this path refused: a read fails, a command is
  reported as refused, and no password is posted. Otherwise log in again. Callers that
  hit one expired session at the same time share one login.
- **A command** after a re-login is **not re-sent blind**: the partition is read first,
  and the command is sent again unless the panel is already settled in the target
  state (`state` and `desiredState` both the target) with no active alarm. A disarm
  cancels an alarm on a disarmed panel, so it always goes out then. If the fresh
  session rejects it too, it is reported as refused, with no further login.
- **The same reply after a re-login** keeps the session if `identities` still answers
  (the path refuses); otherwise the session is dropped and the login back-off starts.
- **409** means 2FA is required **only on a read**. A 409 to a POST is a refusal like
  any other 4xx; the next poll still detects lost trust.
- **5xx or a non-JSON reply** is an outage, not an expiry: no re-login. A GET that answers
  200 non-JSON **3 times in a row** (any other outcome resets the count) forces one
  re-login, in case that is what expiry looks like. If the fresh session gives the same
  reply, the login back-off starts.
- **A POST answered 4xx**, JSON or not, is a refusal (a wrong 2FA code, a rejected
  command). **A command answered 5xx, non-JSON 2xx, or 200 with another `desiredState`**
  is reported as unconfirmed and followed by polls at 5, 30 and 90 s. Only a reply whose
  `desiredState` is the target counts as success.
- **Login**: anything other than 200 on a `/web/system*` path with an `afg` cookie is
  treated as a **refused password and never posted again** until reauth. This includes
  a 429 or an Akamai 403 at login, so either of those needs a manual reauth. A 5xx or
  network error is not latched but starts a back-off of **60 s, doubling with each
  failure in a row up to 30 min**, kept across new clients.
- **A failed poll**: zones go unavailable; the alarm panel shows **unknown but stays
  available**, because HA silently skips unavailable entities in service calls and an
  "arm when we leave" automation would do nothing.

**Bot management**: `adt.com` sets Akamai Bot Manager cookies (`_abck`, `bm_sz`, `bm_sv`,
`bm_mi`). Unknown yet whether `control.adt.com/login.asp` rejects a non-browser POST. This is
the biggest risk to a headless integration.

## Read endpoints (all GET, all verified 200)

| path | returns |
|---|---|
| `/web/api/identities` | the logged-in user; relationships `selectedSystem`, `profile`, `dealer` |
| `/web/api/systems/availableSystemItems` | systems on the login (id, name, `isSelected`) |
| `/web/api/systems/systems/{systemId}` | `systems/system`: `unitId`, `primaryPartitionId`, relationship lists for every device class (`partitions`, `sensors`, `locks`, `lights`, `thermostats`, `garageDoors`, `scenes`, `imageSensors`, `waterSensors`, …) |
| `/web/api/devices/partitions/{unitId}-{deviceId}` | the alarm partition (see below) |
| `/web/api/devices/sensors?ids[]={unitId}-{n}&ids[]=…` | sensors, batch |
| `/web/api/devices/stateInfos/{unitId}-{deviceId}-{n}` | `issues`, `stateTransitionDate` |
| `/web/api/automation/scenes?ids[]=…` | scenes: `name`, `canBeExecuted`, `hasDisarmAction` |
| `/web/api/activity/historyEvents?includeCommands=false&numberOfEvents=N` | event log |
| `/web/api/activity/historyEvents/getTodaysEvents` | today's events |
| `/web/api/systems/systems/{systemId}/getLastSignificantEvent` | last significant event |
| `/web/api/imageSensor/imageSensors/{id}` · `/imageSensorImages/getRecentImages` | image sensor |
| `/web/api/troubleConditions/troubleConditions` | trouble conditions |
| `/web/api/websockets/token` | websocket token + endpoint (see above) |

Device IDs are `"{unitId}-{deviceId}"` strings; system IDs are plain integers.

### Partition (`devices/partition`)

Key attributes: `state`, `desiredState`, `hasActiveAlarm`, `canChooseArmType`,
`extendedArmingOptions` (per target state, the allowed option enum values),
`hasOpenBypassableSensors`, `hasSensorInTroubleCondition`, `isMalfunctioning`,
`remoteCommandsEnabled`, `supportsNightArmingSchedules`.

**State enum** (observed: armed away → `3`; Alarm.com standard):
`0` unknown · `1` disarmed · `2` armed stay · `3` armed away · `4` armed night.

### Sensor (`devices/sensor`)

Key attributes: `description`, `deviceType`, `state`, `openClosedStatus`, `displayStateText`,
`isBypassed`, `supportsBypass`, `batteryLevelNull` (0–100, `null` if not battery),
`isMalfunctioning`, `isMonitoringEnabled`.

`deviceType` values seen on the author's system (zone names changed):

| deviceType | what | examples |
|---|---|---|
| 0 | unknown / generic | "Guest Bedroom - 1" |
| 1 | contact (door/window) | Front Door, Back Door, Garage Door |
| 2 | motion | Back Motion, Hall Motion |
| 5 | smoke / heat | 1ST FLOOR SMK, 1ST FLOOR Heat |
| 6 | CO | 1ST FLOOR CO |
| 9 | panic / fob buttons | Key Fob - 1 … 8 |
| 10 | keypad / panel | Keypad # 1 - 1, System |
| 19 | glass break | Basement Glass Break |
| 91 | image sensor | Back Entry |

`state` seen: `1` = closed/OK, `2` = open (a door held open, 2026-12-21), `3` = idle
(motion). TODO: capture the active (motion) value by
opening a door while polling.

## Command endpoints

The Ember models call `submitCustomApiCall(action, "POST", body)`, which posts to
`/web/api/{modelPath}/{id}/{action}`.

**Recorded live** (both `200`, sent via `fetch`, same `Accept` + `ajaxrequestuniquekey`
headers, `Content-Type: application/json`):

```
POST /web/api/devices/partitions/{unitId}-{partitionDeviceId}/disarm
POST /web/api/devices/partitions/{unitId}-{partitionDeviceId}/armAway
{"forceBypass":false,"noEntryDelay":false,"silentArming":false,"nightArming":false,
 "selectiveBypass":false,"forceArm":false,"statePollOnly":false}
```

The body is the same for disarm and arm. The response is the full updated
`devices/partition` JSON:API document; `state` and `desiredState` came back as the new
value immediately (`1` after disarm, `3` after armAway — before the exit delay ran out).

For the partition:

| action | when |
|---|---|
| `disarm` | `desiredState` → 1 |
| `armAway` | → 3 |
| `armStay` | → 2 |
| `clearPanelFaults` | "clear issues" prompt |
| `bypassSensors` | body `{bypass: "id|id", unbypass: "id|id"}` |

Arm body: `{ statePollOnly: false, forceBypass, noEntryDelay, silentArming, nightArming,
selectiveBypass, forceArm }` — defaults all `false` (`xe` in `chunk.8b4fc…`). Option enum →
key map: SilentArming → `silentArming`, NoEntryDelay → `noEntryDelay`, BypassSensors →
`forceBypass`, SelectivelyBypassSensors → `selectiveBypass`, NightArming → `nightArming`,
ForceArm → `forceArm`.

`armStay` is the same shape by the JS but was not exercised.

Arming options the UI offers (checkboxes on the Disarmed card): Silent Arming, No Entry
Delay, Force Bypass, Night Arming.

Scenes: the scene card calls `executeScene`; endpoint not yet traced.

## Websocket (live push) — decided: poll + websocket

From `chunk.8c47…` (`retrieveToken` / `socketConnect` / `handleMessage`):

1. `GET /web/api/websockets/token` → `{ value: <token>, metaData: { endpoint } }`;
   endpoint is `wss://webskt.alarm.com:8443/`.
2. Connect to **`{endpoint}?f=1&auth={token}`**.
3. Close code **1008** = token rejected → drop the token, fetch a new one. **Seen live
   2026-12-08: the server closes every connection with 1008 after 5 to 6 minutes** (the
   session itself stays valid; no re-login), so 1008 is how a token runs out. The
   integration reconnects at once with a new token when the connection had been up for
   2 minutes or more, and backs off otherwise. Any other close
   except 1000 → reconnect after `floor(1000 * max(rand * t + 5, 5))` ms where
   `t = min(1.5^(attempt-5) + 10, 50) - 5` (roughly 5–50 s, growing).
4. Each message is JSON with `UnitId` and `DeviceId` (device id = `"{UnitId}-{DeviceId}"`)
   plus one of these field sets, which decides its type:

| fields present | type |
|---|---|
| `EventType`, `EventValue`, `QstringForExtraData`, `EventDateUtc` | `event` |
| `EventType`, `CorrelatedEventId` | `monitoringEvent` |
| `Property`, `PropertyValue` | `propertyChange` |
| `FenceId`, `IsInsideNow` | `geofenceCrossing` |
| `NewState`, `FlagMask` | `statusUpdate` |
| `CorrelationId`, `FeatureSource`, `MessageData` | custom |

**`EventType` numbers** (resolved from the bundle's enum, 124 values; the ones that matter here):

| value | name | handled by |
|---|---|---|
| 0 | Closed | sensors |
| 15 | Opened | sensors |
| 13 | Bypassed | sensors |
| 35 | EndOfBypass | sensors |
| 653 | DeviceStateUnknown | sensors |
| 1 | Alarm | partition |
| 22 | PolicePanic | partition |
| 8 | Disarmed | partition |
| 9 | ArmedStay | partition |
| 10 | ArmedAway | partition |
| 113 | ArmedNight | partition |
| 62 | PendingAlarm | alarm banner |
| 238 | AlarmCancelled | alarm banner |
| 17 | AuxiliaryPanic | alarm banner |

Also seen live (2026-12-21): `100` OpenedClosed, `7` Tamper, `29` EndOfTampering.

The web app itself, on most messages, just re-fetches the model over REST; doing the same
(message → refresh that device) is the simplest correct client, with two exceptions
found live on 2026-12-21:

- **A quick open is one event.** A door opened and shut within the panel's reporting
  window (opens of 30 s and less) arrives as a single `EventType 100` after the close:
  `{"EventDateUtc":"...","UnitId":...,"DeviceId":2,"EventType":100,"EventValue":0.0,
  "CorrelatedId":null,"QstringForExtraData":null,"DeviceType":1}`. `devices/sensors`
  reads closed throughout. Longer opens arrive as `15` Opened then `0` Closed.
- **REST lags the push.** After a `0` Closed push at 12:11:46.985, a read 0.1 s later
  still returned open; it was correct by 18 s later.

The integration shows a `100` as open for 1 s, and holds a pushed Opened/Closed until a
read started 20 s or more after the push agrees (at most 60 s).

## Open questions

1. ~~2FA verify + trust~~ - confirmed; trusted cookie skips 2FA (2026-12-07).
2. ~~Non-browser login POST~~ - works, no Akamai block (2026-12-07).
3. Session timeout and whether `KeepAlive.aspx` extends it. Also **what an expired
   session answers to a `/web/api` call** (401? 403? 302? 200 HTML?) and what a
   **wrong password** answers at `login.asp`: both are handled by inference today.
4. Sensor active `state` value (walk past a motion while polling). Open = `2`, seen
   2026-12-21.
5. `armStay` and scene execution, not exercised.
