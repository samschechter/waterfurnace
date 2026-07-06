"""Client for WaterFurnace Symphony geothermal systems."""

import copy
import json
import logging
import ssl
import threading
import time

import requests
import websocket

_LOGGER = logging.getLogger(__name__)

USER_AGENT = "Mozilla/5.0 (X11; Linux x86_64; rv:142.0) Gecko/20100101 Firefox/142.0"
WF_LOGIN_URL = "https://symphony.mywaterfurnace.com/account/login"
WF_WS_URL = "wss://awlclientproxy.mywaterfurnace.com/"
GS_LOGIN_URL = "https://symphony.mygeostar.com/account/login"
GS_WS_URL = "wss://awlclientproxy.mygeostar.com/"

FURNACE_MODE = (
    "Standby",
    "Fan Only",
    "Cooling 1",
    "Cooling 2",
    "Reheat",
    "Heating 1",
    "Heating 2",
    "E-Heat",
    "Aux Heat",
    "Lockout",
)

FAILED_LOGIN = (
    "Your login failed. Please check your email address / password and try again."
)

TIMEOUT = 30
RETRY_INTERVAL = 30
MAX_RETRY_INTERVAL = 300

WRITE_REQUEST = {
    "cmd": "write",
    "tid": None,
    "awlid": None,
}

DATA_REQUEST = {
    "cmd": "read",
    "tid": None,
    "awlid": None,
    "zone": 0,
    "rlist": [  # the list of sensors to return readings for
        "compressorpower",
        "fanpower",
        "auxpower",
        "looppumppower",
        "totalunitpower",
        "AWLABCType",
        "ModeOfOperation",
        "ActualCompressorSpeed",
        "AirflowCurrentSpeed",
        "AuroraOutputEH1",
        "AuroraOutputEH2",
        "AuroraOutputCC",
        "AuroraOutputCC2",
        "TStatDehumidSetpoint",
        "TStatHumidSetpoint",
        "TStatRelativeHumidity",
        "LeavingAirTemp",
        "TStatRoomTemp",
        "EnteringWaterTemp",
        "AOCEnteringWaterTemp",
        "LeavingWaterTemp",
        "WaterFlowRate",
        "lockoutstatus",
        "lastfault",
        "lastlockout",
        "humidity_offset_settings",
        "humidity",
        "outdoorair",
        "homeautomationalarm1",
        "homeautomationalarm2",
        "roomtemp",
        "activesettings",
        "TStatActiveSetpoint",
        "TStatMode",
        "TStatHeatingSetpoint",
        "TStatCoolingSetpoint",
        "AWLTStatType",
        "iz2_z1_activesettings",
        "iz2_z2_activesettings",
        "iz2_z1_roomtemp",
        "iz2_z2_roomtemp",
    ],
    "source": "tstat",
}


class WFException(Exception):
    pass


class WFCredentialError(WFException):
    pass


class WFWebsocketClosedError(WFException):
    pass


class WFError(WFException):
    pass


class SymphonyGeothermal:
    def __init__(self, login_url, ws_url, user, passwd, max_fails=5, device=0):
        self.login_url = login_url
        self.ws_url = ws_url
        self.user = user
        self.passwd = passwd
        self.device = device
        self.gwid = None
        self.sessionid = None
        self.locations = None
        self.ws = None
        self.data = None
        self.tid = 0
        self.max_fails = max_fails
        # Serializes websocket request/response pairs; reads run on the
        # polling thread while writes arrive from Home Assistant's
        # executor threads.
        self._lock = threading.Lock()

    def __repr__(self):
        return f"<Symphony user={self.user}>"

    def next_tid(self):
        self.tid = (self.tid + 1) % 100

    def _get_session_id(self):
        data = dict(
            emailaddress=self.user, password=self.passwd, op="login", redirect="/"
        )
        headers = {
            "user-agent": USER_AGENT,
        }

        res = requests.post(
            self.login_url,
            data=data,
            headers=headers,
            cookies={
                "legal-acknowledge": "yes",
                "energy-base-price": "0.15",
                "temp_unit": "f",
            },
            timeout=TIMEOUT,
            allow_redirects=False,
        )
        try:
            self.sessionid = res.cookies["sessionid"]
        except KeyError:
            _LOGGER.error(
                "Did not find expected session cookie, login failed."
                " A lot of debug info coming..."
            )
            _LOGGER.debug(f"Response: {res}")
            _LOGGER.debug(f"Response Cookies: {res.cookies}")
            _LOGGER.debug(f"Response Content: {res.content}")
            if FAILED_LOGIN in res.text:
                _LOGGER.error(
                    "Failed to log in, are you sure your user / password are correct"
                )
                raise WFCredentialError
            raise WFError

    def _login_ws(self):
        # The following is needed to allow legacy negotiation because
        # WF is kind of slow in updating infrastructure
        sslopt = {}
        ctx = ssl.create_default_context(ssl.Purpose.SERVER_AUTH)
        ctx.options |= 0x4  # OP_LEGACY_SERVER_CONNECT
        sslopt.update({"context": ctx})

        self.ws = websocket.create_connection(
            self.ws_url, timeout=TIMEOUT, sslopt=sslopt
        )
        login = {
            "cmd": "login",
            "tid": self.tid,
            "source": "tstat",
            "sessionid": self.sessionid,
        }
        self.ws.send(json.dumps(login))
        recv = self.ws.recv()
        data = json.loads(recv)
        _LOGGER.debug("Login response: %s", data)

        # An expired or rejected session comes back without the expected
        # payload; surface that as a WFError so callers retry the login
        # instead of crashing on a KeyError.
        try:
            self.locations = data["locations"]
            self.gwid = data["locations"][0]["gateways"][self.device]["gwid"]
        except (KeyError, IndexError, TypeError) as err:
            raise WFError(f"Unexpected websocket login response: {data}") from err

        self.data = data
        self.next_tid()

    def login(self):
        with self._lock:
            self._get_session_id()
            # reset the transaction id if we start over
            self.tid = 1
            self._login_ws()

        return self.data

    def _abort(self, *args, **kwargs):
        _LOGGER.warning("Timeout on websocket request. Aborting websocket")
        try:
            self.ws.abort()
        except Exception:
            _LOGGER.exception("Can't abort, this might be interesting....")

    def _request(self, template, extra=None):
        """Send one request and decode the response. Caller must hold the lock."""
        req = copy.deepcopy(template)
        req["tid"] = self.tid
        req["awlid"] = self.gwid
        if extra:
            req.update(extra)

        _LOGGER.debug("Req: %s", req)
        timer = threading.Timer(10.0, self._abort)
        timer.start()
        try:
            self.ws.send(json.dumps(req))
            raw = self.ws.recv()
        except websocket.WebSocketException as err:
            raise WFWebsocketClosedError(
                "Websocket closed, probably from a timeout"
            ) from err
        except Exception as err:
            raise WFWebsocketClosedError(f"Websocket request failed: {err}") from err
        finally:
            timer.cancel()

        self.next_tid()
        try:
            decoded = json.loads(raw)
        except ValueError as err:
            raise WFWebsocketClosedError(
                f"Unable to decode data as json: {raw}"
            ) from err

        _LOGGER.debug("Resp: %s", decoded)
        if decoded.get("err"):
            raise WFError(decoded["err"])
        return decoded

    def read(self, gwid=None):
        with self._lock:
            if gwid is not None:
                self.gwid = gwid
            return WFReading(self._request(DATA_REQUEST))

    def write(self, request_data, gwid=None):
        with self._lock:
            if gwid is not None:
                self.gwid = gwid
            self._request(WRITE_REQUEST, request_data)
            return True

    def read_with_retry(self, gwid=None):
        """Read, transparently logging back in and retrying on failure."""
        fails = 0
        while True:
            try:
                if fails:
                    self.login()
                    _LOGGER.info("Reconnected to furnace")
                return self.read(gwid)
            except WFCredentialError:
                # The site rejected the credentials; retrying won't help.
                raise
            except (WFException, requests.exceptions.RequestException) as err:
                fails += 1
                if fails > self.max_fails:
                    raise WFWebsocketClosedError(
                        "Failed to refresh credentials after retries"
                    ) from err
                delay = min(fails * RETRY_INTERVAL, MAX_RETRY_INTERVAL)
                _LOGGER.warning(
                    "Read failed (attempt %s of %s), reconnecting in %ss: %s",
                    fails,
                    self.max_fails,
                    delay,
                    err,
                )
                time.sleep(delay)


class WaterFurnace(SymphonyGeothermal):
    def __init__(self, user, passwd, max_fails=5, device=0):
        super().__init__(WF_LOGIN_URL, WF_WS_URL, user, passwd, max_fails, device)


class GeoStar(SymphonyGeothermal):
    def __init__(self, user, passwd, max_fails=5, device=0):
        super().__init__(GS_LOGIN_URL, GS_WS_URL, user, passwd, max_fails, device)


class WFReading:
    def __init__(self, data=None):
        data = data or {}
        self.zone = data.get("zone", 0)
        self.err = data.get("err", "")
        self.awlid = data.get("awlid", "")
        self.tid = data.get("tid", 0)

        # power (Watts)
        self.compressorpower = data.get("compressorpower")
        self.fanpower = data.get("fanpower")
        self.auxpower = data.get("auxpower")
        self.looppumppower = data.get("looppumppower")
        self.totalunitpower = data.get("totalunitpower")

        # modes (0 - 10)
        self.modeofoperation = data.get("modeofoperation")

        # active mode, heat=3, cool=2, off=0
        self.activemode = data.get("activesettings", {}).get("activemode")
        self.activesettings = data.get("activesettings", {})

        # fan speed (0 - 10)
        self.airflowcurrentspeed = data.get("airflowcurrentspeed")

        # compressor speed
        self.actualcompressorspeed = data.get("actualcompressorspeed")

        # humidity (%)
        self.tstatdehumidsetpoint = data.get("tstatdehumidsetpoint")
        self.tstathumidsetpoint = data.get("tstathumidsetpoint")
        self.tstatrelativehumidity = data.get("tstatrelativehumidity")

        # temps (degrees F)
        self.leavingairtemp = data.get("leavingairtemp")
        self.tstatroomtemp = data.get("tstatroomtemp")
        self.enteringwatertemp = data.get("enteringwatertemp")
        self.leavingwatertemp = data.get("leavingwatertemp")

        # setpoints (degrees F)
        self.tstatheatingsetpoint = data.get("tstatheatingsetpoint")
        self.tstatcoolingsetpoint = data.get("tstatcoolingsetpoint")
        self.tstatactivesetpoint = data.get("tstatactivesetpoint")

        # Loop water flow rate (gallons per minute)
        self.waterflowrate = data.get("waterflowrate")

        # IZ2 zones are absent on non-zoned systems
        self.zones = {}
        for zonenumber in (1, 2):
            zone = data.get(f"iz2_z{zonenumber}_activesettings")
            if zone is None:
                continue
            zone["roomtemp"] = data.get(f"iz2_z{zonenumber}_roomtemp")
            self.zones[f"z{zonenumber}"] = zone

    @property
    def mode(self):
        return FURNACE_MODE[self.modeofoperation]

    def __repr__(self):
        return (
            "<FurnaceReading power=%d, mode=%s, looptemp=%.1f, "
            "airtemp=%.1f, roomtemp=%.1f, setpoint=%d>"
            % (
                self.totalunitpower,
                self.mode,
                self.enteringwatertemp,
                self.leavingairtemp,
                self.tstatroomtemp,
                self.tstatactivesetpoint,
            )
        )
