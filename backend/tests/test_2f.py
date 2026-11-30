"""Zweiter Lock-in für 2f, gleichzeitig mit 1f."""

import copy

import pytest

from instruments import lockins, real

from .conftest import advance, run_steps
from .test_split import Pool, split_cfg


class IO:
    def __init__(self, ans=None):
        self.log, self.ans = [], ans or {}

    def write(self, c):
        self.log.append(c)

    def query(self, c):
        self.log.append(c)
        return self.ans.get(c, "0")

    def close(self):
        pass


def test_detector_sr830_external_reference_and_harmonic():
    io = IO({"SNAP? 1,2,3,4": "1e-8,2e-8,2.24e-8,63", "FREQ?": "42"})
    d = lockins.Detector(io, "sr830")
    assert io.log == ["OUTX 1"]                                 # beim Start nichts umschalten
    d.set_detection(2, 1.0)
    assert io.log[1:3] == ["FMOD 0", "RSLP 1"] and "HARM 2" in io.log
    assert d.read()["f"] == 42.0
    with pytest.raises(IOError):
        d.set_drive(21, 1.0)                     # misst nur, treibt nie


def test_build_real_with_second_lockin(cfg):
    c = split_cfg(cfg)
    c["instruments"]["lockin2"] = "GPIB0::5::INSTR"
    inst = real.build_real(c, Pool(), cryo=object())
    try:
        assert isinstance(inst.lockin2, lockins.Detector)
        assert ("lock-in 2 (2f)", "sr830", "GPIB0::5::INSTR") in real.configured_devices(c)
    finally:
        inst.supply.close()


def test_sim_reports_2f_next_to_1f(cfg):
    from core import stack as sm
    c = copy.deepcopy(cfg)
    c["instruments"]["lockin2"] = "GPIB0::5::INSTR"
    st = sm.build(c, virtual=True, noise=False, seed=1)
    st.init_cap()
    st.world.T_set, st.world.T = 302.0, 302.0      # neben dem Sim-Übergang bei 300 K: 2f ist nicht null
    st.world.T_cell = 302.0
    st.supervisor.tick()
    run_steps(st, {"op": "output", "on": True}, {"op": "ac_on", "f": 20, "V": 2.0})
    advance(st, 5)
    s = st.supervisor.last
    assert s["R"] > 0 and s["R2"] is not None and s["R2"] > 0
    assert s["T_2f_K"] is not None and s["T_2f_K"] < s["T_ac_K"]
    rec = st.supervisor.recorder
    rec.start("2f", 1.0)
    advance(st, 2)
    import csv
    rows = list(csv.DictReader(open(rec.stop()["path"], encoding="utf-8")))
    assert rows[-1]["T_2f_K"] != ""


def test_signed_slope_follows_phase_and_tc_sign(stack):
    from .conftest import run_steps as rs
    rs(stack, {"op": "output", "on": True}, {"op": "measure_gain", "step": 4, "settle": 5},
       {"op": "ac_on", "f": 20, "V": 2.0})
    advance(stack, 5)
    s = stack.supervisor.last
    g, gs = s["dT_dsigma_K_MPa"], s["dT_dsigma_signed_K_MPa"]
    assert g > 0 and abs(gs) == pytest.approx(g * abs(__import__("math").cos(__import__("math").radians(s["theta_stack"]))))
    stack.cfg["ac"]["tc_sign"] = -1.0
    advance(stack, 2)
    assert stack.supervisor.last["dT_dsigma_signed_K_MPa"] == pytest.approx(-gs, rel=0.05)


class _IO:
    def __init__(self, sens=26, lias="0"):
        self.log, self.sens, self.lias = [], sens, lias

    def write(self, c):
        self.log.append(c)
        if c.startswith("SENS "):
            self.sens = int(c.split()[1])

    def query(self, c):
        self.log.append(c)
        return {"SENS?": str(self.sens), "LIAS?": self.lias}.get(c, "0")


def test_sr830_input_setup_from_config():
    from instruments import lockins
    io = _IO()
    lockins.sr830_setup(io, {"input": "A", "shield": "float", "coupling": "ac", "reserve": "high",
                             "slope_dB": 24, "sync": True, "notch": "off"})
    assert io.log == ["ISRC 0", "IGND 0", "ICPL 0", "RMOD 0", "OFSL 3", "SYNC 1", "ILIN 0"]
    io = _IO()
    lockins.sr830_setup(io, None)
    assert io.log == []                                          # keine Tabelle: Gerät bleibt, wie es ist
    with pytest.raises(ValueError):
        lockins.sr830_setup(_IO(), {"coupling": "XY"})


def test_sr830_autorange_walks_down_and_backs_off_on_overload():
    from instruments.lockins import AutoRange, SR830_SENS
    io = _IO(sens=26)                                           # 1 V, Signal 0,3 µV
    ar = AutoRange(io, True)
    ar.armed = True                                             # StressCell führt die Anregung
    for _ in range(40):
        ar.after_read(3e-7)
    assert SR830_SENS[ar.i] == pytest.approx(5e-7)               # 0,3 µV liegt bei 60 % von 500 nV: bleibt
    io.lias = "1"                                               # Eingang übersteuert
    ar.after_read(3e-7)
    assert SR830_SENS[ar.i] == pytest.approx(1e-6) and ar.overload
    io.lias = "0"
    for _ in range(10):
        ar.after_read(3e-7)
    assert SR830_SENS[ar.i] == pytest.approx(1e-6)               # nach Overload nicht gleich wieder feiner
    ar.after_read(0.99e-6)
    assert SR830_SENS[ar.i] == pytest.approx(2e-6)               # über 95 %: gröber


def test_sr830_leaves_device_alone_until_stresscell_drives():
    from instruments import lockins
    from core.acchain import AcChain
    io = _IO(sens=17)
    li = lockins.SR830(io, AcChain(1.414), input_settings={"coupling": "AC"}, auto_sens=True)
    li.read = lockins.SR830.read.__get__(li)
    io.log.clear()
    li.range.after_read(1e-9)                                   # AC nicht von StressCell: kein Bereichswechsel
    assert not any(c.startswith(("SENS ", "ICPL", "FMOD")) for c in io.log)
    li.set_drive(10.0, 0.5)                                     # "AC an"
    assert "FMOD 1" in io.log and "PHAS 0" in io.log and "ICPL 0" in io.log and li.range.armed
    li.set_drive(10.0, 0.0)                                     # "AC aus"
    assert not li.range.armed


def test_init_cap_keeps_lockin_when_configure_on_start_is_false(cfg):
    from core import stack as sm
    cfg["ac"]["configure_on_start"] = False
    st = sm.build(cfg, virtual=True, noise=False, seed=1)
    st.world.ac_V, st.world.ac_f = 0.7, 3.7                      # von Hand am Gerät eingestellt
    st.init_cap()
    assert st.world.ac_V == 0.7                                 # StressCell hat SINE OUT nicht angefasst


def test_autorange_survives_a_stale_reply_in_the_buffer():
    from instruments.lockins import AutoRange

    class IO(_IO):
        def __init__(self):
            super().__init__(sens=12)
            self.stale = ["Stanford_Research_Systems,SR830,s/n42768,ver1.07"]
            self.cleared = 0

        def query(self, c):
            if self.stale:
                return self.stale.pop(0)                         # alte Antwort auf *IDN?
            return super().query(c)

        def clear(self):
            self.cleared += 1

    io = IO()
    ar = AutoRange(io, True)
    assert ar.i == 12 and ar.enabled and io.cleared == 1

    class Junk(_IO):
        def query(self, c):
            return "garbage"

    ar = AutoRange(Junk(), True)                                 # nie lesbar: ohne Bereichswahl weiter, kein Absturz
    assert not ar.enabled
