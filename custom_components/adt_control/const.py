"""Constants for the ADT Control integration."""

from datetime import timedelta
import logging

DOMAIN = "adt_control"
LOGGER = logging.getLogger(__package__)
MANUFACTURER = "ADT"

CONF_SYSTEM_ID = "system_id"
# The value of control.adt.com's twoFactorAuthenticationId cookie for the device HA
# was trusted as. Sent on every login so 2FA is not asked again.
CONF_TRUST_COOKIE = "trust_cookie"

# Name HA's trusted device gets in ADT Control's trusted-device list.
TRUSTED_DEVICE_NAME = "Home Assistant"

# Push over the websocket carries the fast changes; the poll is the fallback and keeps
# the session alive (an idle browser session was logged out within about 20 minutes,
# 2026-12-07).
SCAN_INTERVAL = timedelta(seconds=60)

# Seconds after an arm/disarm command at which to poll again. The command's own reply
# already carries the new state; these catch the end of the exit delay or a panel
# that refused late.
COMMAND_FOLLOW_UP_DELAYS = (5, 30, 90)

# Push EventType for a zone opened and shut again before the panel reported the open.
# It arrives after the close, and devices/sensors reads "closed" throughout (seen live
# 2026-12-21 for opens of 30 s and less), so a refresh never shows it.
EVENT_OPENED_CLOSED = 100
# Seconds such a zone shows as open, so "door opened" automations still fire.
OPENED_CLOSED_PULSE = 1.0
EVENT_OPENED = 15
EVENT_CLOSED = 0
# The read right after an Opened/Closed push can still return the old state (seen live
# 2026-12-21: a Closed push, then "open" from a read 0.1 s later, for 18 s). The pushed
# state is shown until a read started at least PUSHED_STATE_SETTLE seconds after the
# push agrees with it, or the first read after PUSHED_STATE_HOLD seconds. Extra reads
# at PUSHED_STATE_READS seconds let it end by agreement.
PUSHED_STATE_SETTLE = 20.0
PUSHED_STATE_READS = (21, 40)
PUSHED_STATE_HOLD = 60.0
