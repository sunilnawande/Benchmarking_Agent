
import re
import subprocess
import uuid
from datetime import datetime

import agent as benchmark_engine
import logger_config

logger = logger_config.get_logger(__name__)


def run_sysbench(threads, cores=None):

    command = [
        "sysbench",
        "cpu",
        "--cpu-max-prime=20000",
        f"--threads={threads}",
        "run"
    ]

    exec_command, _, _ = benchmark_engine.pin_command_to_standard_cores(command, cores=cores)
    logger.info("Running sysbench CPU test | threads=%s | cmd=%s", threads, " ".join(exec_command))

    result = subprocess.run(
        exec_command,
        capture_output=True,
        text=True,
        timeout=60
    )

    if result.returncode != 0:
        logger.error("sysbench CPU failed | threads=%s | rc=%s | stderr=%s", threads, result.returncode, (result.stderr or "").strip()[:200])
        raise RuntimeError(
            result.stderr or "Sysbench CPU benchmark failed."
        )

    output = result.stdout

    def extract(pattern, cast=float):
        match = re.search(pattern, output, re.MULTILINE)

        if not match:
            return None

        return cast(match.group(1))

    return {
        "threads": threads,
        "events_per_second": extract(
            r"events per second:\s*([\d.]+)"
        ),
        "total_events": extract(
            r"total number of events:\s*(\d+)",
            int
        ),
        "total_time_seconds": extract(
            r"total time:\s*([\d.]+)"
        ),
        "latency_min_ms": extract(
            r"min:\s*([\d.]+)"
        ),
        "latency_average_ms": extract(
            r"avg:\s*([\d.]+)"
        ),
        "latency_max_ms": extract(
            r"max:\s*([\d.]+)"
        ),
        "latency_95th_percentile_ms": extract(
            r"95th percentile:\s*([\d.]+)"
        ),
        "raw_output": output
    }


def run_cpu_benchmark(cores=None):

    system_info = benchmark_engine.detect_system_info()

    logical_cpus = system_info.get("logical_cpus")

    if (
        isinstance(logical_cpus, bool)
        or not isinstance(logical_cpus, int)
        or logical_cpus < 1
    ):
        raise RuntimeError("Could not detect logical CPU count.")

    multi_threads, core_notice = benchmark_engine.resolve_benchmark_cores(
        requested_cores=cores,
        logical_cpus=logical_cpus,
    )
    if core_notice:
        print(f"\nNote: {core_notice}")
    cpu_mask = benchmark_engine.pinned_cpu_mask(multi_threads) if system_info.get("pinned_cpus") else None

    print("\nStarting single-thread CPU benchmark...")

    single_thread = run_sysbench(1, cores=multi_threads)

    print("Single-thread test completed.")

    print(
        f"\nStarting CPU multi-thread benchmark "
        f"using {multi_threads} threads"
        + (f" (pinned CPUs {cpu_mask})..." if cpu_mask else "...")
    )

    multi_thread = run_sysbench(multi_threads, cores=multi_threads)

    print("Multi-thread test completed.")

    single_speed = single_thread["events_per_second"]
    multi_speed = multi_thread["events_per_second"]

    speedup = round(
        multi_speed / single_speed,
        2
    ) if single_speed else None

    record = {
        "id": str(uuid.uuid4())[:8],
        "benchmark": "cpu",
        "benchmark_name": "CPU Performance",
        "timestamp": datetime.now(benchmark_engine.IST).isoformat(timespec="seconds"),
        "status": "success",
        "command": f"sysbench cpu --cpu-max-prime=20000 --threads={multi_threads}",
        "config": {
            "tool": "sysbench",
            "cpu_max_prime": 20000,
            "single_threads": 1,
            "multi_threads": multi_threads,
            "benchmark_cores": multi_threads,
            "pinned_cpus": cpu_mask,
            "compiler": system_info.get("compiler"),
            "environment": "WSL2" if system_info.get("wsl") else "Linux",
        },
        "duration_seconds": round(
            single_thread["total_time_seconds"]
            + multi_thread["total_time_seconds"],
            2
        ),
        "system_info": system_info,
        "metrics": {
            "single_thread": {
                key: value
                for key, value in single_thread.items()
                if key != "raw_output"
            },
            "multi_thread": {
                key: value
                for key, value in multi_thread.items()
                if key != "raw_output"
            },
            "multi_thread_speedup": speedup
        },
        "stdout": (
            "SINGLE-THREAD TEST\n"
            + single_thread["raw_output"]
            + "\nMULTI-THREAD TEST\n"
            + multi_thread["raw_output"]
        ),
        "stderr": "",
        "batch_id": str(uuid.uuid4())[:8],
        "repetition": 1
    }

    benchmark_engine.save_record(record)
    logger.info(
        "CPU benchmark saved | id=%s | multi_threads=%s | speedup=%s | duration=%.2fs",
        record["id"],
        multi_threads,
        speedup,
        record["duration_seconds"],
    )

    print("\nCPU benchmark results saved successfully.")

    return record
