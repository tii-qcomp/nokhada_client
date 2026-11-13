"""
Fill a QPU with a synthetic calibration history through the telemetry API.

It reads the QPU's reference topology (qubits and couplers), then replays N days of
daily calibration runs ending now, the way an automated calibration would report
them with the SDK: one experiment id per run, values stamped when each routine
"ran", only some routines every day, so the store keeps deltas and the dashboard's
time scroller, trends, alarms and reports have something to show.

Injected, labelled faults (also printed at the end):

* a TLS defect: one qubit's T1 collapses for three days mid-history, then recovers;
* a slow T1 decline on another qubit over the last ten days, ending below the alarm;
* a readout (SSRO) degradation on a third qubit during the last three days;
* a coupler whose CZ fidelity drops (and leakage rises) during the last four days.

T1-vs-frequency sweeps (``t1_spectroscopy``, read by the dashboard's TLS scan) come with the
runs: weekly for every qubit, and for a qubit whose T1 has collapsed until it is understood.
They tell the two T1 faults apart.  On the TLS qubit a defect drifts up in frequency, parks on
the operating point for the three bad days and moves on, so the sweeps show it coming and
leaving.  On the declining qubit the whole sweep sinks and no dip appears: not a TLS.

Usage (a write-capable token from Settings > API and MCP access, scoped to the QPU):

    python populate_synthetic.py --url https://dashboard:8765 --qpu <id> --token qpumcp_... [--insecure]
    python populate_synthetic.py ... --days 30 --seed 7 --end 2026-11-09T06:00:00Z
    python populate_synthetic.py ... --seed 7 --end <as before> --sweeps-only

Re-running with the same --seed and --end stores nothing new (same experiment ids and times).
--sweeps-only sends just the sweeps: it adds them to a history stored before the script had them.
"""

from __future__ import annotations

import argparse
import hashlib
import math
import os
import random
import sys
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone

from cal_dashboard_client import Client, TelemetryPoint

GHZ, MHZ, KHZ, US, NS = 1e9, 1e6, 1e3, 1e-6, 1e-9
SWEEP = "t1_spectroscopy"
SWEEP_SPAN, SWEEP_STEP = 80 * MHZ, 0.5 * MHZ         # a sweep covers f01 +- 80 MHz in 0.5 MHz steps
TLS_WIDTH, TLS_CLEAR, TLS_DRIFT = 0.45 * MHZ, 4 * MHZ, 1.2 * MHZ   # the fault TLS: half width, stand-off, drift per day


@dataclass
class Qubit:
    id: str
    f01: float
    anh: float
    f_ro: float
    t1: float
    t2_ratio: float
    ssro: float
    rb: float
    amp180: float
    motzoi: float
    ro_amp: float
    qi: float
    qc: float
    chi: float
    ec: float
    ej: float
    teff_mk: float
    photons: float
    f_home: float = 0.0                              # f01 as built: the defects are placed against it

    def __post_init__(self):
        self.f_home = self.f01


@dataclass
class Coupler:
    id: str
    source: str
    target: str
    gst: float
    leak: float
    zz: float
    phase: float
    j1: float
    j2: float
    amp_a: float
    amp_b: float
    faults: list = field(default_factory=list)


def tuid(day: datetime, seed: int) -> str:
    """A Quantify-style TUID: deterministic for a seed and a time."""
    h = hashlib.sha1(f"{seed}{day.isoformat()}".encode()).hexdigest()[:6]
    return day.strftime("%Y%m%d-%H%M%S-") + f"{day.microsecond // 1000:03d}-{h}"


def build_chip(topo: dict, rng: random.Random) -> tuple[dict[str, Qubit], dict[str, Coupler]]:
    qubits: dict[str, Qubit] = {}
    for k, q in enumerate(topo["qubits"]):
        high = k % 2 == 0                            # alternate high / low f01 so neighbours are detuned
        qubits[q["id"]] = Qubit(
            id=q["id"], f01=(5.15 if high else 4.85) * GHZ + rng.uniform(-60, 60) * MHZ,
            anh=-rng.uniform(205, 230) * MHZ, f_ro=rng.uniform(6.9, 7.4) * GHZ,
            t1=rng.uniform(55, 115) * US, t2_ratio=rng.uniform(0.55, 1.15), ssro=rng.uniform(0.962, 0.986),
            rb=rng.uniform(0.9986, 0.9995), amp180=rng.uniform(0.22, 0.42), motzoi=rng.uniform(-0.04, 0.04),
            ro_amp=rng.uniform(0.05, 0.14), qi=rng.uniform(2e5, 8e5), qc=rng.uniform(2e4, 5e4),
            chi=-rng.uniform(0.6, 1.2) * MHZ, ec=rng.uniform(200, 230) * MHZ, ej=rng.uniform(15, 20) * GHZ,
            teff_mk=rng.uniform(40, 60), photons=rng.uniform(0.01, 0.05),
        )
    couplers: dict[str, Coupler] = {}
    for e in topo["edges"]:
        couplers[e["id"]] = Coupler(
            id=e["id"], source=e["source"], target=e["target"], gst=rng.uniform(0.986, 0.995),
            leak=rng.uniform(0.001, 0.005), zz=rng.uniform(20, 80) * KHZ, phase=180 + rng.uniform(-2, 2),
            j1=rng.uniform(6, 12) * MHZ, j2=rng.uniform(6, 12) * MHZ, amp_a=rng.uniform(0.3, 0.6), amp_b=rng.uniform(0.3, 0.6),
        )
    return qubits, couplers


def pick_faults(qubits: dict, couplers: dict, rng: random.Random) -> dict:
    ids = sorted(qubits)
    tls, drift, readout = (ids[len(ids) // 2], ids[-1], ids[0]) if len(ids) >= 3 else (ids[0], ids[0], ids[0])
    coupler = sorted(couplers)[len(couplers) // 2] if couplers else None
    return {"tls": tls, "drift": drift, "readout": readout, "coupler": coupler}


def t1_sweep(q: Qubit, day: int, days: int, t1: float, faults: dict, seed: int) -> dict:
    """One qubit's T1-vs-frequency sweep on a day, as the ``t1_spectroscopy`` value.

    Relaxation rate = a rippled background + one Lorentzian per defect, scaled so that the sweep
    reads *t1* (the T1 measured that day) at the operating frequency.  It draws from its own
    generators, seeded by qubit and day, so the calibration values of a seed do not depend on it.
    """
    chip = random.Random(f"{seed}/{q.id}/defects")    # the qubit's landscape: the same on every day
    ripple = [(chip.uniform(0.03, 0.08), chip.uniform(40, 120) * MHZ, chip.uniform(0, 2 * math.pi)) for _ in range(2)]
    defects = []                                      # (frequency, half width, rate on resonance)
    for _ in range(chip.randint(1, 3)):               # background defects, 30 MHz or more away, wobbling slowly
        det = chip.choice((-1, 1)) * chip.uniform(30, 75) * MHZ
        wobble = chip.uniform(0.5, 4) * MHZ * math.sin(2 * math.pi * day / chip.uniform(40, 120) + chip.uniform(0, 6.28))
        defects.append((q.f_home + det + wobble, chip.uniform(0.4, 1.2) * MHZ, (1 / chip.uniform(0.15, 0.4) - 1) / q.t1))
    if q.id == faults["tls"]:                         # the fault: drifts up, parks on f01 for three days, moves on
        k = day - days // 2
        parked = 0 <= k < 3
        det = (-0.2, 0.1, 0.3)[k] * MHZ if parked else (
            -(TLS_CLEAR + TLS_DRIFT * (-1 - k)) if k < 0 else TLS_CLEAR + TLS_DRIFT * (k - 3))
        line = TLS_WIDTH ** 2 / (det ** 2 + TLS_WIDTH ** 2)
        rate = max(1 / t1 - 1 / q.t1, 0) / line if parked else 1 / (7.5 * US) - 1 / q.t1   # parked: it sets the day's T1
        defects.append((q.f01 + det, TLS_WIDTH, rate))

    def tls_rate(f: float) -> float:
        return sum(r * w ** 2 / ((f - f0) ** 2 + w ** 2) for f0, w, r in defects)

    def shape(f: float) -> float:
        return 1 + sum(a * math.sin(2 * math.pi * (f - q.f_home) / period + ph) for a, period, ph in ripple)

    background = max(1 / t1 - tls_rate(q.f01), 0.5 / max(t1, q.t1)) / shape(q.f01)
    noise = random.Random(f"{seed}/{q.id}/sweep/{day}")
    n = round(SWEEP_SPAN / SWEEP_STEP)
    freqs = [round(q.f01 + i * SWEEP_STEP) for i in range(-n, n + 1)]
    t1s = [round(noise.lognormvariate(0, 0.05) / (background * shape(f) + tls_rate(f)), 9) for f in freqs]
    return {"frequency_hz": freqs, "t1_s": t1s, "operating_f01_hz": round(q.f01), "method": "flux_pulse"}


def run_points(day: int, days: int, start: datetime, qubits: dict, couplers: dict, faults: dict,
               rng: random.Random, seed: int = 0) -> list[TelemetryPoint]:
    """One calibration run: the routines due on this day, in order, each stamped with its own time."""
    pts: list[TelemetryPoint] = []
    sweeps: list[tuple[Qubit, float]] = []           # (qubit, the day's T1): run after everything else
    clock = [start]

    def at(minutes: float) -> datetime:
        clock[0] = clock[0] + timedelta(minutes=minutes)
        return clock[0]

    def conf() -> float:
        return round(rng.uniform(0.86, 0.99), 3)

    first, last = day == 0, day == days - 1
    remaining = days - 1 - day                      # 0 on the last day

    # chip-level environment, every run
    pts.append(TelemetryPoint("fridge.mxc_temperature", round(rng.gauss(0.0108, 0.0004), 5), "", None, at(0)))

    for q in qubits.values():
        q.f01 += rng.gauss(0, 40) * KHZ             # slow spectral drift
        t1 = q.t1 * rng.lognormvariate(0, 0.08)
        if q.id == faults["tls"] and days // 2 <= day < days // 2 + 3:
            t1 = rng.uniform(6, 9) * US              # TLS defect parked on the qubit frequency
        if q.id == faults["drift"] and remaining < 10:
            frac = (10 - remaining) / 10              # 0.1 … 1.0: ends at 7.5 us, below the 10 us alarm
            t1 = (q.t1 * (1 - frac) + 7.5 * US * frac) * rng.lognormvariate(0, 0.03)
        t2 = min(2 * t1, t1 * q.t2_ratio * rng.lognormvariate(0, 0.06))
        ssro = q.ssro + rng.gauss(0, 0.002)
        if q.id == faults["readout"] and remaining < 3:
            ssro = rng.uniform(0.925, 0.94)
        e = q.id
        followed = q.id == faults["tls"] and day >= days // 2 and (day - days // 2) % 2 == 0
        if first or day % 7 == 0 or t1 < 0.5 * q.t1 or followed:   # weekly; daily while T1 is collapsed; the TLS
            sweeps.append((q, t1))                                 # qubit every other day once its defect showed
        pts += [  # every day: spectroscopy, Ramsey, T1/T2, Rabi, readout
            TelemetryPoint("clock_freqs.f01", round(q.f01), e, conf(), at(2)),
            TelemetryPoint("clock_freqs.readout", round(q.f_ro + rng.gauss(0, 20) * KHZ), e, conf(), at(1)),
            TelemetryPoint("qoi.t1", t1, e, conf(), at(3)),
            TelemetryPoint("qoi.t2", t2, e, conf(), at(3)),
            TelemetryPoint("rxy.amp180", round(q.amp180 * rng.lognormvariate(0, 0.01), 5), e, conf(), at(1)),
            TelemetryPoint("qoi.ssro_fidelity", round(min(ssro, 0.999), 4), e, conf(), at(2)),
        ]
        if first or day % 2 == 0:                  # every other day: echo and resonator
            pts += [TelemetryPoint("qoi.t2_echo", min(2 * t1, t2 * rng.uniform(1.2, 1.6)), e, conf(), at(3)),
                    TelemetryPoint("qoi.resonator_qi", round(q.qi * rng.lognormvariate(0, 0.05)), e, conf(), at(1)),
                    TelemetryPoint("qoi.resonator_qc", round(q.qc * rng.lognormvariate(0, 0.02)), e, conf(), at(0))]
        if first or day % 3 == 0:                  # every third day: randomized benchmarking, DRAG
            rb = q.rb - rng.uniform(0, 0.0004)
            pts += [TelemetryPoint("qoi.single_qubit_fidelity_isolated", round(rb, 5), e, conf(), at(6)),
                    TelemetryPoint("qoi.single_qubit_fidelity_simultaneous", round(rb - rng.uniform(0.0001, 0.0006), 5), e, conf(), at(6)),
                    TelemetryPoint("rxy.motzoi", round(q.motzoi + rng.gauss(0, 0.002), 4), e, conf(), at(1))]
        if first or day % 7 == 0:                  # weekly: thermometry and residual photons
            pts += [TelemetryPoint("qoi.effective_temperature", round(q.teff_mk + rng.gauss(0, 1.5), 1), e, conf(), at(2)),
                    TelemetryPoint("qoi.residual_photon_number", round(q.photons * rng.lognormvariate(0, 0.2), 4), e, conf(), at(1))]
        if first:                                  # once: device parameters and pulse settings
            pts += [TelemetryPoint("clock_freqs.f12", round(q.f01 + q.anh), e, None, at(1)),
                    TelemetryPoint("qoi.anharmonicity", round(q.anh), e, None, at(0)),
                    TelemetryPoint("qoi.charging_energy", round(q.ec), e, None, at(0)),
                    TelemetryPoint("qoi.josephson_energy", round(q.ej), e, None, at(0)),
                    TelemetryPoint("qoi.dispersive_shift_state", round(q.chi), e, None, at(0)),
                    TelemetryPoint("rxy.duration", 40 * NS, e, None, at(0)),
                    TelemetryPoint("measure.pulse_amp", round(q.ro_amp, 4), e, None, at(0)),
                    TelemetryPoint("measure.pulse_duration", 1.0 * US, e, None, at(0)),
                    TelemetryPoint("measure.integration_time", 1.2 * US, e, None, at(0)),
                    TelemetryPoint("measure.acq_delay", 100 * NS, e, None, at(0)),
                    TelemetryPoint("reset.duration", 200 * US, e, None, at(0))]

    for c in couplers.values():
        e = c.id
        degraded = c.id == faults["coupler"] and remaining < 4
        if first or day % 2 == 0 or degraded:      # CZ calibration every other day (daily once it degrades)
            gst = (rng.uniform(0.950, 0.962) if degraded else c.gst + rng.gauss(0, 0.0015))
            leak = (rng.uniform(0.015, 0.022) if degraded else c.leak * rng.lognormvariate(0, 0.1))
            pts += [TelemetryPoint("qoi.conditional_oscillation_two_qubit_phase", round(c.phase + rng.gauss(0, 0.4), 2), e, conf(), at(4)),
                    TelemetryPoint("qoi.conditional_oscillation_leakage_estimate", round(leak, 5), e, conf(), at(0)),
                    TelemetryPoint("qoi.cz_fidelity_gst", round(min(gst, 0.9995), 5), e, conf(), at(8)),
                    TelemetryPoint("qoi.cz_fidelity_irb", round(min(gst + rng.gauss(0.001, 0.001), 0.9995), 5), e, conf(), at(5)),
                    TelemetryPoint("cz_sudden_net_zero.snz_amp_A", round(c.amp_a * rng.lognormvariate(0, 0.005), 5), e, conf(), at(0)),
                    TelemetryPoint("cz_sudden_net_zero.snz_amp_B", round(c.amp_b * rng.lognormvariate(0, 0.005), 5), e, conf(), at(0))]
        if first or day % 3 == 0:
            pts.append(TelemetryPoint("qoi.residual_zz_coupling", round(c.zz * rng.lognormvariate(0, 0.05)), e, conf(), at(2)))
        if first:
            pts += [TelemetryPoint("qoi.avoided_crossing_j1", round(c.j1), e, None, at(1)),
                    TelemetryPoint("qoi.chevron_j2", round(c.j2), e, None, at(1)),
                    TelemetryPoint("cz_sudden_net_zero.snz_total_duration", 60 * NS, e, None, at(0))]

    for q, t1 in sweeps:                           # last, so the other routines keep their times
        pts.append(TelemetryPoint(SWEEP, t1_sweep(q, day, days, t1, faults, seed), q.id, None, at(12)))
    return pts


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--url", default=os.environ.get("CAL_DASHBOARD_URL", "http://localhost:8765"))
    ap.add_argument("--token", default=os.environ.get("CAL_DASHBOARD_TOKEN", ""))
    ap.add_argument("--qpu", default=os.environ.get("CAL_DASHBOARD_QPU", ""))
    ap.add_argument("--days", type=int, default=30)
    ap.add_argument("--seed", type=int, default=7)
    ap.add_argument("--end", help="start of the last run (ISO time with zone); default: two hours ago")
    ap.add_argument("--sweeps-only", action="store_true",
                    help="send only the T1-vs-frequency sweeps (adds them to a history this script stored earlier)")
    ap.add_argument("--insecure", action="store_true", help="accept a self-signed TLS certificate")
    a = ap.parse_args(argv)
    if not a.token or not a.qpu:
        ap.error("--token and --qpu are required (or CAL_DASHBOARD_TOKEN / CAL_DASHBOARD_QPU)")

    end = (datetime.fromisoformat(a.end.replace("Z", "+00:00")) if a.end
           else datetime.now(timezone.utc).replace(second=0, microsecond=0) - timedelta(hours=2))
    rng = random.Random(a.seed)
    with Client(a.url, a.token, a.qpu, verify=not a.insecure, batch_size=5000, flush_interval=3600) as client:
        topo = client.topology()
        if not topo.get("defined") or not topo.get("qubits"):
            print("This QPU has no reference topology: define it first (console: Edit > Topology).", file=sys.stderr)
            return 2
        qubits, couplers = build_chip(topo, rng)
        faults = pick_faults(qubits, couplers, rng)
        print(f"{len(qubits)} qubits, {len(couplers)} couplers; {a.days} daily runs ending {end.isoformat()}")
        total = changed = 0
        for day in range(a.days):
            start = end - timedelta(days=a.days - 1 - day) + timedelta(minutes=rng.uniform(-20, 20))
            client.set_experiment(tuid(start, a.seed))
            pts = run_points(day, a.days, start, qubits, couplers, faults, rng, a.seed)
            if a.sweeps_only:
                pts = [p for p in pts if p.parameter_name == SWEEP]
                if not pts:
                    continue
            client.send_many(pts)
            s = client.flush()
            total += s.points
            changed += s.changed
            print(f"  {start:%Y-%m-%d %H:%M} {client.experiment_id}: {s.points:4d} points, {s.changed:4d} changed"
                  f" -> {', '.join(s.snapshots)}")
    print(f"done: {total} points sent, {changed} values stored as changes")
    print("faults: TLS dip on {tls} (mid-history, recovered); T1 decline on {drift} (last 10 days, alarm now); "
          "SSRO drop on {readout} (last 3 days); CZ degradation on {coupler} (last 4 days)".format(**faults))
    print("sweeps: T1 against frequency weekly on every qubit; the TLS drifting across {tls}; "
          "no dip behind the decline on {drift}".format(**faults))
    return 0


if __name__ == "__main__":
    sys.exit(main())
