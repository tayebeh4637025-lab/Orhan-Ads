#!/usr/bin/python3
"""Root-owned, allowlisted operations for the Fragment Ads web panel."""

from __future__ import annotations

import hashlib
import json
import os
import platform
import re
import stat
import subprocess
import sys
import time
import urllib.parse
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import xray_ads


FEEDS_FILE = Path("/etc/x-ui/ads-feeds.json")
REMOVE_CATALOG_ROLLBACK_FILE = Path("/etc/x-ui/.ads-feeds-rollback.json")
STATE_DIR = Path("/var/lib/fragment-ads")
STATE_FILE = STATE_DIR / "status.json"
EVENTS_FILE = STATE_DIR / "events.json"
BACKUP_DIR = Path("/etc/x-ui/backups")
TIMEZONE_FILE = Path("/etc/timezone")
LOCALTIME_FILE = Path("/etc/localtime")
ZONEINFO_DIR = Path("/usr/share/zoneinfo")
TIMER_OVERRIDE = Path(
    "/etc/systemd/system/fragment-ads-feed-update.timer.d/override.conf"
)
UPDATE_COMMAND = "/usr/local/sbin/fragment-ads-update-feed"
FEED_UPDATE_UNIT = "fragment-ads-feed-update.service"
TIMER_UNIT = "fragment-ads-feed-update.timer"
SERVICE_UNIT = "x-ui.service"
INTERVAL_MIN = 1
INTERVAL_MAX = 1440
NEXT_RUN_RETRIES = 10
NEXT_RUN_POLL_SECONDS = 0.5
BACKUP_ID_RE = re.compile(r"feed-[0-9]{8}T[0-9]{6}Z-[0-9]+")


def _fail(message: str) -> None:
    raise xray_ads.ConfigError(message)


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _read_json(path: Path, *, maximum: int = 64 * 1024) -> Any:
    if path.is_symlink() or not path.is_file():
        _fail("A protected management file is missing or unsafe.")
    try:
        info = path.stat()
        if not stat.S_ISREG(info.st_mode) or info.st_size > maximum:
            _fail("A protected management file is unsafe or too large.")
        if os.name == "posix" and (
            info.st_mode & 0o077
            or info.st_nlink != 1
            or (os.geteuid() == 0 and info.st_uid != 0)
        ):
            _fail("A protected management file must be root-only.")
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        _fail("A protected management file could not be read.")


def _write_json(path: Path, value: Any) -> None:
    xray_ads._private_write(
        path,
        (json.dumps(value, separators=(",", ":"), ensure_ascii=False) + "\n").encode(),
    )


def validate_interval(value: Any) -> int:
    if type(value) is not int or not INTERVAL_MIN <= value <= INTERVAL_MAX:
        _fail(f"Update interval must be a whole number from {INTERVAL_MIN} to {INTERVAL_MAX} minutes.")
    return value


def append_event(path: Path, event: dict[str, str]) -> None:
    events: list[dict[str, str]] = []
    if path.exists():
        loaded = _read_json(path, maximum=128 * 1024)
        if not isinstance(loaded, list) or any(
            not isinstance(item, dict)
            or set(item) != {"time", "event", "feed_id"}
            for item in loaded
        ):
            _fail("The protected event history is malformed.")
        events = loaded
    events.append(event)
    _write_json(path, events[-50:])


def record_sync_status(
    status_path: Path,
    events_path: Path,
    success: bool,
) -> None:
    previous: dict[str, Any] = {}
    if status_path.exists() and not status_path.is_symlink():
        try:
            loaded = _read_json(status_path)
            if isinstance(loaded, dict):
                previous = loaded
        except xray_ads.ConfigError:
            raise
    now = _now()
    result = {
        "last_run_at": now,
        "last_result": "success" if success else "failed",
        "last_success_at": now if success else previous.get("last_success_at"),
    }
    feed_last_success = previous.get("feed_last_success_at")
    if not isinstance(feed_last_success, dict):
        feed_last_success = {}
    feed_url_hashes = previous.get("feed_url_sha256")
    if not isinstance(feed_url_hashes, dict):
        feed_url_hashes = {}
    if success:
        feeds = xray_ads.read_feed_catalog(FEEDS_FILE, allow_missing=True)
        feed_last_success = {feed["id"]: now for feed in feeds}
        feed_url_hashes = {
            feed["id"]: hashlib.sha256(feed["url"].encode("utf-8")).hexdigest()
            for feed in feeds
        }
    result["feed_last_success_at"] = feed_last_success
    result["feed_url_sha256"] = feed_url_hashes
    _write_json(status_path, result)
    append_event(
        events_path,
        {"time": now, "event": "sync_succeeded" if success else "sync_failed", "feed_id": ""},
    )


def _run(
    args: list[str],
    *,
    timeout: int = 30,
    env: dict[str, str] | None = None,
    runner: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run,
) -> subprocess.CompletedProcess[str]:
    try:
        return runner(
            args, check=False, capture_output=True, text=True, timeout=timeout,
            env=env,
        )
    except (OSError, subprocess.TimeoutExpired):
        _fail("The requested system operation failed.")


def apply_feed_update(
    *,
    via_service: bool = False,
    runner: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run,
) -> None:
    if via_service:
        active = _run(
            ["systemctl", "is-active", "--quiet", FEED_UPDATE_UNIT], runner=runner
        )
        if active.returncode == 0:
            _fail("A feed update is already running.")
        if active.returncode != 3:
            _fail("systemd could not determine whether a feed update is running.")
        result = _run(
            ["systemctl", "start", "--no-block", FEED_UPDATE_UNIT], runner=runner
        )
    else:
        result = _run([UPDATE_COMMAND], timeout=300, runner=runner)
    if result.returncode != 0:
        _fail("Feed synchronization failed; the previous active Xray configuration was preserved.")


def _timer_state(
    runner: Callable[..., subprocess.CompletedProcess[str]],
) -> tuple[bool, bool]:
    active_result = _run(
        ["systemctl", "is-active", "--quiet", TIMER_UNIT], runner=runner
    )
    if active_result.returncode not in {0, 3}:
        _fail("systemd could not determine whether the feed timer is active.")
    active = active_result.returncode == 0
    enabled_result = _run(["systemctl", "is-enabled", TIMER_UNIT], runner=runner)
    enabled_status = enabled_result.stdout.strip()
    if enabled_status not in {"enabled", "disabled"}:
        _fail("systemd could not determine whether the feed timer is enabled.")
    enabled = enabled_status == "enabled"
    return active, enabled


def _disable_feed_timer(
    runner: Callable[..., subprocess.CompletedProcess[str]],
) -> None:
    result = _run(["systemctl", "disable", "--now", TIMER_UNIT], runner=runner)
    if result.returncode != 0:
        _fail("systemd could not disable the feed timer.")
    active_result = _run(
        ["systemctl", "is-active", "--quiet", TIMER_UNIT], runner=runner
    )
    if active_result.returncode != 3:
        _fail("The feed timer is still active after the disable request.")


def _restore_timer_state(
    state: tuple[bool, bool],
    runner: Callable[..., subprocess.CompletedProcess[str]],
) -> bool:
    active, enabled = state
    enable_command = (
        ["systemctl", "enable", TIMER_UNIT]
        if enabled
        else ["systemctl", "disable", TIMER_UNIT]
    )
    if _run(enable_command, runner=runner).returncode != 0:
        return False
    active_command = (
        ["systemctl", "start", TIMER_UNIT]
        if active
        else ["systemctl", "stop", TIMER_UNIT]
    )
    return _run(active_command, runner=runner).returncode == 0


def _service_state(
    runner: Callable[..., subprocess.CompletedProcess[str]],
) -> bool:
    result = _run(
        ["systemctl", "is-active", "--quiet", SERVICE_UNIT], runner=runner
    )
    if result.returncode not in {0, 3}:
        _fail("systemd could not determine whether x-ui is active.")
    return result.returncode == 0


def _restore_service_state(
    active: bool,
    runner: Callable[..., subprocess.CompletedProcess[str]],
) -> bool:
    try:
        if _service_state(runner) == active:
            return True
        action = "start" if active else "stop"
        if _run(["systemctl", action, SERVICE_UNIT], runner=runner).returncode != 0:
            return False
        return _service_state(runner) == active
    except xray_ads.ConfigError:
        return False


def _next_timer_deadline(
    runner: Callable[..., subprocess.CompletedProcess[str]],
    *,
    strict: bool,
) -> str:
    command_failed = False
    for property_name in ("NextElapseUSecRealtime", "NextElapseUSecMonotonic"):
        result = _run(
            ["systemctl", "show", "-p", property_name, "--value", TIMER_UNIT],
            runner=runner,
        )
        if result.returncode != 0:
            command_failed = True
            continue
        deadline = result.stdout.strip()
        if not deadline or deadline.lower() in {
            "-", "n/a", "never", "0", "0s", "infinity", "infinite",
        }:
            continue
        if property_name == "NextElapseUSecMonotonic":
            return f"monotonic: {deadline}"[:120]
        return deadline[:120]
    if strict and command_failed:
        _fail("Could not verify the update timer's next run.")
    return ""


def _wait_for_next_run(
    runner: Callable[..., subprocess.CompletedProcess[str]],
) -> str:
    for attempt in range(NEXT_RUN_RETRIES):
        next_time = _next_timer_deadline(runner, strict=True)
        if next_time:
            return next_time
        if attempt + 1 < NEXT_RUN_RETRIES:
            time.sleep(NEXT_RUN_POLL_SECONDS)
    _fail("The update timer has no scheduled next run.")


def _utc_timestamp(value: str) -> str:
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return value
    if parsed.tzinfo is None:
        parsed = parsed.astimezone()
    return parsed.astimezone(timezone.utc).isoformat(timespec="seconds")


def _system_timezone_name() -> str | None:
    candidates: list[str] = []
    configured_env = os.environ.get("TZ", "").removeprefix(":")
    if configured_env:
        candidates.append(configured_env)
    try:
        configured = TIMEZONE_FILE.read_text(encoding="ascii").strip()
        if configured:
            candidates.append(configured)
    except OSError:
        pass
    try:
        localtime = LOCALTIME_FILE.resolve(strict=True)
        zoneinfo = ZONEINFO_DIR.resolve(strict=True)
        candidates.append(localtime.relative_to(zoneinfo).as_posix())
    except (OSError, ValueError):
        pass
    for candidate in candidates:
        try:
            ZoneInfo(candidate)
        except (ValueError, ZoneInfoNotFoundError):
            continue
        return candidate
    return None


def _read_sync_state() -> dict[str, Any]:
    if not STATE_FILE.exists():
        return {}
    try:
        loaded = _read_json(STATE_FILE)
        return loaded if isinstance(loaded, dict) else {}
    except xray_ads.ConfigError:
        return {}


def _feed_table_records() -> list[dict[str, str]]:
    feeds = xray_ads.read_feed_catalog(FEEDS_FILE, allow_missing=True)
    sync_state = _read_sync_state()
    per_feed = sync_state.get("feed_last_success_at")
    per_feed_hashes = sync_state.get("feed_url_sha256")
    records = []
    for feed in feeds:
        domain = urllib.parse.urlsplit(feed["url"]).hostname or ""
        current_hash = hashlib.sha256(feed["url"].encode("utf-8")).hexdigest()
        last_updated = "never"
        if (
            isinstance(per_feed, dict)
            and isinstance(per_feed_hashes, dict)
            and per_feed_hashes.get(feed["id"]) == current_hash
        ):
            last_updated = per_feed.get(feed["id"], "never")
        records.append({
            "id": feed["id"],
            "status": "configured",
            "domain": domain,
            "last_updated_at": (
                _utc_timestamp(last_updated)
                if isinstance(last_updated, str) and last_updated != "never"
                else "never"
            ),
        })
    return records


def get_status(
    *,
    state_file: Path = STATE_FILE,
    events_file: Path = EVENTS_FILE,
    runner: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run,
) -> dict[str, Any]:
    def command_ok(args: list[str]) -> bool:
        return _run(args, runner=runner).returncode == 0

    def command_text(args: list[str], timeout: int = 10) -> str:
        result = _run(args, timeout=timeout, runner=runner)
        return result.stdout.strip()[:120] if result.returncode == 0 else ""

    last_run: dict[str, Any] = {}
    if state_file.exists():
        try:
            loaded = _read_json(state_file)
            if isinstance(loaded, dict):
                last_run = loaded
        except xray_ads.ConfigError:
            last_run = {"last_result": "unavailable"}
    events: list[dict[str, str]] = []
    if events_file.exists():
        try:
            loaded_events = _read_json(events_file, maximum=128 * 1024)
            if isinstance(loaded_events, list):
                events = [
                    {"time": item["time"], "event": item["event"]}
                    for item in loaded_events[-10:]
                    if isinstance(item, dict)
                    and isinstance(item.get("time"), str)
                    and isinstance(item.get("event"), str)
                ]
        except xray_ads.ConfigError:
            events = [{"time": "", "event": "event_history_unavailable"}]
    arch = "arm64" if platform.machine().lower() in {"aarch64", "arm64"} else "amd64"
    xray = Path(f"/usr/local/x-ui/bin/xray-linux-{arch}")
    version = command_text([str(xray), "version"])
    xray_healthy = False
    config = Path("/usr/local/x-ui/bin/config.json")
    if xray.is_file() and config.is_file():
        result = _run(
            [str(xray), "run", "-test", "-c", str(config)],
            timeout=30,
            env={**os.environ, "XRAY_LOCATION_ASSET": "/opt/xui-egress"},
            runner=runner,
        )
        xray_healthy = result.returncode == 0
    next_run = _next_timer_deadline(runner, strict=False)
    if next_run and not next_run.startswith("monotonic: "):
        next_run = _utc_timestamp(next_run)
    interval = 5
    if TIMER_OVERRIDE.is_file() and not TIMER_OVERRIDE.is_symlink():
        try:
            match = re.search(
                r"(?m)^OnUnitActiveSec=([1-9][0-9]*)min$",
                TIMER_OVERRIDE.read_text(encoding="ascii"),
            )
            if match:
                interval = int(match.group(1))
        except OSError:
            interval = 5
    return {
        "service_active": command_ok(["systemctl", "is-active", "--quiet", SERVICE_UNIT]),
        "timer_active": command_ok(["systemctl", "is-active", "--quiet", TIMER_UNIT]),
        "timer_enabled": command_text(["systemctl", "is-enabled", TIMER_UNIT]) == "enabled",
        "next_run": next_run or "not scheduled",
        "interval_minutes": interval,
        "xray_version": version.splitlines()[0][:80] if version else "unavailable",
        "xray_healthy": xray_healthy,
        "last_run_at": last_run.get("last_run_at", "never"),
        "last_result": last_run.get("last_result", "not run"),
        "last_success_at": last_run.get("last_success_at", "never"),
        "events": events,
    }


def _schedule_spec(minutes: int) -> str:
    interval = validate_interval(minutes)
    return f"{interval}min"


def set_schedule(
    minutes: Any,
    *,
    override_path: Path = TIMER_OVERRIDE,
    runner: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run,
) -> dict[str, Any]:
    interval = validate_interval(minutes)
    feeds = xray_ads.read_feed_catalog(FEEDS_FILE, allow_missing=True)
    if not feeds:
        _disable_feed_timer(runner)
        _fail("Add and validate at least one feed before configuring scheduled updates.")
    spec = _schedule_spec(interval)
    analysis = _run(["systemd-analyze", "timespan", spec], runner=runner)
    if analysis.returncode != 0:
        _fail("systemd rejected the requested update interval.")
    timer_active_before, timer_enabled_before = _timer_state(runner)
    previous = None
    if override_path.exists():
        if override_path.is_symlink() or not override_path.is_file():
            _fail("The timer override path is unsafe.")
        previous = override_path.read_bytes()
    content = (
        "[Timer]\n"
        "OnCalendar=\n"
        "OnBootSec=\n"
        "OnActiveSec=\n"
        "OnUnitActiveSec=\n"
        f"OnActiveSec={spec}\n"
        f"OnUnitActiveSec={spec}\n"
        "AccuracySec=1s\n"
    ).encode("ascii")
    try:
        xray_ads._private_write(override_path, content, mode=0o644)
        if _run(["systemctl", "daemon-reload"], runner=runner).returncode != 0:
            _fail("systemd could not reload the update schedule.")
        start_command = (
            ["systemctl", "restart", TIMER_UNIT]
            if timer_active_before else ["systemctl", "enable", "--now", TIMER_UNIT]
        )
        if _run(start_command, runner=runner).returncode != 0:
            _fail("systemd could not activate the update schedule.")
        if _run(
            ["systemctl", "is-active", "--quiet", TIMER_UNIT], runner=runner
        ).returncode != 0:
            _fail("The update timer is not active after the change.")
        next_time = _wait_for_next_run(runner)
    except Exception:
        rollback_ok = True
        try:
            if previous is None:
                override_path.unlink(missing_ok=True)
            else:
                xray_ads._private_write(override_path, previous, mode=0o644)
            rollback_ok = _run(
                ["systemctl", "daemon-reload"], runner=runner
            ).returncode == 0
            if timer_active_before:
                rollback_ok = _run(
                    ["systemctl", "restart", TIMER_UNIT], runner=runner
                ).returncode == 0 and rollback_ok
            else:
                rollback_ok = _run(
                    ["systemctl", "stop", TIMER_UNIT], runner=runner
                ).returncode == 0 and rollback_ok
                if not timer_enabled_before:
                    rollback_ok = _run(
                        ["systemctl", "disable", TIMER_UNIT], runner=runner
                    ).returncode == 0 and rollback_ok
        except (OSError, xray_ads.ConfigError):
            rollback_ok = False
        if not rollback_ok:
            _fail("The schedule update failed and systemd could not fully restore the previous timer state.")
        raise
    return {"interval_minutes": interval, "next_run": next_time}


def list_backups(backup_root: Path = BACKUP_DIR) -> list[dict[str, str]]:
    if not backup_root.is_dir() or backup_root.is_symlink():
        return []
    results = []
    for folder in sorted(backup_root.iterdir(), reverse=True):
        if (
            not BACKUP_ID_RE.fullmatch(folder.name)
            or folder.is_symlink()
            or not folder.is_dir()
        ):
            continue
        catalog = folder / "ads-feeds.json"
        if catalog.is_file() and not catalog.is_symlink():
            created_at = datetime.strptime(
                folder.name[5:20], "%Y%m%dT%H%M%S"
            ).replace(tzinfo=timezone.utc)
            results.append({
                "id": folder.name,
                "created": created_at.isoformat(timespec="seconds"),
            })
    return results[:50]


def restore_backup(
    backup_id: Any,
    *,
    catalog_file: Path = FEEDS_FILE,
    backup_root: Path = BACKUP_DIR,
    updater: Callable[[], None] | None = None,
    runner: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run,
) -> dict[str, str]:
    if not isinstance(backup_id, str) or not BACKUP_ID_RE.fullmatch(backup_id):
        _fail("The selected backup ID is invalid.")
    if backup_root.is_symlink():
        _fail("The backup directory is unsafe.")
    backup_catalog = backup_root / backup_id / "ads-feeds.json"
    feeds = xray_ads.read_feed_catalog(backup_catalog)
    if not feeds:
        _fail("The selected backup does not contain any feeds.")
    if not catalog_file.is_file() or catalog_file.is_symlink():
        _fail("The current feed catalog is unsafe.")
    old_bytes = catalog_file.read_bytes()
    via_service = updater is None
    if via_service and (
        REMOVE_CATALOG_ROLLBACK_FILE.exists()
        or REMOVE_CATALOG_ROLLBACK_FILE.is_symlink()
    ):
        _fail("A previous feed update has not completed.")
    if catalog_file.is_file() and not catalog_file.is_symlink():
        current_feeds = xray_ads.read_feed_catalog(catalog_file)
        backup_root.mkdir(mode=0o700, parents=True, exist_ok=True)
        stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        snapshot_id = f"feed-{stamp}-{os.getpid()}"
        sequence = 0
        while (backup_root / snapshot_id).exists():
            sequence += 1
            snapshot_id = f"feed-{stamp}-{os.getpid() + sequence}"
        snapshot_dir = backup_root / snapshot_id
        snapshot_dir.mkdir(mode=0o700)
        xray_ads.write_feed_catalog(snapshot_dir / "ads-feeds.json", current_feeds)
    try:
        if via_service:
            xray_ads._private_write(REMOVE_CATALOG_ROLLBACK_FILE, old_bytes)
        xray_ads.write_feed_catalog(catalog_file, feeds)
        if updater is None:
            apply_feed_update(via_service=True, runner=runner)
        else:
            updater()
    except (xray_ads.ConfigError, OSError) as exc:
        try:
            xray_ads._private_write(catalog_file, old_bytes)
        except (xray_ads.ConfigError, OSError):
            _fail("Backup restore failed and the previous feed catalog could not be fully restored.")
        rollback_ok = True
        if via_service:
            try:
                REMOVE_CATALOG_ROLLBACK_FILE.unlink(missing_ok=True)
            except OSError:
                rollback_ok = False
        if not rollback_ok:
            _fail("Backup restore failed and its rollback marker could not be removed.")
        raise exc
    return {"status": "queued" if via_service else "restored"}


def remove_feed(
    feed_id: Any,
    *,
    catalog_file: Path | None = None,
    runner: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run,
    updater: Callable[[], None] | None = None,
) -> list[dict[str, str]]:
    catalog_file = FEEDS_FILE if catalog_file is None else catalog_file
    old_feeds = xray_ads.read_feed_catalog(catalog_file)
    old_bytes = catalog_file.read_bytes()
    remaining = [entry for entry in old_feeds if entry["id"] != feed_id]
    if len(remaining) == len(old_feeds):
        _fail("The selected feed does not exist.")
    service_state = _service_state(runner)
    timer_state = _timer_state(runner) if not remaining else None
    via_service = updater is None
    if via_service:
        if (
            REMOVE_CATALOG_ROLLBACK_FILE.exists()
            or REMOVE_CATALOG_ROLLBACK_FILE.is_symlink()
        ):
            _fail("A previous feed removal has not completed.")
        xray_ads._private_write(REMOVE_CATALOG_ROLLBACK_FILE, old_bytes)
    update = updater or (lambda: apply_feed_update(via_service=True, runner=runner))
    try:
        result = xray_ads.remove_feed_from_catalog(catalog_file, feed_id)
        if not remaining:
            _disable_feed_timer(runner)
        update()
    except Exception:
        rollback_ok = True
        try:
            xray_ads._private_write(catalog_file, old_bytes)
        except (xray_ads.ConfigError, OSError):
            rollback_ok = False
        if via_service:
            try:
                REMOVE_CATALOG_ROLLBACK_FILE.unlink(missing_ok=True)
            except OSError:
                rollback_ok = False
        if timer_state is not None:
            try:
                rollback_ok = _restore_timer_state(timer_state, runner) and rollback_ok
            except (xray_ads.ConfigError, OSError):
                rollback_ok = False
        rollback_ok = _restore_service_state(service_state, runner) and rollback_ok
        if not rollback_ok:
            _fail("Feed removal failed and the previous feed, timer, or x-ui service state could not be fully restored.")
        raise
    return result


def dispatch(request: Any) -> dict[str, Any]:
    if not isinstance(request, dict) or not isinstance(request.get("action"), str):
        _fail("The management request is invalid.")
    action = request["action"]
    allowed_fields = {
        "list_feeds": {"action"},
        "add_feed": {"action", "url"},
        "replace_feed": {"action", "feed_id", "url"},
        "remove_feed": {"action", "feed_id"},
        "apply": {"action"},
        "status": {"action"},
        "set_schedule": {"action", "minutes"},
        "list_backups": {"action"},
        "restore_backup": {"action", "backup_id"},
    }
    if action not in allowed_fields or set(request) - allowed_fields[action]:
        _fail("The management action is not supported.")
    if action == "list_feeds":
        return {
            "feeds": _feed_table_records(),
            "server_timezone": _system_timezone_name(),
        }
    if action == "add_feed":
        result = xray_ads.add_feed_to_catalog(FEEDS_FILE, request.get("url"))
        append_event(EVENTS_FILE, {"time": _now(), "event": "feed_added", "feed_id": result["id"]})
        return {"feed": result}
    if action == "replace_feed":
        result = xray_ads.replace_feed_in_catalog(
            FEEDS_FILE, request.get("feed_id"), request.get("url")
        )
        append_event(EVENTS_FILE, {"time": _now(), "event": "feed_replaced", "feed_id": result["id"]})
        return {"feed": result}
    if action == "remove_feed":
        feed_id = request.get("feed_id")
        result = remove_feed(feed_id)
        append_event(EVENTS_FILE, {"time": _now(), "event": "feed_removed", "feed_id": feed_id})
        return {"feeds": result}
    if action == "apply":
        if not xray_ads.read_feed_catalog(FEEDS_FILE, allow_missing=True):
            _disable_feed_timer(subprocess.run)
            _fail("Add and validate at least one feed before synchronizing.")
        apply_feed_update(via_service=True)
        return {"status": "queued"}
    if action == "status":
        return get_status()
    if action == "set_schedule":
        result = set_schedule(request.get("minutes"))
        append_event(
            EVENTS_FILE,
            {"time": _now(), "event": f"schedule_set_{result['interval_minutes']}m", "feed_id": ""},
        )
        return result
    if action == "list_backups":
        return {"backups": list_backups()}
    if action == "restore_backup":
        result = restore_backup(
            request.get("backup_id"),
            catalog_file=FEEDS_FILE,
            backup_root=BACKUP_DIR,
        )
        append_event(
            EVENTS_FILE,
            {
                "time": _now(),
                "event": (
                    "backup_restore_queued"
                    if result["status"] == "queued"
                    else "backup_restored"
                ),
                "feed_id": "",
            },
        )
        return result
    _fail("The management action is not supported.")


def main() -> int:
    if os.geteuid() != 0:
        print("ERROR: privileged helper must run as root.", file=sys.stderr)
        return 1
    if sys.argv[1:] == ["--record-sync", "success"] or sys.argv[1:] == [
        "--record-sync", "failed"
    ]:
        try:
            record_sync_status(
                STATE_FILE, EVENTS_FILE, success=sys.argv[2] == "success"
            )
        except (xray_ads.ConfigError, OSError):
            print("ERROR: dashboard sync status could not be saved.", file=sys.stderr)
            return 1
        return 0
    if sys.argv[1:]:
        print("ERROR: unsupported privileged helper arguments.", file=sys.stderr)
        return 2
    try:
        raw = sys.stdin.buffer.read(8193)
        if len(raw) > 8192:
            _fail("The management request is too large.")
        request = json.loads(raw)
        response = dispatch(request)
        print(json.dumps({"ok": True, "data": response}, separators=(",", ":")))
    except (xray_ads.ConfigError, json.JSONDecodeError) as exc:
        message = str(exc) if isinstance(exc, xray_ads.ConfigError) else "The management request is invalid."
        print(json.dumps({"ok": False, "error": message}, separators=(",", ":")))
        return 1
    except (OSError, ValueError) as exc:
        print(json.dumps({"ok": False, "error": "The management operation failed."}, separators=(",", ":")))
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
