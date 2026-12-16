"""Top-level supervisor: consume JSONL, re-stamp, persist.

Two input sources, behind one iterator interface:
  - ``SimulatorSource``    : synthetic, no hardware needed (development).
  - ``MagUsbSubprocessSource``  : spawns ``mag-usb`` and reads its stdout.

The supervisor doesn't care which one it has.  It re-stamps each
incoming sample with a millisecond-precision ISO-8601 UTC timestamp
(upstream mag-usb emits second-resolution; we lose nothing by
re-stamping at receive time given the cadence is wall-clock aligned),
appends to a daily JSONL spool, and pings the systemd watchdog.

What's deliberately NOT here yet:
  - Daily zip packaging (depends on the hs-uploader PSWS-mag transport
    landing; see project_mag_recorder.md memory for the spec).
  - sigmond authority-driven timestamp source (TIMING-PIPELINE-WIRING
    Pattern B is not generally available across clients yet; until it
    is, ``datetime.now(UTC)`` is the right thing to use).  What DOES
    exist now: the timing-provenance sidecar (core.timing_sidecar)
    records what disciplines that clock, so the host-clock stamp is
    annotated even before Pattern B lands.
"""

from __future__ import annotations

import json
import logging
import math
import os
import subprocess
import time
import threading
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Iterable, Iterator, Optional

from mag_recorder.core.simulator import SimulatorConfig, iter_samples
from mag_recorder.core.stderr_relay import StderrRelay, drain

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Sources
# ---------------------------------------------------------------------------

def _simulator_source(cfg: dict) -> Iterator[dict]:
    sim = SimulatorConfig(
        baseline_x_nt = float(cfg.get("baseline_x_nt", 21500.0)),
        baseline_y_nt = float(cfg.get("baseline_y_nt",  1500.0)),
        baseline_z_nt = float(cfg.get("baseline_z_nt", 47500.0)),
        noise_nt      = float(cfg.get("noise_nt",          0.5)),
        baseline_rt_c = float(cfg.get("baseline_rt_c",    22.0)),
        noise_rt_c    = float(cfg.get("noise_rt_c",        0.1)),
        sample_hz     = int(cfg.get("sample_hz", 1)),
    )
    yield from iter_samples(sim, sleep=True)


def build_mag_usb_argv(binary: str, device: str, i2c_address: int,
                       driver_config_path: str,
                       websocket: Optional[dict] = None) -> list[str]:
    """Construct the argv mag-usb is spawned with.

    Factored out of ``_mag_usb_source`` for unit-testability (we can
    assert the argv shape without spawning a subprocess).  The
    contract:

    - ``-O <device>``  -- adapter path; matches install/99-PololuI2C.rules's
                          /dev/ttyMAG0 symlink by default.
    - ``-f <path>``    -- explicit config file (wittend/mag-usb sigmond-integration
                          PR #2).  When -f is given mag-usb skips the historical
                          auto-discovery of /etc/mag-usb/config.toml and
                          ./config.toml, and a missing file is a hard error.
                          mag-recorder renders this file fresh on every daemon
                          start via mag_recorder.core.driver_config.render().
    - ``-A 0x<addr>``  -- I2C address override (same PR).  Cheap belt-and-braces:
                          even though the rendered driver TOML also sets the
                          address, passing -A here means an out-of-sync TOML
                          can't silently route us to the wrong device.
    - ``-W -w -a``     -- optional WebSocket server (existing).
    """
    cmd = [binary,
           "-O", device,
           "-f", driver_config_path,
           "-A", f"0x{int(i2c_address):02x}"]
    ws = websocket or {}
    if ws.get("enable"):
        cmd += ["-W",
                "-w", str(int(ws.get("port", 8765))),
                "-a", str(ws.get("bind_address", "0.0.0.0"))]
    return cmd


def websocket_listening(bind_address: str, port: int, *, timeout: float = 1.0) -> bool:
    """True if something accepts TCP on the WebSocket bind/port.  A wildcard
    bind (0.0.0.0 / ::) is probed on loopback, which is where it also
    answers."""
    import socket
    host = bind_address.strip() or "127.0.0.1"
    if host in ("0.0.0.0", "::", "*"):
        host = "127.0.0.1"
    try:
        with socket.create_connection((host, int(port)), timeout=timeout):
            return True
    except OSError:
        return False


def websocket_missing_message(bind_address: str, port: int) -> str:
    return (
        f"mag-usb was started with -W -w {port} -a {bind_address} but nothing is "
        f"listening on {bind_address}:{port} — the binary was almost certainly "
        "built without ENABLE_WEBSOCKET (the flags are silently ignored). Rebuild "
        "with MAG_USB_ENABLE_WEBSOCKET=ON scripts/build-mag-usb.sh and reinstall, "
        "or set [websocket].enable = false to stop asking for it."
    )


# Seconds after spawn before the one-shot liveness probe; mag-usb opens its
# server during start-up, well inside this.
_WS_PROBE_DELAY_S = 8.0


def _schedule_websocket_probe(websocket: Optional[dict], proc) -> None:
    """One-shot background probe: if -W was requested, confirm a listener
    appears; if not, log ERROR once with the cause + fix.  Never affects
    sampling (the spool is the product; the socket is a convenience)."""
    ws = websocket or {}
    if not ws.get("enable"):
        return
    bind = str(ws.get("bind_address", "0.0.0.0"))
    port = int(ws.get("port", 8765))

    def _probe() -> None:
        time.sleep(_WS_PROBE_DELAY_S)
        if proc.poll() is not None:
            return  # mag-usb already died; its exit is logged elsewhere
        if websocket_listening(bind, port):
            logger.info("mag-usb WebSocket server is up on ws://%s:%d", bind, port)
        else:
            logger.error("%s", websocket_missing_message(bind, port))

    threading.Thread(target=_probe, name="mag-usb-ws-probe", daemon=True).start()


def _mag_usb_source(binary: str, device: str, i2c_address: int,
                    driver_config_path: str,
                    websocket: Optional[dict] = None) -> Iterator[dict]:
    """Spawn mag-usb, parse JSONL lines from stdout.

    Lines that don't start with `{` go to stderr (mag-usb mixes its
    own diagnostic messages with JSON lines on the same FD;
    docs/Data-Format.md acknowledges this).  We log the rejects at
    DEBUG so they don't get lost but don't pollute the spool.
    """
    cmd = build_mag_usb_argv(
        binary=binary, device=device, i2c_address=i2c_address,
        driver_config_path=driver_config_path, websocket=websocket,
    )
    logger.info("spawning upstream mag-usb: %s", " ".join(cmd))
    proc = subprocess.Popen(
        cmd,
        stdout=subprocess.PIPE,
        # mag-usb's diagnostics go through StderrRelay to the journal, so a
        # sensor failing every second prints once and then a count every
        # 10 min.  The drain thread must keep reading: an undrained PIPE
        # fills its ~64 KiB kernel buffer, blocks mag-usb's next stderr
        # write, and deadlocks the pipeline (mag-usb stops emitting stdout
        # -> no samples -> watchdog_ping stops -> systemd WatchdogSec kill).
        stderr=subprocess.PIPE,
        text=True,
        bufsize=1,  # line-buffered
    )
    assert proc.stdout is not None and proc.stderr is not None
    stderr_thread = threading.Thread(
        target=drain, args=(os.dup(proc.stderr.fileno()), StderrRelay(logger)),
        name="mag-usb-stderr", daemon=True)
    proc.stderr.close()
    stderr_thread.start()
    _schedule_websocket_probe(websocket, proc)
    try:
        for line in proc.stdout:
            line = line.strip()
            if not line.startswith("{"):
                logger.debug("mag-usb non-JSON: %s", line)
                continue
            try:
                yield json.loads(line)
            except json.JSONDecodeError as e:
                logger.warning("mag-usb bad JSON (%s): %s", e, line)
    finally:
        if proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()
        stderr_thread.join(timeout=5)
        rc = proc.poll()
        if rc not in (None, 0):
            logger.warning(
                "mag-usb exited (returncode=%s); supervisor will end so "
                "systemd (Restart=always) respawns the daemon", rc,
            )


# ---------------------------------------------------------------------------
# Sink
# ---------------------------------------------------------------------------

class DailySpoolWriter:
    """Append JSONL to ``<spool_dir>/samples-YYYY-MM-DD.jsonl``, rotating at UTC midnight."""

    def __init__(self, spool_dir: Path) -> None:
        self._dir = spool_dir
        self._dir.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._fh: Optional[object] = None
        self._date: Optional[str] = None

    def _path_for(self, date_str: str) -> Path:
        return self._dir / f"samples-{date_str}.jsonl"

    def write(self, sample: dict) -> None:
        """Append one JSON-encoded line; rotate on UTC date change."""
        date_str = sample["ts"][:10]  # ISO-8601 "YYYY-MM-DD"
        line = json.dumps(sample, separators=(",", ":")) + "\n"
        with self._lock:
            if self._date != date_str:
                if self._fh is not None:
                    self._fh.close()  # type: ignore[union-attr]
                self._fh = open(self._path_for(date_str), "a", encoding="utf-8")
                self._date = date_str
            self._fh.write(line)  # type: ignore[union-attr]
            self._fh.flush()  # type: ignore[union-attr]

    def close(self) -> None:
        with self._lock:
            if self._fh is not None:
                self._fh.close()  # type: ignore[union-attr]
                self._fh = None
                self._date = None


# ---------------------------------------------------------------------------
# Supervisor
# ---------------------------------------------------------------------------

def _restamp(sample: dict) -> dict:
    """Replace the upstream `ts` with ISO-8601 UTC at ms precision.

    Upstream mag-usb emits `"ts": "DD Mon YYYY HH:MM:SS"` (no
    timezone, no fractional second).  We re-stamp at receive time
    because the new cadence-aligned loop guarantees we receive the
    line within a few ms of its intended deadline — close enough for
    1 Hz geomagnetic data and a strict upgrade over the stringified
    upstream timestamp.  Sub-second alignment work belongs upstream
    or in a sigmond authority feed; not here.
    """
    sample = dict(sample)
    now = datetime.now(timezone.utc)
    # `2026-05-12T23:45:01.123Z`  -- explicit Z suffix beats "+00:00".
    sample["ts"] = now.strftime("%Y-%m-%dT%H:%M:%S.") + f"{now.microsecond // 1000:03d}Z"
    return sample


class ZeroGuard:
    """Refuse all-zero magnetometer samples.

    A wrong I2C address NACKs, and mag-usb then reports x=y=z=0 at full
    cadence.  Those readings are not data.  ``rt`` (temperature) plays
    no part in the test.  The guard logs on transitions only: one
    WARNING when a zero run starts, one INFO when a good sample ends it.
    """

    def __init__(self) -> None:
        self.dropped = 0   # total refused
        self._run = 0      # refused in the current zero run

    def admit(self, sample: dict) -> bool:
        if sample.get("x") == 0 and sample.get("y") == 0 and sample.get("z") == 0:
            if self._run == 0:
                logger.warning(
                    "magnetometer reports x=y=z=0; refusing all-zero samples "
                    "(wrong I2C address or no sensor?)"
                )
            self._run += 1
            self.dropped += 1
            return False
        if self._run:
            logger.info(
                "magnetometer samples are non-zero again; dropped %d all-zero "
                "samples", self._run,
            )
            self._run = 0
        return True


class SuspectFlag:
    """Name what is wrong with a reading that cannot be the field.

    ``stuck``: x, y and z repeat to the last digit.  A dead USB adapter makes
    mag-usb repeat its last reading with ``rt`` at exactly 0; a live sensor's
    noise changes every sample.  ``scale``: the total field lies outside
    anything Earth's surface has (about 22,000 to 67,000 nT), as when the
    sensor comes back from a power loss without its settings.

    The sample is kept and flagged, never dropped or corrected.  Logs on
    transitions only.  The cure for both is a restart of mag-recorder with
    the sensor connected.
    """

    REPEATS = 2                       # identical to this many before it
    FIELD_NT = (15_000.0, 80_000.0)   # Earth's range with room to spare

    def __init__(self) -> None:
        self._last = None
        self._same = 0
        self._flag: Optional[str] = None
        self._count = 0

    def check(self, sample: dict) -> Optional[str]:
        try:
            xyz = tuple(float(sample[k]) for k in ("x", "y", "z"))
        except (KeyError, TypeError, ValueError):
            return None               # not a reading; the packager drops it
        self._same = self._same + 1 if xyz == self._last else 0
        self._last = xyz
        low, high = self.FIELD_NT
        flag = None
        if self._same >= (1 if sample.get("rt") == 0 else self.REPEATS):
            flag = "stuck"
        elif not low <= math.hypot(*xyz) <= high:
            flag = "scale"
        if flag != self._flag:
            if self._flag:
                logger.info("magnetometer: %d suspect samples (%s) ended",
                            self._count, self._flag)
            if flag:
                logger.warning(
                    "magnetometer readings are suspect (%s): total field %.0f nT, "
                    "rt %s; recording goes on, each sample flagged. Restart "
                    "mag-recorder with the sensor connected", flag,
                    math.hypot(*xyz), sample.get("rt"))
            self._flag, self._count = flag, 0
        self._count += 1
        return flag


@dataclass
class SupervisorConfig:
    spool_dir:    Path
    source:       Iterable[dict]
    watchdog_ping: Optional[Callable[[], None]] = None  # sd_notify, or None
    # Phase-5 (sigmond MULTI-INSTANCE-ARCHITECTURE.md §3): per-
    # instance reporter ID, stamped on every spooled sample when set.
    # None on legacy single-instance hosts — samples omit the field
    # (downstream packagers/uploaders derive identity from
    # [station].psws_station_id as before).
    reporter_id:  Optional[str] = None
    # Timing-provenance sidecar (core.timing_sidecar.TimingSidecar); None
    # disables. Best-effort by construction — it never raises.
    timing_sidecar: Optional[object] = None
    # The public `mag` feed (core.live_feed.LiveFeed); None disables.
    # Best effort: it never raises and never slows the spool.
    live_feed: Optional[object] = None


def run_supervisor(cfg: SupervisorConfig, *, stop_event: Optional[threading.Event] = None) -> None:
    """Drive the source -> restamp -> spool pipeline.

    ``stop_event``, when set, ends the loop after the next sample.
    Tests pass an Event; the daemon CLI installs SIGTERM/SIGINT
    handlers that set the same flag.
    """
    writer = DailySpoolWriter(cfg.spool_dir)
    guard = ZeroGuard()
    suspect = SuspectFlag()
    try:
        for sample in cfg.source:
            if stop_event is not None and stop_event.is_set():
                logger.info("stop requested; exiting supervisor")
                break
            try:
                if not guard.admit(sample):
                    # The loop is alive; keep the watchdog fed.
                    if cfg.watchdog_ping is not None:
                        cfg.watchdog_ping()
                    continue
                restamped = _restamp(sample)
                flag = suspect.check(sample)
                if flag:
                    restamped["flag"] = flag
                if cfg.reporter_id:
                    restamped["reporter_id"] = cfg.reporter_id
                writer.write(restamped)
                if cfg.timing_sidecar is not None:
                    cfg.timing_sidecar.maybe_sample(restamped["ts"])
                if cfg.live_feed is not None:
                    cfg.live_feed.offer(restamped)
                if cfg.watchdog_ping is not None:
                    cfg.watchdog_ping()
            except Exception:
                logger.exception("supervisor: error processing sample %r", sample)
    finally:
        writer.close()


def make_source(config: dict, *, force_simulate: bool = False) -> Iterator[dict]:
    """Pick the right source per config + CLI overrides."""
    sim_cfg = config.get("simulator", {})
    if force_simulate or sim_cfg.get("enabled"):
        logger.info("using simulator source (no hardware required)")
        return _simulator_source(sim_cfg)

    mag_cfg = config.get("mag", {})

    # Materialize a fresh mag-usb driver TOML from this run's loaded
    # config -- see core/driver_config.py for the schema mapping.  The
    # path defaults to /run/mag-recorder/<basename>, which systemd
    # creates+chowns via RuntimeDirectory=mag-recorder in the unit
    # file; setting [mag].driver_config_path overrides for tests /
    # ad-hoc runs.
    from .driver_config import render as _render_driver_config
    driver_config_path = mag_cfg.get(
        "driver_config_path",
        "/run/mag-recorder/mag-usb-driver.toml",
    )
    _render_driver_config(config, driver_config_path)
    logger.info("rendered mag-usb driver config: %s", driver_config_path)

    return _mag_usb_source(
        binary             = mag_cfg.get("mag_usb_binary", "/usr/local/bin/mag-usb"),
        device             = mag_cfg.get("device",         "/dev/ttyMAG0"),
        i2c_address        = int(mag_cfg.get("i2c_address", 0x23)),
        driver_config_path = driver_config_path,
        websocket          = config.get("websocket", {}),
    )
