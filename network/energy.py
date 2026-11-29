"""External ESP32 "energy can": a skill must be granted by it before release.

The arena is the only qi authority. Its `controller:energy` snapshots (about
20Hz while playing) are mirrored to the ESP32, which grants a skill only when
the mirrored qi covers that skill's arena cost.

Serial line protocol (ASCII, newline terminated; qi in hundredths; see
docs/esp32_energy.md):
    PING                                   -> PONG <qi> <max>
    COST <LABEL> <cost>                    (no reply)
    SYNC <qi> <max> <imbalance> <infinite> (no reply)
    REQ <id> <LABEL>                       -> OK <id> <qi>  |  NO <id> <qi> <reason>
Unrelated lines (boot log, late replies to timed-out requests) are ignored.
"""
import threading
import time

from network.commands import Commands

DEFAULT_GATED = ("ATTACK_SKILL", "DEFENSE_SKILL", "CONTROL_SKILL", "ULTIMATE")
REASONS = {
    "QI": "not enough qi",
    "IMBALANCE": "imbalanced",
    "STALE": "no arena qi update; is the arena server up to date?",
    "UNKNOWN": "no cost for this label",
}


def centi(value):
    return round(float(value) * 100)


class EnergyLink:
    """Request/reply transport to the ESP32. Use from one thread only."""

    def __init__(self, url, baudrate=115200, timeout=.15, boot_wait=3.0, port=None):
        if port is None:
            import serial
            # serial_for_url also accepts socket://host:port for a Wi-Fi bridge.
            port = serial.serial_for_url(url, baudrate=baudrate, timeout=.01)
        self.port = port
        self.timeout = timeout
        self.buffer = b""
        self.next_id = 1
        self.energy = None
        self.capacity = None
        try:
            self._handshake(boot_wait)
        except Exception:
            self.close()
            raise

    def _handshake(self, boot_wait):
        # Many ESP32 boards reboot when the port opens; retry PING until boot ends.
        deadline = time.monotonic() + boot_wait
        while time.monotonic() < deadline:
            self._write("PING")
            try:
                parts = self._wait(lambda p: p[0] == "PONG" and len(p) >= 3, .25)
            except TimeoutError:
                continue
            self.energy, self.capacity = int(parts[1]) / 100, int(parts[2]) / 100
            return
        raise RuntimeError("ESP32 energy can did not answer PING")

    def _write(self, line):
        self.port.write((line + "\n").encode("ascii"))

    def _lines(self):
        self.buffer += self.port.read(max(1, self.port.in_waiting))
        while b"\n" in self.buffer:
            line, self.buffer = self.buffer.split(b"\n", 1)
            parts = line.decode("ascii", "replace").split()
            if parts:
                yield parts

    def _wait(self, match, timeout=None):
        deadline = time.monotonic() + (self.timeout if timeout is None else timeout)
        while time.monotonic() < deadline:
            for parts in self._lines():
                try:
                    if match(parts):
                        return parts
                except (IndexError, ValueError):
                    continue
        raise TimeoutError("ESP32 energy can timed out")

    def cost(self, label, cost):
        self._write(f"COST {label} {centi(cost)}")

    def sync(self, qi, capacity, imbalance, infinite):
        self._write(f"SYNC {centi(qi)} {centi(capacity)} {int(bool(imbalance))} {int(bool(infinite))}")
        self.energy, self.capacity = float(qi), float(capacity)

    def request(self, label):
        """Return (granted, reason). Raises TimeoutError if the ESP32 is silent."""
        ticket = self.next_id
        self.next_id += 1
        self._write(f"REQ {ticket} {label}")
        parts = self._wait(lambda p: p[0] in ("OK", "NO") and int(p[1]) == ticket and len(p) >= 3)
        self.energy = int(parts[2]) / 100
        return parts[0] == "OK", parts[3] if len(parts) > 3 else ""

    def close(self):
        try:
            self.port.close()
        except Exception:
            pass


class EnergyGate:
    """Mirror arena qi to the ESP32 and mask skill labels it does not grant.

    A granted press is asked once and kept while held. A press ends only after
    the label has been absent for `release` seconds, mirroring the arena's
    6-tick re-arm, so recognition flicker does not re-ask. A denied press is
    asked again every `retry` seconds while held; the arena has only seen NONE,
    so a later grant still reaches it as a fresh press.
    """

    def __init__(self, link, gated=DEFAULT_GATED, release=.12, retry=.1,
                 fail_open=False, clock=time.monotonic, log=print):
        self.link = link
        self.gated = frozenset(gated)
        self.release = release
        self.retry = retry
        self.fail_open = fail_open
        self.clock = clock
        self.log = log
        self.lock = threading.Lock()
        self.latest = None       # newest controller:energy, set from the Socket.IO thread
        self.costs = {}          # label -> cost last sent to the ESP32
        self.decisions = {}      # label -> granted for the current press
        self.asked = {}          # label -> time of the last request
        self.absent_since = {}   # label -> time it disappeared
        self.last_error = float("-inf")

    def reset(self):
        """Arena context changed: forget presses."""
        self.decisions.clear()
        self.asked.clear()
        self.absent_since.clear()

    def on_energy(self, value):
        """Socket.IO `controller:energy` handler; serial I/O is deferred to filter()."""
        with self.lock:
            self.latest = value

    def filter(self, commands: Commands) -> Commands:
        now = self.clock()
        self._sync(now)
        present = [v for v in (commands.left, commands.right, commands.both) if v in self.gated]
        for label in list(self.decisions):
            if label in present:
                self.absent_since.pop(label, None)
            elif now - self.absent_since.setdefault(label, now) >= self.release:
                del self.decisions[label]
                del self.absent_since[label]
                self.asked.pop(label, None)
        for label in present:
            granted = self.decisions.get(label)
            if granted is None or (not granted and now - self.asked[label] >= self.retry):
                self.decisions[label] = self._ask(label, now, granted is None)

        def mask(value):
            return "NONE" if value in self.gated and not self.decisions.get(value) else value
        return Commands(mask(commands.left), mask(commands.right), mask(commands.both))

    def _sync(self, now):
        with self.lock:
            value, self.latest = self.latest, None
        if not isinstance(value, dict):
            return
        try:
            for label, cost in (value.get("costs") or {}).items():
                if self.costs.get(label) != cost:
                    self.link.cost(label, cost)
                    self.costs[label] = cost
            self.link.sync(value["qi"], value["max"], value.get("imbalance"), value.get("infinite"))
        except (KeyError, TypeError, ValueError) as exc:
            self._error(now, f"bad controller:energy {exc!r}")
        except Exception as exc:
            self._error(now, exc)

    def _ask(self, label, now, first):
        self.asked[label] = now
        try:
            granted, reason = self.link.request(label)
        except Exception as exc:
            self._error(now, exc)
            return self.fail_open
        if granted:
            self.log(f"Energy granted: {label} (qi={self.link.energy:g})")
        elif first:
            self.log(f"Energy denied: {label} (qi={self.link.energy:g}, {REASONS.get(reason, reason)})")
        return granted

    def _error(self, now, exc):
        if now - self.last_error >= 2:
            self.log(f"Energy can error: {exc}; {'allowing' if self.fail_open else 'blocking'} skills")
            self.last_error = now
