"""Support for Waterfurnaces."""

from datetime import timedelta
import logging
import threading

import voluptuous as vol

from homeassistant.components import persistent_notification
from homeassistant.const import (
    CONF_PASSWORD,
    CONF_USERNAME,
    EVENT_HOMEASSISTANT_STOP,
    Platform,
)
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import config_validation as cv, discovery
from homeassistant.helpers.dispatcher import dispatcher_send
from homeassistant.helpers.typing import ConfigType

from .waterfurnace import (
    WaterFurnace,
    WFCredentialError,
    WFException,
    WFReading,
)

_LOGGER = logging.getLogger(__name__)

DOMAIN = "waterfurnace"
UPDATE_TOPIC = f"{DOMAIN}_update"
SCAN_INTERVAL = timedelta(seconds=10)
ERROR_INTERVAL = timedelta(seconds=300)
MAX_ERROR_INTERVAL = timedelta(seconds=900)
MAX_FAILS = 10
NOTIFICATION_ID = "waterfurnace_website_notification"
NOTIFICATION_TITLE = "WaterFurnace website status"


CONFIG_SCHEMA = vol.Schema(
    {
        DOMAIN: vol.Schema(
            {
                vol.Required(CONF_PASSWORD): cv.string,
                vol.Required(CONF_USERNAME): cv.string,
            }
        )
    },
    extra=vol.ALLOW_EXTRA,
)


def setup(hass: HomeAssistant, base_config: ConfigType) -> bool:
    """Set up waterfurnace platform."""

    config = base_config[DOMAIN]

    username = config[CONF_USERNAME]
    password = config[CONF_PASSWORD]

    wfconn = WaterFurnace(username, password)
    # NOTE(sdague): login will throw an exception if this doesn't
    # work, which will abort the setup.
    try:
        login_resp = wfconn.login()
    except WFCredentialError:
        _LOGGER.error("Invalid credentials for waterfurnace login")
        return False
    except WFException:
        _LOGGER.exception("Failed to connect to the waterfurnace service")
        return False

    hass.data[DOMAIN] = WaterFurnaceData(hass, wfconn, login_resp)
    hass.data[DOMAIN].start()

    discovery.load_platform(hass, Platform.SENSOR, DOMAIN, {}, config)
    discovery.load_platform(hass, Platform.CLIMATE, DOMAIN, {}, config)
    return True


class WaterFurnaceData(threading.Thread):
    """WaterFurnace Data collector.

    This is implemented as a dedicated thread polling a websocket in a
    tight loop. The websocket will shut itself from the server side if
    a packet is not sent at least every 30 seconds. The reading is
    cheap, the login is less cheap, so keeping this open and polling
    on a very regular cadence is actually the least io intensive thing
    to do.
    """

    def __init__(self, hass, client, login_resp):
        """Initialize the data object."""
        super().__init__(daemon=True)
        self.hass = hass
        self.client = client
        self.unit = self.client.gwid
        self.data = None
        self.datas = {}
        self._shutdown = threading.Event()
        self._fails = 0
        self.gwids = [
            gateway["gwid"]
            for location in login_resp["locations"]
            for gateway in location["gateways"]
        ]

    def _read_all(self):
        """Read every gateway and notify its entities."""
        for gwid in self.gwids:
            self.data = self.client.read_with_retry(gwid)
            self.datas[gwid] = self.data
            dispatcher_send(self.hass, f"{UPDATE_TOPIC}-{gwid}")

    def _reconnect(self):
        """Reconnect on a failure."""

        self._fails += 1
        if self._fails > MAX_FAILS:
            _LOGGER.error("Failed to refresh login credentials. Thread stopped")
            persistent_notification.create(
                self.hass,
                (
                    "Error:<br/>Connection to waterfurnace website failed "
                    "the maximum number of times. Thread has stopped"
                ),
                title=NOTIFICATION_TITLE,
                notification_id=NOTIFICATION_ID,
            )

            self._shutdown.set()
            return

        # back off before the reconnect attempt, but wake immediately
        # if home assistant is shutting down
        delay = min(
            self._fails * ERROR_INTERVAL.total_seconds(),
            MAX_ERROR_INTERVAL.total_seconds(),
        )
        _LOGGER.debug("Sleeping %ss for fail # %s", delay, self._fails)
        if self._shutdown.wait(delay):
            return

        try:
            self.client.login()
            self._read_all()
        except WFException:
            _LOGGER.exception("Failed to reconnect attempt %s", self._fails)
        else:
            _LOGGER.debug("Reconnected to furnace")
            self._fails = 0

    def run(self):
        """Thread run loop."""

        @callback
        def register():
            """Connect to hass for shutdown."""

            def shutdown(event):
                """Shutdown the thread."""
                _LOGGER.debug("Signaled to shutdown")
                self._shutdown.set()
                self.join(10)

            self.hass.bus.async_listen_once(EVENT_HOMEASSISTANT_STOP, shutdown)

        self.hass.add_job(register)

        # This does a tight loop in sending read calls to the
        # websocket. That's a blocking call, which returns pretty
        # quickly (1 second). It's important that we do this
        # frequently though, because if we don't call the websocket at
        # least every 30 seconds the server side closes the
        # connection.
        while not self._shutdown.is_set():
            try:
                self._read_all()
            except WFException:
                # WFExceptions are things the WF library understands
                # that pretty much can all be solved by logging in and
                # back out again.
                _LOGGER.exception("Failed to read data, attempting to recover")
                self._reconnect()
            except Exception:
                # An unexpected error must not kill the thread; a dead
                # thread freezes every entity until HA is restarted.
                _LOGGER.exception(
                    "Unexpected error reading data, attempting to recover"
                )
                self._reconnect()
            else:
                self._fails = 0
                self._shutdown.wait(SCAN_INTERVAL.total_seconds())

        _LOGGER.debug("Graceful shutdown")
