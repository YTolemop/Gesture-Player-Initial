import pytest
from network.commands import Commands
from network.energy import EnergyGate, EnergyLink


class FakeCan:
    """Serial port double that follows the firmware protocol."""

    def __init__(self, chunk=4096, boot=b""):
        self.qi = 0
        self.max = 600
        self.imbalance = False
        self.infinite = False
        self.synced = False
        self.costs = {}
        self.chunk = chunk
        self.output = boot
        self.silent = False
        self.writes = []

    @property
    def in_waiting(self):
        return len(self.output)

    def read(self, size):
        size = min(size, self.chunk)
        data, self.output = self.output[:size], self.output[size:]
        return data

    def write(self, data):
        text = data.decode("ascii").strip()
        self.writes.append(text)
        if self.silent:
            return
        parts = text.split()
        if parts[0] == "PING":
            self.output += f"PONG {self.qi} {self.max}\n".encode()
        elif parts[0] == "SYNC":
            self.qi, self.max = int(parts[1]), int(parts[2])
            self.imbalance, self.infinite = parts[3] == "1", parts[4] == "1"
            self.synced = True
        elif parts[0] == "COST":
            self.costs[parts[1]] = int(parts[2])
        elif parts[0] == "REQ":
            ticket, cost = parts[1], self.costs.get(parts[2], -1)
            reason = ("STALE" if not self.synced else "UNKNOWN" if cost < 0 else
                      "" if cost == 0 or self.infinite else
                      "IMBALANCE" if self.imbalance else "QI" if self.qi < cost else "")
            if reason:
                self.output += f"NO {ticket} {self.qi} {reason}\n".encode()
            else:
                if cost > 0 and not self.infinite:
                    self.qi -= cost
                self.output += f"OK {ticket} {self.qi}\n".encode()

    def close(self):
        pass

    def sent(self, kind):
        return [w for w in self.writes if w.startswith(kind)]


class Clock:
    def __init__(self):
        self.now = 100.0

    def __call__(self):
        return self.now


COSTS = {"JUMP": 0, "NORMAL_ATTACK": 0, "ATTACK_SKILL": 3, "DEFENSE_SKILL": 1,
         "CONTROL_SKILL": 2, "ULTIMATE": 3}


def energy(qi, **extra):
    return {"protocolVersion": 1, "matchId": "m", "generation": 1, "tick": 1,
            "qi": qi, "max": 6, "imbalance": False, "infinite": False,
            "costs": COSTS, **extra}


def gate(can=None, **kwargs):
    can = can or FakeCan()
    clock = Clock()
    link = EnergyLink("fake", port=can, timeout=.05, boot_wait=.5)
    return EnergyGate(link, clock=clock, log=lambda *_: None, **kwargs), clock, can


def test_handshake_skips_boot_noise_and_partial_lines():
    can = FakeCan(chunk=3, boot=b"\x00rst:0x1 boot\nREADY 0 600\n")
    can.qi = 250
    link = EnergyLink("fake", port=can, timeout=.05, boot_wait=.5)
    assert (link.energy, link.capacity) == (2.5, 6)


def test_silent_device_fails_to_connect():
    can = FakeCan()
    can.silent = True
    with pytest.raises(RuntimeError):
        EnergyLink("fake", port=can, timeout=.05, boot_wait=.3)


def test_arena_snapshot_is_mirrored_and_costs_sent_only_on_change():
    g, _, can = gate()
    g.on_energy(energy(2.53))
    g.filter(Commands())
    assert can.sent("SYNC") == ["SYNC 253 600 0 0"]
    assert sorted(can.sent("COST")) == sorted(f"COST {k} {v * 100}" for k, v in COSTS.items())
    g.on_energy(energy(2.6, costs={**COSTS, "ATTACK_SKILL": 2}))
    g.filter(Commands())
    assert can.sent("COST")[-1] == "COST ATTACK_SKILL 200"
    assert len(can.sent("COST")) == len(COSTS) + 1
    assert g.link.energy == 2.6


def test_grant_uses_the_arena_cost_of_the_chosen_skill():
    g, _, can = gate()
    g.on_energy(energy(2.5))
    assert g.filter(Commands(right="ATTACK_SKILL")) == Commands()
    g.reset()
    g.on_energy(energy(3))
    assert g.filter(Commands(right="ATTACK_SKILL")) == Commands(right="ATTACK_SKILL")


def test_holding_a_granted_press_asks_once():
    g, clock, can = gate()
    g.on_energy(energy(6))
    for _ in range(5):
        assert g.filter(Commands("MOVE_LEFT", "DEFENSE_SKILL")) == Commands("MOVE_LEFT", "DEFENSE_SKILL")
        clock.now += .03
    assert len(can.sent("REQ")) == 1


def test_denied_press_retries_while_held_and_fires_once_qi_arrives():
    g, clock, can = gate()
    g.on_energy(energy(1))
    assert g.filter(Commands("BLOCK", "CONTROL_SKILL")) == Commands("BLOCK", "NONE")
    clock.now += .05
    g.filter(Commands("BLOCK", "CONTROL_SKILL"))
    assert len(can.sent("REQ")) == 1
    g.on_energy(energy(2))
    clock.now += .06
    assert g.filter(Commands("BLOCK", "CONTROL_SKILL")) == Commands("BLOCK", "CONTROL_SKILL")
    assert len(can.sent("REQ")) == 2


def test_imbalance_blocks_costly_skills_and_infinite_allows_them():
    g, _, can = gate()
    g.on_energy(energy(6, imbalance=True))
    assert g.filter(Commands(right="DEFENSE_SKILL")) == Commands()
    g.reset()
    g.on_energy(energy(0, infinite=True))
    assert g.filter(Commands(both="ULTIMATE")) == Commands(both="ULTIMATE")


def test_no_arena_snapshot_blocks_skills():
    g, _, _ = gate()
    assert g.filter(Commands(right="ATTACK_SKILL")) == Commands()


def test_ungated_labels_never_ask():
    g, _, can = gate()
    assert g.filter(Commands("JUMP", "NORMAL_ATTACK")) == Commands("JUMP", "NORMAL_ATTACK")
    assert can.sent("REQ") == []


def test_flicker_keeps_press_and_release_allows_next_press():
    g, clock, can = gate()
    g.on_energy(energy(6))
    g.filter(Commands(right="DEFENSE_SKILL"))
    clock.now += .05
    g.filter(Commands())
    clock.now += .05
    g.filter(Commands(right="DEFENSE_SKILL"))
    assert len(can.sent("REQ")) == 1
    clock.now += .05
    g.filter(Commands())
    clock.now += .2
    g.filter(Commands())
    g.on_energy(energy(6))
    g.filter(Commands(right="DEFENSE_SKILL"))
    assert len(can.sent("REQ")) == 2


def test_silent_device_blocks_by_default_or_allows_when_fail_open():
    for fail_open, expected in ((False, Commands()), (True, Commands(right="ATTACK_SKILL"))):
        g, _, can = gate(fail_open=fail_open)
        can.silent = True
        assert g.filter(Commands(right="ATTACK_SKILL")) == expected


def test_malformed_snapshot_is_ignored():
    g, _, can = gate()
    for value in ({"qi": 3}, None, "qi"):
        g.on_energy(value)
        g.filter(Commands())
    assert can.sent("SYNC") == []
