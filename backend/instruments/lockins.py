"""Lock-ins, Funktionsgeneratoren und die Lock-in-Kapazitätsmessung.

Schnittstelle ``LockIn`` (siehe base.py): set_drive(f, V_stack_peak), set_detection(h, tau),
read() -> {"X", "Y", "R", "theta", "f"}. Die Umrechnung von Stapelspannung auf Geräteausgang
macht die AcChain (Verstärkung und RC-Tiefpass), die jeder Treiber mitbekommt.

  SR830          Stanford Research, Befehle laut Handbuch. SINE OUT bis 5 V rms, minimal
                 4 mV rms: "aus" heißt hier 4 mV, am Stapel harmlos.
  SR860, SR865A  in real.py (SR860), SR865A spricht denselben Befehlssatz.
  SR7265/SR7270  Signal Recovery (EG&G). Gleitkomma-Befehle mit Punkt (OF., OA., X., ...).
                 Zeitkonstanten-Tabelle wie in pymeasure. Am Gerät prüfen.
  Generator      Keysight 33500B/33600A, 33210A/33220A. Ausgang auf hochohmig (OUTP:LOAD INF),
                 SYNC-Ausgang an den Referenzeingang des Lock-ins, der läuft auf externer
                 Referenz. Der 33500B kann eine Ausgangsgrenze (VOLT:LIM), die nutzen wir.
  LockInCap      Kapazität des Kraftsensors mit einem zweiten Lock-in: SINE OUT an High, Low
                 an den Stromeingang. C = Y / (2 pi f V). Selbstbau, reicht für etwa 0,1 N.

Kein Treiber an echter Hardware getestet. check_instruments.py fragt nur *IDN? ab.
"""

from __future__ import annotations

import math

from .base import CapacitanceMeter, LockIn


def _nearest(table, value):
    return min(range(len(table)), key=lambda k: abs(math.log(table[k] / value)))


# ── SR830: Eingang und Messbereich ────────────────────────────────────────
SR830_SENS = [m * 10.0 ** e for e in range(-9, 0) for m in (2.0, 5.0, 10.0)][:26] + [1.0]   # SENS 0..26: 2 nV ... 1 V
SR830_INPUT = {                         # Befehl: (Config-Schlüssel, Vorgabe, Werte)
    "ISRC": ("input", "A", {"A": 0, "A-B": 1}),
    "IGND": ("shield", "float", {"float": 0, "ground": 1}),
    "ICPL": ("coupling", "AC", {"AC": 0, "DC": 1}),
    "RMOD": ("reserve", "normal", {"high": 0, "normal": 1, "low_noise": 2}),
    "OFSL": ("slope_dB", 24, {6: 0, 12: 1, 18: 2, 24: 3}),
    "SYNC": ("sync", True, {False: 0, True: 1}),
    "ILIN": ("notch", "off", {"off": 0, "line": 1, "2xline": 2, "both": 3}),
}


def sr830_setup(io, settings: dict | None):
    """Eingang so einstellen, wie es die Messung braucht, statt am Gerät zu suchen. None: nichts ändern."""
    if settings is None:
        return
    for cmd, (key, default, values) in SR830_INPUT.items():
        v = settings.get(key, default)
        if isinstance(v, str) and v not in values:
            v = {k.lower() if isinstance(k, str) else k: k for k in values}.get(v.lower(), v)
        if v not in values:
            raise ValueError(f"[ac.lockin_input] {key} = {v!r}: use one of {', '.join(map(str, values))}")
        io.write(f"{cmd} {values[v]}")


class AutoRange:
    """Messbereich (SENS) nachführen: bei Overload oder R > 95 % eine Stufe gröber, bei R < 35 % eine feiner
    (Stufen 1-2-5: nach einem Schritt feiner höchstens 35 % x 2,5 = 88 %, also kein Pendeln).
    Eine Stufe je Messwert. Nach einem Overload nicht sofort wieder feiner (sonst Pendeln, wenn eine
    Störung außerhalb von f den Eingang übersteuert)."""

    def __init__(self, io, enabled=True, hold=60):
        self.io, self.enabled, self.hold = io, enabled, hold
        self.i = self._read_sens() if enabled else None
        if enabled and self.i is None:
            self.enabled = False             # lieber ohne Bereichswahl als ein Programm, das nicht startet
        self.floor, self._floor_left = 0, 0
        self.overload = False
        self.armed = False               # nur wenn StressCell die Anregung führt: sonst am Gerät nichts umschalten

    def _read_sens(self):
        """SENS? lesen. Eine fremde Antwort im Puffer (z. B. *IDN?) einmal wegräumen und neu fragen."""
        for attempt in range(2):
            try:
                v = int(float(self.io.query("SENS?")))
                if 0 <= v < len(SR830_SENS):
                    return v
            except (ValueError, TypeError):
                pass
            if hasattr(self.io, "clear"):
                self.io.clear()
        import logging
        logging.getLogger("stresscell.lockins").warning("SR830: SENS? unreadable, automatic sensitivity off")
        return None

    def after_read(self, R):
        if not self.enabled or not self.armed:
            self.overload = False
            return
        st = int(float(self.io.query("LIAS?")))       # Bit 0 Eingang/Reserve, 1 Filter, 2 Ausgang: Overload seit letzter Abfrage
        self.overload = bool(st & 0b111)
        fs = SR830_SENS[self.i]
        new = self.i
        if self.overload or abs(R) > 0.95 * fs:
            new = min(self.i + 1, len(SR830_SENS) - 1)
            if self.overload:
                self.floor, self._floor_left = new, self.hold
        elif abs(R) < 0.35 * fs and self.i > self.floor:
            new = self.i - 1
        if self._floor_left:
            self._floor_left -= 1
            if not self._floor_left:
                self.floor = 0
        if new != self.i:
            self.io.write(f"SENS {new}")
            self.i = new

    def info(self):
        return {"sens_V": SR830_SENS[self.i] if self.i is not None else None, "overload": self.overload}


class SR830(LockIn):
    TAU = [m * 10.0 ** e for e in range(-5, 5) for m in (1.0, 3.0)]   # 10 us ... 30 ks, OFLT 0..19
    VRMS_MIN = 0.004

    def __init__(self, io, chain, vrms_max=5.0, reference="internal", gpib=True, input_settings=None,
                 auto_sens=False):
        self.io = io
        self.chain = chain
        self.vrms_max = float(vrms_max)
        self.v = 0.0
        io.write(f"OUTX {1 if gpib else 0}")             # Antworten an die richtige Schnittstelle
        self._reference = reference
        self._input = input_settings
        self._configured = False
        self.range = AutoRange(io, auto_sens)

    def _configure(self):
        """Erst bei der ersten Aktion aus StressCell (AC an, Lock-in setzen): beim Start bleibt das Gerät,
        wie es ist."""
        if not self._configured:
            self.io.write("FMOD 1" if self._reference == "internal" else "FMOD 0")
            self.io.write("PHAS 0")                   # theta_stack setzt Phasenversatz 0 voraus (kein +90°, kein Auto-Phase)
            sr830_setup(self.io, self._input)
            self._configured = True

    def identify(self):
        return self.io.query("*IDN?")

    def set_drive(self, frequency_Hz, V_stack_peak):
        if V_stack_peak == 0.0:
            self.io.write(f"SLVL {self.VRMS_MIN:.3f}")
            self.v = 0.0
            self.range.armed = False
            return
        v = self.chain.out_rms(frequency_Hz, V_stack_peak)
        if not self.VRMS_MIN <= v <= self.vrms_max:
            raise ValueError(f"SR830: {v:.4f} V rms outside {self.VRMS_MIN} ... {self.vrms_max}")
        self._configure()
        self.range.armed = True
        if v < self.v:
            self.io.write(f"SLVL {v:.3f}")              # erst runter, dann die höhere Frequenz
        self.io.write(f"FREQ {frequency_Hz:.4f}")
        self.io.write(f"SLVL {v:.3f}")
        self.v = v

    def set_detection(self, harmonic, time_constant_s):
        self._configure()
        self.io.write(f"HARM {int(harmonic)}")
        self.io.write(f"OFLT {_nearest(self.TAU, time_constant_s)}")

    def read(self):
        x, y, r, th = (float(p) for p in self.io.query("SNAP? 1,2,3,4").split(","))
        out = {"X": x, "Y": y, "R": r, "theta": th, "f": float(self.io.query("FREQ?"))}
        self.range.after_read(r)
        if self.range.enabled:
            out.update(self.range.info())
        return out

    def close(self):
        self.io.close()


class SR7265(LockIn):
    """Signal Recovery 7265/7270. TC-Index laut Tabelle unten (pymeasure DSPBase)."""

    TAU = [10e-6, 20e-6, 40e-6, 80e-6, 160e-6, 320e-6, 640e-6, 5e-3, 10e-3, 20e-3, 50e-3, 100e-3,
           200e-3, 500e-3, 1.0, 2.0, 5.0, 10.0, 20.0, 50.0, 100.0, 200.0, 500.0, 1e3, 2e3, 5e3, 1e4,
           2e4, 5e4, 1e5]

    def __init__(self, io, chain, vrms_max=5.0, reference="internal"):
        self.io = io
        self.chain = chain
        self.vrms_max = float(vrms_max)
        self.v = 0.0
        io.write("IE 0" if reference == "internal" else "IE 2")

    def identify(self):
        return self.io.query("ID")

    def set_drive(self, frequency_Hz, V_stack_peak):
        if V_stack_peak == 0.0:
            self.io.write("OA. 0")
            self.v = 0.0
            return
        v = self.chain.out_rms(frequency_Hz, V_stack_peak)
        if not 0.0 < v <= self.vrms_max:
            raise ValueError(f"SR7265: {v:.4f} V rms outside 0 ... {self.vrms_max}")
        if v < self.v:
            self.io.write(f"OA. {v:.6f}")
        self.io.write(f"OF. {frequency_Hz:.4f}")
        self.io.write(f"OA. {v:.6f}")
        self.v = v

    def set_detection(self, harmonic, time_constant_s):
        self.io.write(f"REFN {int(harmonic)}")
        self.io.write(f"TC {_nearest(self.TAU, time_constant_s)}")

    def _f(self, cmd):
        return float(self.io.query(cmd).strip().strip("\x00"))

    def read(self):
        return {"X": self._f("X."), "Y": self._f("Y."), "R": self._f("MAG."), "theta": self._f("PHA."),
                "f": self._f("FRQ.")}

    def close(self):
        self.io.close()


class Detector(LockIn):
    """Zweiter Lock-in, der nur misst: externe Referenz (TTL des ersten), eigene Harmonische.
    set_drive wird nie benutzt, damit er nie etwas auf den Stapel gibt."""

    def __init__(self, io, model="sr830", input_settings=None, auto_sens=False):
        self.io, self.model = io, model
        self.range = None
        self._input, self._configured = input_settings, False
        if model == "sr830":
            io.write("OUTX 1")
            self.range = AutoRange(io, auto_sens)
        elif model in ("sr860", "sr865"):
            io.write("RSRC 1")
        else:
            io.write("IE 2")

    def identify(self):
        return self.io.query("ID" if self.model.startswith("sr72") else "*IDN?")

    def set_drive(self, frequency_Hz, V_stack_peak):
        raise IOError("the detection lock-in never drives")

    def set_detection(self, harmonic, time_constant_s):
        if self.model == "sr830" and not self._configured:
            self.io.write("FMOD 0")
            self.io.write("RSLP 1")                   # REF IN auf TTL, steigende Flanke (TTL OUT des ersten)
            self.io.write("PHAS 0")
            sr830_setup(self.io, self._input)
            self._configured = True
        if self.model == "sr830":
            self.io.write(f"HARM {int(harmonic)}")
            self.io.write(f"OFLT {_nearest(SR830.TAU, time_constant_s)}")
        elif self.model in ("sr860", "sr865"):
            from .real import SR860
            self.io.write(f"HARM {int(harmonic)}")
            self.io.write(f"OFLT {_nearest(SR860.TAU, time_constant_s)}")
        else:
            self.io.write(f"REFN {int(harmonic)}")
            self.io.write(f"TC {_nearest(SR7265.TAU, time_constant_s)}")

    def read(self):
        if self.model == "sr830":
            x, y, r, th = (float(p) for p in self.io.query("SNAP? 1,2,3,4").split(","))
            f = float(self.io.query("FREQ?"))
            self.range.after_read(r)
        elif self.model in ("sr860", "sr865"):
            x, y, r, th = (float(self.io.query(f"OUTP? {i}")) for i in range(4))
            f = float(self.io.query("FREQ?"))
        else:
            g = lambda c: float(self.io.query(c).strip().strip("\x00"))
            x, y, r, th, f = g("X."), g("Y."), g("MAG."), g("PHA."), g("FRQ.")
        return {"X": x, "Y": y, "R": r, "theta": th, "f": f}

    def close(self):
        self.io.close()


class FunctionGenerator:
    """Keysight/Agilent 33210A, 33220A, 33500B, 33600A. Amplitude als V rms an hochohmiger Last."""

    def __init__(self, io, model="33500b", vlimit_peak=None):
        self.io = io
        self.model = model
        io.write("OUTP OFF")
        io.write("OUTP:LOAD INF")
        io.write("FUNC SIN")
        io.write("VOLT:UNIT VRMS")
        io.write("VOLT:OFFS 0")
        io.write("OUTP:SYNC ON")
        if vlimit_peak and model in ("33500b", "33600a"):
            io.write(f"VOLT:LIM:HIGH {vlimit_peak:g}")
            io.write(f"VOLT:LIM:LOW {-vlimit_peak:g}")
            io.write("VOLT:LIM:STAT ON")
        self.on = False

    def identify(self):
        return self.io.query("*IDN?")

    def apply(self, f, vrms):
        if vrms <= 0:
            self.io.write("OUTP OFF")
            self.on = False
            return
        self.io.write(f"FREQ {f:.6f}")
        self.io.write(f"VOLT {vrms:.5f}")
        if not self.on:
            self.io.write("OUTP ON")
            self.on = True

    def close(self):
        self.io.close()


class ExternalRefDrive(LockIn):
    """Generator regt an, Lock-in misst auf externer Referenz (SYNC des Generators)."""

    def __init__(self, gen: FunctionGenerator, detector: LockIn, chain, vrms_max=7.0):
        self.gen, self.det, self.chain = gen, detector, chain
        self.vrms_max = float(vrms_max)
        self.v = 0.0
        self.f = None

    def identify(self):
        return f"{self.gen.identify()} -> {self.det.identify()}"

    def set_drive(self, frequency_Hz, V_stack_peak):
        if V_stack_peak == 0.0:
            self.gen.apply(frequency_Hz, 0.0)
            self.v = 0.0
            return
        v = self.chain.out_rms(frequency_Hz, V_stack_peak)
        if not 0.0 < v <= self.vrms_max:
            raise ValueError(f"generator: {v:.4f} V rms outside 0 ... {self.vrms_max}")
        if hasattr(self.det, "_configure"):
            self.det._configure()                      # Lock-in auf externe Referenz, erst jetzt
        if v < self.v and self.f is not None:
            self.gen.apply(self.f, v)                  # erst bei alter Frequenz leiser
        self.gen.apply(frequency_Hz, v)
        self.f, self.v = frequency_Hz, v

    def set_detection(self, harmonic, time_constant_s):
        self.det.set_detection(harmonic, time_constant_s)

    def read(self):
        return self.det.read()

    def close(self):
        for d in (self.gen, self.det):
            try:
                d.close()
            except Exception:
                pass


class LockInCap(CapacitanceMeter):
    """Kraftsensor mit einem (zweiten) Lock-in: SINE OUT an High, Low an den Stromeingang.
    Der kapazitive Strom liegt 90° vor der Spannung, also in Y. C = Y / (2 pi f V_rms).
    phase_deg gleicht Kabelphasen aus (einmal mit offenem Kabelende bestimmen)."""

    def __init__(self, io, model="sr830", current_gain="1M", phase_deg=0.0):
        self.io, self.model = io, model
        self.f, self.v = 1000.0, 1.0
        if model == "sr830":
            io.write("OUTX 1")
            io.write("FMOD 1")
            io.write("ISRC 2" if current_gain == "1M" else "ISRC 3")
        else:
            io.write("RSRC 0")
            io.write("IVMD 1")
            io.write("ICUR 0" if current_gain == "1M" else "ICUR 1")
        io.write(f"PHAS {phase_deg:g}")

    def identify(self):
        return f"{self.io.query('*IDN?')} (capacitance via current input)"

    def configure(self, frequency_Hz, excitation_Vrms):
        self.f, self.v = float(frequency_Hz), float(excitation_Vrms)
        self.io.write(f"FREQ {self.f:.4f}")
        self.io.write(f"SLVL {self.v:.4f}")

    def read(self):
        if self.model == "sr830":
            x, y = (float(p) for p in self.io.query("SNAP? 1,2").split(","))
        else:
            x, y = (float(p) for p in self.io.query("SNAP? 0,1").split(","))
        if y <= 0:
            return {"C_pF": None, "loss": None, "V_exc": self.v}
        return {"C_pF": y / (2.0 * math.pi * self.f * self.v) * 1e12, "loss": x / y, "V_exc": self.v}

    def close(self):
        self.io.close()
