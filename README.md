# nokhada-client

Python client for the nokhada telemetry API (`/api/v1/telemetry`).
It batches parameter updates, retries transient failures, stamps every value
with the time it was recorded, and ships connectors that turn a calibration
framework's state into deltas.

```bash
pip install nokhada-client        # or, from a checkout of this repository: pip install -e .
```

This repository holds only the client. The dashboard itself (server, console, MCP servers) is the
separate `nokhada` project; the client talks to it over the REST API, so the two are
installed, versioned and licensed independently.

## Push values

```python
from nokhada_client import Client

with Client("https://dashboard.example.org", TOKEN, qpu_id="06b7e69b", experiment_id=tuid) as c:
    c.send("t1", 4.2e-5, element_id="q0", confidence=0.9)     # 'T1', 't_1' and 'qoi.t1' are the same parameter
    c.send("qoi.t2", 3.1e-5, element_id="q1")
    c.send_dict({"q0": {"clock_freqs": {"f01": 5.02e9}}})      # nested dicts flatten to dotted names
    summary = c.flush()                                        # also happens when the block exits
print(summary.changed, summary.snapshots)
```

`TOKEN` is a write-capable personal access token (Settings › API and MCP access, issued
by an administrator) or a dashboard login token of a user.  Values are queued
and sent in batches (`batch_size`, `flush_interval`); `flush()` sends what is
left and returns an `IngestSummary`.  Only changed values are stored by the
server, so sending the whole parameter set after every routine is fine.

Configuration can come from the environment: `Client.from_env()` reads
`NOKHADA_URL`, `NOKHADA_TOKEN`, `NOKHADA_QPU` and `NOKHADA_VERIFY` (`0` for a self-signed
server). The experiment id is never taken from the environment: pass `experiment_id=`, call
`set_experiment()`, or let a connector tag the values; otherwise they carry none. When `NOKHADA_TOKEN` is unset the token is read from the
file `NOKHADA_TOKEN_FILE` names, else from `~/.config/nokhada/token` or `~/.nokhada_token`
(the per-user token on a shared JupyterHub). These names and their precedence are defined
once in `nokhada_client.env` and shared by every Nokhada package (`nokhada_records`,
`scqt_tools`, the lab init scripts).

## Read values

```python
c.latest(elements=["q0"], parameters=["t1", "t2"])
c.latest(nested=True)["elements"]["q0"]["qoi"]["t1"]
c.history("t1", elements=["q0"], bucket="1h", agg="last")
c.parameters()
```

## Example: a synthetic calibration history

[`examples/populate_synthetic.py`](examples/populate_synthetic.py) reads a QPU's reference
topology and replays N days of daily calibration runs through this client: one experiment
id per run, routines on realistic schedules (T1/T2 daily, RB every third day, CZ every
other day), qubit and coupler parameters, a chip-level fridge temperature, and four
labelled faults (a TLS dip, a T1 decline, an SSRO drop, a degraded coupler). It also sends
T1-vs-frequency sweeps for the TLS scan: weekly for every qubit, and more often for a qubit
whose T1 has collapsed. They show the TLS drifting onto its qubit and away again, and no dip
behind the T1 decline. It is the quickest way to see every dashboard view working on a QPU
defined only in the console.

```bash
python examples/populate_synthetic.py --url https://dashboard:8765 --insecure \
    --qpu <id> --token <write-capable token> --days 30 --seed 7
```

Add `--sweeps-only` with the same `--seed`, `--days` and `--end` to add the sweeps to a
history stored by an earlier version of the script.

## Connectors

A `Connector` knows how to take a snapshot of a framework's calibration state
as `{(element, parameter): value}`; entering it as a context manager records a
baseline and leaving it sends only what changed:

```python
from nokhada_client.integrations.quantify import QuantifyConnector

with QuantifyConnector(client, quantum_device, measurement_control=mc):
    run_calibration()          # every parameter set is streamed; the rest is diffed at exit
```

* `QuantifyConnector` – quantify-scheduler `QuantumDevice`: reads element and
  edge QCoDeS parameters from their caches, optionally hooks `set()` so every
  update is streamed as it happens, and uses the MeasurementControl TUID as
  `experiment_id`. A component that defines `telemetry_parameters()` (yielding
  `(name, parameter)` pairs) names its own parameters, which is how scqt_tools'
  `CrossResonanceEdge` reports its pulse as `cnot.<name>`; private parameters
  (leading underscore) are skipped otherwise.
* `QiboConnector` – qibolab `Platform`: diffs `platform.parameters` (0.2) or the
  qubits' characterization (0.1) before and after a qibocal routine.
* `QuamConnector` – QUAM machines: records attribute writes on components in a
  dirty cache and flushes it when `machine.save()` is called.
* `DictConnector` / your own subclass – anything that can produce a nested
  dict: implement `snapshot()`.

The adapters import their frameworks lazily and are tested against small
fakes; treat them as reference implementations to adjust for your setup.
