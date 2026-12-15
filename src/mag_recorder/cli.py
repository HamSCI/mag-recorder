"""mag-recorder CLI entry point.

Subcommands:
    inventory   --json   CONTRACT v0.8 inventory
    validate    --json   CONTRACT v0.8 validation
    version     --json   version + git info
    config init|edit     §14 configuration interview
    daemon               long-running supervisor (with --simulate)
    probe-i2c            write the I2C addresses that answer (install runs it)
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import signal
import sys
import threading
from pathlib import Path


def _resolve_log_level() -> int:
    """§11 precedence: MAG_RECORDER_LOG_LEVEL -> CLIENT_LOG_LEVEL -> INFO."""
    for env_key in ("MAG_RECORDER_LOG_LEVEL", "CLIENT_LOG_LEVEL"):
        val = os.environ.get(env_key, "").upper().strip()
        if val and hasattr(logging, val):
            return getattr(logging, val)
    return logging.INFO


def _install_sighup_handler() -> None:
    """§11: re-read log level from env on SIGHUP."""
    def _on_sighup(signum, frame):
        level = _resolve_log_level()
        logging.getLogger().setLevel(level)
        logging.getLogger(__name__).info(
            "SIGHUP: log level set to %s", logging.getLevelName(level)
        )
    if hasattr(signal, "SIGHUP"):
        signal.signal(signal.SIGHUP, _on_sighup)


def _add_common(sub):
    sub.add_argument("--config", type=Path, default=None,
                     help="path to mag-recorder-config.toml")
    sub.add_argument("--log-level", default=None,
                     help="override log level (DEBUG/INFO/WARNING/ERROR)")


def main():
    contract_quiet = any(
        arg in ("inventory", "validate", "version") for arg in sys.argv[1:3]
    )

    root = logging.getLogger()
    root.setLevel(logging.WARNING if contract_quiet else _resolve_log_level())
    if not root.handlers:
        handler = logging.StreamHandler(sys.stderr)
        handler.setFormatter(
            logging.Formatter("%(levelname)s:%(name)s:%(message)s")
        )
        root.addHandler(handler)

    parser = argparse.ArgumentParser(
        prog="mag-recorder",
        description="RM3100 magnetometer recorder + PSWS uploader (sigmond client)",
    )
    sub = parser.add_subparsers(dest="command", help="command to run")

    sub_inv = sub.add_parser("inventory", help="CONTRACT v0.8 inventory")
    sub_inv.add_argument("--json", action="store_true", default=True)
    _add_common(sub_inv)

    sub_val = sub.add_parser("validate", help="CONTRACT v0.8 validation")
    sub_val.add_argument("--json", action="store_true", default=True)
    _add_common(sub_val)

    sub_ver = sub.add_parser("version", help="version info")
    sub_ver.add_argument("--json", action="store_true", default=True)
    _add_common(sub_ver)

    sub_dae = sub.add_parser("daemon", help="run recorder daemon")
    sub_dae.add_argument("--simulate", action="store_true",
                         help="use the simulator instead of mag-usb (no hardware needed)")
    sub_dae.add_argument("--instance", default=None,
                         help="Reporter-ID instance (loads /etc/mag-recorder/"
                              "<instance>.toml when present; falls back to "
                              "shared config otherwise). See sigmond's "
                              "MULTI-INSTANCE-ARCHITECTURE.md §6. "
                              "Dormant until the systemd unit is converted "
                              "to template form (Phase 8 migration).")
    _add_common(sub_dae)

    sub_pkg = sub.add_parser("package",
                             help="bundle a day's JSONL into OBS<date>T00:00.zip")
    sub_pkg.add_argument("--date", default=None,
                         help="UTC day to package (YYYY-MM-DD); default: yesterday")
    sub_pkg.add_argument("--overwrite", action="store_true",
                         help="replace an existing zip in the queue dir")
    sub_pkg.add_argument("--delete-source", action="store_true",
                         help="delete the source JSONL after packaging "
                              "(default: leave for trim janitor)")
    _add_common(sub_pkg)

    sub_up = sub.add_parser("upload",
                            help="drain the upload queue to PSWS via SFTP")
    sub_up.add_argument("--dry-run", action="store_true",
                        help="log what would be uploaded; do not invoke sftp")
    sub_up.add_argument("--max-uploads", type=int, default=None,
                        help="cap the number of zips shipped this run")
    _add_common(sub_up)

    sub_probe = sub.add_parser(
        "probe-i2c",
        help="scan the I2C bus and write the magnetometer and temperature "
             "addresses that answer")
    _add_common(sub_probe)

    sub_cfg = sub.add_parser("config", help="initialize or edit configuration")
    cfg_sub = sub_cfg.add_subparsers(dest="config_command")

    sub_init = cfg_sub.add_parser("init", help="write a fresh config from template")
    sub_init.add_argument("--reconfig", action="store_true",
                          help="overwrite existing config")
    sub_init.add_argument("--non-interactive", action="store_true",
                          help="use env-var defaults, do not prompt")
    _add_common(sub_init)

    sub_edit = cfg_sub.add_parser("edit", help="review the current config")
    sub_edit.add_argument("--non-interactive", action="store_true",
                          help="show current values, do not prompt")
    _add_common(sub_edit)

    # `config show` / `config apply` exist for the whiptail wizard
    # (scripts/config-wizard.sh) and any other tooling that wants to
    # round-trip the config as JSON through the same validator the
    # daemon uses.  Wired in via configurator.add_show_apply_subparsers
    # so the schema-aware code stays in one module.  We hand it
    # _add_common so the new subcommands inherit --config / --log-level
    # like every other sub.
    from mag_recorder import configurator as _cfg
    _cfg.add_show_apply_subparsers(cfg_sub, common=_add_common)

    args = parser.parse_args()
    if args.log_level and not contract_quiet:
        level_name = args.log_level.upper()
        if hasattr(logging, level_name):
            root.setLevel(getattr(logging, level_name))

    handlers = {
        "inventory": _handle_inventory,
        "validate":  _handle_validate,
        "version":   _handle_version,
        "daemon":    _handle_daemon,
        "config":    _handle_config,
        "package":   _handle_package,
        "upload":    _handle_upload,
        "probe-i2c": _handle_probe_i2c,
    }
    fn = handlers.get(args.command)
    if fn is None:
        parser.print_help()
        sys.exit(1)
    fn(args)


def _handle_probe_i2c(args):
    from mag_recorder import i2c_probe
    cfg = args.config or i2c_probe.DEFAULT_CONFIG
    sys.exit(i2c_probe.probe(cfg))


def _handle_config(args):
    from mag_recorder import configurator
    sub = getattr(args, "config_command", None)
    if sub == "init":
        sys.exit(configurator.cmd_config_init(args))
    if sub == "edit":
        sys.exit(configurator.cmd_config_edit(args))
    if sub == "show":
        sys.exit(configurator.cmd_config_show(args))
    if sub == "apply":
        sys.exit(configurator.cmd_config_apply(args))
    print("usage: mag-recorder config {init|edit|show|apply} [...]")
    sys.exit(2)


def _handle_inventory(args):
    from mag_recorder.config import DEFAULT_CONFIG_PATH, load_config
    from mag_recorder.contract import build_inventory, CONTRACT_VERSION

    config_path = args.config or Path(
        os.environ.get("MAG_RECORDER_CONFIG", str(DEFAULT_CONFIG_PATH))
    )
    try:
        config = load_config(config_path)
    except FileNotFoundError:
        payload = {
            "client":           "mag-recorder",
            "version":          "0.1.0",
            "contract_version": CONTRACT_VERSION,
            "config_path":      str(config_path),
            "instances":        [],
            "issues": [{
                "severity": "fail",
                "instance": "all",
                "message":  f"config not found: {config_path}",
            }],
        }
        print(json.dumps(payload, indent=2))
        return

    print(json.dumps(build_inventory(config, config_path), indent=2))


def _handle_validate(args):
    from mag_recorder.config import DEFAULT_CONFIG_PATH, load_config
    from mag_recorder.contract import build_validate

    config_path = args.config or Path(
        os.environ.get("MAG_RECORDER_CONFIG", str(DEFAULT_CONFIG_PATH))
    )
    try:
        config = load_config(config_path)
    except FileNotFoundError:
        payload = {
            "ok":          False,
            "config_path": str(config_path),
            "issues": [{
                "severity": "fail",
                "instance": "all",
                "message":  f"config not found: {config_path}",
            }],
        }
        print(json.dumps(payload, indent=2))
        sys.exit(1)
        return

    payload = build_validate(config, config_path)
    print(json.dumps(payload, indent=2))
    if not payload["ok"]:
        sys.exit(1)


def _handle_version(args):
    from mag_recorder import __version__
    from mag_recorder.version import GIT_INFO

    payload = {"client": "mag-recorder", "version": __version__}
    if GIT_INFO:
        payload["git"] = GIT_INFO
    print(json.dumps(payload, indent=2))


def _add_daemon_file_log(logger, config):
    """Tee daemon logging to the contract-declared process log.

    REQUIREMENTS.md §Logs promises "/var/log/mag-recorder/mag-recorder.log
    + journal", and contract.py advertises that path in the inventory, but
    the unit used to deliver only the file: StandardOutput=append: plus
    StandardError=inherit sent BOTH streams there, so nothing reached the
    journal.  A config-placeholder exit then looked like a bare
    "status=78/CONFIG" in systemctl with the reason visible only to someone
    who knew to cat the file.  The unit now sends stderr to the journal;
    this handler keeps the file half of the promise.

    Daemon-only on purpose: the inventory/validate/version subcommands emit
    JSON on stdout under the client contract, and must not gain log output.
    """
    log_dir = Path(
        (config.get("paths") or {}).get("log_dir", "/var/log/mag-recorder")
    )
    try:
        log_dir.mkdir(parents=True, exist_ok=True)
        handler = logging.FileHandler(log_dir / "mag-recorder.log")
    except OSError as exc:
        # Never let a log-path problem stop the daemon: stderr still goes
        # to the journal, which is now the primary channel.
        logger.warning("could not open process log in %s (%s); "
                       "journal-only for this run", log_dir, exc)
        return
    handler.setFormatter(logging.Formatter("%(levelname)s:%(name)s:%(message)s"))
    logging.getLogger().addHandler(handler)


def _handle_daemon(args):
    _install_sighup_handler()
    logger = logging.getLogger("mag_recorder.daemon")

    from mag_recorder.config import (
        extract_reporter_id, load_config, resolve_config_path,
    )
    from mag_recorder.core.live_feed import LiveFeed
    from mag_recorder.core.supervisor import (
        SupervisorConfig, run_supervisor, make_source,
    )

    # Phase-5 cutover (sigmond MULTI-INSTANCE-ARCHITECTURE.md §4).
    # Dormant on the current singleton systemd unit (args.instance is
    # None) until Phase 8 migration converts the unit to template form.
    instance = getattr(args, "instance", None)
    config_path = resolve_config_path(
        instance=instance, explicit_path=args.config,
    )
    config = load_config(config_path)
    # Before the placeholder gate below, so an EX_CONFIG exit is recorded in
    # the process log as well as the journal.
    _add_daemon_file_log(logger, config)
    reporter_id = extract_reporter_id(config_path)

    # ⛔ RECORD ANYWAY.  This used to sys.exit(78) and it cost W3USR-019
    # days of data from a healthy RM3100 (issue #8): the daemon consumes
    # none of these fields, so refusing to collect over them traded a
    # recoverable metadata gap for an unrecoverable one.  Samples are
    # cheap to keep and impossible to backfill; a station id can be typed
    # in next week and the whole banked spool then ships.
    from mag_recorder.config import unconfigured_placeholders, upload_blockers
    stale = unconfigured_placeholders(config)
    if stale:
        blocked = upload_blockers(config)
        logger.warning(
            "config still at template placeholders (%s) — RECORDING ANYWAY; "
            "samples accumulate in %s. %s Run `mag-recorder config init` "
            "(or `smd config init mag-recorder`) when PSWS has issued the "
            "identity, and the banked spool ships on the next upload.",
            ", ".join(stale),
            config["paths"]["spool_dir"],
            (f"Upload is HELD until {', '.join(blocked)} is set."
             if blocked else "Upload is unaffected."),
        )

    force_sim = args.simulate or \
        os.environ.get("MAG_RECORDER_SIMULATE", "").lower() in ("1", "true", "yes")
    logger.info("starting mag-recorder daemon (config=%s, simulate=%s, reporter_id=%s)",
                config_path, force_sim,
                reporter_id or "<not set; samples untagged>")

    stop_event = threading.Event()
    def _on_stop(signum, frame):
        logger.info("received signal %d; shutting down", signum)
        stop_event.set()
    signal.signal(signal.SIGTERM, _on_stop)
    signal.signal(signal.SIGINT,  _on_stop)

    # sd_notify via stdlib AF_UNIX SOCK_DGRAM -- same dependency-free
    # pattern wspr-recorder / psk-recorder / hfdl-recorder use.  No-op
    # when not running under systemd (NOTIFY_SOCKET unset).  Without
    # this, Type=notify in the unit times out at TimeoutStartSec because
    # mag-recorder never says "I'm READY", and systemd marks the unit
    # failed even though the supervisor is happily spooling samples.
    def _sd_notify(message: bytes) -> None:
        addr = os.environ.get("NOTIFY_SOCKET")
        if not addr:
            return
        try:
            import socket
            # Abstract-namespace sockets arrive '@'-prefixed in the env.
            if addr.startswith("@"):
                addr = "\0" + addr[1:]
            with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as sock:
                sock.connect(addr)
                sock.sendall(message)
        except OSError as exc:
            logger.debug("sd_notify %r failed: %s", message, exc)

    watchdog_ping = lambda: _sd_notify(b"WATCHDOG=1")  # noqa: E731
    notify_ready  = lambda: _sd_notify(b"READY=1")     # noqa: E731

    source = make_source(config, force_simulate=force_sim)

    tcfg = config.get("timing", {})
    timing_sidecar = None
    if tcfg.get("provenance", True):
        from mag_recorder.core.timing_sidecar import TimingSidecar
        timing_sidecar = TimingSidecar(
            Path(config["paths"]["spool_dir"]),
            interval_sec  = float(tcfg.get("provenance_interval_sec", 60)),
            heartbeat_sec = float(tcfg.get("provenance_heartbeat_sec", 600)),
        )

    sup_cfg = SupervisorConfig(
        spool_dir      = Path(config["paths"]["spool_dir"]),
        source         = source,
        watchdog_ping  = watchdog_ping,
        reporter_id    = reporter_id,
        timing_sidecar = timing_sidecar,
        live_feed      = LiveFeed(),
    )

    if notify_ready is not None:
        notify_ready()
    run_supervisor(sup_cfg, stop_event=stop_event)


def _handle_package(args):
    logger = logging.getLogger("mag_recorder.package")
    from mag_recorder.config import DEFAULT_CONFIG_PATH, load_config
    from mag_recorder.core.packager import package_day, yesterday_utc

    config_path = args.config or Path(
        os.environ.get("MAG_RECORDER_CONFIG", str(DEFAULT_CONFIG_PATH))
    )
    config = load_config(config_path)
    paths = config["paths"]
    date_str = args.date or yesterday_utc()

    try:
        station = config.get("station", {}) or {}
        result = package_day(
            spool_dir     = Path(paths["spool_dir"]),
            queue_dir     = Path(paths["upload_queue_dir"]),
            date_str      = date_str,
            delete_source = args.delete_source,
            overwrite     = args.overwrite,
            # <site>-<YYYYMMDD>-runmag.log prefix: callsign, else PSWS id.
            site          = station.get("callsign") or station.get("psws_station_id"),
        )
    except FileExistsError as exc:
        logger.error("%s", exc)
        sys.exit(2)

    if getattr(result, "already_packaged", False):
        # A re-run (boot, sdr-recover restore, a second timer firing) with
        # nothing new.  Exit 0 so the unit moves on to the upload step.
        where = ("waits in the queue" if result.queued
                 else "was shipped and acked")
        logger.info("already packaged %s: %s %s; nothing new",
                    date_str, result.out_zip.name, where)
        print(f"already packaged {date_str}: {result.out_zip.name} {where}")
        return

    if getattr(result, "skipped", False):
        # All-zero day: package_day logged why, once.  Build nothing, exit 0
        # so the unit moves on to the upload step.
        return

    if result is None:
        # Not an error -- the scheduled timer runs whether or not
        # the daemon collected data for the day.  An operator who
        # wanted strict "must have data" semantics would check the
        # log for this warning.
        logger.warning("nothing to package for %s", date_str)
        return

    print(f"packaged {result.sample_lines} samples: {result.out_zip}")


def _handle_upload(args):
    logger = logging.getLogger("mag_recorder.upload")
    from mag_recorder.config import DEFAULT_CONFIG_PATH, load_config
    from mag_recorder.core.uploader import drain_queue

    config_path = args.config or Path(
        os.environ.get("MAG_RECORDER_CONFIG", str(DEFAULT_CONFIG_PATH))
    )
    config = load_config(config_path)
    paths = config["paths"]
    queue_dir = Path(paths["upload_queue_dir"])

    if not config.get("uploader", {}).get("enabled", True):
        logger.error("uploader.enabled = false in config; nothing to do")
        sys.exit(1)

    # ⛔ No identity yet is WAITING, not failing.  Exiting non-zero would
    # paint mag-recorder-upload.timer failed on every tick and bury the
    # real upload faults among the noise -- and nothing is wrong here: the
    # archives are packaged, intact, and will ship unchanged once PSWS
    # issues the identity.  Report the depth so an operator can see what
    # is waiting on them.
    from mag_recorder.config import upload_blockers
    blocked = upload_blockers(config)
    if blocked:
        from mag_recorder.core.uploader import find_zips
        held = len(find_zips(queue_dir))
        logger.warning(
            "upload HELD: %s not set. %d archive(s) waiting in %s; they "
            "ship unchanged once PSWS issues the identity. Nothing is lost.",
            ", ".join(blocked), held, queue_dir,
        )
        print(f"upload: held={held} (waiting on {', '.join(blocked)})")
        return

    acked, failed, remaining = drain_queue(
        queue_dir,
        config,
        dry_run     = args.dry_run,
        max_uploads = args.max_uploads,
    )

    suffix = " [dry-run]" if args.dry_run else ""
    print(f"upload: acked={acked} failed={failed} remaining={len(remaining)}{suffix}")
    if failed > 0:
        sys.exit(1)


if __name__ == "__main__":
    main()
