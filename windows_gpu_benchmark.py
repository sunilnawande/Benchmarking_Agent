"""Run a no-admin native Windows Direct3D 11 GPU compute benchmark from WSL.

Executes a Direct3D 11 hardware compute shader (cs_5_0) and staging buffer
readback with ordinary Windows user permissions, then appends the record to
results.json without replacing history.
"""
from __future__ import annotations

import json
import shutil
import subprocess
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import logger_config

logger = logger_config.get_logger(__name__)

PROJECT_DIR = Path(__file__).resolve().parent
POWERSHELL_SCRIPT = PROJECT_DIR / "windows_gpu_benchmark.ps1"
RESULTS_DIR = PROJECT_DIR / "results"
RESULTS_FILE = RESULTS_DIR / "results.json"


def _windows_path(path: Path) -> str:
    converter = shutil.which("wslpath")
    if not converter:
        raise RuntimeError("wslpath was not found. Run this module from WSL Ubuntu.")
    completed = subprocess.run([converter, "-w", str(path)], capture_output=True, text=True, timeout=10, check=True)
    return completed.stdout.strip()


def _append_result(record: dict[str, Any]) -> Path:
    try:
        import agent as benchmark_engine
        saved_run_path = benchmark_engine.save_record(record)
        return saved_run_path or RESULTS_FILE
    except ImportError:
        pass

    RESULTS_DIR.mkdir(parents=True, exist_ok=True)
    if RESULTS_FILE.exists():
        try:
            payload = json.loads(RESULTS_FILE.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError) as exc:
            raise RuntimeError(f"Cannot safely read {RESULTS_FILE}: {exc}") from exc
        if isinstance(payload, list):
            payload = {"system_info": {}, "results": payload}
        elif isinstance(payload, dict):
            target_key = next(
                (k for k in ("results", "runs", "agent_runs") if isinstance(payload.get(k), list)),
                None,
            )
            if target_key is None:
                if "results" not in payload:
                    payload["results"] = []
                    target_key = "results"
                else:
                    raise RuntimeError("results.json 'results' field must be a JSON list; refusing to overwrite it.")
            payload[target_key].append(record)
            temp_file = RESULTS_FILE.with_suffix(".json.tmp")
            temp_file.write_text(json.dumps(payload, indent=2), encoding="utf-8")
            temp_file.replace(RESULTS_FILE)
            return RESULTS_FILE
        else:
            raise RuntimeError("results.json must contain a JSON object or list; refusing to overwrite it.")
    else:
        payload = {"system_info": {}, "results": []}
    payload["results"].append(record)
    temp_file = RESULTS_FILE.with_suffix(".json.tmp")
    temp_file.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    temp_file.replace(RESULTS_FILE)
    return RESULTS_FILE


def run_windows_gpu_benchmark(timeout_seconds: int = 30) -> dict[str, Any]:
    """Run no-admin Direct3D 11 GPU compute & readback benchmark via Windows PowerShell."""
    if not POWERSHELL_SCRIPT.is_file():
        raise FileNotFoundError(f"Missing PowerShell script: {POWERSHELL_SCRIPT}")
    command = [
        "powershell.exe", "-NoLogo", "-NoProfile", "-NonInteractive",
        "-ExecutionPolicy", "Bypass", "-File", _windows_path(POWERSHELL_SCRIPT),
    ]
    logger.info("Executing Windows D3D11 GPU benchmark | script=%s", POWERSHELL_SCRIPT.name)
    completed = subprocess.run(command, capture_output=True, text=True,
                               timeout=max(10, min(int(timeout_seconds), 30)), check=False)
    if completed.returncode != 0:
        logger.error("Windows GPU benchmark failed | rc=%s | stderr=%s", completed.returncode, (completed.stderr or "").strip()[:300])
        raise RuntimeError(f"Windows GPU benchmark failed: {(completed.stderr or completed.stdout)[-2000:]}")
    try:
        result = json.loads(completed.stdout.strip())
    except json.JSONDecodeError as exc:
        logger.error("Windows GPU benchmark returned invalid JSON | error=%s", exc)
        raise RuntimeError(f"PowerShell returned invalid JSON: {completed.stdout[-2000:]}") from exc
    result.setdefault("timestamp", datetime.now(timezone.utc).isoformat())
    result["source"] = "Windows PowerShell invoked from WSL; no administrator elevation requested"
    _append_result(result)
    logger.info(
        "Windows GPU benchmark saved | status=%s | adapter=%s",
        result.get("status"),
        (result.get("metrics") or {}).get("adapter_name") or (result.get("gpu") or {}).get("Name"),
    )
    return result


def main() -> None:
    print("Running no-admin native Windows Direct3D 11 GPU benchmark...")
    result = run_windows_gpu_benchmark()
    gpu = result.get("gpu") or {}
    m = result.get("metrics") or {}
    print("\nWINDOWS GPU BENCHMARK")
    print(f"Status: {result.get('status')}")
    print(f"GPU: {m.get('adapter_name') or gpu.get('Name', 'Not detected')}")
    print(f"Driver: {gpu.get('DriverVersion', 'Unknown')}")
    if m:
        print(f"Feature Level: {m.get('feature_level')} | Dedicated VRAM: {m.get('dedicated_vram_mib')} MiB | Shared RAM: {m.get('shared_system_memory_mib')} MiB")
        print(f"Compute (FP32): {m.get('compute_gflops')} GFLOP/s ({m.get('compute_duration_ms')} ms)")
        print(f"Buffer readback: {m.get('buffer_readback_mibs')} MiB/s")
    if result.get("error"):
        print(f"Error: {result.get('error')}")
    print(f"Result saved to: {RESULTS_FILE}")


if __name__ == "__main__":
    main()
