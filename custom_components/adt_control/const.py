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
