"""Generate a standalone HTML website for the latest PC usage scorecard."""
from datetime import datetime, timedelta, timezone
from html import escape
from pathlib import Path
import json
import shutil
import subprocess

import logger_config

logger = logger_config.get_logger(__name__)

BASE_DIR = Path(__file__).resolve().parent
OUTPUT = BASE_DIR / "pc_usage_scorecard.html"
IST = timezone(timedelta(hours=5, minutes=30), "IST")


def open_in_windows_browser(file_path):
    """Open a local HTML file in the Windows default browser without blocking WSL stdin/stdout."""
    target = Path(file_path).resolve()
    if not target.exists():
        return False, f"File does not exist: {target}"

    fallback_cmd = f'explorer.exe "$(wslpath -w {target})"'
    wslpath_bin = shutil.which("wslpath")
    if not wslpath_bin:
        return False, f"wslpath not found (not running inside WSL). Open manually with: {fallback_cmd}"

    try:
        win_path = subprocess.check_output(
            [wslpath_bin, "-w", str(target)],
            text=True,
            timeout=5,
        ).strip()
    except Exception as exc:
        return False, f"Could not convert path for Windows: {exc}. Open manually with: {fallback_cmd}"

    win_cwd = "/mnt/c" if Path("/mnt/c").is_dir() else None
    popen_kwargs = {
        "cwd": win_cwd,
        "stdin": subprocess.DEVNULL,
        "stdout": subprocess.DEVNULL,
        "stderr": subprocess.DEVNULL,
        "start_new_session": True,
    }

    powershell_bin = shutil.which("powershell.exe")
    if powershell_bin:
        escaped_path = win_path.replace("'", "''")
        try:
            subprocess.Popen(
                [
                    powershell_bin,
                    "-NoLogo",
                    "-NoProfile",
                    "-NonInteractive",
                    "-WindowStyle",
                    "Hidden",
                    "-Command",
                    f"Start-Process -FilePath '{escaped_path}'",
                ],
                **popen_kwargs,
            )
            return True, win_path
        except Exception:
            pass

    for launcher in (
        ["cmd.exe", "/c", "start", "", win_path],
        ["explorer.exe", win_path],
    ):
        if shutil.which(launcher[0]):
            try:
                subprocess.Popen(launcher, **popen_kwargs)
                return True, win_path
            except Exception:
                continue

    return False, f"No Windows launcher available for {win_path}. Open manually with: {fallback_cmd}"


def _fmt(value, suffix=""):
    return "Not measured" if value is None else f"{value:,.1f}{suffix}"


def _fmt_precise(value, digits=3, suffix=""):
    return "Not measured" if value is None else f"{value:,.{digits}f}{suffix}"


def _load_system_info():
    for results_file in (BASE_DIR / "results" / "results.json", BASE_DIR / "results.json"):
        if results_file.is_file():
            try:
                data = json.loads(results_file.read_text(encoding="utf-8"))
                if isinstance(data, dict):
                    sys_data = data.get("system_info") or data.get("system")
                    if isinstance(sys_data, dict) and sys_data:
                        return sys_data
            except Exception:
                pass
    sys_file = BASE_DIR / "system_info.json"
    if not sys_file.is_file():
        return {}
    try:
        data = json.loads(sys_file.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def generate_scorecard_website(data, open_browser=True):
    scores = data.get("scores", {})
    measurements = data.get("measurements", {})
    targets = data.get("targets", {})
    notes = data.get("notes", [])
    gpu = data.get("gpu") or {}
    sys_info = _load_system_info()
    score_rows = [
        ("Everyday work", scores.get("everyday_work")),
        ("Programming", scores.get("programming")),
        ("Multitasking", scores.get("multitasking")),
        ("GPU compute", scores.get("gpu_compute")),
    ]
    cards = "".join(
        f'<article class="score"><div class="muted">{escape(name)}</div>'
        f'<div class="number">{escape(_fmt(value, "/100"))}</div>'
        f'<div class="track"><span style="width:{max(0,min(100,float(value or 0)))}%"></span></div></article>'
        for name, value in score_rows
    )

    loaded_lat = measurements.get("loaded_latency_ns")
    loaded_bw = measurements.get("loaded_latency_bandwidth_mib_s")
    loaded_text = (
        f"{loaded_lat:,.3f} ns | {loaded_bw:,.2f} MiB/s load"
        if loaded_lat is not None and loaded_bw is not None
        else "Not measured"
    )
    pp_mean = measurements.get("pingpong_mean_ns")
    pp_min = measurements.get("pingpong_min_ns")
    pp_max = measurements.get("pingpong_max_ns")
    pingpong_text = (
        f"Avg {pp_mean:,.3f} ns (min {pp_min:,.3f}, max {pp_max:,.3f})"
        if pp_mean is not None and pp_min is not None and pp_max is not None
        else "Not measured"
    )
    fair_unrel = measurements.get("fairness_unrelaxed_ns")
    fair_rel = measurements.get("fairness_relaxed_ns")
    fairness_text = (
        f"Unrelaxed {fair_unrel:,.3f} ns | Relaxed {fair_rel:,.3f} ns"
        if fair_unrel is not None and fair_rel is not None
        else "Not measured"
    )

    metric_rows = [
        ("CPU single-thread (sysbench)", _fmt(measurements.get("cpu_single_events_per_second")), "events/s"),
        ("CPU multi-thread (sysbench)", _fmt(measurements.get("cpu_multi_events_per_second")), "events/s"),
        ("Memory latency (multichase)", _fmt_precise(measurements.get("memory_latency_ns"), 3), "ns"),
        ("Multiload latency (multiload)", _fmt_precise(measurements.get("multiload_latency_ns"), 3), "ns"),
        ("Memory bandwidth (multiload)", _fmt_precise(measurements.get("memory_bandwidth_mib_s"), 2), "MiB/s"),
        ("Loaded latency (multiload)", loaded_text, "ns / MiB/s"),
        ("Core-to-core (pingpong)", pingpong_text, "ns"),
        ("Thread fairness (fairness)", fairness_text, "ns"),
        ("Disk sequential read (fio)", _fmt(measurements.get("disk_sequential_read_mib_s")), "MiB/s"),
        ("Disk sequential write (fio)", _fmt(measurements.get("disk_sequential_write_mib_s")), "MiB/s"),
        ("Network latency (ping)", _fmt_precise(measurements.get("network_latency_ms"), 3), "ms"),
        ("GPU compute (D3D11 FP32)", _fmt(measurements.get("gpu_compute_gflops")), "GFLOP/s"),
        ("GPU readback (D3D11)", _fmt(measurements.get("gpu_readback_mib_s")), "MiB/s"),
    ]
    table_rows = "".join(
        f"<tr><td>{escape(label)}</td><td>{escape(str(value))}</td><td>{escape(unit)}</td></tr>"
        for label, value, unit in metric_rows
    )

    cores = sys_info.get("physical_cores")
    threads = sys_info.get("host_threads") or sys_info.get("logical_cpus")
    cores_threads = f"{cores} / {threads}" if cores and threads else str(threads or "Unknown")
    win_ram = f"{sys_info['windows_ram_gb']:.2f} GB" if sys_info.get("windows_ram_gb") is not None else "Not available"
    wsl_ram = f"{sys_info['memory_gb']:.2f} GB" if sys_info.get("memory_gb") is not None else "Not available"
    gpu_label = gpu.get("name") or "Not detected"
    if gpu.get("driver_version"):
        gpu_label += f" (Driver {gpu['driver_version']})"
    model_host = " ".join(part for part in [sys_info.get("manufacturer"), sys_info.get("model")] if part) or "Unknown"
    if sys_info.get("hostname"):
        model_host += f" ({sys_info['hostname']})"
    bench_cores = sys_info.get("benchmark_cores")
    pinned_cpus = sys_info.get("pinned_cpus")
    bench_cap = (
        f"{bench_cores} cores (pinned CPUs {pinned_cpus})"
        if bench_cores and pinned_cpus
        else (f"{bench_cores} cores" if bench_cores else "Not capped")
    )
    import agent as benchmark_engine

    os_version = benchmark_engine.format_os_version(sys_info)
    kernel_version = benchmark_engine.format_kernel_version(sys_info)
    ram_hardware = benchmark_engine.format_ram_details(sys_info)

    sys_rows = "".join(
        f"<tr><th>{escape(k)}</th><td>{escape(str(v))}</td></tr>"
        for k, v in [
            ("Model / Host", model_host),
            ("Processor", sys_info.get("cpu") or "Unknown"),
            ("OS Version", os_version),
            ("Kernel Version", kernel_version),
            ("Compiler", sys_info.get("compiler") or "Not detected"),
            ("Cores / Threads", cores_threads),
            ("Benchmark core cap", bench_cap),
            ("Windows RAM", win_ram),
            ("RAM Hardware", ram_hardware),
            ("WSL RAM", wsl_ram),
            ("Windows GPU (detected)", gpu_label),
        ]
    )

    note_items = "".join(f"<li>{escape(str(note))}</li>" for note in notes)
    target_rows = "".join(
        f"<tr><td>{escape(str(key))}</td><td>{escape(str(value))}</td></tr>"
        for key, value in targets.items()
    )
    overall = scores.get("overall")
    coverage = data.get("coverage", {})
    covered = sum(1 for value in coverage.values() if value)
    total = len(coverage)
    coverage_msg = (
        f"<strong>{covered} of {total}</strong> tracked categories currently have coverage. Thermal telemetry is not measured yet."
        if coverage.get("gpu_compute")
        else f"<strong>{covered} of {total}</strong> tracked categories currently have coverage. GPU performance and thermal telemetry are not measured yet."
    )
    generated = datetime.now(IST).strftime("%d %B %Y, %H:%M:%S %Z")
    html_doc = f'''<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>PC Usage Performance Scorecard</title>
<style>
:root{{--bg:#f4f7fb;--card:#fff;--ink:#172033;--muted:#667085;--line:#e5eaf1;--blue:#315ee8;--green:#159b67}}
*{{box-sizing:border-box}}body{{margin:0;background:var(--bg);color:var(--ink);font:15px/1.55 Inter,Segoe UI,Arial,sans-serif}}
main{{max-width:1050px;margin:38px auto;padding:0 20px 50px}}header{{display:flex;justify-content:space-between;align-items:flex-start;gap:20px;margin-bottom:24px}}
h1{{font-size:30px;line-height:1.2;margin:0 0 8px}}h2{{font-size:18px;margin:0 0 16px}}.muted{{color:var(--muted)}}.pill{{display:inline-block;padding:5px 10px;border-radius:30px;background:#fff3d8;color:#8b5b00;font-size:12px;font-weight:700}}
.hero,.panel,.score{{background:var(--card);border:1px solid var(--line);border-radius:16px;box-shadow:0 5px 22px #182b4a08}}
.hero{{padding:24px;margin-bottom:20px;display:flex;justify-content:space-between;align-items:center;gap:20px}}.hero .number{{font-size:48px;font-weight:800;letter-spacing:-2px;color:var(--blue)}}
.grid{{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:14px;margin-bottom:20px}}.score{{padding:18px}}.score .number{{font-size:27px;font-weight:750;margin:5px 0 12px}}.track{{height:8px;background:#edf1f7;border-radius:20px;overflow:hidden}}.track span{{display:block;height:100%;background:var(--green);border-radius:20px}}
.panel{{padding:22px;margin:18px 0}}table{{width:100%;border-collapse:collapse}}th,td{{padding:11px 10px;text-align:left;border-bottom:1px solid var(--line)}}th{{color:var(--muted);font-size:12px;text-transform:uppercase;letter-spacing:.04em}}tr:last-child td,tr:last-child th{{border-bottom:0}}ul{{padding-left:20px;margin-bottom:0}}.foot{{font-size:12px;color:var(--muted);margin-top:22px}}
.actions{{display:flex;gap:10px}}button{{border:1px solid var(--line);background:#fff;border-radius:9px;padding:9px 13px;cursor:pointer;font-weight:600}}
@media(max-width:650px){{header,.hero{{display:block}}.grid{{grid-template-columns:1fr}}.hero .number{{font-size:40px}}}}
@media print{{body{{background:#fff}}main{{margin:0 auto}}.actions{{display:none}}.hero,.panel,.score{{box-shadow:none;break-inside:avoid}}}}
</style></head><body><main>
<header><div><h1>PC Usage Performance Scorecard</h1><div class="muted">Generated {escape(generated)} · {escape(str(data.get('environment','')))}</div></div><div class="actions"><button onclick="window.print()">Print / Save PDF</button></div></header>
<section class="hero"><div><div class="muted">OVERALL SCORE</div><div class="number">{escape(_fmt(overall, '/100'))}</div></div><div class="muted">Local WSL2 + Windows benchmark summary</div></section>
<section class="panel"><h2>System specifications</h2><table><tbody>{sys_rows}</tbody></table></section>
<h2>Workload scores</h2><section class="grid">{cards}</section>
<section class="panel"><h2>Latest measured performance (including Google Multichase)</h2><table><thead><tr><th>Component</th><th>Result</th><th>Unit</th></tr></thead><tbody>{table_rows}</tbody></table></section>
<section class="panel"><h2>Measurement coverage</h2><p>{coverage_msg}</p></section>
<section class="panel"><h2>Scoring targets</h2><table><thead><tr><th>Metric</th><th>Reference target</th></tr></thead><tbody>{target_rows}</tbody></table></section>
<section class="panel"><h2>Notes</h2><ul>{note_items}</ul></section>
<div class="foot">Generated locally by BenchmarkAgent.</div>
</main></body></html>'''
    OUTPUT.write_text(html_doc, encoding="utf-8")
    logger.info("Generated HTML scorecard | path=%s | overall_score=%s | open_browser=%s", OUTPUT, overall, open_browser)
    if open_browser:
        opened, detail = open_in_windows_browser(OUTPUT)
        if not opened:
            logger.warning("Browser auto-open failed | path=%s | detail=%s", OUTPUT, detail)
    return OUTPUT
