"""Safe optional benchmarks and live system snapshots for the local agent."""
import json
import os
import platform
import re
import shutil
import subprocess
import time
import uuid
from datetime import datetime
from pathlib import Path

import agent as engine
import logger_config

logger = logger_config.get_logger(__name__)

DATA_DIR = Path(__file__).resolve().parent
DISK_TEST_FILE = DATA_DIR / ".benchmark-agent-fio-test.bin"


def _record(kind, name, command, start, status, metrics=None, stdout="", stderr="", config=None):
    item = {
        "id": str(uuid.uuid4())[:8],
        "benchmark": kind,
        "benchmark_name": name,
        "timestamp": datetime.now(engine.IST).isoformat(timespec="seconds"),
        "status": status,
        "command": command,
        "config": config or {},
        "duration_seconds": round(time.time() - start, 2),
        "metrics": metrics or {},
        "stdout": (stdout or "")[:1_048_576],
        "stderr": (stderr or "")[:1_048_576],
        "environment": "WSL2" if "microsoft" in platform.release().lower() else platform.system(),
    }
    engine.save_record(item)
    logger.info(
        "Recorded system benchmark | id=%s | benchmark=%s | status=%s | duration=%.2fs",
        item["id"],
        kind,
        status,
        item["duration_seconds"],
    )
    return item


def run_disk_benchmark(cores=None):
    """Run bounded fio tests against a temporary file, never a raw device."""
    start = time.time()
    fio = shutil.which("fio")
    if not fio:
        return _record("disk", "Disk I/O (fio)", "fio not installed", start,
                       "unavailable", {}, "", "fio is not installed. Install with: sudo apt install fio")
    if DISK_TEST_FILE.exists():
        DISK_TEST_FILE.unlink()
    common = [fio, "--name=agent_disk_test", f"--filename={DISK_TEST_FILE}",
              "--size=256M", "--ioengine=libaio", "--direct=0",
              "--time_based=0", "--group_reporting", "--output-format=json"]
    tests = [
        ("sequential_write", ["--rw=write", "--bs=1M", "--iodepth=1"]),
        ("sequential_read", ["--rw=read", "--bs=1M", "--iodepth=1"]),
        ("random_read", ["--rw=randread", "--bs=4k", "--iodepth=16"]),
        ("random_write", ["--rw=randwrite", "--bs=4k", "--iodepth=16"]),
    ]
    results, outputs = {}, []
    overall = "success"
    _, cpu_mask, core_limit = engine.pin_command_to_standard_cores(common, cores=cores)
    disk_config = {
        "tool": "fio",
        "size": "256M",
        "ioengine": "libaio",
        "direct": 0,
        "benchmark_cores": core_limit,
        "pinned_cpus": cpu_mask,
        "tests": {key: options for key, options in tests},
    }
    try:
        for key, options in tests:
            cmd = common + options
            exec_cmd, _, _ = engine.pin_command_to_standard_cores(cmd, cores=cores)
            logger.debug("Running fio subtest | key=%s | cmd=%s", key, " ".join(exec_cmd))
            proc = subprocess.run(exec_cmd, capture_output=True, text=True, timeout=120)
            outputs.append(f"$ {' '.join(cmd)}\n{proc.stdout}\n{proc.stderr}")
            if proc.returncode != 0:
                logger.warning("fio subtest failed | key=%s | rc=%s", key, proc.returncode)
                overall = "failed"
                continue
            try:
                payload = json.loads(proc.stdout)
                job = payload["jobs"][0]
                direction = "write" if "write" in key else "read"
                block = job[direction]
                results[key] = {
                    "bandwidth_bytes_per_second": block.get("bw_bytes"),
                    "iops": block.get("iops"),
                    "latency_mean_ns": block.get("lat_ns", {}).get("mean"),
                    "latency_p95_ns": block.get("lat_ns", {}).get("percentile", {}).get("95.000000"),
                }
            except (ValueError, KeyError, IndexError, TypeError):
                overall = "failed"
        return _record("disk", "Disk I/O (fio)", "fio temporary-file tests (256 MiB)",
                       start, overall, results, "\n".join(outputs),
                       "" if overall == "success" else "One or more fio tests failed; see raw output.",
                       config=disk_config)
    except subprocess.TimeoutExpired as exc:
        return _record("disk", "Disk I/O (fio)", "fio temporary-file tests (256 MiB)",
                       start, "timeout", results, str(exc), "fio test timed out.",
                       config=disk_config)
    finally:
        try:
            DISK_TEST_FILE.unlink(missing_ok=True)
        except OSError:
            pass


def run_network_latency(host="1.1.1.1", count=5):
    """Measure ICMP latency only; this is not a network throughput test."""
    start = time.time()
    ping = shutil.which("ping")
    if not ping:
        return _record("network", "Network latency", "ping not installed", start,
                       "unavailable", {}, "", "Install with: sudo apt install iputils-ping")
    command = [ping, "-c", str(count), "-W", "2", host]
    try:
        proc = subprocess.run(command, capture_output=True, text=True, timeout=20)
        output = proc.stdout + proc.stderr
        match = re.search(r"min/avg/max(?:/mdev)? = ([\d.]+)/([\d.]+)/([\d.]+)", output)
        metrics = {}
        if match:
            metrics = {"min_ms": float(match.group(1)), "average_ms": float(match.group(2)),
                       "max_ms": float(match.group(3))}
        received = re.search(r"(\d+)% packet loss", output)
        if received:
            metrics["packet_loss_percent"] = int(received.group(1))
        status = "success" if proc.returncode == 0 and metrics else "failed"
        net_config = {"tool": "ping", "host": host, "count": count, "timeout_seconds": 2}
        return _record("network", "Network latency", command, start, status, metrics,
                       output, proc.stderr if proc.returncode else "", config=net_config)
    except subprocess.TimeoutExpired as exc:
        return _record("network", "Network latency", command, start, "timeout", {}, str(exc), "Ping timed out.",
                       config={"tool": "ping", "host": host, "count": count, "timeout_seconds": 2})


def system_snapshot():
    """Read current resource counters from procfs; no extra package required."""
    snapshot = {"timestamp": datetime.now().astimezone().isoformat(),
                "cpu_logical_count": os.cpu_count(), "load_average": None,
                "memory": {}, "swap": {}, "disk": {}, "network": {},
                "temperatures": "Not exposed by this WSL/Linux environment unless a sensor interface is available."}
    try:
        snapshot["load_average"] = list(os.getloadavg())
    except (OSError, AttributeError):
        pass
    try:
        mem = {}
        for line in Path("/proc/meminfo").read_text().splitlines():
            parts = line.split()
            if len(parts) >= 2 and parts[0].rstrip(":") in ("MemTotal", "MemAvailable", "SwapTotal", "SwapFree"):
                mem[parts[0].rstrip(":")] = int(parts[1]) * 1024
        snapshot["memory"] = {k: v for k, v in mem.items() if not k.startswith("Swap")}
        snapshot["swap"] = {k: v for k, v in mem.items() if k.startswith("Swap")}
    except OSError:
        pass
    try:
        usage = shutil.disk_usage("/")
        snapshot["disk"]["root_filesystem"] = {
            "total_bytes": usage.total, "used_bytes": usage.used, "free_bytes": usage.free,
            "used_percent": round(usage.used / usage.total * 100, 2) if usage.total else None}
    except OSError:
        pass
    try:
        for line in Path("/proc/net/dev").read_text().splitlines()[2:]:
            iface, values = line.split(":", 1)
            nums = values.split()
            if iface.strip() != "lo" and len(nums) >= 9:
                snapshot["network"][iface.strip()] = {
                    "rx_bytes": int(nums[0]), "tx_bytes": int(nums[8])}
    except (OSError, ValueError):
        pass
    return snapshot


def save_snapshot():
    start = time.time()
    data = system_snapshot()
    return _record("system_monitor", "System resource snapshot", "Read /proc and filesystem counters",
                   start, "success", data)
