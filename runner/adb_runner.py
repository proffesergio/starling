"""Host-side fleet runner.

Discovers adb-attached devices, leases one task per device from the
orchestration server, and executes the leased scenario through
`am instrument`. Runs on the workstation the fleet is tethered to.

The runner never invents interactions: it executes a JUnit target that was
compiled into the tenant's test bundle. The server chooses which scenario runs
and supplies parameters; it cannot supply steps.
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import logging
import re
import subprocess
import sys
import time
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx

log = logging.getLogger("starling.runner")

ADB_TIMEOUT_SECONDS = 60
INSTRUMENT_POLL_SECONDS = 2

# `am instrument -r` emits a stream of key/value blocks; these are the fields
# needed to turn a run into a pass/fail summary.
_STATUS_CODE_RE = re.compile(r"^INSTRUMENTATION_STATUS_CODE:\s*(-?\d+)", re.M)
_RESULT_RE = re.compile(r"^INSTRUMENTATION_STATUS:\s*([\w.]+)=(.*)$", re.M)
_TESTS_RE = re.compile(r"Tests run:\s*(\d+),\s*Failures:\s*(\d+)", re.M)


@dataclass(slots=True)
class DeviceSlot:
    serial: str
    model: str
    access_token: str | None = None
    device_id: str | None = None
    log_seq: int = 0
    pending_logs: list[dict[str, Any]] = field(default_factory=list)


def _adb(serial: str | None, *args: str, timeout: int = ADB_TIMEOUT_SECONDS) -> str:
    cmd = ["adb"]
    if serial:
        cmd += ["-s", serial]
    cmd += list(args)
    proc = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    if proc.returncode != 0:
        raise RuntimeError(f"adb {' '.join(args)} failed: {proc.stderr.strip()}")
    return proc.stdout


def discover_devices() -> list[DeviceSlot]:
    out = _adb(None, "devices", "-l")
    slots: list[DeviceSlot] = []
    for line in out.splitlines()[1:]:
        # `adb devices -l` rows are "<serial> <state> [key:value ...]";
        # trailing blank lines and the "* daemon started *" notices are not.
        parts = line.split()
        if len(parts) < 2:
            continue
        serial, state = parts[0], parts[1]
        if state != "device":
            log.warning("skipping %s (state=%s)", serial, state)
            continue
        try:
            model = _adb(serial, "shell", "getprop", "ro.product.model").strip()
        except Exception:
            model = "unknown"
        slots.append(DeviceSlot(serial=serial, model=model))
    return slots


def device_fingerprint(serial: str) -> str:
    """Stable per-device identifier that is not a raw hardware ID.

    Derived from serial plus immutable build props, then hashed, so the server
    never receives an identifier that can be traced back to the handset.
    """
    props = []
    for prop in ("ro.product.model", "ro.product.manufacturer", "ro.build.fingerprint"):
        try:
            props.append(_adb(serial, "shell", "getprop", prop).strip())
        except Exception:
            props.append("")
    material = "|".join([serial, *props])
    return hashlib.sha256(material.encode()).hexdigest()


class RunnerClient:
    def __init__(self, base_url: str, http: httpx.AsyncClient) -> None:
        self._base = base_url.rstrip("/")
        self._http = http

    async def register(self, slot: DeviceSlot, code: str) -> None:
        body = {
            "enrollment_code": code,
            "fingerprint": device_fingerprint(slot.serial),
            "label": f"{slot.model} ({slot.serial})",
            "model": slot.model,
            "client_version": "runner-1.0.0",
        }
        try:
            body["manufacturer"] = _adb(
                slot.serial, "shell", "getprop", "ro.product.manufacturer"
            ).strip()
            body["os_version"] = _adb(
                slot.serial, "shell", "getprop", "ro.build.version.release"
            ).strip()
            body["sdk_int"] = int(
                _adb(slot.serial, "shell", "getprop", "ro.build.version.sdk").strip()
            )
        except Exception:
            log.debug("optional props unavailable for %s", slot.serial)

        r = await self._http.post(f"{self._base}/api/v1/devices/register", json=body)
        if r.status_code != 201:
            raise RuntimeError(f"enroll {slot.serial}: {r.status_code} {r.text}")
        data = r.json()
        slot.access_token = data["access_token"]
        slot.device_id = data["device_id"]
        log.info("enrolled %s as %s", slot.serial, slot.device_id)

    def _auth(self, slot: DeviceSlot) -> dict[str, str]:
        return {"Authorization": f"Bearer {slot.access_token}"}

    async def heartbeat(self, slot: DeviceSlot) -> list[str]:
        battery = None
        try:
            dump = _adb(slot.serial, "shell", "dumpsys", "battery")
            m = re.search(r"level:\s*(\d+)", dump)
            if m:
                battery = int(m.group(1))
        except Exception:
            pass
        r = await self._http.post(
            f"{self._base}/api/v1/devices/heartbeat",
            headers=self._auth(slot),
            json={"battery_pct": battery, "client_version": "runner-1.0.0"},
        )
        if r.status_code != 200:
            log.warning("heartbeat %s: %s", slot.serial, r.status_code)
            return []
        return r.json().get("directives", [])

    async def lease(self, slot: DeviceSlot) -> dict[str, Any] | None:
        r = await self._http.post(
            f"{self._base}/api/v1/tasks/next", headers=self._auth(slot)
        )
        if r.status_code == 204:
            return None
        if r.status_code != 200:
            log.warning("lease %s: %s %s", slot.serial, r.status_code, r.text)
            return None
        return r.json()

    async def report(self, slot: DeviceSlot, task_id: str, payload: dict[str, Any]) -> None:
        r = await self._http.post(
            f"{self._base}/api/v1/tasks/{task_id}/result",
            headers=self._auth(slot),
            json=payload,
        )
        if r.status_code != 200:
            log.warning("result %s: %s %s", slot.serial, r.status_code, r.text)

    async def flush_logs(self, slot: DeviceSlot) -> None:
        if not slot.pending_logs:
            return
        batch, slot.pending_logs = slot.pending_logs[:500], slot.pending_logs[500:]
        try:
            await self._http.post(
                f"{self._base}/api/v1/telemetry/log",
                headers=self._auth(slot),
                json={"entries": batch},
            )
        except Exception:
            # At-least-once: requeue and retry rather than dropping the batch.
            slot.pending_logs = batch + slot.pending_logs
            log.exception("log flush failed for %s", slot.serial)

    def enqueue_log(
        self, slot: DeviceSlot, message: str, level: str = "info", **ctx: Any
    ) -> None:
        slot.log_seq += 1
        slot.pending_logs.append(
            {
                "observed_at": datetime.now(UTC).isoformat(),
                "client_seq": slot.log_seq,
                "level": level,
                "message": message[:8192],
                **ctx,
            }
        )


def verify_and_install(slot: DeviceSlot, apk: Path, expected_sha256: str) -> None:
    digest = hashlib.sha256(apk.read_bytes()).hexdigest()
    if digest != expected_sha256.lower():
        raise RuntimeError(
            f"bundle digest mismatch: expected {expected_sha256}, got {digest}"
        )
    _adb(slot.serial, "install", "-r", "-t", str(apk), timeout=300)


def run_instrumentation(
    slot: DeviceSlot,
    test_package: str,
    runner_class: str,
    junit_target: str,
    parameters: dict[str, Any],
    timeout_seconds: int,
) -> tuple[str, int, int, str]:
    """Execute one scenario. Returns (outcome, passed, failed, raw_output)."""
    args = ["shell", "am", "instrument", "-w", "-r", "-e", "class", junit_target]
    for key, value in parameters.items():
        if not re.fullmatch(r"[A-Za-z0-9_.\-]{1,64}", str(key)):
            raise ValueError(f"illegal parameter name: {key!r}")
        args += ["-e", str(key), str(value)]
    args.append(f"{test_package}/{runner_class}")

    started = time.monotonic()
    try:
        out = _adb(slot.serial, *args, timeout=timeout_seconds)
    except subprocess.TimeoutExpired:
        return "timed_out", 0, 0, f"exceeded {timeout_seconds}s"
    except RuntimeError as exc:
        return "failed", 0, 0, str(exc)

    elapsed = time.monotonic() - started
    m = _TESTS_RE.search(out)
    if m:
        total, failures = int(m.group(1)), int(m.group(2))
        passed = total - failures
    else:
        codes = [int(c) for c in _STATUS_CODE_RE.findall(out)]
        failures = sum(1 for c in codes if c in (-1, -2))
        passed = sum(1 for c in codes if c == 0)

    outcome = "succeeded" if failures == 0 and passed > 0 else "failed"
    log.info(
        "%s %s -> %s (%d passed, %d failed, %.1fs)",
        slot.serial, junit_target, outcome, passed, failures, elapsed,
    )
    return outcome, passed, failures, out


def install_and_run(
    slot: DeviceSlot, apk: Path, lease: dict[str, Any]
) -> tuple[str, int, int, str]:
    """Blocking half of one lease: verify, install, instrument.

    Kept as a named function rather than an inline lambda so it can be called
    directly from a worker thread and unit-tested without an event loop.
    """
    verify_and_install(slot, apk, lease["artifact_sha256"])
    return run_instrumentation(
        slot,
        lease["test_package"],
        lease["runner_class"],
        lease["junit_target"],
        lease.get("parameters", {}),
        lease["timeout_seconds"],
    )


async def device_loop(
    client: RunnerClient, slot: DeviceSlot, bundle_dir: Path, poll_seconds: int
) -> None:
    while True:
        try:
            directives = await client.heartbeat(slot)
            if "halt" in directives:
                log.warning("%s halted by server directive", slot.serial)
                await asyncio.sleep(poll_seconds * 4)
                continue
            if "drain" in directives:
                log.info("%s draining", slot.serial)
                await asyncio.sleep(poll_seconds * 2)
                continue

            lease = await client.lease(slot)
            if lease is None:
                await client.flush_logs(slot)
                await asyncio.sleep(poll_seconds)
                continue

            task_id, run_id = lease["task_id"], lease["run_id"]
            client.enqueue_log(
                slot, f"leased scenario {lease['scenario_key']}",
                task_id=task_id, run_id=run_id,
            )

            apk = bundle_dir / f"{lease['test_package']}-{lease['artifact_sha256'][:12]}.apk"
            if not apk.exists():
                client.enqueue_log(
                    slot, f"bundle not staged: {apk.name}", level="error",
                    task_id=task_id, run_id=run_id,
                )
                await client.report(
                    slot, task_id,
                    {"run_id": run_id, "outcome": "abandoned",
                     "summary": {"error": "bundle not staged locally"}},
                )
                await client.flush_logs(slot)
                continue

            outcome, passed, failed, raw = await asyncio.to_thread(
                install_and_run, slot, apk, lease
            )

            client.enqueue_log(
                slot, f"scenario {lease['scenario_key']} -> {outcome}",
                level="info" if outcome == "succeeded" else "error",
                task_id=task_id, run_id=run_id,
                payload={"passed": passed, "failed": failed},
            )
            await client.report(
                slot, task_id,
                {
                    "run_id": run_id,
                    "outcome": outcome,
                    "assertions_passed": passed,
                    "assertions_failed": failed,
                    "summary": {"tail": raw[-4000:]},
                },
            )
            await client.flush_logs(slot)

        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("device loop error on %s", slot.serial)
            await asyncio.sleep(poll_seconds)


async def main_async(args: argparse.Namespace) -> int:
    slots = discover_devices()
    if not slots:
        log.error("no adb devices in state 'device'")
        return 1
    log.info("discovered %d device(s): %s", len(slots), ", ".join(s.serial for s in slots))

    async with httpx.AsyncClient(timeout=30.0) as http:
        client = RunnerClient(args.server, http)

        for slot in slots:
            try:
                await client.register(slot, args.enrollment_code)
            except Exception:
                log.exception("enrollment failed for %s", slot.serial)

        active = [s for s in slots if s.access_token]
        if not active:
            log.error("no devices enrolled successfully")
            return 1

        log.info("starting %d device loop(s)", len(active))
        tasks = [
            asyncio.create_task(
                device_loop(client, s, args.bundle_dir, args.poll_seconds),
                name=f"loop-{s.serial}",
            )
            for s in active
        ]
        try:
            await asyncio.gather(*tasks)
        except asyncio.CancelledError:
            for t in tasks:
                t.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
    return 0


def main() -> int:
    p = argparse.ArgumentParser(description="Starling adb fleet runner")
    p.add_argument("--server", required=True, help="Orchestration server base URL")
    p.add_argument("--enrollment-code", required=True)
    p.add_argument("--bundle-dir", type=Path, default=Path("./bundles"))
    p.add_argument("--poll-seconds", type=int, default=15)
    p.add_argument("--log-level", default="INFO")
    args = p.parse_args()

    logging.basicConfig(
        level=args.log_level.upper(),
        format="%(asctime)s %(levelname)-7s %(name)s %(message)s",
    )
    args.bundle_dir.mkdir(parents=True, exist_ok=True)

    try:
        return asyncio.run(main_async(args))
    except KeyboardInterrupt:
        log.info("shutting down")
        return 0


if __name__ == "__main__":
    sys.exit(main())
