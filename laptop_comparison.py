"""Parse saved colleague reports (Markdown or HTML) and compare with local results."""
from __future__ import annotations

from datetime import datetime
from html import unescape
import json
import re
from pathlib import Path

import agent as benchmark_engine
import logger_config
import performance_scoring

logger = logger_config.get_logger(__name__)

BASE_DIR = Path(__file__).resolve().parent
PEER_REPORTS_DIR = BASE_DIR / "peer_reports"
RAJNANDAN_FILE = PEER_REPORTS_DIR / "rajnandan.md" if (PEER_REPORTS_DIR / "rajnandan.md").exists() else BASE_DIR / "colleague_report.md"
ATHARV_FILE = PEER_REPORTS_DIR / "atharv.json" if (PEER_REPORTS_DIR / "atharv.json").exists() else BASE_DIR / "atharv.json"
DISHA_FILE = PEER_REPORTS_DIR / "disha.txt"


def _parse_markdown_tables(text: str):
    """Return all pipe-delimited Markdown table rows grouped by table."""
    tables = []
    current = []
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if line.startswith("|") and line.endswith("|"):
            cells = [cell.strip() for cell in line[1:-1].split("|")]
            if all(re.fullmatch(r":?-{3,}:?", c or "---") for c in cells):
                continue
            current.append(cells)
        elif current:
            tables.append(current)
            current = []
    if current:
        tables.append(current)
    return tables


def _extract_float(pattern: str, text: str):
    match = re.search(pattern, text, re.IGNORECASE)
    return float(match.group(1)) if match else None


def parse_colleague_markdown(path: Path = RAJNANDAN_FILE) -> dict:
    """Extract system specs, benchmark results, and commands from Rajnandan's Markdown report."""
    report_path = Path(path)
    if not report_path.is_file():
        raise FileNotFoundError(f"Report file not found: {report_path}")

    content = report_path.read_text(encoding="utf-8")
    specs = {}
    results = {}
    commands = {}

    for rows in _parse_markdown_tables(content):
        if not rows:
            continue
        header = [col.lower() for col in rows[0]]
        if header == ["field", "value"] or header == ["component", "detected specification"]:
            for row in rows[1:]:
                if len(row) >= 2:
                    specs[row[0]] = row[1]
        elif header[:4] == ["benchmark", "run", "result", "status"]:
            for row in rows[1:]:
                if len(row) >= 4:
                    bench = row[0]
                    res_text = row[2]
                    status = row[3]
                    entry = {"raw": res_text, "status": status}
                    if bench in {"memory_latency", "multiload_latency"}:
                        entry["latency_ns"] = _extract_float(r"([\d.]+)\s*ns", res_text)
                    elif bench == "memory_bandwidth":
                        entry["bandwidth_mibs"] = _extract_float(r"([\d.]+)\s*MiB/s", res_text)
                    elif bench == "loaded_latency":
                        entry["latency_ns"] = _extract_float(r"([\d.]+)\s*ns", res_text)
                        entry["bandwidth_mibs"] = _extract_float(r"([\d.]+)\s*MiB/s", res_text)
                    elif bench == "fairness":
                        entry["unrelaxed_ns"] = _extract_float(r"\bUnrelaxed\s+([\d.]+)\s*ns", res_text)
                        entry["relaxed_ns"] = _extract_float(r"\bRelaxed\s+([\d.]+)\s*ns", res_text)
                    elif bench == "pingpong":
                        entry["mean_ns"] = _extract_float(r"Avg\s+([\d.]+)\s*ns", res_text)
                        entry["min_ns"] = _extract_float(r"min\s+([\d.]+)", res_text)
                        entry["max_ns"] = _extract_float(r"max\s+([\d.]+)", res_text)
                    results[bench] = entry
        elif header[:3] == ["benchmark", "run", "actual command"]:
            for row in rows[1:]:
                if len(row) >= 3:
                    commands[row[0]] = row[2].strip("` ")

    return {
        "name": specs.get("Colleague name") or specs.get("Hostname") or report_path.stem.title(),
        "file": str(report_path),
        "specs": specs,
        "results": results,
        "commands": commands,
    }


def parse_atharv_html(path: Path = ATHARV_FILE) -> dict:
    """Extract system specs, commands, and raw metrics from Atharv's HTML report."""
    report_path = Path(path)
    if not report_path.is_file():
        raise FileNotFoundError(f"Report file not found: {report_path}")

    content = report_path.read_text(encoding="utf-8")
    peer_name = path.stem.title()
    specs = {"Colleague name": peer_name}

    hero_match = re.search(
        r"Generated\s+([^•<]+)\s*•\s*Host:\s*([^•<]+)\s*•\s*Telemetry:\s*([^<]+)",
        content,
    )
    if hero_match:
        specs["Report date"] = hero_match.group(1).strip()
        specs["Hostname"] = hero_match.group(2).strip()
        specs["Execution environment"] = hero_match.group(3).strip()

    cores_match = re.search(r"<div class=\"sub\">(\d+\s+logical\s+cores)</div>", content)
    if cores_match:
        specs["Logical processors"] = cores_match.group(1).split()[0]

    ram_match = re.search(r"RAM Usage.*?<div class=\"sub\">[^<]*of\s*([\d.]+\s*GiB)</div>", content, re.DOTALL)
    if ram_match:
        specs["WSL-visible RAM"] = ram_match.group(1).strip()

    disk_match = re.search(r"Disk.*?<div class=\"sub\">[^<]*of\s*([\d.]+\s*GiB)</div>", content, re.DOTALL)
    if disk_match:
        specs["Disk (/mnt/c)"] = disk_match.group(1).strip()

    results = {}
    commands = {}
    card_pattern = re.compile(
        r'<details class="raw-card"[^>]*>\s*<summary><span>(.*?)</span><code>(.*?)</code></summary><pre>(.*?)</pre></details>',
        re.DOTALL,
    )
    for title_raw, cmd_raw, pre_raw in card_pattern.findall(content):
        title = unescape(title_raw).lower()
        cmd = unescape(cmd_raw).split("•")[0].strip()
        raw_stdout = unescape(pre_raw)

        if "multichase" in title and "memory" in title:
            parsed = benchmark_engine.parse_metrics("multichase", raw_stdout)
            lat = parsed.get("latency_ns")
            results["memory_latency"] = {
                "latency_ns": lat,
                "raw": f"{lat:.3f} ns" if lat is not None else "N/A",
                "status": "PASS",
            }
            commands["memory_latency"] = cmd
        elif "memory bandwidth" in title:
            parsed = benchmark_engine.parse_metrics("multiload", raw_stdout)
            bw = parsed.get("average_bandwidth_mibs")
            results["memory_bandwidth"] = {
                "bandwidth_mibs": bw,
                "raw": f"{bw:.2f} MiB/s ({parsed.get('workload', '')})" if bw is not None else "N/A",
                "status": "PASS",
            }
            commands["memory_bandwidth"] = cmd
        elif "loaded latency" in title:
            parsed = benchmark_engine.parse_metrics("loaded_latency", raw_stdout)
            lat = parsed.get("latency_ns")
            bw = parsed.get("average_bandwidth_mibs")
            results["loaded_latency"] = {
                "latency_ns": lat,
                "bandwidth_mibs": bw,
                "raw": f"{lat:.3f} ns | {bw:.2f} MiB/s" if lat is not None and bw is not None else "N/A",
                "status": "PASS",
            }
            commands["loaded_latency"] = cmd
        elif "pingpong" in title:
            parsed = benchmark_engine.parse_metrics("pingpong", raw_stdout)
            mean_ns = parsed.get("mean_ns")
            min_ns = parsed.get("minimum_ns")
            max_ns = parsed.get("maximum_ns")
            results["pingpong"] = {
                "mean_ns": mean_ns,
                "min_ns": min_ns,
                "max_ns": max_ns,
                "raw": (
                    f"{mean_ns:.3f} ns ({min_ns:.1f}-{max_ns:.1f})"
                    if mean_ns is not None and min_ns is not None and max_ns is not None
                    else "N/A"
                ),
                "status": "PASS",
            }
            commands["pingpong"] = cmd
        elif "fairness" in title:
            parsed = benchmark_engine.parse_metrics("fairness", raw_stdout)
            unrel = (parsed.get("unrelaxed") or {}).get("average_latency_ns")
            rel = (parsed.get("relaxed") or {}).get("average_latency_ns")
            results["fairness"] = {
                "unrelaxed_ns": unrel,
                "relaxed_ns": rel,
                "raw": f"Unrelaxed {unrel:.3f} ns / Relaxed {rel:.3f} ns" if unrel is not None and rel is not None else "N/A",
                "status": "PASS",
            }
            commands["fairness"] = cmd

    return {
        "name": peer_name,
        "file": str(report_path),
        "specs": specs,
        "results": results,
        "commands": commands,
    }


def parse_disha_text(path: Path = DISHA_FILE) -> dict:
    """Extract system specs, CPU sysbench, and Multichase metrics from Disha's text report."""
    report_path = Path(path)
    if not report_path.is_file():
        raise FileNotFoundError(f"Report file not found: {report_path}")

    content = report_path.read_text(encoding="utf-8")
    sections = {}
    current_name = None
    buf = []
    for line in content.splitlines():
        m = re.match(r"^===\s*(.+?)\s*===\s*$", line.strip())
        if m:
            if current_name is not None:
                sections[current_name] = "\n".join(buf)
            current_name = m.group(1).upper()
            buf = []
        elif current_name is not None:
            buf.append(line)
    if current_name is not None:
        sections[current_name] = "\n".join(buf)

    sys_text = sections.get("SYSTEM AND HARDWARE INFORMATION") or sections.get("SYSTEM INFORMATION", "")
    peer_name = path.stem.title()
    match = re.search(r"Generated on:\s*(.+)$", content, re.MULTILINE)
    specs = {"Colleague name": peer_name}
    if match:
        specs["Report date"] = match.group(1).strip()
    for key, label in (
        ("OS", "OS version"),
        ("OS details", "OS version"),
        ("Kernel", "Kernel version"),
        ("CPU model", "Processor"),
        ("CPU logical cores", "Logical processors"),
        ("Logical CPU cores", "Logical processors"),
        ("CPU physical cores", "Physical cores"),
        ("Physical CPU cores", "Physical cores"),
        ("RAM total", "WSL-visible RAM"),
        ("Total RAM", "WSL-visible RAM"),
    ):
        match = re.search(rf"^{re.escape(key)}:\s*(.+)$", sys_text, re.MULTILINE)
        if match:
            specs[label] = match.group(1).strip()
    if "Kernel version" in specs and "Linux kernel" not in specs:
        specs["Linux kernel"] = specs["Kernel version"]

    results = {}
    commands = {}

    if "MULTICHASE - DEFAULT" in sections:
        parsed = benchmark_engine.parse_metrics("multichase", sections["MULTICHASE - DEFAULT"])
        lat = parsed.get("latency_ns")
        results["memory_latency"] = {
            "latency_ns": lat,
            "raw": f"{lat:.3f} ns" if lat is not None else "N/A",
            "status": "PASS",
        }
        commands["memory_latency"] = "multichase (default)"

    if "MULTILOAD - LATENCY ONLY" in sections:
        parsed = benchmark_engine.parse_metrics("multiload_latency", sections["MULTILOAD - LATENCY ONLY"])
        lat = parsed.get("latency_ns")
        results["multiload_latency"] = {
            "latency_ns": lat,
            "raw": f"{lat:.3f} ns" if lat is not None else "N/A",
            "status": "PASS",
        }
        commands["multiload_latency"] = "multiload -c simple -m 256m"

    if "MEMORY BANDWIDTH - MEMCPY" in sections:
        parsed = benchmark_engine.parse_metrics("multiload", sections["MEMORY BANDWIDTH - MEMCPY"])
        bw = parsed.get("average_bandwidth_mibs")
        results["memory_bandwidth"] = {
            "bandwidth_mibs": bw,
            "raw": f"{bw:.2f} MiB/s" if bw is not None else "N/A",
            "status": "PASS",
        }
        commands["memory_bandwidth"] = "multiload -t 4 -m 64m -l memcpy-libc"

    if "MULTILOAD - LOADED LATENCY" in sections:
        parsed = benchmark_engine.parse_metrics("loaded_latency", sections["MULTILOAD - LOADED LATENCY"])
        lat = parsed.get("latency_ns")
        bw = parsed.get("average_bandwidth_mibs")
        results["loaded_latency"] = {
            "latency_ns": lat,
            "bandwidth_mibs": bw,
            "raw": f"{lat:.3f} ns | {bw:.2f} MiB/s" if lat is not None and bw is not None else "N/A",
            "status": "PASS",
        }
        commands["loaded_latency"] = "multiload -t 4 -m 64m -c chaseload -l stream-sum"

    if "PINGPONG - CORE COMMUNICATION" in sections:
        parsed = benchmark_engine.parse_metrics("pingpong", sections["PINGPONG - CORE COMMUNICATION"])
        mean_ns = parsed.get("mean_ns")
        min_ns = parsed.get("minimum_ns")
        max_ns = parsed.get("maximum_ns")
        results["pingpong"] = {
            "mean_ns": mean_ns,
            "min_ns": min_ns,
            "max_ns": max_ns,
            "raw": (
                f"{mean_ns:.3f} ns ({min_ns:.1f}-{max_ns:.1f})"
                if mean_ns is not None and min_ns is not None and max_ns is not None
                else "N/A"
            ),
            "status": "PASS",
        }
        commands["pingpong"] = "pingpong"

    if "FAIRNESS - THREAD CONTENTION" in sections:
        parsed = benchmark_engine.parse_metrics("fairness", sections["FAIRNESS - THREAD CONTENTION"])
        unrel = (parsed.get("unrelaxed") or {}).get("average_latency_ns")
        rel = (parsed.get("relaxed") or {}).get("average_latency_ns")
        results["fairness"] = {
            "unrelaxed_ns": unrel,
            "relaxed_ns": rel,
            "raw": f"Unrelaxed {unrel:.3f} ns / Relaxed {rel:.3f} ns" if unrel is not None and rel is not None else "N/A",
            "status": "PASS",
        }
        commands["fairness"] = "fairness"

    cpu_text = sections.get("CPU PERFORMANCE - SYSBENCH") or sections.get("CPU BENCHMARK", "")
    if cpu_text:
        eps = _extract_float(r"events per second:\s*([\d.]+)", cpu_text)
        thr = _extract_float(r"Number of threads:\s*(\d+)", cpu_text)
        prime = _extract_float(r"Prime numbers limit:\s*(\d+)", cpu_text)
        if eps is not None:
            specs["CPU benchmark"] = f"{eps:.2f} events/s ({int(thr or 0)}T, prime={int(prime or 0)})"

    disk_text = sections.get("DISK READ AND WRITE SPEED", "")
    if disk_text:
        read_s = _extract_float(r"Sequential read speed:\s*([\d.]+)\s*MiB/s", disk_text)
        write_s = _extract_float(r"Sequential write speed:\s*([\d.]+)\s*MiB/s", disk_text)
        size_s = _extract_float(r"Test file size:\s*([\d.]+)\s*MiB", disk_text)
        if read_s is not None or write_s is not None:
            specs["Disk benchmark"] = f"{read_s} read / {write_s} write MiB/s ({int(size_s or 0)} MiB file)"

    return {
        "name": peer_name,
        "file": str(report_path),
        "specs": specs,
        "results": results,
        "commands": commands,
    }


def _buffer_bytes(size_str: str) -> int:
    match = re.fullmatch(r"(\d+(?:\.\d+)?)([kmg]?)", (size_str or "").strip().lower())
    if not match:
        return 0
    val = float(match.group(1))
    scale = {"": 1, "k": 1024, "m": 1024**2, "g": 1024**3}[match.group(2)]
    return int(val * scale)


def _parse_results_list_json(payload: dict, report_path: Path, peer_name: str) -> dict:
    """Parse peer JSON reports containing `system`, `summary`, and `results` list."""
    sys_info = payload.get("system") or {}
    cores_threads = str(sys_info.get("cores_threads") or "")
    phys_cores, logical_threads = (
        [part.strip() for part in cores_threads.split("/", 1)]
        if "/" in cores_threads
        else ("", cores_threads.strip())
    )

    specs = {
        "Colleague name": peer_name,
        "Report date": payload.get("generated_at") or "unknown",
        "Hostname": sys_info.get("hostname"),
        "Manufacturer": sys_info.get("manufacturer"),
        "Model": sys_info.get("model"),
        "Processor": sys_info.get("processor") or "Unknown",
        "Compiler": sys_info.get("compiler"),
        "Physical cores": phys_cores or None,
        "Logical processors": logical_threads or "?",
        "Benchmark cores": str(sys_info["benchmark_cores"]) if sys_info.get("benchmark_cores") is not None else None,
        "Pinned CPUs": sys_info.get("pinned_cpus"),
        "Windows RAM": sys_info.get("windows_ram"),
        "WSL-visible RAM": sys_info.get("wsl_ram"),
        "OS version": sys_info.get("os_version") or sys_info.get("operating_system") or sys_info.get("windows_os"),
        "Kernel version": sys_info.get("kernel_version") or sys_info.get("os_kernel") or "Unknown",
        "Linux kernel": sys_info.get("os_kernel") or sys_info.get("kernel_version") or "Unknown",
        "Caches": sys_info.get("caches"),
    }
    extra_bench = payload.get("extra_benchmarks") or {}
    if extra_bench.get("cpu_single_events_per_second") is not None or extra_bench.get("cpu_multi_events_per_second") is not None:
        thr = extra_bench.get("cpu_multi_threads") or sys_info.get("benchmark_cores") or "?"
        specs["CPU benchmark"] = (
            f"{extra_bench.get('cpu_single_events_per_second')} single / "
            f"{extra_bench.get('cpu_multi_events_per_second')} multi events/s ({thr}T)"
        )
    if extra_bench.get("disk_sequential_read_mib_s") is not None or extra_bench.get("disk_sequential_write_mib_s") is not None:
        specs["Disk benchmark"] = (
            f"{extra_bench.get('disk_sequential_read_mib_s')} read / "
            f"{extra_bench.get('disk_sequential_write_mib_s')} write MiB/s"
        )
    if extra_bench.get("gpu_compute_gflops") is not None:
        rb = extra_bench.get("gpu_readback_mib_s") or extra_bench.get("gpu_readback_mibs")
        specs["GPU benchmark"] = (
            f"{extra_bench.get('gpu_compute_gflops')} GFLOP/s"
            f" | {rb} MiB/s readback"
        )

    by_bench = {}
    all_runs = []
    for item in payload.get("results") or []:
        status = str(item.get("status") or "").upper()
        if status not in {"SUCCESS", "PASS"}:
            continue
        bench = item.get("benchmark")
        cmd = re.sub(r"^\./", "", str(item.get("command") or "").strip())
        res_text = str(item.get("result") or "")
        all_runs.append(f"{bench}: {res_text} ({cmd})")
        by_bench.setdefault(bench, []).append({"command": cmd, "result": res_text, "status": status})

    def _pick_run(bench_key: str, selector):
        items = by_bench.get(bench_key) or []
        if not items:
            return None
        return max(items, key=lambda x: selector(x, _parse_cmd_flags(x["command"])))

    results = {}
    commands = {}

    ml_pick = _pick_run(
        "memory_latency",
        lambda x, opts: (
            opts.get("kv", {}).get("-t") in (None, "1"),
            _buffer_bytes(opts.get("kv", {}).get("-m", "")),
        ),
    )
    if ml_pick:
        results["memory_latency"] = {
            "latency_ns": _extract_float(r"([\d.]+)\s*ns", ml_pick["result"]),
            "raw": ml_pick["result"],
            "status": ml_pick["status"],
        }
        commands["memory_latency"] = ml_pick["command"]

    mb_pick = _pick_run(
        "memory_bandwidth",
        lambda x, opts: (_buffer_bytes(opts.get("kv", {}).get("-m", "")),),
    )
    if mb_pick:
        results["memory_bandwidth"] = {
            "bandwidth_mibs": _extract_float(r"([\d.]+)\s*MiB/s", mb_pick["result"]),
            "raw": mb_pick["result"],
            "status": mb_pick["status"],
        }
        commands["memory_bandwidth"] = mb_pick["command"]

    ld_pick = _pick_run(
        "loaded_latency",
        lambda x, opts: (opts.get("kv", {}).get("-t") == "2",),
    )
    if ld_pick:
        results["loaded_latency"] = {
            "latency_ns": _extract_float(r"([\d.]+)\s*ns", ld_pick["result"]),
            "bandwidth_mibs": _extract_float(r"([\d.]+)\s*MiB/s", ld_pick["result"]),
            "raw": ld_pick["result"],
            "status": ld_pick["status"],
        }
        commands["loaded_latency"] = ld_pick["command"]

    pp_pick = _pick_run(
        "pingpong",
        lambda x, opts: ("-u" in opts.get("flags", set()), opts.get("kv", {}).get("-c") == "4"),
    )
    if pp_pick:
        results["pingpong"] = {
            "mean_ns": _extract_float(r"Avg\s+([\d.]+)\s*ns", pp_pick["result"]),
            "min_ns": _extract_float(r"min\s+([\d.]+)", pp_pick["result"]),
            "max_ns": _extract_float(r"max\s+([\d.]+)", pp_pick["result"]),
            "raw": pp_pick["result"],
            "status": pp_pick["status"],
        }
        commands["pingpong"] = pp_pick["command"]

    fair_pick = _pick_run(
        "fairness",
        lambda x, opts: (opts.get("kv", {}).get("-n") == "4",),
    )
    if fair_pick:
        results["fairness"] = {
            "unrelaxed_ns": _extract_float(r"\bUnrelaxed\s+([\d.]+)\s*ns", fair_pick["result"]),
            "relaxed_ns": _extract_float(r"\bRelaxed\s+([\d.]+)\s*ns", fair_pick["result"]),
            "raw": fair_pick["result"],
            "status": fair_pick["status"],
        }
        commands["fairness"] = fair_pick["command"]

    if len(all_runs) > len(results):
        lat_sweeps = [
            f"{_parse_cmd_flags(x['command']).get('kv', {}).get('-m', '?')}"
            f"{'(t=' + _parse_cmd_flags(x['command'])['kv']['-t'] + ')' if _parse_cmd_flags(x['command']).get('kv', {}).get('-t') else ''}: {x['result']}"
            for x in by_bench.get("memory_latency", [])
        ]
        if lat_sweeps:
            specs["Cache/RAM sweeps"] = ", ".join(lat_sweeps)

    return {
        "name": peer_name,
        "file": str(report_path),
        "specs": {k: v for k, v in specs.items() if v is not None},
        "results": results,
        "commands": commands,
    }


def _parse_benchmarks_list_json(payload: dict, report_path: Path, peer_name: str) -> dict:
    """Parse peer JSON reports containing a `benchmarks` list with per-run stdout."""
    sys_info = payload.get("system") or {}
    wsl_ram = sys_info.get("memory_visible_to_wsl_gib")
    specs = {
        "Colleague name": peer_name,
        "Report date": payload.get("timestamp") or "unknown",
        "Processor": sys_info.get("processor") or "Unknown",
        "Logical processors": str(sys_info.get("cpu_cores") or "?"),
        "WSL-visible RAM": f"{wsl_ram} GiB" if wsl_ram is not None else None,
        "Linux kernel": sys_info.get("os") or "Unknown",
        "Runs per test": str(payload.get("runs_per_test") or ""),
    }

    bench_map = {
        "Memory latency": ("memory_latency", "multichase"),
        "Memory bandwidth": ("memory_bandwidth", "multiload"),
        "Loaded memory latency": ("loaded_latency", "loaded_latency"),
        "CPU core communication": ("pingpong", "pingpong"),
        "CPU thread fairness": ("fairness", "fairness"),
    }

    results = {}
    commands = {}

    for item in payload.get("benchmarks") or []:
        mapping = bench_map.get(item.get("name"))
        if not mapping:
            continue
        row_key, parser_key = mapping
        cmd = re.sub(r"^\./", "", str(item.get("command") or "").strip())
        if cmd:
            commands[row_key] = cmd

        parsed_runs = []
        for run in item.get("runs") or []:
            if run.get("status") != "success":
                continue
            parsed = benchmark_engine.parse_metrics(parser_key, run.get("stdout") or "")
            if parsed:
                parsed_runs.append(parsed)

        if not parsed_runs:
            continue

        if row_key == "memory_latency":
            vals = [r["latency_ns"] for r in parsed_runs if r.get("latency_ns") is not None]
            if vals:
                avg = sum(vals) / len(vals)
                results[row_key] = {
                    "latency_ns": round(avg, 3),
                    "raw": f"{avg:.3f} ns (mean of {len(vals)})",
                    "status": "PASS",
                }
        elif row_key == "memory_bandwidth":
            vals = [r["average_bandwidth_mibs"] for r in parsed_runs if r.get("average_bandwidth_mibs") is not None]
            if vals:
                avg = sum(vals) / len(vals)
                results[row_key] = {
                    "bandwidth_mibs": round(avg, 2),
                    "raw": f"{avg:.2f} MiB/s",
                    "status": "PASS",
                }
        elif row_key == "loaded_latency":
            lats = [r["latency_ns"] for r in parsed_runs if r.get("latency_ns") is not None]
            bws = [r["average_bandwidth_mibs"] for r in parsed_runs if r.get("average_bandwidth_mibs") is not None]
            if lats and bws:
                lat_avg = sum(lats) / len(lats)
                bw_avg = sum(bws) / len(bws)
                results[row_key] = {
                    "latency_ns": round(lat_avg, 3),
                    "bandwidth_mibs": round(bw_avg, 2),
                    "raw": f"{lat_avg:.3f} ns | {bw_avg:.2f} MiB/s",
                    "status": "PASS",
                }
        elif row_key == "pingpong":
            means = [r["mean_ns"] for r in parsed_runs if r.get("mean_ns") is not None]
            mins = [r["minimum_ns"] for r in parsed_runs if r.get("minimum_ns") is not None]
            maxs = [r["maximum_ns"] for r in parsed_runs if r.get("maximum_ns") is not None]
            if means:
                mean_avg = sum(means) / len(means)
                min_val = min(mins) if mins else mean_avg
                max_val = max(maxs) if maxs else mean_avg
                results[row_key] = {
                    "mean_ns": round(mean_avg, 3),
                    "min_ns": round(min_val, 3),
                    "max_ns": round(max_val, 3),
                    "raw": f"{mean_avg:.3f} ns ({min_val:.1f}-{max_val:.1f})",
                    "status": "PASS",
                }
        elif row_key == "fairness":
            unrels = [
                (r.get("unrelaxed") or {}).get("average_latency_ns")
                for r in parsed_runs
                if (r.get("unrelaxed") or {}).get("average_latency_ns") is not None
            ]
            rels = [
                (r.get("relaxed") or {}).get("average_latency_ns")
                for r in parsed_runs
                if (r.get("relaxed") or {}).get("average_latency_ns") is not None
            ]
            if unrels and rels:
                unrel_avg = sum(unrels) / len(unrels)
                rel_avg = sum(rels) / len(rels)
                results[row_key] = {
                    "unrelaxed_ns": round(unrel_avg, 3),
                    "relaxed_ns": round(rel_avg, 3),
                    "raw": f"Unrelaxed {unrel_avg:.3f} ns / Relaxed {rel_avg:.3f} ns",
                    "status": "PASS",
                }

    return {
        "name": peer_name,
        "file": str(report_path),
        "specs": {k: v for k, v in specs.items() if v is not None},
        "results": results,
        "commands": commands,
    }


def _parse_v2_results_dict_json(payload: dict, report_path: Path, peer_name: str) -> dict:
    """Parse Benchmark Agent V2 JSON reports with a `results` dictionary."""
    res_map = payload.get("results") or {}
    sys_entry = res_map.get("collect_system_info") or {}
    ram_gib = sys_entry.get("total_ram_gib")

    specs = {
        "Colleague name": peer_name,
        "Report date": payload.get("timestamp") or "unknown",
        "Processor": f"Not listed ({sys_entry.get('architecture') or 'x86_64'})",
        "Physical cores": str(sys_entry["physical_cpu_cores"]) if sys_entry.get("physical_cpu_cores") is not None else None,
        "Logical processors": str(sys_entry.get("logical_cpu_cores") or "?"),
        "WSL-visible RAM": f"{ram_gib} GiB" if ram_gib is not None else None,
        "Linux kernel": sys_entry.get("kernel") or sys_entry.get("os") or "Unknown",
    }

    results = {}
    commands = {}

    ml = res_map.get("memory_latency") or {}
    if ml.get("status") == "success" and ml.get("latency_ns") is not None:
        lat = float(ml["latency_ns"])
        results["memory_latency"] = {
            "latency_ns": lat,
            "raw": f"{lat:.3f} ns",
            "status": "PASS",
        }
        parts = ["multichase"]
        if ml.get("working_set_mib") is not None:
            parts.extend(["-m", f"{int(ml['working_set_mib'])}m"])
        if ml.get("stride_bytes") is not None:
            parts.extend(["-s", str(int(ml["stride_bytes"]))])
        if ml.get("samples") is not None:
            parts.extend(["-n", str(int(ml["samples"]))])
        commands["memory_latency"] = " ".join(parts)

    mb = res_map.get("memory_bandwidth") or {}
    bw_val = mb.get("avg_bandwidth_mib_s") if mb.get("avg_bandwidth_mib_s") is not None else mb.get("max_bandwidth_mib_s")
    if mb.get("status") == "success" and bw_val is not None:
        bw = float(bw_val)
        results["memory_bandwidth"] = {
            "bandwidth_mibs": bw,
            "raw": f"{bw:.2f} MiB/s",
            "status": "PASS",
        }
        parts = ["multiload"]
        if mb.get("threads") is not None:
            parts.extend(["-t", str(int(mb["threads"]))])
        if mb.get("buffer_per_thread_mib") is not None:
            parts.extend(["-m", f"{int(mb['buffer_per_thread_mib'])}m"])
        if mb.get("samples") is not None:
            parts.extend(["-n", str(int(mb["samples"]))])
        commands["memory_bandwidth"] = " ".join(parts)

    cpu = res_map.get("cpu_benchmark") or {}
    if cpu.get("status") == "success" and cpu.get("events_per_second") is not None:
        specs["CPU benchmark"] = (
            f"{float(cpu['events_per_second']):.2f} events/s "
            f"({cpu.get('threads', '?')}T, prime={cpu.get('max_prime', '?')})"
        )

    disk = res_map.get("disk_benchmark") or {}
    disk_res = disk.get("results") or {}
    read_bw = (disk_res.get("read") or {}).get("bandwidth_mib_s")
    write_bw = (disk_res.get("write") or {}).get("bandwidth_mib_s")
    if disk.get("status") == "success" and (read_bw is not None or write_bw is not None):
        specs["Disk benchmark"] = (
            f"{read_bw} read / {write_bw} write MiB/s "
            f"({disk.get('test_file_size_mib', '?')} MiB file)"
        )

    return {
        "name": peer_name,
        "file": str(report_path),
        "specs": {k: v for k, v in specs.items() if v is not None},
        "results": results,
        "commands": commands,
    }


def _parse_merged_results_json(payload: dict | list, report_path: Path, peer_name: str) -> dict:
    """Parse a unified results.json report containing system_info + raw benchmark records."""
    if isinstance(payload, list):
        records = [r for r in payload if isinstance(r, dict)]
        sys_info = {}
        for rec in reversed(records):
            if isinstance(rec.get("system_info"), dict) and rec["system_info"]:
                sys_info = rec["system_info"]
                break
    else:
        records = [r for r in (payload.get("results") or payload.get("runs") or payload.get("agent_runs") or []) if isinstance(r, dict)]
        sys_info = payload.get("system_info") or payload.get("system") or {}

    latest = _latest_by_key(records)
    scorecard = performance_scoring.build_scorecard(records)
    meas = scorecard.get("measurements", {})

    cores = sys_info.get("physical_cores")
    threads = sys_info.get("host_threads") or sys_info.get("logical_cpus")
    win_ram = f"{sys_info['windows_ram_gb']:.2f} GB" if sys_info.get("windows_ram_gb") is not None else sys_info.get("windows_ram")
    wsl_ram = f"{sys_info['memory_gb']:.2f} GB" if sys_info.get("memory_gb") is not None else sys_info.get("wsl_ram")
    report_date = sys_info.get("detected_at") or (records[-1].get("timestamp") if records else None) or "unknown"

    specs = {
        "Colleague name": peer_name,
        "Report date": report_date,
        "Hostname": sys_info.get("hostname"),
        "Manufacturer": sys_info.get("manufacturer"),
        "Model": sys_info.get("model"),
        "Processor": sys_info.get("cpu") or sys_info.get("processor") or "Unknown",
        "Compiler": sys_info.get("compiler"),
        "Physical cores": str(cores) if cores is not None else None,
        "Logical processors": str(threads or "?"),
        "Benchmark cores": str(sys_info["benchmark_cores"]) if sys_info.get("benchmark_cores") is not None else None,
        "Pinned CPUs": sys_info.get("pinned_cpus"),
        "Windows RAM": win_ram,
        "WSL-visible RAM": wsl_ram,
        "OS version": benchmark_engine.format_os_version(sys_info) if sys_info else None,
        "Kernel version": benchmark_engine.format_kernel_version(sys_info) if sys_info else None,
        "Linux kernel": sys_info.get("kernel") or sys_info.get("os_kernel") or "Unknown",
    }

    if meas.get("cpu_single_events_per_second") is not None or meas.get("cpu_multi_events_per_second") is not None:
        cpu_rec = latest.get("cpu") or {}
        thr = (
            (cpu_rec.get("metrics") or {}).get("multi_thread", {}).get("threads")
            or (cpu_rec.get("config") or {}).get("multi_threads")
            or sys_info.get("benchmark_cores")
            or "?"
        )
        specs["CPU benchmark"] = (
            f"{meas.get('cpu_single_events_per_second')} single / "
            f"{meas.get('cpu_multi_events_per_second')} multi events/s ({thr}T)"
        )
    if meas.get("disk_sequential_read_mib_s") is not None or meas.get("disk_sequential_write_mib_s") is not None:
        specs["Disk benchmark"] = (
            f"{meas.get('disk_sequential_read_mib_s')} read / "
            f"{meas.get('disk_sequential_write_mib_s')} write MiB/s"
        )
    if meas.get("gpu_compute_gflops") is not None:
        specs["GPU benchmark"] = (
            f"{meas.get('gpu_compute_gflops')} GFLOP/s | {meas.get('gpu_readback_mib_s')} MiB/s readback"
        )

    results = {}
    commands = {}
    order = [
        ("memory_latency", "multichase"),
        ("multiload_latency", "multiload_latency"),
        ("memory_bandwidth", "multiload"),
        ("loaded_latency", "loaded_latency"),
        ("fairness", "fairness"),
        ("pingpong", "pingpong"),
    ]
    for display_bench, rec_key in order:
        rec = latest.get(rec_key)
        if not rec:
            continue
        m = rec.get("metrics") or {}
        cmd_str = _command_str(rec)
        commands[display_bench] = cmd_str
        raw_text = _mc_result_text(rec_key, rec)
        if display_bench in {"memory_latency", "multiload_latency"}:
            results[display_bench] = {"latency_ns": m.get("latency_ns"), "raw": raw_text, "status": "PASS"}
        elif display_bench == "memory_bandwidth":
            results[display_bench] = {"bandwidth_mibs": m.get("average_bandwidth_mibs"), "raw": raw_text, "status": "PASS"}
        elif display_bench == "loaded_latency":
            results[display_bench] = {
                "latency_ns": m.get("latency_ns"),
                "bandwidth_mibs": m.get("average_bandwidth_mibs"),
                "raw": raw_text,
                "status": "PASS",
            }
        elif display_bench == "fairness":
            results[display_bench] = {
                "unrelaxed_ns": (m.get("unrelaxed") or {}).get("average_latency_ns"),
                "relaxed_ns": (m.get("relaxed") or {}).get("average_latency_ns"),
                "raw": raw_text,
                "status": "PASS",
            }
        elif display_bench == "pingpong":
            results[display_bench] = {
                "mean_ns": m.get("mean_ns"),
                "min_ns": m.get("minimum_ns"),
                "max_ns": m.get("maximum_ns"),
                "raw": raw_text,
                "status": "PASS",
            }

    return {
        "name": peer_name,
        "file": str(report_path),
        "specs": {k: v for k, v in specs.items() if v is not None},
        "results": results,
        "commands": commands,
    }


def parse_peer_json(path: Path) -> dict:
    """Extract system specs and Multichase metrics from a JSON benchmark report."""
    report_path = Path(path)
    if not report_path.is_file():
        raise FileNotFoundError(f"Report file not found: {report_path}")

    payload = json.loads(report_path.read_text(encoding="utf-8"))
    stem_clean = re.sub(r"report$", "", report_path.stem, flags=re.IGNORECASE).strip("_- ")
    peer_name = stem_clean.replace("_", " ").title() or report_path.stem.title()

    if isinstance(payload, list):
        return _parse_merged_results_json(payload, report_path, peer_name)
    if isinstance(payload.get("results"), list):
        res_list = payload.get("results") or []
        is_raw_merged = "system_info" in payload or any(
            isinstance(item, dict) and isinstance(item.get("metrics"), dict)
            for item in res_list
        )
        if is_raw_merged:
            return _parse_merged_results_json(payload, report_path, peer_name)
        return _parse_results_list_json(payload, report_path, peer_name)
    if isinstance(payload.get("benchmarks"), list):
        return _parse_benchmarks_list_json(payload, report_path, peer_name)
    if isinstance(payload.get("results"), dict):
        return _parse_v2_results_dict_json(payload, report_path, peer_name)

    sys_info = payload.get("system") or {}
    analysis = payload.get("analysis") or {}

    specs = {
        "Colleague name": peer_name,
        "Report date": payload.get("timestamp") or "unknown",
        "Processor": sys_info.get("processor") or "Unknown",
        "Logical processors": str(sys_info.get("cpu_cores") or "?"),
        "Linux kernel": sys_info.get("os") or "Unknown",
        "Runs per test": str(payload.get("runs_per_test") or ""),
    }

    results = {}
    ml = (analysis.get("Memory latency") or {}).get("latency_ns") or {}
    if ml.get("mean") is not None:
        results["memory_latency"] = {
            "latency_ns": float(ml["mean"]),
            "raw": f"{float(ml['mean']):.3f} ns (mean of {ml.get('runs', '?')})",
            "status": "PASS",
        }

    mb = (analysis.get("Memory bandwidth") or {}).get("bandwidth_mib_s") or {}
    if mb.get("mean") is not None:
        results["memory_bandwidth"] = {
            "bandwidth_mibs": float(mb["mean"]),
            "raw": f"{float(mb['mean']):.2f} MiB/s",
            "status": "PASS",
        }

    lm = analysis.get("Loaded memory latency") or {}
    lm_lat = (lm.get("chase_latency_ns") or {}).get("mean")
    lm_bw = (lm.get("bandwidth_mib_s") or {}).get("mean")
    if lm_lat is not None and lm_bw is not None:
        results["loaded_latency"] = {
            "latency_ns": float(lm_lat),
            "bandwidth_mibs": float(lm_bw),
            "raw": f"{float(lm_lat):.3f} ns | {float(lm_bw):.2f} MiB/s",
            "status": "PASS",
        }

    pp = (analysis.get("CPU core communication") or {}).get("average_latency_ns") or {}
    if pp.get("mean") is not None:
        results["pingpong"] = {
            "mean_ns": float(pp["mean"]),
            "min_ns": float(pp.get("minimum", pp["mean"])),
            "max_ns": float(pp.get("maximum", pp["mean"])),
            "raw": f"{float(pp['mean']):.3f} ns ({float(pp.get('minimum', pp['mean'])):.1f}-{float(pp.get('maximum', pp['mean'])):.1f})",
            "status": "PASS",
        }

    fair = analysis.get("CPU thread fairness") or {}
    unrel = (fair.get("unrelaxed_average_ns") or {}).get("mean")
    rel = (fair.get("relaxed_average_ns") or {}).get("mean")
    if unrel is not None and rel is not None:
        results["fairness"] = {
            "unrelaxed_ns": float(unrel),
            "relaxed_ns": float(rel),
            "raw": f"Unrelaxed {float(unrel):.3f} ns / Relaxed {float(rel):.3f} ns",
            "status": "PASS",
        }

    return {
        "name": peer_name,
        "file": str(report_path),
        "specs": specs,
        "results": results,
        "commands": {},
    }


def _latest_by_key(records):
    latest = {}
    for rec in records:
        if rec.get("status") != "success":
            continue
        key = rec.get("benchmark")
        if key:
            latest[key] = rec
    return latest


def _command_str(record) -> str:
    if not record:
        return ""
    cmd = record.get("command")
    if isinstance(cmd, list):
        parts = [Path(str(cmd[0])).name] + [str(arg) for arg in cmd[1:]]
        return " ".join(parts)
    return str(cmd or "")


def _parse_cmd_flags(cmd_str: str) -> dict:
    """Normalize a benchmark command string into executable + flag options."""
    tokens = (cmd_str or "").strip().split()
    if not tokens:
        return {}
    exe = Path(tokens[0]).name
    opts = {"exe": exe, "flags": set(), "kv": {}}
    i = 1
    while i < len(tokens):
        tok = tokens[i]
        if tok in {"-m", "-s", "-t", "-l", "-c", "-n"} and i + 1 < len(tokens):
            val = tokens[i + 1]
            opts["kv"][tok] = val.lower() if tok == "-m" else val
            i += 2
        elif tok.startswith("-"):
            opts["flags"].add(tok)
            i += 1
        else:
            i += 1
    return opts


def _are_commands_equivalent(row_key: str, yours_cmd: str, peer_cmd: str) -> tuple[bool, str]:
    """Return (True, '') only when two runs share equivalent benchmark flags/workload."""
    y = _parse_cmd_flags(yours_cmd)
    p = _parse_cmd_flags(peer_cmd)
    if not y or not p:
        return False, "Missing command flags"
    if y["exe"] != p["exe"]:
        return False, f"Different binaries ({y['exe']} vs {p['exe']})"

    if row_key in {"memory_latency", "multiload_latency"}:
        y_m, p_m = y["kv"].get("-m", "256m"), p["kv"].get("-m", "256m")
        y_s, p_s = y["kv"].get("-s", "256"), p["kv"].get("-s", "256")
        y_t, p_t = y["kv"].get("-t", "1"), p["kv"].get("-t", "1")
        y_c, p_c = y["kv"].get("-c", "simple"), p["kv"].get("-c", "simple")
        y_a, p_a = ("-a" in y["flags"]), ("-a" in p["flags"])
        if (y_m, y_s, y_t, y_c, y_a) != (p_m, p_s, p_t, p_c, p_a):
            return False, "Not comparable (flags differ)"
        return True, ""

    if row_key == "memory_bandwidth":
        y_key = (y["kv"].get("-m", "256m"), y["kv"].get("-t", "1"), y["kv"].get("-l", "memcpy-libc"))
        p_key = (p["kv"].get("-m", "256m"), p["kv"].get("-t", "1"), p["kv"].get("-l", "memcpy-libc"))
        if y_key != p_key:
            return False, "Not comparable (flags/workload differ)"
        return True, ""

    if row_key == "loaded_latency":
        y_key = (y["kv"].get("-m", "256m"), y["kv"].get("-s", "256"), y["kv"].get("-t", "1"),
                 y["kv"].get("-c", "simple"), y["kv"].get("-l", ""), "-a" in y["flags"])
        p_key = (p["kv"].get("-m", "256m"), p["kv"].get("-s", "256"), p["kv"].get("-t", "1"),
                 p["kv"].get("-c", "simple"), p["kv"].get("-l", ""), "-a" in p["flags"])
        if y_key != p_key:
            return False, "Not comparable (flags differ)"
        return True, ""

    if row_key.startswith("fairness"):
        if y["kv"].get("-t") != p["kv"].get("-t"):
            return False, "Not comparable (-t duration differs)"
        return True, ""

    if row_key == "pingpong":
        if ("-u" in y["flags"]) != ("-u" in p["flags"]) or ("-l" in y["flags"]) != ("-l" in p["flags"]):
            return False, "Not comparable (-u/-l mode differs)"
        if y["kv"].get("-c") != p["kv"].get("-c"):
            return False, "Not comparable (-c thread/core count differs)"
        return True, ""

    return False, "Not comparable"


def _pct_delta(yours, peer, lower_is_better=True):
    if yours is None or peer is None or peer == 0:
        return "N/A"
    pct = ((yours - peer) / peer) * 100.0
    if lower_is_better:
        if pct < -0.5:
            return f"{abs(pct):.1f}% faster"
        if pct > 0.5:
            return f"{pct:.1f}% slower"
        return "Within 0.5%"
    if pct > 0.5:
        return f"{pct:.1f}% higher"
    if pct < -0.5:
        return f"{abs(pct):.1f}% lower"
    return "Within 0.5%"


def _load_local_side():
    records = benchmark_engine.get_all_records()
    latest = _latest_by_key(records)
    local_sys = benchmark_engine.get_system_info()
    scorecard = performance_scoring.build_scorecard(records)
    local_m = scorecard.get("measurements", {})
    return local_sys, local_m, latest, scorecard


def _peer_value_and_text(peer: dict, row_key: str):
    res = peer["results"]
    if row_key == "memory_latency":
        entry = res.get("memory_latency") or {}
        return entry.get("latency_ns"), entry.get("raw", "Not tested")
    if row_key == "multiload_latency":
        entry = res.get("multiload_latency") or {}
        return entry.get("latency_ns"), entry.get("raw", "Not tested")
    if row_key == "memory_bandwidth":
        entry = res.get("memory_bandwidth") or {}
        val = entry.get("bandwidth_mibs")
        return val, (f"{val:.2f} MiB/s" if val is not None else "Not tested")
    if row_key == "loaded_latency":
        entry = res.get("loaded_latency") or {}
        lat = entry.get("latency_ns")
        bw = entry.get("bandwidth_mibs")
        text = f"{lat:.3f} ns | {bw:.2f} MiB/s" if lat is not None and bw is not None else "Not tested"
        return lat, text
    if row_key == "fairness_unrelaxed":
        entry = res.get("fairness") or {}
        val = entry.get("unrelaxed_ns")
        return val, (f"{val:.3f} ns" if val is not None else "Not tested")
    if row_key == "fairness_relaxed":
        entry = res.get("fairness") or {}
        val = entry.get("relaxed_ns")
        return val, (f"{val:.3f} ns" if val is not None else "Not tested")
    if row_key == "pingpong":
        entry = res.get("pingpong") or {}
        mean_ns = entry.get("mean_ns")
        min_ns = entry.get("min_ns")
        max_ns = entry.get("max_ns")
        text = (
            f"{mean_ns:.3f} ns ({min_ns:.1f}-{max_ns:.1f})"
            if mean_ns is not None and min_ns is not None and max_ns is not None
            else "Not tested"
        )
        return mean_ns, text
    return None, "Not tested"


def _parser_for_file(path: Path):
    try:
        head = path.read_text(encoding="utf-8", errors="ignore")[:2048].lstrip()
    except OSError:
        return None
    if head.startswith(("{", "[")):
        return parse_peer_json
    if "=== " in head:
        return parse_disha_text
    if "<html" in head.lower() or "<!doctype html" in head.lower():
        return parse_atharv_html
    suffix = path.suffix.lower()
    if suffix == ".md":
        return parse_colleague_markdown
    if suffix in {".html", ".htm"}:
        return parse_atharv_html
    if suffix == ".txt":
        return parse_disha_text
    if suffix == ".json":
        return parse_peer_json
    return None


def get_peer_registry() -> dict:
    """Dynamically discover all peer reports matching peer_reports/* (with root fallbacks)."""
    registry = {}
    if PEER_REPORTS_DIR.is_dir():
        for path in sorted(PEER_REPORTS_DIR.iterdir()):
            if not path.is_file() or path.name.startswith(".") or ":" in path.name:
                continue
            parser = _parser_for_file(path)
            if parser is not None:
                key = re.sub(r"report$", "", path.stem.lower()).strip("_- ") or path.stem.lower()
                registry[key] = {"path": path, "parser": parser}

    fallbacks = [
        ("rajnandan", RAJNANDAN_FILE, parse_colleague_markdown),
        ("atharv", ATHARV_FILE, parse_peer_json),
    ]
    for key, path, parser in fallbacks:
        if key not in registry and path.exists():
            registry[key] = {"path": path, "parser": parser}
    return registry


def build_laptop_comparison(target: str = "all") -> dict:
    """Compare the latest local benchmark records against registered peers."""
    local_sys, local_m, latest, scorecard = _load_local_side()
    target_norm = (target or "all").strip().lower()
    if target_norm == "rajanandan":
        target_norm = "rajnandan"

    registry = get_peer_registry()
    if target_norm == "all":
        selected_keys = list(registry.keys())
    elif target_norm in registry:
        selected_keys = [target_norm]
    else:
        selected_keys = []

    peers = [registry[k]["parser"](registry[k]["path"]) for k in selected_keys]
    if not peers:
        logger.warning("Peer comparison found no matching reports | target=%s | registered=%s", target, list(registry.keys()))
        raise FileNotFoundError(f"No saved report file found for target '{target}'.")
    logger.info("Built laptop comparison | target=%s | peers=%s | rows=%d", target_norm, [p["name"] for p in peers], 7)

    metric_specs = [
        ("memory_latency", "memory_latency", f"{local_m['memory_latency_ns']:.3f} ns" if local_m.get("memory_latency_ns") is not None else "Not measured", local_m.get("memory_latency_ns"), True, _command_str(latest.get("multichase"))),
        ("multiload_latency", "multiload_latency", f"{local_m['multiload_latency_ns']:.3f} ns" if local_m.get("multiload_latency_ns") is not None else "Not measured", local_m.get("multiload_latency_ns"), True, _command_str(latest.get("multiload_latency"))),
        ("memory_bandwidth", "memory_bandwidth", f"{local_m['memory_bandwidth_mib_s']:.2f} MiB/s" if local_m.get("memory_bandwidth_mib_s") is not None else "Not measured", local_m.get("memory_bandwidth_mib_s"), False, _command_str(latest.get("multiload"))),
        ("loaded_latency", "loaded_latency", f"{local_m['loaded_latency_ns']:.3f} ns | {local_m['loaded_latency_bandwidth_mib_s']:.2f} MiB/s" if local_m.get("loaded_latency_ns") is not None and local_m.get("loaded_latency_bandwidth_mib_s") is not None else "Not measured", local_m.get("loaded_latency_ns"), True, _command_str(latest.get("loaded_latency"))),
        ("fairness (unrelaxed)", "fairness_unrelaxed", f"{local_m['fairness_unrelaxed_ns']:.3f} ns" if local_m.get("fairness_unrelaxed_ns") is not None else "Not measured", local_m.get("fairness_unrelaxed_ns"), True, _command_str(latest.get("fairness"))),
        ("fairness (relaxed)", "fairness_relaxed", f"{local_m['fairness_relaxed_ns']:.3f} ns" if local_m.get("fairness_relaxed_ns") is not None else "Not measured", local_m.get("fairness_relaxed_ns"), True, _command_str(latest.get("fairness"))),
        ("pingpong (avg)", "pingpong", f"{local_m['pingpong_mean_ns']:.3f} ns ({local_m['pingpong_min_ns']:.1f}-{local_m['pingpong_max_ns']:.1f})" if local_m.get("pingpong_mean_ns") is not None else "Not measured", local_m.get("pingpong_mean_ns"), True, _command_str(latest.get("pingpong"))),
    ]

    rows = []
    for display_name, row_key, yours_text, yours_val, lower_is_better, yours_cmd in metric_specs:
        peer_cols = {}
        for peer in peers:
            p_val, p_text = _peer_value_and_text(peer, row_key)
            cmd_key = "fairness" if row_key.startswith("fairness") else row_key
            p_cmd = peer["commands"].get(cmd_key, "")
            is_eq, reason = _are_commands_equivalent(row_key, yours_cmd, p_cmd)
            peer_cols[peer["name"]] = {
                "value": p_val,
                "text": p_text,
                "command": p_cmd,
                "comparable": is_eq,
                "delta_vs_yours": (
                    _pct_delta(yours_val, p_val, lower_is_better=lower_is_better)
                    if is_eq
                    else reason
                ),
            }
        rows.append({
            "benchmark": display_name,
            "yours_value": yours_val,
            "yours_text": yours_text,
            "yours_command": yours_cmd,
            "peers": peer_cols,
        })

    cpu_rec = latest.get("cpu") or {}
    cpu_cfg = cpu_rec.get("config") or {}
    cpu_multi_threads = (
        (cpu_rec.get("metrics") or {}).get("multi_thread", {}).get("threads")
        or cpu_cfg.get("multi_threads")
        or local_sys.get("benchmark_cores")
        or "?"
    )

    return {
        "target": target_norm,
        "yours_system": local_sys,
        "peers": [{"name": p["name"], "file": p["file"], "specs": p["specs"], "commands": p["commands"]} for p in peers],
        "rows": rows,
        "yours_extra_measurements": {
            "cpu_single_events_per_second": local_m.get("cpu_single_events_per_second"),
            "cpu_multi_events_per_second": local_m.get("cpu_multi_events_per_second"),
            "cpu_multi_threads": cpu_multi_threads,
            "disk_sequential_read_mib_s": local_m.get("disk_sequential_read_mib_s"),
            "disk_sequential_write_mib_s": local_m.get("disk_sequential_write_mib_s"),
            "network_latency_ms": local_m.get("network_latency_ms"),
            "gpu_compute_gflops": local_m.get("gpu_compute_gflops"),
            "gpu_readback_mib_s": local_m.get("gpu_readback_mib_s"),
            "overall_score": (scorecard.get("scores") or {}).get("overall"),
        },
    }


def format_laptop_comparison(comparison: dict) -> str:
    """Format a readable side-by-side laptop comparison table for terminal output."""
    ys = comparison["yours_system"]
    peers = comparison["peers"]
    peer_names = [p["name"] for p in peers]
    title_names = " vs ".join(["YOUR LAPTOP"] + [name.upper() for name in peer_names])

    y_cores = ys.get("physical_cores")
    y_threads = ys.get("host_threads") or ys.get("logical_cpus")
    y_ct = f"{y_cores} / {y_threads}" if y_cores and y_threads else str(y_threads or "Unknown")
    y_ram = f"{ys['windows_ram_gb']:.2f} GB / {ys['memory_gb']:.2f} GB" if ys.get("windows_ram_gb") is not None else "Unknown"

    col_w = 27 if len(peers) >= 3 else (29 if len(peers) == 2 else 33)
    total_w = 22 + col_w * (1 + len(peers)) + (26 if len(peers) == 1 else 0)

    lines = [
        "=" * total_w,
        f"SIDE-BY-SIDE LAPTOP COMPARISON: {title_names}",
        "=" * total_w,
    ]
    for peer in peers:
        rdate = peer["specs"].get("Report date") or "date unknown"
        lines.append(f"{peer['name']} report ({rdate}): {peer['file']}")

    lines.extend([
        "",
        "SYSTEM SPECS",
        "-" * total_w,
        f"{'SPEC':<22}" + f"{'YOUR LAPTOP':<{col_w}}" + "".join(f"{p['name'].upper():<{col_w}}" for p in peers),
        "-" * total_w,
    ])

    def _peer_spec(p, keys, default="Not listed"):
        for k in keys:
            if p["specs"].get(k):
                return str(p["specs"][k])
        return default

    y_model_host = " ".join(part for part in [ys.get("manufacturer"), ys.get("model")] if part).strip() or "Unknown"
    if ys.get("hostname"):
        y_model_host = f"{y_model_host} ({ys['hostname']})"
    y_bench_cores = ys.get("benchmark_cores")
    y_cap = (
        f"{y_bench_cores} cores ({ys['pinned_cpus']})"
        if y_bench_cores and ys.get("pinned_cpus")
        else (f"{y_bench_cores} cores" if y_bench_cores else "Uncapped")
    )

    spec_rows = [
        ("Model / Host", y_model_host,
         [f"{_peer_spec(p, ['Manufacturer'], '')} {_peer_spec(p, ['Model', 'Hostname'], '')}".strip() or "Not listed" for p in peers]),
        ("Processor", str(ys.get("cpu", "Unknown")),
         [_peer_spec(p, ["Processor"], "Not listed in report") for p in peers]),
        ("OS Version", benchmark_engine.format_os_version(ys),
         [_peer_spec(p, ["OS version", "Windows OS"], "Not listed") for p in peers]),
        ("Kernel Version", str(ys.get("kernel") or benchmark_engine.format_kernel_version(ys)),
         [_peer_spec(p, ["Kernel version", "Linux kernel"], "Not listed") for p in peers]),
        ("Compiler", str(ys.get("compiler") or "Not detected"),
         [_peer_spec(p, ["Compiler"], "Not listed") for p in peers]),
        ("Cores / Threads", y_ct,
         [(f"{_peer_spec(p, ['Physical cores'], '?')} / {_peer_spec(p, ['Logical processors'], '?')}"
           if p["specs"].get("Physical cores")
           else f"{_peer_spec(p, ['Logical processors'], '?')} logical") for p in peers]),
        ("Test Core Cap", y_cap,
         [(f"{p['specs']['Benchmark cores']} cores ({p['specs'].get('Pinned CPUs') or 'capped'})"
           if p["specs"].get("Benchmark cores")
           else "Not listed") for p in peers]),
        ("Win / WSL RAM", y_ram,
         [(f"{_peer_spec(p, ['Windows RAM'], '?')} / {_peer_spec(p, ['WSL-visible RAM'], '?')}"
           if p["specs"].get("Windows RAM")
           else f"WSL {_peer_spec(p, ['WSL-visible RAM'], '?')}") for p in peers]),
    ]
    for label, y_val, p_vals in spec_rows:
        lines.append(f"{label:<22}" + f"{y_val[:col_w - 1]:<{col_w}}" + "".join(f"{v[:col_w - 1]:<{col_w}}" for v in p_vals))

    lines.extend([
        "",
        "GOOGLE MULTICHASE COMPARISON",
        "-" * total_w,
        f"{'BENCHMARK':<22}" + f"{'YOURS':<{col_w}}" + "".join(f"{name.upper():<{col_w}}" for name in peer_names) + ("DELTA (YOURS vs PEER)" if len(peers) == 1 else ""),
        "-" * total_w,
    ])

    for row in comparison["rows"]:
        line = f"{row['benchmark']:<22}" + f"{row['yours_text'][:col_w - 1]:<{col_w}}"
        for name in peer_names:
            line += f"{row['peers'][name]['text'][:col_w - 1]:<{col_w}}"
        if len(peers) == 1:
            line += row["peers"][peer_names[0]]["delta_vs_yours"]
        lines.append(line)

    lines.extend(["-" * total_w, "COMMAND FLAGS PER SIDE (check before treating memory latency/bandwidth as apples-to-apples):"])
    for row in comparison["rows"]:
        if row["benchmark"] in {"fairness (relaxed)"}:
            continue
        parts = [f"Yours: {row['yours_command'] or 'N/A'}"]
        for name in peer_names:
            parts.append(f"{name}: {row['peers'][name]['command'] or 'N/A'}")
        lines.append(f"- {row['benchmark']}: " + " | ".join(parts))

    extra = comparison["yours_extra_measurements"]
    lines.extend([
        "",
        "ADDITIONAL TESTS:",
        f"- Yours CPU (sysbench {extra.get('cpu_multi_threads', '?')}T prime=20000): {extra.get('cpu_single_events_per_second')} single / {extra.get('cpu_multi_events_per_second')} multi events/s",
        f"- Yours Disk I/O (fio): {extra.get('disk_sequential_read_mib_s')} read / {extra.get('disk_sequential_write_mib_s')} write MiB/s",
        f"- Yours GPU (D3D11): {extra.get('gpu_compute_gflops')} GFLOP/s | {extra.get('gpu_readback_mib_s')} MiB/s readback",
        f"- Yours Network ping: {extra.get('network_latency_ms')} ms | Overall score: {extra.get('overall_score')}/100",
    ])
    for peer in peers:
        if peer["specs"].get("CPU benchmark"):
            lines.append(f"- {peer['name']} CPU (sysbench): {peer['specs']['CPU benchmark']}")
        if peer["specs"].get("Disk benchmark"):
            lines.append(f"- {peer['name']} Disk: {peer['specs']['Disk benchmark']}")
        if peer["specs"].get("GPU benchmark"):
            lines.append(f"- {peer['name']} GPU (D3D11): {peer['specs']['GPU benchmark']}")
        if peer["specs"].get("Cache/RAM sweeps"):
            lines.append(f"- {peer['name']} Multichase sweeps: {peer['specs']['Cache/RAM sweeps']}")
    return "\n".join(lines)


def _mc_result_text(rec_key: str, rec: dict) -> str:
    m = (rec or {}).get("metrics") or {}
    if rec_key in {"multichase", "multiload_latency"}:
        return f"{m['latency_ns']:.3f} ns" if m.get("latency_ns") is not None else "N/A"
    if rec_key == "multiload":
        return f"{m['average_bandwidth_mibs']:.2f} MiB/s" if m.get("average_bandwidth_mibs") is not None else "N/A"
    if rec_key == "loaded_latency":
        if m.get("latency_ns") is not None and m.get("average_bandwidth_mibs") is not None:
            return f"{m['latency_ns']:.3f} ns latency | {m['average_bandwidth_mibs']:.2f} MiB/s load"
        return "N/A"
    if rec_key == "fairness":
        u = (m.get("unrelaxed") or {}).get("average_latency_ns")
        r = (m.get("relaxed") or {}).get("average_latency_ns")
        return f"Unrelaxed {u:.3f} ns | Relaxed {r:.3f} ns" if u is not None and r is not None else "N/A"
    if rec_key == "pingpong":
        if m.get("mean_ns") is not None and m.get("minimum_ns") is not None and m.get("maximum_ns") is not None:
            return f"Avg {m['mean_ns']:.3f} ns (min {m['minimum_ns']:.3f}, max {m['maximum_ns']:.3f})"
        return "N/A"
    return "N/A"


def export_local_peer_report(system_info: dict | None = None, records: list | None = None, output_path: Path | None = None) -> Path:
    """Export latest standardized local measurements as a portable JSON file for peer comparison."""
    sys_info = system_info or benchmark_engine.detect_system_info()
    all_records = records if records is not None else benchmark_engine.get_all_records()
    latest = _latest_by_key(all_records)
    scorecard = performance_scoring.build_scorecard(all_records)
    meas = scorecard.get("measurements", {})
    scores = scorecard.get("scores", {})

    host_raw = sys_info.get("hostname") or sys_info.get("model") or "laptop"
    host_slug = re.sub(r"[^a-z0-9]+", "_", str(host_raw).lower()).strip("_") or "laptop"
    target_path = Path(output_path) if output_path else (BASE_DIR / f"peer_export_{host_slug}.json")

    cores = sys_info.get("physical_cores")
    threads = sys_info.get("host_threads") or sys_info.get("logical_cpus")
    cores_threads = f"{cores} / {threads}" if cores and threads else str(threads or "Unknown")

    order = [
        ("memory_latency", "multichase"),
        ("multiload_latency", "multiload_latency"),
        ("memory_bandwidth", "multiload"),
        ("loaded_latency", "loaded_latency"),
        ("fairness", "fairness"),
        ("pingpong", "pingpong"),
    ]
    exported_results = []
    for display_bench, rec_key in order:
        rec = latest.get(rec_key)
        if not rec:
            continue
        cmd_str = _command_str(rec)
        cfg = rec.get("config") or {}
        exported_results.append({
            "benchmark": display_bench,
            "binary": rec_key,
            "command": f"./{cmd_str}" if cmd_str and not cmd_str.startswith("./") else cmd_str,
            "pinned_cpus": cfg.get("pinned_cpus") or sys_info.get("pinned_cpus"),
            "benchmark_cores": cfg.get("benchmark_cores") or sys_info.get("benchmark_cores"),
            "result": _mc_result_text(rec_key, rec),
            "elapsed_sec": rec.get("duration_seconds"),
            "status": "SUCCESS",
        })

    cpu_rec = latest.get("cpu") or {}
    cpu_multi_threads = (
        (cpu_rec.get("metrics") or {}).get("multi_thread", {}).get("threads")
        or (cpu_rec.get("config") or {}).get("multi_threads")
        or sys_info.get("benchmark_cores")
    )

    payload = {
        "generated_at": datetime.now(benchmark_engine.IST).strftime("%Y-%m-%d %H:%M:%S IST"),
        "system": {
            "hostname": sys_info.get("hostname"),
            "manufacturer": sys_info.get("manufacturer"),
            "model": sys_info.get("model"),
            "processor": sys_info.get("cpu"),
            "compiler": sys_info.get("compiler"),
            "cores_threads": cores_threads,
            "benchmark_cores": sys_info.get("benchmark_cores"),
            "pinned_cpus": sys_info.get("pinned_cpus"),
            "windows_ram": f"{sys_info['windows_ram_gb']:.2f} GB" if sys_info.get("windows_ram_gb") is not None else None,
            "wsl_ram": f"{sys_info['memory_gb']:.2f} GB" if sys_info.get("memory_gb") is not None else None,
            "ram_make": sys_info.get("ram_make"),
            "ram_details": benchmark_engine.format_ram_details(sys_info),
            "os_version": benchmark_engine.format_os_version(sys_info),
            "windows_os": sys_info.get("windows_os"),
            "windows_os_version": sys_info.get("windows_os_version"),
            "kernel_version": benchmark_engine.format_kernel_version(sys_info),
            "os_kernel": f"{sys_info.get('kernel')} ({sys_info.get('architecture')})" if sys_info.get("kernel") else None,
        },
        "summary": {
            "successful_tests": len(exported_results),
            "failed_tests": 0,
            "total_tests": len(order),
        },
        "results": exported_results,
        "extra_benchmarks": {
            "cpu_single_events_per_second": meas.get("cpu_single_events_per_second"),
            "cpu_multi_events_per_second": meas.get("cpu_multi_events_per_second"),
            "cpu_multi_threads": cpu_multi_threads,
            "disk_sequential_read_mib_s": meas.get("disk_sequential_read_mib_s"),
            "disk_sequential_write_mib_s": meas.get("disk_sequential_write_mib_s"),
            "network_latency_ms": meas.get("network_latency_ms"),
            "gpu_compute_gflops": meas.get("gpu_compute_gflops"),
            "gpu_readback_mib_s": meas.get("gpu_readback_mib_s"),
            "overall_score": scores.get("overall"),
        },
    }
    target_path.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    logger.info("Exported local peer report | path=%s | multichase_tests=%d", target_path, len(exported_results))
    return target_path
