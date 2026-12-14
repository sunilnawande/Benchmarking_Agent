
import csv
import html
import json
import os
import platform
import re
import shutil
import statistics
import subprocess
import time
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

import logger_config

logger = logger_config.get_logger(__name__)

# ==================================================
# CONFIGURATION
# ==================================================

BASE_DIR = Path(__file__).resolve().parent
DEFAULT_BENCHMARK_CORES = 4
STANDARD_BENCHMARK_CORES = DEFAULT_BENCHMARK_CORES


MULTICHASE_BINARIES = ("multichase", "multiload", "pingpong", "fairness")


def _has_all_multichase_binaries(directory: Path) -> bool:
    return all(os.access(directory / exe, os.X_OK) for exe in MULTICHASE_BINARIES)


def _resolve_bench_dir():
    """Locate compiled Google Multichase binaries across different user machines."""
    candidates = []
    env_dir = os.environ.get("MULTICHASE_DIR", "").strip()
    if env_dir:
        candidates.append(Path(env_dir).expanduser())
    which_mc = shutil.which("multichase")
    if which_mc:
        candidates.append(Path(which_mc).resolve().parent)
    candidates.extend([
        BASE_DIR / "multichase",
        BASE_DIR.parent / "multichase",
        Path.home() / "multichase",
        Path.home() / "google" / "multichase",
        Path.home() / "sunil" / "multichase",
    ])
    for candidate in candidates:
        if _has_all_multichase_binaries(candidate):
            return candidate
    return BASE_DIR / "multichase"


def ensure_multichase_built():
    """Ensure Multichase executables exist, compiling bundled ./multichase source if needed."""
    global BENCH_DIR
    resolved = _resolve_bench_dir()
    if _has_all_multichase_binaries(resolved):
        BENCH_DIR = resolved
        return BENCH_DIR

    local_dir = BASE_DIR / "multichase"
    make_bin = shutil.which("make")
    cc_bin = shutil.which("gcc") or shutil.which("cc")
    git_bin = shutil.which("git")

    if not (local_dir / "Makefile").is_file() and git_bin and not local_dir.exists():
        print("\nGoogle Multichase source not found; cloning into", local_dir)
        subprocess.run(
            [git_bin, "clone", "https://github.com/google/multichase.git", str(local_dir)],
            check=False,
            timeout=60,
        )

    if (local_dir / "Makefile").is_file():
        if not make_bin or not cc_bin:
            print(
                "\nGoogle Multichase needs compilation, but build tools are missing.\n"
                "Install them with: sudo apt update && sudo apt install -y build-essential make perl"
            )
            return BENCH_DIR
        print(f"\nBuilding Google Multichase binaries in {local_dir} (first-time setup)...")
        proc = subprocess.run(
            [make_bin, "-C", str(local_dir)],
            capture_output=True,
            text=True,
            timeout=90,
            check=False,
        )
        if proc.returncode == 0 and _has_all_multichase_binaries(local_dir):
            print("Google Multichase built successfully.")
            BENCH_DIR = local_dir
            return BENCH_DIR
        print("Failed to compile Google Multichase:", (proc.stderr or proc.stdout or "").strip()[:400])
    return BENCH_DIR


BENCH_DIR = _resolve_bench_dir()

RESULTS_DIR = BASE_DIR / "results"
RESULTS_FILE = RESULTS_DIR / "results.json"
LEGACY_RESULTS_FILE = BASE_DIR / "results.json"
SYSTEM_FILE = BASE_DIR / "system_info.json"
REPORT_FILE = BASE_DIR / "benchmark_report.html"
IST = timezone(timedelta(hours=5, minutes=30), "IST")

_ACTIVE_RUN_FILE: Path | None = None
_ACTIVE_RUN_LABEL: str | None = None
_ACTIVE_RUN_STARTED: str | None = None


def resolve_benchmark_cores(requested_cores=None, logical_cpus=None):
    """Resolve user-requested core count (int, 'all', or None -> 4 default) within WSL limits."""
    available = (
        int(logical_cpus)
        if isinstance(logical_cpus, int) and not isinstance(logical_cpus, bool) and logical_cpus > 0
        else (os.cpu_count() or 1)
    )
    if requested_cores is None:
        return max(1, min(available, DEFAULT_BENCHMARK_CORES)), None
    if isinstance(requested_cores, str):
        norm = requested_cores.strip().lower()
        if norm in {"all", "max", "full"}:
            return available, None
        requested_cores = int(norm)
    if isinstance(requested_cores, bool) or not isinstance(requested_cores, int):
        raise ValueError("Core count must be an integer or 'all'.")
    if requested_cores < 1:
        raise ValueError("Core count must be at least 1.")
    if requested_cores > available:
        return (
            available,
            f"Requested {requested_cores} cores exceeds {available} available WSL logical CPUs; using {available} cores.",
        )
    return requested_cores, None


def benchmark_core_limit(logical_cpus=None, requested_cores=None):
    """Return the benchmark CPU core count (defaults to min(logical_cpus, 4) when unspecified)."""
    limit, _ = resolve_benchmark_cores(requested_cores=requested_cores, logical_cpus=logical_cpus)
    return limit


def pinned_cpu_mask(core_limit=None):
    """Return Linux CPU affinity mask string for benchmark runs (e.g. '0-3' or '0-5')."""
    limit = core_limit or benchmark_core_limit()
    return "0" if limit <= 1 else f"0-{limit - 1}"


def pin_command_to_standard_cores(command, cores=None):
    """Wrap command with `taskset -c 0-(N-1)` when available for consistent core counts."""
    limit, _ = resolve_benchmark_cores(requested_cores=cores)
    taskset_bin = shutil.which("taskset")
    if taskset_bin:
        mask = pinned_cpu_mask(limit)
        return [taskset_bin, "-c", mask] + list(command), mask, limit
    return list(command), None, limit


def _detect_compiler():
    """Detect installed C compiler version for reproducible benchmark reporting."""
    for name in ("gcc", "cc", "clang"):
        compiler_bin = shutil.which(name)
        if not compiler_bin:
            continue
        try:
            proc = subprocess.run(
                [compiler_bin, "--version"],
                capture_output=True,
                text=True,
                timeout=5,
                check=False,
            )
            first_line = (proc.stdout or proc.stderr or "").strip().splitlines()
            if first_line:
                return first_line[0].strip()
        except Exception:
            continue
    return "Not detected"


def _format_ist_timestamp(value):
    """Format an ISO timestamp (treating naive values as UTC) in IST."""
    text = str(value or "").strip()
    if not text:
        return ""
    try:
        dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(IST).strftime("%d %b %Y, %H:%M:%S %Z")
    except ValueError:
        return text

PROGRAMS = {
    "1": ("Memory latency", "multichase"),
    "2": ("Memory bandwidth", "multiload"),
    "3": ("Core-to-core communication", "pingpong"),
    "4": ("Thread fairness", "fairness"),
    "5_ml": ("Multiload latency", "multiload_latency"),
    "6_ld": ("Loaded latency", "loaded_latency"),
}


# ==================================================
# SYSTEM INFORMATION
# ==================================================

def _detect_linux_os_version():
    """Detect human-readable Linux/WSL distribution version from /etc/os-release."""
    os_release = Path("/etc/os-release")
    if os_release.is_file():
        try:
            values = {}
            for line in os_release.read_text(encoding="utf-8", errors="ignore").splitlines():
                if "=" in line and not line.lstrip().startswith("#"):
                    k, v = line.split("=", 1)
                    values[k.strip()] = v.strip().strip('"').strip("'")
            if values.get("PRETTY_NAME"):
                return values["PRETTY_NAME"]
            if values.get("NAME") and values.get("VERSION_ID"):
                return f"{values['NAME']} {values['VERSION_ID']}"
        except OSError:
            pass
    return platform.platform()


_SMBIOS_MEMORY_TYPES = {
    20: "DDR",
    21: "DDR2",
    24: "DDR3",
    26: "DDR4",
    27: "LPDDR",
    28: "LPDDR2",
    29: "LPDDR3",
    30: "LPDDR4",
    34: "DDR5",
    35: "LPDDR5",
}


def _parse_ram_modules(raw_modules):
    """Normalize Win32_PhysicalMemory entries into structured modules and summary fields."""
    if isinstance(raw_modules, dict):
        raw_modules = [raw_modules]
    if not isinstance(raw_modules, list):
        return [], {}

    modules = []
    makes = []
    parts = []
    types = []
    speeds = []
    total_gb = 0.0

    for item in raw_modules:
        if not isinstance(item, dict):
            continue
        make = (item.get("Manufacturer") or "").strip() or None
        part = (item.get("PartNumber") or "").strip() or None
        slot = (item.get("DeviceLocator") or item.get("BankLabel") or "").strip() or None
        cap_bytes = item.get("Capacity")
        cap_gb = round(float(cap_bytes) / (1024 ** 3), 2) if cap_bytes else None
        if cap_gb:
            total_gb += cap_gb
        speed_raw = item.get("ConfiguredClockSpeed") or item.get("Speed")
        speed_mts = int(speed_raw) if speed_raw else None
        mem_code = item.get("SMBIOSMemoryType")
        mem_type = _SMBIOS_MEMORY_TYPES.get(int(mem_code)) if mem_code is not None else None

        modules.append({
            "slot": slot,
            "manufacturer": make,
            "part_number": part,
            "capacity_gb": cap_gb,
            "speed_mts": speed_mts,
            "memory_type": mem_type,
        })
        if make and make not in makes:
            makes.append(make)
        if part and part not in parts:
            parts.append(part)
        if mem_type and mem_type not in types:
            types.append(mem_type)
        if speed_mts and speed_mts not in speeds:
            speeds.append(speed_mts)

    if not modules:
        return [], {}

    ram_make = ", ".join(makes) if makes else None
    ram_parts = ", ".join(parts) if parts else None
    ram_type = "/".join(types) if types else None
    ram_speed = max(speeds) if speeds else None

    total_label = f"{int(total_gb) if total_gb.is_integer() else round(total_gb, 2)} GB" if total_gb else None
    slot_caps = [m["capacity_gb"] for m in modules if m.get("capacity_gb")]
    if len(modules) > 1 and slot_caps and len(set(slot_caps)) == 1:
        cap_one = int(slot_caps[0]) if float(slot_caps[0]).is_integer() else slot_caps[0]
        layout = f"{len(modules)}x {cap_one} GB"
    elif total_label:
        layout = f"{len(modules)} module{'s' if len(modules) != 1 else ''}"
    else:
        layout = None

    detail_parts = [p for p in [total_label, f"({layout})" if layout else None, ram_make, ram_type, f"@ {ram_speed} MT/s" if ram_speed else None] if p]
    summary = {
        "ram_make": ram_make,
        "ram_part_numbers": ram_parts,
        "ram_type": ram_type,
        "ram_speed_mts": ram_speed,
        "ram_details": " ".join(detail_parts) if detail_parts else None,
        "ram_modules": modules,
    }
    return modules, summary


def _detect_windows_host_info():
    """Collect Manufacturer, Model, OS version, physical cores/threads, host RAM, and RAM modules when running under WSL."""
    powershell_bin = shutil.which("powershell.exe")
    if not powershell_bin:
        logger.debug("Skipping Windows host query: powershell.exe not found on PATH")
        return {}
    script = (
        "$cs=Get-CimInstance Win32_ComputerSystem; "
        "$cpu=Get-CimInstance Win32_Processor | Select-Object -First 1; "
        "$os=Get-CimInstance Win32_OperatingSystem | Select-Object -First 1; "
        "$mem=@(Get-CimInstance Win32_PhysicalMemory | Select-Object Manufacturer,PartNumber,Capacity,ConfiguredClockSpeed,Speed,SMBIOSMemoryType,DeviceLocator,BankLabel); "
        "[pscustomobject]@{"
        "manufacturer=$cs.Manufacturer;"
        "model=$cs.Model;"
        "windows_ram_bytes=$cs.TotalPhysicalMemory;"
        "processor=$cpu.Name;"
        "physical_cores=$cpu.NumberOfCores;"
        "host_threads=$cpu.NumberOfLogicalProcessors;"
        "windows_os=$os.Caption;"
        "windows_os_version=$os.Version;"
        "ram_modules=$mem"
        "} | ConvertTo-Json -Depth 4 -Compress"
    )
    t0 = time.time()
    try:
        win_cwd = "/mnt/c" if Path("/mnt/c").is_dir() else None
        proc = subprocess.run(
            [powershell_bin, "-NoLogo", "-NoProfile", "-NonInteractive", "-Command", script],
            cwd=win_cwd,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=8,
            check=False,
        )
        if proc.returncode != 0 or not proc.stdout.strip():
            logger.warning(
                "Windows host CIM query returned empty/non-zero | rc=%s | elapsed=%.2fs | stderr=%s",
                proc.returncode,
                time.time() - t0,
                (proc.stderr or "").strip()[:200],
            )
            return {}
        payload = json.loads(proc.stdout.strip())
        if not isinstance(payload, dict):
            return {}
        win_bytes = payload.get("windows_ram_bytes")
        win_gb = round(float(win_bytes) / (1024 ** 3), 2) if win_bytes else None
        mods, ram_summary = _parse_ram_modules(payload.get("ram_modules"))
        logger.info(
            "Windows host specs queried via PowerShell | elapsed=%.2fs | manufacturer=%s | model=%s | ram_modules=%d",
            time.time() - t0,
            (payload.get("manufacturer") or "").strip() or None,
            (payload.get("model") or "").strip() or None,
            len(mods),
        )
        out = {
            "manufacturer": (payload.get("manufacturer") or "").strip() or None,
            "model": (payload.get("model") or "").strip() or None,
            "windows_processor": (payload.get("processor") or "").strip() or None,
            "physical_cores": payload.get("physical_cores"),
            "host_threads": payload.get("host_threads"),
            "windows_ram_gb": win_gb,
            "windows_os": (payload.get("windows_os") or "").strip() or None,
            "windows_os_version": (payload.get("windows_os_version") or "").strip() or None,
        }
        out.update(ram_summary)
        return out
    except Exception as exc:
        logger.warning("Windows host CIM query failed | elapsed=%.2fs | error=%s: %s", time.time() - t0, type(exc).__name__, exc)
        return {}


def format_ram_details(sys_info):
    """Return a concise RAM hardware summary from system_info metadata."""
    info = sys_info or {}
    if info.get("ram_details"):
        if info.get("ram_part_numbers"):
            return f"{info['ram_details']} ({info['ram_part_numbers']})"
        return str(info["ram_details"])
    if info.get("ram_make"):
        parts = [str(info["ram_make"])]
        if info.get("ram_type"):
            parts.append(str(info["ram_type"]))
        if info.get("ram_speed_mts"):
            parts.append(f"@ {info['ram_speed_mts']} MT/s")
        if info.get("ram_part_numbers"):
            parts.append(f"({info['ram_part_numbers']})")
        return " ".join(parts)
    if info.get("windows_ram_gb") is not None:
        return f"{info['windows_ram_gb']:.2f} GB (make/model not detected)"
    return "Not detected"


def format_os_version(sys_info):
    """Return a concise combined OS version string from system_info metadata."""
    info = sys_info or {}
    linux_os = info.get("os_version") or info.get("operating_system")
    win_os = info.get("windows_os")
    win_ver = info.get("windows_os_version")
    win_label = f"{win_os} ({win_ver})" if win_os and win_ver else (win_os or win_ver)
    if linux_os and win_label:
        return f"{linux_os} | {win_label}"
    return linux_os or win_label or "Unknown"


def format_kernel_version(sys_info):
    """Return a readable kernel version string from system_info metadata."""
    info = sys_info or {}
    kernel = info.get("kernel")
    kernel_ver = info.get("kernel_version")
    if kernel_ver and kernel and not str(kernel_ver).startswith(str(kernel)):
        return f"{kernel} ({kernel_ver})"
    return kernel_ver or kernel or "Unknown"


def _load_results_document():
    """Load unified {system_info, results} document from results/results.json (migrating legacy paths)."""
    records = []
    system_info = {}
    extra = {}

    source_file = RESULTS_FILE if RESULTS_FILE.exists() else (LEGACY_RESULTS_FILE if LEGACY_RESULTS_FILE.exists() else None)
    if source_file is not None:
        try:
            data = json.loads(source_file.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError):
            print("Warning: Existing results.json could not be read (malformed JSON).")
            data = []

        if isinstance(data, list):
            records = data
        elif isinstance(data, dict):
            if isinstance(data.get("system_info"), dict):
                system_info = dict(data["system_info"])
            elif isinstance(data.get("system"), dict):
                system_info = dict(data["system"])
            for key in ("results", "runs", "agent_runs"):
                if isinstance(data.get(key), list):
                    records = list(data[key])
                    break
            for k, v in data.items():
                if k not in {"system_info", "system", "results", "runs", "agent_runs"}:
                    extra[k] = v

    if not system_info and SYSTEM_FILE.exists():
        try:
            legacy_sys = json.loads(SYSTEM_FILE.read_text(encoding="utf-8"))
            if isinstance(legacy_sys, dict):
                system_info = legacy_sys
        except (json.JSONDecodeError, OSError):
            pass

    doc = {"system_info": system_info, "results": records}
    doc.update(extra)
    return doc


def _save_results_document(doc):
    """Persist unified {system_info, results} document to results/results.json atomically."""
    RESULTS_DIR.mkdir(parents=True, exist_ok=True)
    payload = {
        "system_info": doc.get("system_info") if isinstance(doc.get("system_info"), dict) else {},
        "results": doc.get("results") if isinstance(doc.get("results"), list) else [],
    }
    for k, v in doc.items():
        if k not in {"system_info", "results"}:
            payload[k] = v
    temp_file = RESULTS_FILE.with_suffix(".json.tmp")
    temp_file.write_text(json.dumps(payload, indent=4), encoding="utf-8")
    temp_file.replace(RESULTS_FILE)
    if LEGACY_RESULTS_FILE.exists() and LEGACY_RESULTS_FILE.resolve() != RESULTS_FILE.resolve():
        try:
            LEGACY_RESULTS_FILE.unlink()
            logger.info("Migrated legacy root results.json to %s", RESULTS_FILE)
        except OSError:
            pass


def get_system_info():
    """Return saved system_info from results.json, detecting it if not yet stored."""
    doc = _load_results_document()
    if doc.get("system_info"):
        return doc["system_info"]
    return detect_system_info()


def detect_system_info():

    cpu = "Unknown CPU"
    memory_gb = None

    try:
        with open("/proc/cpuinfo") as file:
            for line in file:
                if "model name" in line:
                    cpu = line.split(":", 1)[1].strip()
                    break
    except OSError:
        pass

    try:
        with open("/proc/meminfo") as file:
            for line in file:
                if line.startswith("MemTotal:"):
                    memory_gb = round(
                        int(line.split()[1]) / 1024 / 1024, 2
                    )
                    break
    except (OSError, ValueError):
        pass

    doc = _load_results_document()
    prev_info = doc.get("system_info") or {}
    is_wsl = "microsoft" in platform.release().lower()
    host_info = _detect_windows_host_info() if is_wsl else {}

    # Fallback for Windows OS metadata from latest gpu_d3d record if PowerShell wasn't reachable.
    gpu_os = {}
    if is_wsl and (not host_info.get("windows_os") or not host_info.get("windows_os_version")):
        for rec in reversed(doc.get("results") or []):
            if rec.get("benchmark") == "gpu_d3d" and isinstance(rec.get("operating_system"), dict):
                gpu_os = rec["operating_system"]
                break

    logical = os.cpu_count()
    bench_cores = benchmark_core_limit(logical)
    cpu_mask = pinned_cpu_mask(bench_cores) if shutil.which("taskset") else None
    kernel_release = platform.release()
    kernel_build = platform.version()

    detected_host = platform.node()
    if detected_host in {"", "sandbox", "localhost"} and prev_info.get("hostname"):
        hostname = prev_info.get("hostname")
    else:
        hostname = detected_host or prev_info.get("hostname")

    info = {
        "hostname": hostname,
        "manufacturer": host_info.get("manufacturer") or prev_info.get("manufacturer"),
        "model": host_info.get("model") or prev_info.get("model"),
        "cpu": host_info.get("windows_processor") or (prev_info.get("cpu") if prev_info.get("cpu") and prev_info.get("cpu") != "Unknown CPU" else None) or cpu,
        "compiler": _detect_compiler(),
        "architecture": platform.machine(),
        "physical_cores": host_info.get("physical_cores") or prev_info.get("physical_cores"),
        "host_threads": host_info.get("host_threads") or prev_info.get("host_threads"),
        "logical_cpus": logical,
        "benchmark_cores": bench_cores,
        "pinned_cpus": cpu_mask,
        "windows_ram_gb": host_info.get("windows_ram_gb") if host_info.get("windows_ram_gb") is not None else prev_info.get("windows_ram_gb"),
        "memory_gb": memory_gb,
        "ram_make": host_info.get("ram_make") or prev_info.get("ram_make"),
        "ram_part_numbers": host_info.get("ram_part_numbers") or prev_info.get("ram_part_numbers"),
        "ram_type": host_info.get("ram_type") or prev_info.get("ram_type"),
        "ram_speed_mts": host_info.get("ram_speed_mts") or prev_info.get("ram_speed_mts"),
        "ram_details": host_info.get("ram_details") or prev_info.get("ram_details"),
        "ram_modules": host_info.get("ram_modules") or prev_info.get("ram_modules"),
        "os_version": _detect_linux_os_version(),
        "windows_os": host_info.get("windows_os") or prev_info.get("windows_os") or gpu_os.get("Caption"),
        "windows_os_version": host_info.get("windows_os_version") or prev_info.get("windows_os_version") or gpu_os.get("Version"),
        "operating_system": platform.platform(),
        "kernel": kernel_release,
        "kernel_version": f"{kernel_release} ({kernel_build})" if kernel_build else kernel_release,
        "python_version": platform.python_version(),
        "wsl": is_wsl,
        "detected_at": datetime.now(IST).isoformat(timespec="seconds"),
    }

    doc["system_info"] = info
    _save_results_document(doc)
    logger.info(
        "System info updated in results.json | host=%s | os=%s | kernel=%s | ram_make=%s | bench_cores=%s",
        info.get("hostname"),
        info.get("os_version"),
        info.get("kernel"),
        info.get("ram_make"),
        info.get("benchmark_cores"),
    )
    if SYSTEM_FILE.exists():
        try:
            SYSTEM_FILE.unlink()
            logger.info("Removed legacy system_info.json after merging into results.json")
        except OSError:
            pass
    return info


# ==================================================
# RESULT STORAGE
# ==================================================

def _backup_corrupt_results():
    """Preserve unreadable results.json before resetting so history is never silently lost."""
    if not RESULTS_FILE.exists():
        return None
    stamp = datetime.now(IST).strftime("%Y%m%d-%H%M%S")
    backup_path = RESULTS_FILE.with_name(f"results.corrupt.{stamp}.json")
    try:
        backup_path.write_bytes(RESULTS_FILE.read_bytes())
        return backup_path
    except OSError:
        return None


def load_data():
    return _load_results_document()["results"]


def _make_run_file_path(label="benchmark", when=None):
    """Build a unique timestamped JSON file path inside results/ for a benchmark run."""
    RESULTS_DIR.mkdir(parents=True, exist_ok=True)
    dt = when or datetime.now(IST)
    stamp = dt.strftime("%Y-%m-%d_%H-%M-%S")
    slug = re.sub(r"[^a-z0-9]+", "_", str(label or "benchmark").lower()).strip("_") or "benchmark"
    candidate = RESULTS_DIR / f"{stamp}_{slug}.json"
    counter = 2
    while candidate.exists() or candidate == RESULTS_FILE:
        candidate = RESULTS_DIR / f"{stamp}_{slug}_{counter}.json"
        counter += 1
    return candidate


def start_run_session(label="benchmark"):
    """Open a timestamped run file in results/ so all tests in a suite share one run JSON."""
    global _ACTIVE_RUN_FILE, _ACTIVE_RUN_LABEL, _ACTIVE_RUN_STARTED
    now = datetime.now(IST)
    _ACTIVE_RUN_FILE = _make_run_file_path(label=label, when=now)
    _ACTIVE_RUN_LABEL = str(label or "benchmark")
    _ACTIVE_RUN_STARTED = now.isoformat(timespec="seconds")
    logger.info("Opened per-run result file | label=%s | path=%s", _ACTIVE_RUN_LABEL, _ACTIVE_RUN_FILE)
    return _ACTIVE_RUN_FILE


def end_run_session():
    """Close the active timestamped run file context and return its path."""
    global _ACTIVE_RUN_FILE, _ACTIVE_RUN_LABEL, _ACTIVE_RUN_STARTED
    closed_path = _ACTIVE_RUN_FILE
    if closed_path is not None:
        logger.info("Closed per-run result file | path=%s", closed_path)
    _ACTIVE_RUN_FILE = None
    _ACTIVE_RUN_LABEL = None
    _ACTIVE_RUN_STARTED = None
    return closed_path


def _save_run_snapshot(record, doc):
    """Write the record into either the active suite run file or a new standalone timestamped JSON."""
    RESULTS_DIR.mkdir(parents=True, exist_ok=True)
    sys_info = doc.get("system_info") if isinstance(doc.get("system_info"), dict) else {}

    if _ACTIVE_RUN_FILE is not None:
        target = _ACTIVE_RUN_FILE
        if target.exists():
            try:
                run_doc = json.loads(target.read_text(encoding="utf-8"))
                if not isinstance(run_doc, dict):
                    run_doc = {}
            except (json.JSONDecodeError, OSError):
                run_doc = {}
        else:
            run_doc = {}
        run_results = run_doc.get("results") if isinstance(run_doc.get("results"), list) else []
        run_results.append(record)
        payload = {
            "run_label": run_doc.get("run_label") or _ACTIVE_RUN_LABEL or "suite",
            "started_at": run_doc.get("started_at") or _ACTIVE_RUN_STARTED or datetime.now(IST).isoformat(timespec="seconds"),
            "updated_at": datetime.now(IST).isoformat(timespec="seconds"),
            "system_info": sys_info,
            "results": run_results,
        }
    else:
        label = record.get("benchmark") or record.get("benchmark_name") or "benchmark"
        target = _make_run_file_path(label=label)
        payload = {
            "created_at": datetime.now(IST).isoformat(timespec="seconds"),
            "system_info": sys_info,
            "results": [record],
        }

    temp_file = target.with_suffix(".json.tmp")
    temp_file.write_text(json.dumps(payload, indent=4), encoding="utf-8")
    temp_file.replace(target)
    logger.info("Saved timestamped run JSON | path=%s | benchmark=%s", target, record.get("benchmark"))
    return target


def save_record(record):
    source_file = RESULTS_FILE if RESULTS_FILE.exists() else (LEGACY_RESULTS_FILE if LEGACY_RESULTS_FILE.exists() else None)
    if source_file is not None:
        try:
            raw = json.loads(source_file.read_text(encoding="utf-8"))
            if not isinstance(raw, (list, dict)):
                raise ValueError("Unexpected results.json root type")
        except (json.JSONDecodeError, OSError, ValueError):
            backup_path = _backup_corrupt_results()
            if backup_path:
                print(f"Warning: Malformed results.json preserved at {backup_path}")
            doc = {"system_info": {}, "results": []}
        else:
            doc = _load_results_document()
    else:
        doc = _load_results_document()

    doc["results"].append(record)
    _save_results_document(doc)
    return _save_run_snapshot(record, doc)


def get_all_records():
    return load_data()


# ==================================================
# METRIC PARSING
# ==================================================

def parse_metrics(benchmark, output):

    metrics = {}

    # MEMORY LATENCY
    if benchmark == "multichase":

        values = re.findall(
            r"^\s*([0-9]+(?:\.[0-9]+)?)\s*$",
            output,
            re.MULTILINE,
        )

        if values:
            metrics["latency_ns"] = float(values[-1])

    # MEMORY BANDWIDTH / MULTILOAD LATENCY / LOADED LATENCY
    elif benchmark in {"multiload", "multiload_latency", "loaded_latency"}:

        lines = output.splitlines()

        header = None
        result = None

        for line in lines:
            columns = [item.strip() for item in line.split(",")]

            if "LdAvgMibs" in columns or "ChaseNS" in columns:
                header = columns

            elif header and len(columns) == len(header):
                result = columns

        if header and result:

            row = dict(zip(header, result))

            numeric_fields = {
                "samples": "Samples",
                "memory_bytes_per_thread": "Byte/thd",
                "chase_threads": "ChaseThds",
                "latency_ns": "ChaseNS",
                "chase_bandwidth_mibs": "ChaseMibs",
                "chase_deviation": "ChDeviate",
                "load_threads": "LoadThds",
                "max_bandwidth_mibs": "LdMaxMibs",
                "average_bandwidth_mibs": "LdAvgMibs",
                "bandwidth_deviation": "LdDeviate",
            }

            for metric_name, column_name in numeric_fields.items():
                try:
                    metrics[metric_name] = float(row[column_name])
                except (KeyError, ValueError):
                    pass

            if row.get("ChaseArg"):
                metrics["chase_arg"] = row.get("ChaseArg", "").strip()
            metrics["workload"] = row.get("MemLdArg", "").strip()

    # CORE-TO-CORE COMMUNICATION
    elif benchmark == "pingpong":

        pair_values = []

        for line in output.splitlines():

            match = re.match(
                r"^\s*\d+\s*:\s*(.*)$",
                line,
            )

            if not match:
                continue

            values = re.findall(
                r"\d+(?:\.\d+)?",
                match.group(1),
            )

            pair_values.extend(float(value) for value in values)

        if pair_values:

            metrics["pair_count"] = len(pair_values)
            metrics["minimum_ns"] = min(pair_values)
            metrics["maximum_ns"] = max(pair_values)
            metrics["mean_ns"] = round(
                statistics.mean(pair_values), 3
            )
            metrics["median_ns"] = round(
                statistics.median(pair_values), 3
            )

            if len(pair_values) > 1:
                metrics["standard_deviation_ns"] = round(
                    statistics.stdev(pair_values), 3
                )

    # THREAD FAIRNESS
    elif benchmark == "fairness":

        current_mode = None
        modes = {
            "unrelaxed": [],
            "relaxed": [],
        }

        for line in output.splitlines():

            text = line.strip().lower()

            if text == "unrelaxed:":
                current_mode = "unrelaxed"
                continue

            if text == "relaxed:":
                current_mode = "relaxed"
                continue

            if current_mode is None:
                continue

            match = re.search(
                r":\s*avg\s+([\d.]+)\s+"
                r"sdev\s+([\d.]+)\s+"
                r"min\s+([\d.]+)\s+"
                r"max\s+([\d.]+)",
                line,
                re.IGNORECASE,
            )

            if match:

                modes[current_mode].append({
                    "average_ns": float(match.group(1)),
                    "standard_deviation_ns": float(match.group(2)),
                    "minimum_ns": float(match.group(3)),
                    "maximum_ns": float(match.group(4)),
                })

        for mode, rounds in modes.items():

            if not rounds:
                continue

            metrics[mode] = {
                "rounds": len(rounds),
                "average_latency_ns": round(
                    statistics.mean(
                        item["average_ns"] for item in rounds
                    ), 3
                ),
                "average_thread_deviation_ns": round(
                    statistics.mean(
                        item["standard_deviation_ns"] for item in rounds
                    ), 3
                ),
                "minimum_ns": min(
                    item["minimum_ns"] for item in rounds
                ),
                "maximum_ns": max(
                    item["maximum_ns"] for item in rounds
                ),
                "round_details": rounds,
            }

    return metrics


# ==================================================
# BENCHMARK COMMANDS
# ==================================================

def build_command(choice, cores=None):

    ensure_multichase_built()
    limit, _ = resolve_benchmark_cores(requested_cores=cores)
    load_threads = limit if limit > 4 else min(limit, 2)

    if choice == "1":

        return [
            str(BENCH_DIR / "multichase"),
            "-m", "256m",
            "-s", "64",
            "-n", "5",
            "-a",
        ]

    if choice == "2":

        return [
            str(BENCH_DIR / "multiload"),
            "-l", "stream-sum",
            "-m", "256m",
            "-t", str(load_threads),
            "-n", "2",
        ]

    if choice == "3":

        return [
            str(BENCH_DIR / "pingpong"),
            "-u",
        ]

    if choice == "4":

        return [
            str(BENCH_DIR / "fairness"),
            "-n", "5",
        ]

    if choice == "5_ml":

        return [
            str(BENCH_DIR / "multiload"),
            "-c", "simple",
            "-m", "256m",
            "-s", "64",
            "-n", "2",
            "-a",
        ]

    if choice == "6_ld":

        return [
            str(BENCH_DIR / "multiload"),
            "-c", "chaseload",
            "-l", "stream-sum",
            "-m", "256m",
            "-t", str(load_threads),
            "-n", "2",
            "-a",
        ]

    raise ValueError("Invalid benchmark selection")


# ==================================================
# RUN BENCHMARK
# ==================================================

def run_benchmark(choice, batch_id=None, repetition=None, cores=None):

    name, executable = PROGRAMS[choice]
    command = build_command(choice, cores=cores)

    if not Path(command[0]).is_file():
        logger.error("Benchmark executable missing | benchmark=%s | path=%s", name, command[0])
        print("Benchmark executable not found:", command[0])
        print("Run ./setup_laptop.sh (requires: sudo apt install -y build-essential make perl) or set MULTICHASE_DIR.")
        return None

    exec_command, cpu_mask, core_limit = pin_command_to_standard_cores(command, cores=cores)
    logger.info(
        "Starting benchmark | name=%s | executable=%s | cores=%s | pinned_cpus=%s | cmd=%s",
        name,
        executable,
        core_limit,
        cpu_mask,
        " ".join(exec_command),
    )

    print("\nRunning:", name)
    print("Command:", " ".join(exec_command))
    print("\nPlease wait. Benchmark is running.\n")

    start_time = time.time()

    try:

        result = subprocess.run(
            exec_command,
            capture_output=True,
            text=True,
            timeout=120,
        )

        duration = round(time.time() - start_time, 2)
        stdout_text = (result.stdout or "")[:1_048_576]
        stderr_text = (result.stderr or "")[:1_048_576]

        record = {
            "id": str(uuid.uuid4())[:8],
            "benchmark": executable,
            "benchmark_name": name,
            "timestamp": datetime.now(IST).isoformat(timespec="seconds"),
            "command": command,
            "config": {
                "executable": Path(command[0]).name,
                "flags": command[1:],
                "benchmark_cores": core_limit,
                "pinned_cpus": cpu_mask,
                "environment": "WSL2" if "microsoft" in platform.release().lower() else platform.system(),
            },
            "duration_seconds": duration,
            "return_code": result.returncode,
            "status": (
                "success" if result.returncode == 0 else "failed"
            ),
            "stdout": stdout_text,
            "stderr": stderr_text,
            "metrics": parse_metrics(executable, stdout_text),
            "batch_id": batch_id,
            "repetition": repetition,
        }

    except subprocess.TimeoutExpired as error:

        duration = round(time.time() - start_time, 2)
        record = {
            "id": str(uuid.uuid4())[:8],
            "benchmark": executable,
            "benchmark_name": name,
            "timestamp": datetime.now(IST).isoformat(timespec="seconds"),
            "command": command,
            "config": {
                "executable": Path(command[0]).name,
                "flags": command[1:],
                "benchmark_cores": core_limit,
                "pinned_cpus": cpu_mask,
                "environment": "WSL2" if "microsoft" in platform.release().lower() else platform.system(),
            },
            "duration_seconds": 120,
            "return_code": None,
            "status": "timeout",
            "stdout": (error.stdout or "")[:1_048_576],
            "stderr": (error.stderr or "")[:1_048_576],
            "metrics": {},
            "batch_id": batch_id,
            "repetition": repetition,
        }

    save_record(record)
    if record["status"] == "success":
        logger.info(
            "Benchmark completed | id=%s | benchmark=%s | status=%s | rc=%s | duration=%.2fs | metrics=%s",
            record["id"],
            executable,
            record["status"],
            record["return_code"],
            record["duration_seconds"],
            list((record.get("metrics") or {}).keys()),
        )
    else:
        logger.error(
            "Benchmark abnormal completion | id=%s | benchmark=%s | status=%s | rc=%s | duration=%.2fs | stderr=%s",
            record["id"],
            executable,
            record["status"],
            record["return_code"],
            record["duration_seconds"],
            (record.get("stderr") or "").strip()[:300],
        )

    print("Status:", record["status"])
    print("Duration:", duration, "seconds")

    if record["metrics"]:
        print("\nExtracted metrics:")

        for key, value in record["metrics"].items():
            print(f"{key}: {value}")

    else:
        print("\nNo structured metrics extracted.")

    if record["status"] != "success":
        print("\nError output:")
        print(record["stderr"][:2000])

    print("\nRaw benchmark output:")
    print(record["stdout"][:4000])

    return record


# ==================================================
# RUN ALL BENCHMARKS
# ==================================================

def run_all_benchmarks():
    start_run_session("multichase_all")
    try:
        for choice in PROGRAMS:
            run_benchmark(choice)
    finally:
        end_run_session()


# ==================================================
# REPEATED TEST
# ==================================================

def run_repeated_test():

    print("\nSelect benchmark:")

    for key, (name, executable) in PROGRAMS.items():
        print(f"{key}. {name}")

    choice = input("Enter choice: ").strip()

    if choice not in PROGRAMS:
        print("Invalid selection.")
        return

    try:
        count = int(input("Number of repetitions (2-10): "))
    except ValueError:
        print("Enter a valid number.")
        return

    if not 2 <= count <= 10:
        print("Choose between 2 and 10 repetitions.")
        return

    batch_id = str(uuid.uuid4())[:8]

    print("\nRepeated test batch:", batch_id)
    start_run_session(f"repeated_{PROGRAMS[choice][1]}")
    try:
        for number in range(1, count + 1):

            print(f"\nRepetition {number} of {count}")

            run_benchmark(
                choice,
                batch_id,
                number,
            )
    finally:
        end_run_session()

    print("\nRepeated test completed.")
    show_repeatability(batch_id)


# ==================================================
# REPEATABILITY ANALYSIS
# ==================================================

def show_repeatability(batch_id=None):

    records = get_all_records()

    if batch_id is None:

        batches = [
            record for record in records
            if record.get("batch_id")
        ]

        if not batches:
            print("No repeated tests found.")
            return

        batch_id = batches[-1]["batch_id"]

    records = [
        record for record in records
        if record.get("batch_id") == batch_id
        and record.get("status") == "success"
    ]

    print("\nRepeatability Analysis")
    print("Batch ID:", batch_id)
    print("Successful runs:", len(records))

    if len(records) < 2:
        print("At least two successful runs are required.")
        return

    metric_keys = set()

    for record in records:
        metric_keys.update(record.get("metrics", {}).keys())

    for key in sorted(metric_keys):

        values = []

        for record in records:

            value = record.get("metrics", {}).get(key)

            if isinstance(value, (int, float)):
                values.append(float(value))

        if len(values) < 2:
            continue

        mean_value = statistics.mean(values)
        deviation = statistics.stdev(values)

        cv = deviation / mean_value * 100 if mean_value else 0

        print("\nMetric:", key)
        print("Mean:", round(mean_value, 3))
        print("Minimum:", round(min(values), 3))
        print("Maximum:", round(max(values), 3))
        print("Standard deviation:", round(deviation, 3))
        print("Coefficient of variation:", round(cv, 2), "%")


# ==================================================
# ANALYSE RESULTS
# ==================================================

def analyse_results():

    records = get_all_records()

    print("\nBenchmark History")
    print("Total saved records:", len(records))

    if not records:
        print("No benchmark results available.")
        return

    for record in records[-10:]:

        print("\n--------------------------------")

        print("Date:", record.get("timestamp", "Unknown"))

        print(
            "Benchmark:",
            record.get(
                "benchmark_name",
                record.get("benchmark", "Unknown"),
            ),
        )

        print("Status:", record.get("status", "Legacy record"))

        metrics = record.get("metrics", {})

        if not metrics:
            print("No structured metrics available.")
            continue

        for key, value in metrics.items():

            if key == "round_details":
                continue

            print(f"{key}: {value}")


# ==================================================
# HTML REPORT
# ==================================================

def _build_scorecard_section(records):
    """Build an optional workload-fit scorecard HTML section for the full report."""
    try:
        import performance_scoring
        scorecard = performance_scoring.build_scorecard(records)
    except Exception:
        return ""

    scores = scorecard.get("scores", {})
    measurements = scorecard.get("measurements", {})
    labels = [
        ("Everyday work", scores.get("everyday_work")),
        ("Programming", scores.get("programming")),
        ("Multitasking", scores.get("multitasking")),
        ("GPU compute", scores.get("gpu_compute")),
        ("Overall score", scores.get("overall")),
    ]
    score_rows = "".join(
        f"<tr><th>{html.escape(name)}</th>"
        f"<td>{html.escape(f'{val:.1f}/100' if val is not None else 'Not rated (missing data)')}</td></tr>"
        for name, val in labels
    )
    metric_rows = "".join(
        f"<tr><th>{html.escape(str(k))}</th>"
        f"<td>{html.escape(str(v) if v is not None else 'Not measured')}</td></tr>"
        for k, v in measurements.items()
    )
    return f"""
<h2>PC Usage Scorecard Summary</h2>
<table>
{score_rows}
</table>
<h3>Latest Scorecard Measurements</h3>
<table>
{metric_rows}
</table>
"""


def generate_report(open_browser=False):

    info = detect_system_info()
    records = get_all_records()

    successful = sum(
        1 for record in records
        if record.get("status") == "success"
    )

    failed = sum(
        1 for record in records
        if record.get("status") in ("failed", "timeout")
    )

    scorecard_section = _build_scorecard_section(records)

    rows = []

    for record in reversed(records):

        metrics = record.get("metrics", {})

        metric_text = json.dumps(metrics, indent=2)

        raw_output = html.escape(
            str(record.get("stdout", "No raw output saved"))
        )

        rows.append(f"""
        <tr>
            <td>{html.escape(_format_ist_timestamp(record.get('timestamp', '')))}</td>
            <td>{html.escape(str(record.get('benchmark_name', record.get('benchmark', ''))))}</td>
            <td>{html.escape(str(record.get('status', 'Legacy')))}</td>
            <td><pre>{html.escape(metric_text)}</pre></td>
            <td>{html.escape(str(record.get('duration_seconds', '')))}</td>
        </tr>
        <tr>
            <td colspan="5">
                <details>
                    <summary>View raw output</summary>
                    <pre>{raw_output}</pre>
                </details>
            </td>
        </tr>
        """)

    system_rows = "".join(
        f"<tr><th>{html.escape(str(key))}</th>"
        f"<td>{html.escape(_format_ist_timestamp(value) if key == 'detected_at' else str(value))}</td></tr>"
        for key, value in info.items()
    )

    report = f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8">
<title>Benchmark Agent Report</title>
<style>
body {{
    font-family: Arial, sans-serif;
    margin: 35px;
    color: #222;
}}
h1, h2 {{
    color: #183153;
}}
table {{
    width: 100%;
    border-collapse: collapse;
    margin-bottom: 25px;
}}
th, td {{
    border: 1px solid #ccc;
    padding: 10px;
    text-align: left;
    vertical-align: top;
}}
th {{
    background: #edf2f7;
}}
pre {{
    white-space: pre-wrap;
    overflow-wrap: anywhere;
    background: #f4f4f4;
    padding: 12px;
}}
summary {{
    cursor: pointer;
}}
</style>
</head>
<body>

<h1>Benchmark Agent Performance Report</h1>

<p>Generated: {datetime.now(IST).strftime('%d %B %Y, %H:%M:%S %Z')}</p>

<h2>System Information</h2>
<table>
{system_rows}
</table>

<h2>Benchmark Summary</h2>
<p>Total records: {len(records)}</p>
<p>Successful runs: {successful}</p>
<p>Failed or timed-out runs: {failed}</p>

{scorecard_section}

<h2>Benchmark Results and History</h2>

<table>
<tr>
<th>Date</th>
<th>Benchmark</th>
<th>Status</th>
<th>Metrics</th>
<th>Duration (seconds)</th>
</tr>

{''.join(rows)}

</table>

<h2>Environment Limitations</h2>

<p>
This report describes the environment exposed to Linux by WSL2
when running inside WSL. Results should not automatically be
treated as bare-metal hardware measurements. Background processes,
thermal conditions, virtualization and CPU scheduling can affect
benchmark results.
</p>

</body>
</html>
"""

    REPORT_FILE.write_text(report, encoding="utf-8")
    logger.info(
        "Generated HTML report | path=%s | total_records=%d | successful=%d | failed=%d | open_browser=%s",
        REPORT_FILE,
        len(records),
        successful,
        failed,
        open_browser,
    )

    print("\nHTML report generated successfully.")
    print("Location:", REPORT_FILE)

    if open_browser:
        try:
            import scorecard_website
            opened, detail = scorecard_website.open_in_windows_browser(REPORT_FILE)
            if opened:
                print("Opened report in Windows browser:", detail)
            else:
                print("Could not auto-open Windows browser:", detail)
        except Exception as exc:
            print("Could not auto-open Windows browser:", exc)

    return REPORT_FILE


# ==================================================
# SYSTEM INFORMATION DISPLAY
# ==================================================

def show_system_info():

    info = detect_system_info()

    print("\nSystem Information")

    for key, value in info.items():
        print(f"{key}: {value}")


# ==================================================
# MAIN MENU
# ==================================================

def main():

    print("====================================")
    print("       PYTHON BENCHMARK AGENT")
    print("====================================")

    detect_system_info()

    while True:

        print("""
1. Memory latency benchmark
2. Memory bandwidth benchmark
3. Core-to-core communication benchmark
4. Thread fairness benchmark
5. Run all benchmarks
6. Show system information
7. Analyse benchmark results
8. Generate HTML performance report
9. Run repeated benchmark test
10. Analyse latest repeated test
11. Multiload latency benchmark
12. Loaded latency benchmark
0. Exit
""")

        choice = input("Select an option: ").strip()

        if choice in PROGRAMS:
            run_benchmark(choice)

        elif choice == "11":
            run_benchmark("5_ml")

        elif choice == "12":
            run_benchmark("6_ld")

        elif choice == "5":
            run_all_benchmarks()

        elif choice == "6":
            show_system_info()

        elif choice == "7":
            analyse_results()

        elif choice == "8":
            generate_report()

        elif choice == "9":
            run_repeated_test()

        elif choice == "10":
            show_repeatability()

        elif choice == "0":
            print("Exiting Benchmark Agent.")
            break

        else:
            print("Invalid choice. Please select a valid option.")


if __name__ == "__main__":
    main()
