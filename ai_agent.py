import argparse
import cpu_benchmark
import logging
import system_benchmarks
import os
import json
import re
import shutil
import sys
import traceback
try:
    import readline
except ImportError:
    readline = None
import time
import uuid
from datetime import datetime
from pathlib import Path
import openai
from openai import OpenAI
import agent as benchmark_engine
import laptop_comparison
import logger_config
import performance_analysis
import performance_scoring
import gpu_diagnostics
import scorecard_website
import windows_gpu_benchmark
from ram_diagnostics import detect_ram_info, show_ram_info


def _load_dotenv():
    """Load optional .env values from the project root without overriding exported env vars."""
    env_path = Path(__file__).resolve().parent / ".env"
    if not env_path.is_file():
        return
    try:
        for raw_line in env_path.read_text(encoding="utf-8").splitlines():
            line = raw_line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, value = line.split("=", 1)
            key = key.strip()
            value = value.strip().strip('"').strip("'")
            if key and value and key not in os.environ:
                os.environ[key] = value
    except OSError:
        pass


_load_dotenv()

LOG_DIR = logger_config.LOG_DIR
LOG_FILE = logger_config.LOG_FILE
logger = logger_config.get_logger(__name__)
_SESSION_START_TS = None


def _redact_secrets(text):
    """Mask API keys and Bearer tokens before writing any text to log files."""
    return logger_config.redact_secrets(text)


def log_event(level, message):
    """Log an operational message through the centralized benchmark_agent logger."""
    lvl = getattr(logging, str(level).upper(), logging.INFO) if "logging" in globals() else 20
    clean_msg = " ".join(str(message).splitlines()).strip()
    logger.log(lvl, clean_msg)


def _init_session_logging(mode="interactive"):
    """Start a traced session in logs/agent.log (operational logs only)."""
    global _SESSION_START_TS
    _SESSION_START_TS = time.time()
    sid, log_path = logger_config.start_new_session()
    base_url = getattr(client, "base_url", "unknown")
    peers = sorted(laptop_comparison.get_peer_registry().keys())
    logger.info(
        "Session started | sid=%s | mode=%s | model=%s | base_url=%s | pid=%s | cwd=%s | peers=%d",
        sid,
        mode,
        MODEL,
        base_url,
        os.getpid(),
        os.getcwd(),
        len(peers),
    )
    return log_path


def _close_session_logging():
    """Record session completion in logs/agent.log."""
    global _SESSION_START_TS
    if _SESSION_START_TS is not None:
        elapsed = round(time.time() - _SESSION_START_TS, 2)
        logger.info("Session ended | duration=%.2fs", elapsed)
        _SESSION_START_TS = None


def _create_ai_client():
    """Create a bounded-timeout OpenAI-compatible client without hanging indefinitely."""
    timeout_cfg = openai.Timeout(60.0, connect=30.0) if hasattr(openai, "Timeout") else 60.0
    company_key = os.getenv("COMPANY_AI_API_KEY") or os.getenv("QWEN_API_KEY")
    groq_key = os.getenv("GROQ_API_KEY")
    if company_key:
        return (
            OpenAI(
                api_key=company_key,
                base_url=os.getenv("COMPANY_AI_BASE_URL", "http://10.84.0.86:3000/api/v1"),
                timeout=timeout_cfg,
                max_retries=0,
            ),
            os.getenv("COMPANY_AI_MODEL", "qwen3.5:9b"),
        )
    if groq_key:
        return (
            OpenAI(
                api_key=groq_key,
                base_url="https://api.groq.com/openai/v1",
                timeout=timeout_cfg,
                max_retries=0,
            ),
            "qwen/qwen3.8-27b",
        )
    return (
        OpenAI(
            api_key="missing-key",
            base_url=os.getenv("COMPANY_AI_BASE_URL", "http://10.84.0.86:3000/api/v1"),
            timeout=timeout_cfg,
            max_retries=0,
        ),
        os.getenv("COMPANY_AI_MODEL", "qwen3.5:9b"),
    )


client, MODEL = _create_ai_client()


BENCHMARKS = {
    "memory latency": "1",
    "memory bandwidth": "2",
    "core-to-core communication": "3",
    "thread fairness": "4",
    "multiload latency": "5_ml",
    "loaded latency": "6_ld",
}
HISTORY_BENCHMARKS = set(BENCHMARKS) | {"cpu", "disk", "network", "system_monitor", "gpu_d3d"}


def normalize_history_benchmark(value):
    """Map natural-language benchmark names to internal history keys."""
    if not isinstance(value, str):
        return value
    value = value.strip().lower()
    aliases = {
        "cpu performance": "cpu",
        "cpu benchmark": "cpu",
        "cpu benchmarks": "cpu",
        "processor": "cpu",
        "disk i/o": "disk",
        "disk io": "disk",
        "disk benchmark": "disk",
        "network latency": "network",
        "network benchmark": "network",
        "memory latency benchmark": "memory latency",
        "memory bandwidth benchmark": "memory bandwidth",
        "multiload": "memory bandwidth",
        "multiload_latency": "multiload latency",
        "loaded_latency": "loaded latency",
        "pingpong": "core-to-core communication",
        "fairness": "thread fairness",
        "gpu": "gpu_d3d",
        "gpu compute": "gpu_d3d",
        "gpu benchmark": "gpu_d3d",
    }
    return aliases.get(value, value)


def _extract_requested_cores(text):
    """Extract optional core count (int or 'all') from a user request."""
    m = re.search(r"\b(\d+)\s*(?:cores?|cpus?|threads?)\b", text)
    if m:
        return int(m.group(1))
    if re.search(r"\b(?:all|max(?:imum)?|every|full)\s+(?:available\s+|wsl\s+|system\s+)?(?:cores?|cpus?)\b", text):
        return "all"
    return None


def _with_cores(action_dict, cores):
    if cores is not None:
        action_dict["cores"] = cores
    return action_dict


QUICK_SHORTCUTS = {
    "1": {"action": "run_full_suite"},
    "2": {"action": "run_multichase_suite"},
    "3": {"action": "generate_report"},
    "4": {"action": "performance_scorecard"},
    "5": {"action": "compare_laptops", "target": "all"},
    "6": {"action": "analyze_performance"},
    "7": {"action": "gpu_diagnostics"},
    "8": {"action": "system_info"},
    "9": {"action": "system_monitor"},
}


def _quick_menu_text():
    peers = sorted(laptop_comparison.get_peer_registry().keys())
    peers_line = ", ".join(peers) if peers else "none found in peer_reports/"
    return "\n".join([
        "Quick shortcuts (type a number, command, or ask naturally):",
        "  1  Run full benchmark suite + open HTML report",
        "  2  Run all 6 Google Multichase tests",
        "  3  Generate & open HTML report (benchmark_report.html)",
        "  4  Generate & open HTML scorecard (pc_usage_scorecard.html)",
        f"  5  Compare with peers ({peers_line})",
        "  6  Analyze saved performance & diagnostics",
        "  7  Run Windows Direct3D 11 GPU benchmark & capability check",
        "  8  Show host & WSL hardware specs",
        "  9  Live CPU / RAM / disk / network snapshot",
        "  help  Show this menu  |  exit  Quit",
    ])


def _detect_spec_focus(text):
    """Detect targeted hardware/OS spec questions so we only return what the user asked."""
    is_bench_or_monitor = any(
        term in text for term in (
            "latency", "bandwidth", "multichase", "multiload", "benchmark",
            "test", "speed test", "usage", "snapshot", "available", "free"
        )
    )
    if (
        ("ram" in text or ("memory" in text and not is_bench_or_monitor))
        and any(term in text for term in (
            "make", "brand", "manufacturer", "vendor", "model", "part",
            "speed", "mhz", "mt/s", "ddr", "slot", "stick", "module",
            "type", "detail", "spec", "info", "capacity", "size", "how much",
            "what", "which", "who", "give", "show", "tell", "check", "get"
        ))
    ):
        return "ram"
    if any(term in text for term in ("os version", "windows version", "ubuntu version", "operating system", "what os", "which os")):
        return "os"
    if any(term in text for term in ("kernel version", "linux kernel", "what kernel", "which kernel")):
        return "kernel"
    if (
        not is_bench_or_monitor
        and any(term in text for term in ("which cpu", "what cpu", "cpu model", "cpu name", "which processor", "what processor", "processor model", "cpu specs", "processor info"))
    ):
        return "cpu"
    if any(term in text for term in ("compiler", "gcc version")):
        return "compiler"
    return None


def local_action_for_request(user_input):
    """Handle clear commands locally so model latency or malformed JSON cannot block them."""
    text = re.sub(r"\b(?:cmpair|compair|comapre|compre|campare|compaire)\b", "compare", user_input.lower().strip())
    text = re.sub(r"\bonlymy\b", "only my", text)
    if text in QUICK_SHORTCUTS:
        return dict(QUICK_SHORTCUTS[text])
    cores = _extract_requested_cores(text)
    normalized = re.sub(r"[?!.,]+$", "", text).strip()
    if normalized in {"help", "menu", "commands", "?"}:
        return {"action": "chat", "response": _quick_menu_text()}
    if normalized in {"peers", "colleagues", "list peers", "peer list"}:
        peers = sorted(laptop_comparison.get_peer_registry().keys())
        return {
            "action": "chat",
            "response": (
                f"Registered peers in peer_reports/: {', '.join(peers)}. "
                "Say 'compare all' or 'compare with <name>'."
                if peers else "No peer reports found in peer_reports/."
            ),
        }
    if normalized in {"compare", "compare laptops", "compare peers"}:
        return {"action": "compare_laptops", "target": "all"}
    if normalized in {"report", "html report", "launch report"}:
        return {"action": "generate_report"}
    if normalized in {"score", "scorecard", "html scorecard"}:
        return {"action": "performance_scorecard"}
    if normalized in {
        "run test", "run the test", "run tests", "run the tests",
        "run benchmark", "run a benchmark", "test it", "benchmark", "start test",
    }:
        return {
            "action": "chat",
            "response": (
                "Which benchmark would you like to run? You can say 'run full benchmark' "
                "(all tests, ~4-6 min), 'run google multichase' (6 memory/core tests, ~2 min), "
                "or a specific test like 'run cpu benchmark', 'run disk benchmark', or 'run network benchmark'."
            ),
        }
    if any(term in text for term in (
        "full benchmark", "full suite", "all benchmarks", "all the benchmark",
        "all the benchmarks", "complete benchmark", "all benchmarking test",
        "all benchmarking tests", "run all benchmarking", "benchmark my pc",
        "benchmark my laptop", "test my laptop", "test my pc",
        "overall benchmark", "complete laptop", "run all benchmark", "run all tests",
        "all benchmark test", "all test"
    )):
        return _with_cores({"action": "run_full_suite"}, cores)
    if any(term in text for term in (
        "google multichase", "multichase suite", "multichase results",
        "run multichase", "all multichase"
    )):
        return _with_cores({"action": "run_multichase_suite"}, cores)
    if any(term in text for term in (
        "scorecard", "score card", "performance score", "pc score",
        "usage score", "rate my pc", "score my pc", "html scorecard"
    )) or ("score" in text and "html" in text):
        return {"action": "performance_scorecard"}
    if any(term in text for term in (
        "launch the report", "launch report", "open the report", "open report",
        "show the report", "html report", "generate report", "generate the report",
        "create report", "create the report", "benchmark report", "launch html", "open html",
        "give me report", "give me the report"
    )) or ("report" in text and any(w in text for w in ("launch", "open", "html", "generate", "create", "show", "view", "build", "give", "get", "make"))):
        return {"action": "generate_report"}
    if any(term in text for term in (
        "gpu detection", "detect gpu", "check gpu", "graphics card",
        "graphics capability", "gpu information", "gpu info", "windows gpu",
        "directx", "dxdiag"
    )) or ("gpu" in text and any(w in text for w in ("check", "detect", "info", "test", "benchmark", "status"))):
        return {"action": "gpu_diagnostics"}
    peer_keys = set(laptop_comparison.get_peer_registry().keys())
    peer_aliases = {"rajanandan": "rajnandan"}
    matched_peers = [
        name for name in sorted(peer_keys, key=len, reverse=True)
        if re.search(rf"\b{re.escape(name)}\b", text)
    ]
    for alias, canonical in peer_aliases.items():
        if alias in text and canonical in peer_keys and canonical not in matched_peers:
            matched_peers.append(canonical)
    local_history_hints = (
        "not all", "only my", "my local", "local laptop", "last two", "last 2",
        "latest two", "latest 2", "previous two", "previous 2", "past two", "past 2",
        "previous runs", "past runs", "history", "my own", "own results", "saved runs",
    )
    has_peer_terms = any(
        term in text for term in (
            "colleague", "colleagues", "peer", "peers", "other laptop", "others laptop",
            "compare both", "compare file", "compare files", "compare everyone",
            "performance report", "performance reports", "peer report", "peer reports",
        )
    )
    is_local_history_compare = (
        any(term in text for term in ("compare", "comparison"))
        and not matched_peers
        and not has_peer_terms
        and any(hint in text for hint in local_history_hints)
    )
    if is_local_history_compare:
        if any(term in text for term in ("cpu", "processor")):
            return {"action": "compare_history", "benchmark": "cpu"}
        if "disk" in text:
            return {"action": "compare_history", "benchmark": "disk"}
        if "multiload latency" in text:
            return {"action": "compare_history", "benchmark": "multiload latency"}
        if "loaded latency" in text:
            return {"action": "compare_history", "benchmark": "loaded latency"}
        if "memory latency" in text:
            return {"action": "compare_history", "benchmark": "memory latency"}
        if "memory bandwidth" in text:
            return {"action": "compare_history", "benchmark": "memory bandwidth"}
        if "core-to-core" in text or "core to core" in text:
            return {"action": "compare_history", "benchmark": "core-to-core communication"}
        if "fairness" in text:
            return {"action": "compare_history", "benchmark": "thread fairness"}
        if "network" in text:
            return {"action": "compare_history", "benchmark": "network"}
        if "gpu" in text:
            return {"action": "compare_history", "benchmark": "gpu_d3d"}
        return {"action": "compare_history", "benchmark": "all"}
    has_history_bench = any(
        term in text for term in (
            "cpu", "processor", "disk", "memory latency", "memory bandwidth",
            "multiload latency", "loaded latency", "core-to-core", "core to core",
            "fairness", "network", "history", "previous runs", "past runs"
        )
    )
    if (
        matched_peers
        or any(term in text for term in (
            "compare both", "compare all", "compare file", "compare files", "compare colleague",
            "compare with colleague", "colleague", "compare laptop", "compare laptops",
            "compare my laptop", "other laptop", "others laptop", "compare everyone",
            "performance report", "performance reports", "peer report", "peer reports"
        ))
        or ("compare" in text and any(w in text for w in ("report", "reports", "peer", "peers", "all")) and "not all" not in text and not has_history_bench)
    ) and (
        matched_peers
        or any(w in text for w in ("compare", "comparison", "vs", "versus", "colleague", "both", "all", "report", "reports"))
    ):
        target = matched_peers[0] if len(matched_peers) == 1 and "all" not in text else "all"
        return {"action": "compare_laptops", "target": target}
    if any(term in text for term in ("compare", "comparison")):
        if any(term in text for term in ("cpu", "processor")):
            return {"action": "compare_history", "benchmark": "cpu"}
        if "disk" in text:
            return {"action": "compare_history", "benchmark": "disk"}
        if "multiload latency" in text:
            return {"action": "compare_history", "benchmark": "multiload latency"}
        if "loaded latency" in text:
            return {"action": "compare_history", "benchmark": "loaded latency"}
        if "memory latency" in text:
            return {"action": "compare_history", "benchmark": "memory latency"}
        if "memory bandwidth" in text:
            return {"action": "compare_history", "benchmark": "memory bandwidth"}
        if "core-to-core" in text or "core to core" in text:
            return {"action": "compare_history", "benchmark": "core-to-core communication"}
        if "fairness" in text:
            return {"action": "compare_history", "benchmark": "thread fairness"}
        if "network" in text:
            return {"action": "compare_history", "benchmark": "network"}
        if "gpu" in text:
            return {"action": "compare_history", "benchmark": "gpu_d3d"}
        return {"action": "compare_history", "benchmark": "all"}
    if any(term in text for term in ("history", "previous runs", "past runs", "saved results")):
        return {"action": "show_history", "benchmark": "all", "limit": 5}
    if "disk" in text and any(term in text for term in ("benchmark", "test", "speed", "iops", "read/write", "fio")):
        return _with_cores({"action": "run_disk_benchmark"}, cores)
    if "cpu" in text and any(term in text for term in ("benchmark", "test", "sysbench", "run")):
        return _with_cores({"action": "run_cpu_benchmark"}, cores)
    if any(term in text for term in ("network", "ping")) and any(term in text for term in ("benchmark", "test", "latency", "packet loss")):
        return {"action": "run_network_benchmark"}
    if any(term in text for term in ("run", "test", "benchmark")):
        repeat_match = re.search(r"\b(\d+)\s*(?:times|runs|reps|repetitions)\b", text)
        repeat = max(1, min(10, int(repeat_match.group(1)))) if repeat_match else 1
        if "multiload latency" in text:
            return _with_cores({"action": "run_benchmark", "benchmark": "multiload latency", "repeat": repeat}, cores)
        if "loaded latency" in text:
            return _with_cores({"action": "run_benchmark", "benchmark": "loaded latency", "repeat": repeat}, cores)
        if "memory latency" in text:
            return _with_cores({"action": "run_benchmark", "benchmark": "memory latency", "repeat": repeat}, cores)
        if "memory bandwidth" in text:
            return _with_cores({"action": "run_benchmark", "benchmark": "memory bandwidth", "repeat": repeat}, cores)
        if "core-to-core" in text or "core to core" in text:
            return _with_cores({"action": "run_benchmark", "benchmark": "core-to-core communication", "repeat": repeat}, cores)
        if "thread fairness" in text or "fairness" in text:
            return _with_cores({"action": "run_benchmark", "benchmark": "thread fairness", "repeat": repeat}, cores)
    if any(term in text for term in (
        "analyse my overall", "analyze my overall", "overall computer performance",
        "analyse performance", "analyze performance", "analyse my computer",
        "analyze my computer", "diagnostics", "performance analysis",
        "slowing down", "slow pc", "bottleneck"
    )):
        return {"action": "analyze_performance"}
    if any(term in text for term in ("system resource", "resource usage", "current system usage", "system snapshot", "live usage")):
        return {"action": "system_monitor"}
    spec_focus = _detect_spec_focus(text)
    if spec_focus:
        return {"action": "system_info", "focus": spec_focus}
    if any(term in text for term in ("system info", "system information", "pc specs", "laptop specs", "hardware specs", "computer specifications")):
        return {"action": "system_info", "focus": "all"}
    return None

SYSTEM_PROMPT = """
You are an AI assistant for a local computer benchmarking agent.

Understand the user's request and return ONLY valid JSON.

For a benchmark request:
{
    "action": "run_benchmark",
    "benchmark": "memory latency",
    "repeat": 3
}

For a history request:
{
    "action": "show_history",
    "benchmark": "memory latency",
    "limit": 5
}

For all benchmark history:
{
    "action": "show_history",
    "benchmark": "all",
    "limit": 5
}

For a comparison request:
{
    "action": "compare_history",
    "benchmark": "memory latency"
}

For a system information request:
{
    "action": "system_info",
    "focus": "all"
}

For a normal question:
{
    "action": "chat",
    "response": "Your answer here"
}

For a report request:
{
    "action": "generate_report"
}

For a CPU benchmark request:
{
    "action": "run_cpu_benchmark"
}

For a disk benchmark request:
{
    "action": "run_disk_benchmark"
}

For a network latency request:
{
    "action": "run_network_benchmark"
}

For a live system monitoring request:
{
    "action": "system_monitor"
}

For a full benchmark suite request:
{
    "action": "run_full_suite"
}

For an overall performance analysis request:
{
    "action": "analyze_performance"
}

For a PC usage scorecard or HTML scorecard request:
{
    "action": "performance_scorecard"
}

For a GPU capability check request:
{
    "action": "gpu_diagnostics"
}

For a Google Multichase 6-test suite request:
{
    "action": "run_multichase_suite"
}

For comparing this laptop against saved colleague/peer performance reports:
{
    "action": "compare_laptops",
    "target": "all"
}

Use run_cpu_benchmark when the user explicitly asks to test CPU performance.
Use generate_report when the user asks to create, generate, open, or launch a benchmark report.
Use performance_scorecard when the user asks for a PC usage scorecard or HTML scorecard.
Use gpu_diagnostics when the user asks to detect or check GPU/graphics capabilities.
Use run_multichase_suite when the user asks to run all Google Multichase tests.
Use run_disk_benchmark for disk speed, read/write, IOPS or storage testing.
Use run_network_benchmark for network latency or packet loss testing. It does not measure internet bandwidth.
Use system_monitor for current CPU load, memory, swap, root filesystem and network counters.
Use run_full_suite only when the user asks for a complete/full benchmark.
Use analyze_performance to review saved benchmark results and identify evidence-based observations.
Supported benchmarks:
- memory latency
- multiload latency
- memory bandwidth
- loaded latency
- core-to-core communication
- thread fairness
- CPU performance
- disk I/O
- network latency

Rules:
1. Run a benchmark only when explicitly requested.
2. Default repetitions to 1.
3. Repetitions must be between 1 and 10.
4. Never invent benchmark results.
5. Never return shell commands or Python code.
6. Return JSON only.
7. For history requests, default limit to 5.
8. History limit must be between 1 and 20.
9. Use benchmark="all" for all benchmark history.
10. Use compare_history (with "benchmark": "all" or one benchmark name) when comparing past local runs on this PC. Use compare_laptops (target="all" or peer name) when comparing saved peer/colleague reports.
11. Use system_info when the user asks about their computer specifications.
12. Use ram_diagnostics when the user asks about installed RAM,
memory make, manufacturer, brand, model, part number,
hardware specifications or datasheet.

Understand the user's intent regardless of how the question
is phrased.

Return {"action": "ram_diagnostics"} for these requests.
Never invent RAM hardware information.
13. If a benchmark request is ambiguous (e.g., 'run the test' without specifying full suite or which component), return action="chat" asking one short clarifying question instead of launching run_full_suite.
14. Optional "cores" field (integer 1..N or "all"; omit for default 4 cores) may be included on run_full_suite, run_multichase_suite, run_cpu_benchmark, run_disk_benchmark, or run_benchmark when the user specifies a core count (e.g. "on 6 cores", "using 10 cores", "on all cores").
=======
11. Use system_info (with "focus": "ram" | "cpu" | "os" | "kernel" | "compiler" | "all") when the user asks about computer specifications. Set "focus" to the specific component asked about (e.g. "ram" for RAM make/brand/speed/modules), or "all" for full system specs.
12. If a benchmark request is ambiguous (e.g., 'run the test' without specifying full suite or which component), return action="chat" asking one short clarifying question instead of launching run_full_suite.
13. Optional "cores" field (integer 1..N or "all"; omit for default 4 cores) may be included on run_full_suite, run_multichase_suite, run_cpu_benchmark, run_disk_benchmark, or run_benchmark when the user specifies a core count (e.g. "on 6 cores", "using 10 cores", "on all cores").
"""


def _extra_model_kwargs():
    if "qwen3.5" in MODEL.lower():
        return {"extra_body": {"chat_template_kwargs": {"enable_thinking": False}}}
    return {}


def _strip_thinking_and_fences(content):
    text = (content or "").strip()
    text = re.sub(r"<think>.*?</think>", "", text, flags=re.DOTALL).strip()
    if text.startswith("```"):
        text = re.sub(r"^```(?:json)?\s*|\s*```$", "", text, flags=re.DOTALL).strip()
    return text


CHAT_HISTORY = []


def ask_ai(user_input):
    messages = [{"role": "system", "content": SYSTEM_PROMPT}]
    messages.extend(CHAT_HISTORY[-12:])
    messages.append({"role": "user", "content": user_input})

    t0 = time.time()
    logger.debug("Sending intent classification request | model=%s | input_chars=%d", MODEL, len(user_input))
    try:
        response = client.chat.completions.create(
            model=MODEL,
            messages=messages,
            temperature=0,
            **_extra_model_kwargs(),
        )
        usage = getattr(response, "usage", None)
        finish = getattr(response.choices[0], "finish_reason", None) if getattr(response, "choices", None) else None
        logger.info(
            "AI intent classification succeeded | model=%s | elapsed=%.2fs | finish_reason=%s | prompt_tokens=%s | completion_tokens=%s",
            MODEL,
            time.time() - t0,
            finish,
            getattr(usage, "prompt_tokens", None),
            getattr(usage, "completion_tokens", None),
        )
    except Exception as exc:
        logger.error("AI intent classification failed | model=%s | elapsed=%.2fs | error=%s: %s", MODEL, time.time() - t0, type(exc).__name__, exc)
        raise RuntimeError(
            f"AI service is unreachable or timed out ({type(exc).__name__}). "
            "You can still run local commands directly: 'run full benchmark', "
            "'run google multichase', 'launch the report', 'give me scorecard in html format', "
            "'gpu diagnostics', 'analyze performance', or 'system info'."
        ) from exc

    cleaned = _strip_thinking_and_fences(response.choices[0].message.content)
    try:
        parsed = json.loads(cleaned)
    except json.JSONDecodeError:
        match = re.search(r"\{.*\}", cleaned, flags=re.DOTALL)
        if match:
            try:
                parsed = json.loads(match.group(0))
            except json.JSONDecodeError:
                parsed = {"action": "chat", "response": cleaned}
        else:
            parsed = {"action": "chat", "response": cleaned}

    CHAT_HISTORY.append({"role": "user", "content": user_input})
    CHAT_HISTORY.append({"role": "assistant", "content": json.dumps(parsed)})
    return parsed


def validate_action(data):

    if not isinstance(data, dict):
        raise ValueError("Invalid AI response.")

    action = data.get("action")
    if action == "compare_laptops":
        target = str(data.get("target", "all")).strip().lower()
        if target == "rajanandan":
            target = "rajnandan"
        valid_targets = {"all"} | set(laptop_comparison.get_peer_registry().keys())
        if target not in valid_targets:
            target = "all"
        return {"action": "compare_laptops", "target": target}
    def _validated_cores(value):
        if value is None:
            return None
        if isinstance(value, str) and value.strip().lower() in {"all", "max", "full"}:
            return "all"
        if isinstance(value, bool) or not isinstance(value, int) or value < 1:
            raise ValueError("Invalid core count.")
        return value

    if action in {
        "run_cpu_benchmark", "run_disk_benchmark",
        "run_network_benchmark", "system_monitor",
        "run_full_suite", "run_multichase_suite",
        "analyze_performance", "performance_scorecard", "gpu_diagnostics"
    }:
        out = {"action": action}
        cores_val = _validated_cores(data.get("cores"))
        if cores_val is not None and action in {"run_cpu_benchmark", "run_disk_benchmark", "run_full_suite", "run_multichase_suite"}:
            out["cores"] = cores_val
        return out
    if action == "generate_report":
        return {"action": "generate_report"}
    if action == "chat":
        if not isinstance(data.get("response"), str):
            raise ValueError("Invalid chat response.")
        return data
    
    if action == "system_info":
        return {"action": "system_info"}
    if action == "ram_diagnostics":
        return {"action": "ram_diagnostics"}
        focus = str(data.get("focus") or "all").strip().lower()
        if focus not in {"all", "ram", "cpu", "os", "kernel", "compiler"}:
            focus = "all"
        return {"action": "system_info", "focus": focus}

    if action == "ram_diagnostics":
        return {"action": "ram_diagnostics"}

    if action == "show_history":

        benchmark = normalize_history_benchmark(data.get("benchmark", "all"))
        limit = data.get("limit", 5)

        if benchmark != "all" and benchmark not in HISTORY_BENCHMARKS:
            raise ValueError("Unsupported benchmark.")

        if isinstance(limit, bool) or not isinstance(limit, int):
            raise ValueError("Invalid history limit.")

        if not 1 <= limit <= 20:
            raise ValueError("History limit must be between 1 and 20.")

        return {
            "action": "show_history",
            "benchmark": benchmark,
            "limit": limit
        }

    if action == "compare_history":

        raw_bench = str(data.get("benchmark") or "").strip().lower()
        if raw_bench in {"report", "reports", "performance report", "performance reports", "laptop", "laptops", "peer", "peers", "colleague", "colleagues"}:
            return {"action": "compare_laptops", "target": "all"}
        if raw_bench in set(laptop_comparison.get_peer_registry().keys()):
            return {"action": "compare_laptops", "target": raw_bench}
        if raw_bench == "all":
            return {"action": "compare_history", "benchmark": "all"}

        benchmark = normalize_history_benchmark(data.get("benchmark"))

        if benchmark not in HISTORY_BENCHMARKS:
            raise ValueError("Unsupported benchmark.")

        return {
            "action": "compare_history",
            "benchmark": benchmark
        }

    if action != "run_benchmark":
        raise ValueError("Unsupported action.")

    benchmark = data.get("benchmark")

    if benchmark not in BENCHMARKS:
        raise ValueError("Unsupported benchmark.")

    repeat = data.get("repeat")

    if isinstance(repeat, bool) or not isinstance(repeat, int):
        raise ValueError("Invalid repetition count.")

    if not 1 <= repeat <= 10:
        raise ValueError("Repetitions must be between 1 and 10.")

    cores_val = _validated_cores(data.get("cores"))
    out = {"action": "run_benchmark", "benchmark": benchmark, "repeat": repeat}
    if cores_val is not None:
        out["cores"] = cores_val
    return out


def execute_benchmark(benchmark, repeat, cores=None):

    choice = BENCHMARKS[benchmark]
    batch_id = str(uuid.uuid4())[:8]
    resolved_cores, core_notice = benchmark_engine.resolve_benchmark_cores(cores)

    print("\n======================================")
    print("       BENCHMARK EXECUTION")
    print("======================================")
    print("Benchmark:", benchmark)
    print("Repetitions:", repeat)
    print("Cores:", resolved_cores)
    if core_notice:
        print("Note:", core_notice)
    print("Batch ID:", batch_id)

    records = []

    for number in range(1, repeat + 1):

        print(f"\nRun {number} of {repeat}")

        record = benchmark_engine.run_benchmark(
            choice,
            batch_id=batch_id,
            repetition=number,
            cores=resolved_cores,
        )

        if record is not None:
            records.append(record)

    successful = [
        record for record in records
        if record.get("status") == "success"
    ]

    result_summary = {
        "benchmark": benchmark,
        "batch_id": batch_id,
        "requested_repetitions": repeat,
        "successful_runs": len(successful),
        "runs": [
            {
                "status": record.get("status"),
                "duration_seconds": record.get("duration_seconds"),
                "metrics": record.get("metrics", {})
            }
            for record in records
        ]
    }

    if repeat >= 2:
        benchmark_engine.show_repeatability(batch_id)

    return result_summary


def get_timestamp(record):

    value = record.get("timestamp", "")

    try:
        return datetime.fromisoformat(
            value.replace("Z", "+00:00")
        ).timestamp()
    except (ValueError, TypeError):
        return 0


def get_history(benchmark, limit):

    records = benchmark_engine.get_all_records()

    if benchmark != "all":

        if benchmark in {"cpu", "disk", "network", "system_monitor"}:
            records = [
                record for record in records
                if record.get("benchmark") == benchmark
            ]

        else:
            choice = BENCHMARKS[benchmark]
            executable = benchmark_engine.PROGRAMS[choice][1]

            records = [
                record for record in records
                if record.get("benchmark") in {choice, executable}
                or record.get("benchmark_name", "").lower() == benchmark
            ]

    records.sort(key=get_timestamp, reverse=True)

    selected_records = records[:limit]

    history = []

    for record in selected_records:

        history.append({
            "timestamp": record.get("timestamp"),
            "benchmark": record.get("benchmark_name"),
            "status": record.get("status"),
            "duration_seconds": record.get("duration_seconds"),
            "metrics": record.get("metrics", {}),
            "batch_id": record.get("batch_id"),
            "repetition": record.get("repetition")
        })

    return {
        "requested_benchmark": benchmark,
        "total_matching_records": len(records),
        "records_shown": len(history),
        "history": history
    }


def extract_numeric_metrics(metrics, prefix=""):

    values = {}

    if not isinstance(metrics, dict):
        return values

    for key, value in metrics.items():

        metric_name = f"{prefix}.{key}" if prefix else key

        if isinstance(value, dict):
            values.update(
                extract_numeric_metrics(value, metric_name)
            )

        elif (
            isinstance(value, (int, float))
            and not isinstance(value, bool)
        ):
            values[metric_name] = value

    return values


def _record_config_signature(record):
    """Build a normalized configuration signature so only equivalent runs are compared."""
    cfg = record.get("config")
    if isinstance(cfg, dict) and cfg:
        return json.dumps(cfg, sort_keys=True)
    cmd = record.get("command")
    if isinstance(cmd, list) and cmd:
        normalized = [os.path.basename(str(cmd[0]))] + [str(arg) for arg in cmd[1:]]
        return json.dumps(normalized)
    if isinstance(cmd, str) and cmd.strip():
        return cmd.strip()
    return str(record.get("benchmark") or "")


def _compare_single_benchmark_history(benchmark, records=None):
    records = records if records is not None else benchmark_engine.get_all_records()

    if benchmark in {"cpu", "disk", "network", "system_monitor", "gpu_d3d"}:
        matching_records = [
            record for record in records
            if record.get("benchmark") == benchmark
            and record.get("status") == "success"
        ]

    else:
        choice = BENCHMARKS[benchmark]
        executable = benchmark_engine.PROGRAMS[choice][1]

        matching_records = [
            record for record in records
            if (
                record.get("benchmark") in {choice, executable}
                or record.get("benchmark_name", "").lower() == benchmark
            )
            and record.get("status") == "success"
        ]

    matching_records.sort(key=get_timestamp, reverse=True)

    if len(matching_records) < 2:
        return {
            "benchmark": benchmark,
            "message": "At least two successful runs are required.",
            "successful_runs_found": len(matching_records)
        }

    latest = matching_records[0]
    latest_sig = _record_config_signature(latest)
    previous = next(
        (rec for rec in matching_records[1:] if _record_config_signature(rec) == latest_sig),
        None,
    )
    equivalent_configs = previous is not None
    if previous is None:
        previous = matching_records[1]

    latest_metrics = extract_numeric_metrics(
        latest.get("metrics", {})
    )

    previous_metrics = extract_numeric_metrics(
        previous.get("metrics", {})
    )

    comparisons = {}

    for metric_name in latest_metrics:

        if metric_name not in previous_metrics:
            continue

        old_value = previous_metrics[metric_name]
        new_value = latest_metrics[metric_name]

        difference = new_value - old_value

        percentage_change = None

        if equivalent_configs and old_value != 0:
            percentage_change = (difference / old_value) * 100

        comparisons[metric_name] = {
            "previous_value": old_value,
            "latest_value": new_value,
            "difference": round(difference, 6) if equivalent_configs else None,
            "percentage_change": (
                round(percentage_change, 2)
                if percentage_change is not None
                else None
            )
        }

    result = {
        "benchmark": benchmark,
        "equivalent_configurations": equivalent_configs,
        "comparison_basis": (
            "Two most recent successful runs with equivalent flags/configuration"
            if equivalent_configs
            else "Last two runs used different flags/core caps (percentages suppressed)"
        ),
        "previous_run": {
            "timestamp": previous.get("timestamp"),
            "duration_seconds": previous.get("duration_seconds"),
            "batch_id": previous.get("batch_id"),
            "repetition": previous.get("repetition"),
            "configuration": previous.get("config") or previous.get("command"),
        },
        "latest_run": {
            "timestamp": latest.get("timestamp"),
            "duration_seconds": latest.get("duration_seconds"),
            "batch_id": latest.get("batch_id"),
            "repetition": latest.get("repetition"),
            "configuration": latest.get("config") or latest.get("command"),
        },
        "comparisons": comparisons,
    }
    if not equivalent_configs:
        result["note"] = "Configs/cores differ between the latest two runs; delta suppressed."
    return result


def compare_history(benchmark):
    records = benchmark_engine.get_all_records()
    if benchmark == "all":
        categories = [
            "cpu",
            "memory latency",
            "multiload latency",
            "memory bandwidth",
            "loaded latency",
            "core-to-core communication",
            "thread fairness",
            "disk",
            "network",
            "gpu_d3d",
        ]
        items = []
        for cat in categories:
            res = _compare_single_benchmark_history(cat, records=records)
            if "comparisons" in res:
                items.append(res)
        if not items:
            return {
                "benchmark": "all",
                "message": "No local benchmark category has at least two successful runs yet.",
            }
        return {
            "benchmark": "all",
            "comparison_basis": "Latest two successful runs per local benchmark category",
            "items": items,
        }
    return _compare_single_benchmark_history(benchmark, records=records)


def _format_local_history_comparison(comparison):
    """Render a clean terminal summary comparing the user's last two local runs."""
    def _pick_headline(bench, comps):
        preferred = {
            "cpu": ("single_thread.events_per_second", "multi_thread.events_per_second"),
            "memory latency": ("latency_ns",),
            "multiload latency": ("latency_ns",),
            "memory bandwidth": ("average_bandwidth_mibs",),
            "loaded latency": ("latency_ns", "average_bandwidth_mibs"),
            "core-to-core communication": ("mean_ns",),
            "thread fairness": ("unrelaxed.average_latency_ns", "relaxed.average_latency_ns"),
            "disk": ("sequential_read.bandwidth_bytes_per_second", "sequential_write.bandwidth_bytes_per_second"),
            "network": ("average_ms",),
            "gpu_d3d": ("compute_gflops", "buffer_readback_mibs"),
        }.get(bench, ())
        keys = [k for k in preferred if k in comps] or list(comps.keys())[:2]
        return keys

    items = comparison.get("items") if comparison.get("benchmark") == "all" else ([comparison] if "comparisons" in comparison else [])
    if not items:
        return comparison.get("message", "Unable to compare local runs.")

    lines = [
        "=" * 105,
        "LOCAL BENCHMARK HISTORY COMPARISON (LAST TWO SAVED RUNS PER TEST)",
        "=" * 105,
        f"{'BENCHMARK / METRIC':<38} {'PREVIOUS RUN':<20} {'LATEST RUN':<20} {'DELTA'}",
        "-" * 105,
    ]
    for item in items:
        bench = item["benchmark"]
        eq = item.get("equivalent_configurations", True)
        prev_ts = str((item.get("previous_run") or {}).get("timestamp") or "")[:19]
        lat_ts = str((item.get("latest_run") or {}).get("timestamp") or "")[:19]
        prev_cfg = (item.get("previous_run") or {}).get("configuration") or {}
        lat_cfg = (item.get("latest_run") or {}).get("configuration") or {}
        prev_c = prev_cfg.get("benchmark_cores") if isinstance(prev_cfg, dict) else None
        lat_c = lat_cfg.get("benchmark_cores") if isinstance(lat_cfg, dict) else None
        core_note = f" [{prev_c}c -> {lat_c}c]" if prev_c or lat_c else ""
        comps = item.get("comparisons") or {}
        for metric_key in _pick_headline(bench, comps):
            c = comps[metric_key]
            label = f"{bench}: {metric_key}"[:37]
            if not eq or c.get("percentage_change") is None:
                delta_str = "Config/cores differ" if not eq else "N/A"
            else:
                delta_str = f"{c['percentage_change']:+.2f}%"
            lines.append(
                f"{label:<38} {str(c['previous_value']):<20} {str(c['latest_value']):<20} {delta_str}{core_note}"
            )
            core_note = ""
        lines.append(f"  timestamps: prev={prev_ts} | latest={lat_ts}")
    lines.append("=" * 105)
    return "\n".join(lines)


def compact_for_ai(value, depth=0):
    """Remove bulky logs and cap nested data before sending it to the model."""
    if depth > 4:
        return "[nested detail omitted]"
    if isinstance(value, dict):
        cleaned = {}
        for key, item in list(value.items())[:24]:
            key_text = str(key).lower()
            if key_text in {"stdout", "stderr", "raw_output", "round_details", "command"}:
                continue
            cleaned[str(key)] = compact_for_ai(item, depth + 1)
        return cleaned
    if isinstance(value, list):
        return [compact_for_ai(item, depth + 1) for item in value[:4]]
    if isinstance(value, str):
        return value[:180] + ("…" if len(value) > 180 else "")
    if isinstance(value, (int, float, bool)) or value is None:
        return value
    return str(value)[:180]


def explain_with_ai(system_message, user_message):
    """Use a bounded response; fall back gracefully if the model is rate-limited or offline."""
    t0 = time.time()
    logger.debug("Sending AI explanation request | model=%s | payload_chars=%d", MODEL, len(user_message[:9000]))
    try:
        response = client.chat.completions.create(
            model=MODEL,
            messages=[
                {"role": "system", "content": system_message},
                {"role": "user", "content": user_message[:9000]}
            ],
            temperature=0.2,
            max_tokens=900,
            **_extra_model_kwargs(),
        )
        usage = getattr(response, "usage", None)
        finish = getattr(response.choices[0], "finish_reason", None) if getattr(response, "choices", None) else None
        logger.info(
            "AI explanation generated | model=%s | elapsed=%.2fs | finish_reason=%s | prompt_tokens=%s | completion_tokens=%s",
            MODEL,
            time.time() - t0,
            finish,
            getattr(usage, "prompt_tokens", None),
            getattr(usage, "completion_tokens", None),
        )
        return _strip_thinking_and_fences(response.choices[0].message.content)
    except Exception as exc:
        logger.warning("AI explanation unavailable | model=%s | elapsed=%.2fs | error=%s: %s", MODEL, time.time() - t0, type(exc).__name__, exc)
        message = str(exc)
        if "413" in message or "tokens per minute" in message.lower():
            return ("The benchmark completed, but the AI explanation was deferred "
                    "because the model's input-token-per-minute limit was reached. "
                    "Your measured results remain saved. Wait about one minute and "
                    "ask for the analysis again.")
        return ("The benchmark data is available, but the AI explanation service "
                f"could not respond ({type(exc).__name__}). Your saved results were not lost.")


def explain_results(user_request, results):
    compact = compact_for_ai(results)
    return explain_with_ai(
        """You are a computer benchmarking analyst. Explain only supplied measurements.
        Never invent results. Mention failed runs. Distinguish WSL measurements from
        native laptop hardware measurements. Use simple language and concise bullets.""",
        "Request: " + user_request + "\nMeasured results (logs removed):\n" +
        json.dumps(compact, separators=(",", ":"))
    )

def explain_history(user_request, history):

    if history["records_shown"] == 0:
        return "No matching benchmark history was found."

    return explain_with_ai(
        """
        You are a computer benchmarking history analyst.
        Use only the supplied records.
        Never invent results.
        Identify successful and failed runs.
        Explain measurements in simple language.
        """,
        "User request: " + user_request +
        "\n\nActual saved benchmark history:\n" +
        json.dumps(compact_for_ai(history), separators=(",", ":"))
    )


def explain_comparison(user_request, comparison):

    if "comparisons" not in comparison and "items" not in comparison:
        return comparison.get("message", "Unable to compare runs.")

    return explain_with_ai(
        """
        You are a computer benchmarking comparison analyst.
        Use only the supplied measurements.
        Explain previous and latest values.
        Explain percentage changes accurately.
        Lower latency is generally better.
        Higher bandwidth is generally better.
        Do not assume higher or lower is always better for other metrics.
        Do not claim a change proves overall computer improvement.
        Use simple language.
        """,
        "User request: " + user_request +
        "\n\nPython-calculated comparison:\n" +
        json.dumps(compact_for_ai(comparison), separators=(",", ":"))
    )


def _focused_system_info_subset(system_info, focus):
    """Extract only the fields relevant to a targeted specification question."""
    info = system_info or {}
    if focus == "ram":
        return {
            "ram_make": info.get("ram_make"),
            "ram_type": info.get("ram_type"),
            "ram_speed_mts": info.get("ram_speed_mts"),
            "ram_part_numbers": info.get("ram_part_numbers"),
            "ram_details": benchmark_engine.format_ram_details(info),
            "windows_ram_gb": info.get("windows_ram_gb"),
            "wsl_ram_gb": info.get("memory_gb"),
            "ram_modules": info.get("ram_modules"),
            "wsl": info.get("wsl"),
        }
    if focus == "os":
        return {
            "os_version": benchmark_engine.format_os_version(info),
            "linux_distro": info.get("os_version"),
            "windows_os": info.get("windows_os"),
            "windows_os_version": info.get("windows_os_version"),
            "operating_system": info.get("operating_system"),
            "wsl": info.get("wsl"),
        }
    if focus == "kernel":
        return {
            "kernel": info.get("kernel"),
            "kernel_version": benchmark_engine.format_kernel_version(info),
            "architecture": info.get("architecture"),
            "wsl": info.get("wsl"),
        }
    if focus == "cpu":
        return {
            "cpu": info.get("cpu"),
            "architecture": info.get("architecture"),
            "physical_cores": info.get("physical_cores"),
            "host_threads": info.get("host_threads"),
            "logical_cpus": info.get("logical_cpus"),
            "benchmark_cores": info.get("benchmark_cores"),
            "pinned_cpus": info.get("pinned_cpus"),
            "wsl": info.get("wsl"),
        }
    if focus == "compiler":
        return {"compiler": info.get("compiler")}
    return info


def explain_system_info(user_request, system_info, focus="all"):

    payload = system_info if focus == "all" else _focused_system_info_subset(system_info, focus)
    focus_rule = (
        f"7. The user specifically asked about '{focus}'. Answer ONLY what they asked about in 1-3 concise sentences or bullets; do NOT list unrelated specifications."
        if focus != "all"
        else ""
    )

    return explain_with_ai(
        f"""
        You are a computer hardware and system information assistant.

        Explain the actual system information supplied by Python.

        Rules:
        1. Use only the supplied system information.
        2. Never invent missing specifications.
        3. Explain technical terms in beginner-friendly language.
        4. Clearly mention that this information was detected inside WSL
           if the wsl field is true.
        5. Do not confuse logical CPUs with physical CPU cores.
        6. Do not describe WSL-visible memory as the laptop's total
           physical RAM.
        {focus_rule}
        """,
        "User request: " + user_request +
        "\n\nActual detected system information:\n" +
        json.dumps(compact_for_ai(payload), separators=(",", ":"))
    )



def analyze_saved_performance(user_request):
    records = benchmark_engine.get_all_records()
    records = sorted(records, key=get_timestamp, reverse=True)
    if not records:
        return "No saved benchmark records are available yet. Run benchmarks first."

    # Keep the latest successful record per benchmark category, plus recent failures.
    latest_by_category = {}
    recent_failures = []
    for record in records:
        category = record.get("benchmark_name") or record.get("benchmark") or "unknown"
        if record.get("status") == "success" and category not in latest_by_category:
            latest_by_category[category] = {
                "timestamp": record.get("timestamp"),
                "benchmark": category,
                "status": "success",
                "metrics": compact_for_ai(record.get("metrics", {}))
            }
        elif record.get("status") != "success" and len(recent_failures) < 3:
            recent_failures.append({
                "benchmark": category,
                "status": record.get("status"),
                "error": str(record.get("error") or "")[:120]
            })

    overview = {
        "environment": "WSL2/Linux benchmark results; not a direct native Windows hardware test",
        "latest_successful_result_per_category": list(latest_by_category.values())[:10],
        "recent_failures": recent_failures,
        "categories_with_successful_results": list(latest_by_category.keys())[:10]
    }
    return explain_with_ai(
        """You are a careful PC performance analyst. Analyse only supplied measurements.
        Separate facts from possible explanations. Do not invent a numeric overall score,
        hardware specification, temperature, or bottleneck. Identify coverage gaps.
        Explain that WSL2 results can differ from native Windows performance. Keep it
        concise and beginner-friendly, maximum 8 bullets.""",
        "User request: " + user_request + "\nCompact performance overview:\n" +
        json.dumps(overview, separators=(",", ":"))
    )

def _format_multichase_row(key, record):
    if not record:
        return "Not run", "NOT RUN"
    status = str(record.get("status", "unknown")).upper()
    m = record.get("metrics", {}) or {}
    if status != "SUCCESS":
        return str(record.get("error") or status)[:44], status
    if key in {"multichase", "multiload_latency"}:
        val = m.get("latency_ns")
        return (f"{val:.3f} ns" if val is not None else "No metric"), status
    if key == "multiload":
        val = m.get("average_bandwidth_mibs")
        return (f"{val:.2f} MiB/s" if val is not None else "No metric"), status
    if key == "loaded_latency":
        lat = m.get("latency_ns")
        bw = m.get("average_bandwidth_mibs")
        if lat is not None and bw is not None:
            return f"{lat:.3f} ns latency | {bw:.2f} MiB/s load", status
        return "No metric", status
    if key == "fairness":
        unrel = (m.get("unrelaxed") or {}).get("average_latency_ns")
        rel = (m.get("relaxed") or {}).get("average_latency_ns")
        if unrel is not None and rel is not None:
            return f"Unrelaxed {unrel:.3f} ns | Relaxed {rel:.3f} ns", status
        return "No metric", status
    if key == "pingpong":
        avg = m.get("mean_ns")
        mn = m.get("minimum_ns")
        mx = m.get("maximum_ns")
        if avg is not None and mn is not None and mx is not None:
            return f"Avg {avg:.3f} ns (min {mn:.3f}, max {mx:.3f})", status
        return "No metric", status
    return "Completed", status


def add_ram_details(system_info):
    ram_info = detect_ram_info()
    modules = ram_info.get("modules", [])

    system_info["ram_make"] = ", ".join(dict.fromkeys(
        m.get("manufacturer") or "Unknown"
        for m in modules
    )) or "Unknown"

    system_info["ram_datasheet_url"] = ", ".join(dict.fromkeys(
        m["datasheet_search_url"]
        for m in modules
        if m.get("datasheet_search_url")
    )) or "Not Available"

    return system_info


def format_multichase_results_table(system_info, records):
    """Render the 6-test Google Multichase summary table with Windows/WSL system details."""
    by_key = {}
    for rec in records:
        key = rec.get("benchmark")
        if key in {"multichase", "multiload_latency", "multiload", "loaded_latency", "fairness", "pingpong"}:
            by_key[key] = rec

    model_host = " ".join(
        part for part in [system_info.get("manufacturer"), system_info.get("model")] if part
    ) or "Unknown"
    hostname = system_info.get("hostname")
    if hostname:
        model_host = f"{model_host} ({hostname})"

    cores = system_info.get("physical_cores")
    threads = system_info.get("host_threads") or system_info.get("logical_cpus")
    cores_threads = f"{cores} / {threads}" if cores and threads else str(threads or "Unknown")
    bench_cores = system_info.get("benchmark_cores") or benchmark_engine.benchmark_core_limit(system_info.get("logical_cpus"))
    pin_mask = system_info.get("pinned_cpus")
    cap_label = f"{bench_cores} cores (pinned CPUs {pin_mask})" if pin_mask else f"{bench_cores} cores"
    win_ram = f"{system_info['windows_ram_gb']:.2f} GB" if system_info.get("windows_ram_gb") is not None else "Not available"
    wsl_ram = f"{system_info['memory_gb']:.2f} GB" if system_info.get("memory_gb") is not None else "Not available"
    compiler = system_info.get("compiler") or "Not detected"
    os_version = benchmark_engine.format_os_version(system_info)
    kernel_version = benchmark_engine.format_kernel_version(system_info)
    ram_hardware = benchmark_engine.format_ram_details(system_info)

    lines = [
        "=" * 80,
        "             AI BENCHMARKING AGENT",
        "             GOOGLE MULTICHASE RESULTS",
        "=" * 80,
        "",
        "SYSTEM",
        "-" * 80,
        f"Model / Host   : {model_host}",
        f"Processor      : {system_info.get('cpu') or 'Unknown'}",
        f"OS Version     : {os_version}",
        f"Kernel Version : {kernel_version}",
        f"Compiler       : {compiler}",
        f"Win / WSL RAM  : {win_ram} / {wsl_ram}",
        f"RAM Make       : {system_info.get('ram_make', 'Unknown')}",
        f"RAM Datasheet  : {system_info.get('ram_datasheet_url', 'Not Available')}",
        f"RAM Hardware   : {ram_hardware}",
        f"Cores / Threads: {cores_threads} (Host) | Test Cap: {cap_label}",
        "",
        "BENCHMARK RESULTS",
        "-" * 80,
        f"{'BENCHMARK':<25} {'RESULT':<45} {'STATUS'}",
        "-" * 80,
    ]
    order = [
        ("memory_latency", "multichase"),
        ("multiload_latency", "multiload_latency"),
        ("memory_bandwidth", "multiload"),
        ("loaded_latency", "loaded_latency"),
        ("fairness", "fairness"),
        ("pingpong", "pingpong"),
    ]
    ok_count = 0
    fail_count = 0
    for display_name, key in order:
        rec = by_key.get(key)
        res_text, status = _format_multichase_row(key, rec)
        if status == "SUCCESS":
            ok_count += 1
        elif rec is not None:
            fail_count += 1
        lines.append(f"{display_name:<25} {res_text:<45} {status}")
    lines.extend([
        "-" * 80,
        f"Successful tests: {ok_count} / {len(order)}",
        f"Failed tests    : {fail_count}",
    ])
    return "\n".join(lines)


def _verify_freshness(file_path, run_start):
    """Verify an output file exists and was modified after run_start."""
    if not file_path:
        return False, "Not generated"
    p = os.fspath(file_path)
    if not os.path.isfile(p):
        return False, f"Missing ({p})"
    mtime = os.path.getmtime(p)
    if mtime > run_start:
        return True, f"Refreshed ({p})"
    return False, f"Stale - not updated in this run ({p})"


def _print_suite_completion_summary(title, results, run_start, scorecard, report_path, scorecard_path, peer_export_path=None, run_file=None):
    completed = sum(1 for r in results if r.get("status") in {"success", "detected_not_benchmarked"})
    failed = sum(1 for r in results if r.get("status") in {"failed", "timeout"})
    skipped = sum(1 for r in results if r.get("status") in {"unavailable", "skipped"})
    elapsed = round(time.time() - run_start, 2)
    run_status = "PARTIAL" if failed > 0 or skipped > 0 else "COMPLETE"

    report_ok, report_msg = _verify_freshness(report_path, run_start)
    sc_ok, sc_msg = _verify_freshness(scorecard_path, run_start)
    scores = (scorecard or {}).get("scores", {})
    gpu = (scorecard or {}).get("gpu") or {}

    print("\n" + "=" * 80)
    print(f"{title} SUMMARY ({run_status})")
    print("=" * 80)
    print(f"Tasks         : {completed} completed, {failed} failed, {skipped} skipped | Total runtime: {elapsed:.2f}s")
    if run_file:
        print(f"Run JSON      : {run_file}")
    print(f"All Results   : {benchmark_engine.RESULTS_FILE}")
    print(f"Report HTML   : {report_msg}")
    print(f"Scorecard HTML: {sc_msg}")
    if peer_export_path:
        print(f"Peer Export   : {peer_export_path}")
    if scores:
        print(
            f"Scores        : Everyday {scores.get('everyday_work')}, "
            f"Programming {scores.get('programming')}, "
            f"Multitasking {scores.get('multitasking')}, "
            f"GPU compute {scores.get('gpu_compute')}, "
            f"Overall {scores.get('overall')}/100"
        )
    print(
        f"GPU / Thermal : GPU {gpu.get('name') or 'Unknown'} ({gpu.get('status') or 'not measured'}); "
        "Thermal telemetry not measured"
    )
    print("Limitations   : Measured inside WSL2; compare only equivalent flags/configurations.")
    if not report_ok and report_path:
        print(f"Manual view   : explorer.exe \"$(wslpath -w {report_path})\"")


def run_multichase_suite(user_request, cores=None):
    """Run all 6 Google Multichase tests, print the summary table, and refresh HTML pages."""
    run_start = time.time()
    system_info = add_ram_details(
        benchmark_engine.detect_system_info()
    )
    resolved_cores, core_notice = benchmark_engine.resolve_benchmark_cores(cores, system_info.get("logical_cpus"))
    run_system_info = dict(system_info)
    run_system_info["benchmark_cores"] = resolved_cores
    if shutil.which("taskset"):
        run_system_info["pinned_cpus"] = benchmark_engine.pinned_cpu_mask(resolved_cores)

    print(f"\nRunning all 6 Google Multichase benchmarks on {resolved_cores} cores (CPUs {run_system_info.get('pinned_cpus') or 'unpinned'})...")
    log_event("INFO", f"Multichase suite started (cores={resolved_cores}, pinned_cpus={run_system_info.get('pinned_cpus')})")
    if core_notice:
        print(f"Note: {core_notice}")
    choices = ["1", "5_ml", "2", "6_ld", "4", "3"]
    results = []
    run_file = benchmark_engine.start_run_session("multichase_suite")
    try:
        for index, choice in enumerate(choices, start=1):
            label = benchmark_engine.PROGRAMS[choice][0]
            print(f"\n[{index}/{len(choices)}] {label}")
            task_t0 = time.time()
            try:
                rec = benchmark_engine.run_benchmark(choice, cores=resolved_cores)
                if rec is not None:
                    results.append(rec)
                    log_event("INFO", f"Task [{index}/{len(choices)}] '{label}' finished (status={rec.get('status')}, elapsed={time.time() - task_t0:.2f}s)")
                else:
                    results.append({"benchmark": benchmark_engine.PROGRAMS[choice][1], "benchmark_name": label, "status": "unavailable"})
                    log_event("WARN", f"Task [{index}/{len(choices)}] '{label}' unavailable (elapsed={time.time() - task_t0:.2f}s)")
            except Exception as exc:
                results.append({"benchmark": benchmark_engine.PROGRAMS[choice][1], "benchmark_name": label, "status": "failed", "error": str(exc)})
                log_event("ERROR", f"Task [{index}/{len(choices)}] '{label}' failed ({type(exc).__name__}): {exc}")
    finally:
        benchmark_engine.end_run_session()

    print("\n" + format_multichase_results_table(run_system_info, results))

    all_records = benchmark_engine.get_all_records()
    scorecard = performance_scoring.build_scorecard(all_records)
    report_path = None
    scorecard_path = None
    try:
        report_path = benchmark_engine.generate_report(open_browser=True)
        log_event("INFO", f"Generated HTML report: {report_path}")
    except Exception as exc:
        log_event("ERROR", f"HTML report generation failed: {exc}")
        print("HTML report generation failed:", exc)
    try:
        scorecard_path = scorecard_website.generate_scorecard_website(scorecard, open_browser=False)
        log_event("INFO", f"Generated HTML scorecard: {scorecard_path}")
    except Exception as exc:
        log_event("ERROR", f"HTML scorecard generation failed: {exc}")
        print("HTML scorecard generation failed:", exc)

    peer_export_path = None
    try:
        peer_export_path = laptop_comparison.export_local_peer_report(system_info=run_system_info, records=all_records)
        log_event("INFO", f"Generated peer export: {peer_export_path}")
    except Exception as exc:
        log_event("ERROR", f"Peer export generation failed: {exc}")
        print("Peer export generation failed:", exc)

    log_event("INFO", f"Multichase suite finished (elapsed={time.time() - run_start:.2f}s)")
    _print_suite_completion_summary("GOOGLE MULTICHASE SUITE", results, run_start, scorecard, report_path, scorecard_path, peer_export_path=peer_export_path, run_file=run_file)
    return explain_results(user_request, results)


def run_full_suite(user_request, cores=None):
    """Run every supported local test, collect native Windows GPU info, then create HTML reports."""
    run_start = time.time()
    system_info = add_ram_details(benchmark_engine.detect_system_info())
    resolved_cores, core_notice = benchmark_engine.resolve_benchmark_cores(cores, system_info.get("logical_cpus"))
    run_system_info = dict(system_info)
    run_system_info["benchmark_cores"] = resolved_cores
    if shutil.which("taskset"):
        run_system_info["pinned_cpus"] = benchmark_engine.pinned_cpu_mask(resolved_cores)

    print(f"\nRunning the complete available laptop benchmark suite on {resolved_cores} cores (CPUs {run_system_info.get('pinned_cpus') or 'unpinned'}).")
    log_event("INFO", f"Full benchmark suite started (cores={resolved_cores}, pinned_cpus={run_system_info.get('pinned_cpus')})")
    if core_notice:
        print(f"Note: {core_notice}")
    print("CPU/RAM/disk/network tests run in WSL; Windows GPU benchmark runs without administrator access.")
    print("Disk testing uses a temporary 256 MiB file. This may take several minutes.")
    results = []

    tasks = [
        ("CPU performance", lambda: cpu_benchmark.run_cpu_benchmark(cores=resolved_cores)),
        ("Memory latency (multichase)", lambda: benchmark_engine.run_benchmark("1", cores=resolved_cores)),
        ("Multiload latency", lambda: benchmark_engine.run_benchmark("5_ml", cores=resolved_cores)),
        ("Memory bandwidth (multiload)", lambda: benchmark_engine.run_benchmark("2", cores=resolved_cores)),
        ("Loaded latency (multiload)", lambda: benchmark_engine.run_benchmark("6_ld", cores=resolved_cores)),
        ("Core-to-core communication (pingpong)", lambda: benchmark_engine.run_benchmark("3", cores=resolved_cores)),
        ("Thread fairness (fairness)", lambda: benchmark_engine.run_benchmark("4", cores=resolved_cores)),
        ("Disk I/O", lambda: system_benchmarks.run_disk_benchmark(cores=resolved_cores)),
        ("Network latency", lambda: system_benchmarks.run_network_latency()),
        ("System resource snapshot", lambda: system_benchmarks.save_snapshot()),
        ("Windows Direct3D 11 GPU compute benchmark", lambda: windows_gpu_benchmark.run_windows_gpu_benchmark()),
    ]

    run_file = benchmark_engine.start_run_session("full_suite")
    try:
        for index, (label, task) in enumerate(tasks, start=1):
            print(f"\n[{index}/{len(tasks)}] {label}")
            task_t0 = time.time()
            try:
                result = task()
                if result is not None:
                    results.append(result)
                    log_event("INFO", f"Task [{index}/{len(tasks)}] '{label}' finished (status={result.get('status')}, elapsed={time.time() - task_t0:.2f}s)")
                else:
                    results.append({"benchmark_name": label, "status": "unavailable", "error": "No result returned"})
                    log_event("WARN", f"Task [{index}/{len(tasks)}] '{label}' unavailable (elapsed={time.time() - task_t0:.2f}s)")
            except Exception as exc:
                print(f"{label} could not complete: {type(exc).__name__}: {exc}")
                results.append({"benchmark_name": label, "status": "failed", "error": f"{type(exc).__name__}: {exc}"})
                log_event("ERROR", f"Task [{index}/{len(tasks)}] '{label}' failed ({type(exc).__name__}): {exc}")
    finally:
        benchmark_engine.end_run_session()

    print("\n" + format_multichase_results_table(run_system_info, results))

    all_records = benchmark_engine.get_all_records()
    scorecard = performance_scoring.build_scorecard(all_records)
    scorecard["coverage"]["gpu_compute"] = any(
        r.get("status") == "success" and r.get("benchmark") == "gpu_d3d"
        and bool((r.get("metrics") or {}).get("compute_gflops")) for r in all_records
    )

    print("\nFINAL LAPTOP PERFORMANCE SCORECARD")
    print(performance_scoring.format_scorecard(scorecard))

    report_path = None
    scorecard_path = None
    try:
        report_path = benchmark_engine.generate_report(open_browser=True)
        log_event("INFO", f"Generated HTML report: {report_path}")
    except Exception as exc:
        log_event("ERROR", f"HTML report generation failed: {exc}")
        print("HTML report generation failed:", exc)

    try:
        scorecard_path = scorecard_website.generate_scorecard_website(scorecard, open_browser=False)
        log_event("INFO", f"Generated HTML scorecard: {scorecard_path}")
    except Exception as exc:
        log_event("ERROR", f"HTML scorecard generation failed: {exc}")
        print("HTML scorecard generation failed:", exc)

    diagnostics = performance_analysis.build_diagnostics(all_records)
    print("\n" + performance_analysis.format_diagnostics(diagnostics))
    peer_export_path = None
    try:
        peer_export_path = laptop_comparison.export_local_peer_report(system_info=run_system_info, records=all_records)
        log_event("INFO", f"Generated peer export: {peer_export_path}")
    except Exception as exc:
        log_event("ERROR", f"Peer export generation failed: {exc}")
        print("Peer export generation failed:", exc)

    log_event("INFO", f"Full benchmark suite finished (elapsed={time.time() - run_start:.2f}s)")
    _print_suite_completion_summary("FULL BENCHMARK SUITE", results, run_start, scorecard, report_path, scorecard_path, peer_export_path=peer_export_path, run_file=run_file)

    summary = {
        "run_results": [
            {"benchmark": r.get("benchmark_name", r.get("benchmark", "unknown")),
             "status": r.get("status", "unknown"),
             "metrics": compact_for_ai(r.get("metrics", {})),
             "error": str(r.get("error") or "")[:160]}
            for r in results
        ],
        "scorecard": scorecard,
        "system_snapshot": compact_for_ai(system_benchmarks.system_snapshot()),
    }
    return explain_results(user_request, summary)


def _handle_action(user_input, action):
    action_name = action.get("action")
    action_t0 = time.time()
    logger.info("Action dispatch started | action=%s | payload=%s", action_name, json.dumps(action, separators=(",", ":")))
    try:
        _dispatch_action(user_input, action)
        logger.info("Action dispatch completed | action=%s | elapsed=%.2fs", action_name, time.time() - action_t0)
    except Exception as exc:
        logger.exception("Action dispatch failed | action=%s | elapsed=%.2fs | error=%s", action_name, time.time() - action_t0, exc)
        raise


def _dispatch_action(user_input, action):
    if action["action"] == "chat":
        print("\nAI:", action["response"])

    elif action["action"] == "run_benchmark":
        print("\nValidated benchmark request:")
        print(json.dumps(action, indent=4))

        results = execute_benchmark(
            action["benchmark"],
            action["repeat"],
            cores=action.get("cores"),
        )

        print("\nAI is analysing the actual results...")
        explanation = explain_results(user_input, results)
        print("\nBENCHMARK ANALYSIS:")
        print(explanation)

    elif action["action"] == "show_history":
        print("\nRetrieving saved benchmark history...")
        history = get_history(
            action["benchmark"],
            action["limit"]
        )
        explanation = explain_history(user_input, history)
        print("\nBENCHMARK HISTORY:")
        print(explanation)

    elif action["action"] == "compare_history":
        print("\nComparing saved benchmark runs...")
        comparison = compare_history(action["benchmark"])
        print("\n" + _format_local_history_comparison(comparison))
        explanation = explain_comparison(
            user_input,
            comparison
        )
        print("\nBENCHMARK COMPARISON:")
        print(explanation)

    elif action["action"] == "system_info":
        print("\nDetecting local system information...")
        system_info = add_ram_details(
            benchmark_engine.detect_system_info()
        )
        print("\nDETECTED SYSTEM INFORMATION:")
        for key, value in system_info.items():
            print(f"- {key}: {value}")
        focus = action.get("focus", "all")
        system_info = benchmark_engine.detect_system_info()
        if focus == "all":
            print("\nDetecting local system information...")
            print("\nDETECTED SYSTEM INFORMATION:")
            for key, value in system_info.items():
                print(f"- {key}: {value}")
        else:
            subset = _focused_system_info_subset(system_info, focus)
            print(f"\nDETECTED {focus.upper()} SPECIFICATIONS:")
            for key, value in subset.items():
                print(f"- {key}: {value}")
        explanation = explain_system_info(
            user_input,
            system_info,
            focus=focus,
        )
        print("\nSYSTEM INFORMATION ANALYSIS:")
        print(explanation)
    elif action["action"] == "ram_diagnostics":
        show_ram_info()
    elif action["action"] == "generate_report":
        print("\nGenerating benchmark performance report...")
        action_start = time.time()
        report_path = benchmark_engine.generate_report(open_browser=True)
        scorecard = performance_scoring.build_scorecard(benchmark_engine.get_all_records())
        scorecard_path = scorecard_website.generate_scorecard_website(scorecard, open_browser=False)
        _, report_status = _verify_freshness(report_path, action_start)
        _, sc_status = _verify_freshness(scorecard_path, action_start)
        print("\nYour report is ready.")
        print("Report HTML:", report_status)
        print("Scorecard HTML:", sc_status)

    elif action["action"] == "run_cpu_benchmark":
        print("\nStarting CPU performance benchmark...")
        results = cpu_benchmark.run_cpu_benchmark(cores=action.get("cores"))
        print("\nAI is analysing CPU performance...")
        explanation = explain_results(
            user_input,
            results["metrics"]
        )
        print("\nCPU PERFORMANCE ANALYSIS:")
        print(explanation)

    elif action["action"] == "run_disk_benchmark":
        print("\nRunning safe disk I/O tests using a temporary file...")
        result = system_benchmarks.run_disk_benchmark(cores=action.get("cores"))
        print(explain_results(user_input, result))

    elif action["action"] == "run_network_benchmark":
        print("\nMeasuring network latency and packet loss...")
        result = system_benchmarks.run_network_latency()
        print(explain_results(user_input, result))

    elif action["action"] == "system_monitor":
        snapshot = system_benchmarks.system_snapshot()
        print("\nCURRENT SYSTEM SNAPSHOT:")
        print(json.dumps(snapshot, indent=2))

    elif action["action"] == "performance_scorecard":
        print("\nPC USAGE PERFORMANCE SCORECARD:")
        action_start = time.time()
        benchmark_engine.detect_system_info()
        scorecard = performance_scoring.build_scorecard(benchmark_engine.get_all_records())
        print(performance_scoring.format_scorecard(scorecard))
        page = scorecard_website.generate_scorecard_website(scorecard, open_browser=False)
        _, sc_status = _verify_freshness(page, action_start)
        print("\nHTML scorecard website generated:")
        print(sc_status)
        opened, detail = scorecard_website.open_in_windows_browser(page)
        if opened:
            print("Opened the scorecard in your Windows browser:", detail)
        else:
            print("Could not auto-open Windows browser:", detail)

    elif action["action"] == "gpu_diagnostics":
        print("\nChecking WSL2 graphics stack and running no-admin Windows Direct3D 11 GPU benchmark...")
        gpu_report = gpu_diagnostics.detect_gpu()
        print(gpu_diagnostics.format_gpu_report(gpu_report))
        try:
            win_gpu = windows_gpu_benchmark.run_windows_gpu_benchmark()
            gpu = win_gpu.get("gpu") or {}
            gm = win_gpu.get("metrics") or {}
            print("\nNATIVE WINDOWS DIRECT3D 11 GPU BENCHMARK:")
            print(f"- Status: {win_gpu.get('status')}")
            print(f"- GPU: {gm.get('adapter_name') or gpu.get('Name', 'Not detected')}")
            print(f"- Driver: {gpu.get('DriverVersion', 'Unknown')}")
            if gm:
                print(f"- Feature Level: {gm.get('feature_level')} | Dedicated VRAM: {gm.get('dedicated_vram_mib')} MiB | Shared RAM: {gm.get('shared_system_memory_mib')} MiB")
                print(f"- Compute (FP32): {gm.get('compute_gflops')} GFLOP/s ({gm.get('compute_duration_ms')} ms)")
                print(f"- Buffer readback: {gm.get('buffer_readback_mibs')} MiB/s")
            elif win_gpu.get("error"):
                print(f"- Error: {win_gpu.get('error')}")
        except Exception as exc:
            print("\nNative Windows GPU benchmark unavailable:", exc)

    elif action["action"] == "run_multichase_suite":
        print("\nGOOGLE MULTICHASE ANALYSIS:")
        print(run_multichase_suite(user_input, cores=action.get("cores")))

    elif action["action"] == "run_full_suite":
        print("\nFULL SUITE ANALYSIS:")
        print(run_full_suite(user_input, cores=action.get("cores")))

    elif action["action"] == "compare_laptops":
        target = action.get("target", "all")
        print(f"\nComparing your latest local results (target: {target})...")
        try:
            comparison = laptop_comparison.build_laptop_comparison(target=target)
        except FileNotFoundError as exc:
            print(f"\n{exc}")
            print("Place peer report files (e.g. peer_export_<host>.json) inside peer_reports/ and run compare again.")
            return
        table_text = laptop_comparison.format_laptop_comparison(comparison)
        print("\n" + table_text)
        print("\nAI COMPARISON SUMMARY:")
        print(explain_with_ai(
            "You are a hardware benchmarking analyst. Summarize the supplied comparison table in 5 to 7 concise bullet points. "
            "Use ONLY exact values and command flags present in the table. Only compare percentages for rows marked comparable; "
            "do not compute deltas where flags/workloads differ, and never invent missing values.",
            "User request: " + user_input + "\n\nVerified comparison table:\n" + table_text
        ))

    elif action["action"] == "analyze_performance":
        print("\nANALYSING SAVED PERFORMANCE HISTORY...")
        records = benchmark_engine.get_all_records()
        diagnostics = performance_analysis.build_diagnostics(records)
        print(performance_analysis.format_diagnostics(diagnostics))
        print("\nAI NARRATIVE:")
        print(analyze_saved_performance(user_input))


def main():
    parser = argparse.ArgumentParser(description="AI Benchmark Assistant")
    parser.add_argument("--full", action="store_true", help="Run the full benchmark suite and open the HTML report")
    parser.add_argument("--multichase", action="store_true", help="Run all 6 Google Multichase tests and print summary table")
    parser.add_argument("--compare-colleague", action="store_true", help="Compare local results with saved reports in peer_reports/")
    parser.add_argument("--report", action="store_true", help="Generate and launch the HTML report")
    parser.add_argument("--scorecard", action="store_true", help="Generate and launch the HTML scorecard")
    parser.add_argument("--gpu", action="store_true", help="Run Linux/WSL and Windows GPU diagnostics")
    args = parser.parse_args()

    if args.full:
        _init_session_logging(mode="cli:--full")
        try:
            _handle_action("Run the full benchmark suite", {"action": "run_full_suite"})
        finally:
            _close_session_logging()
        return
    if args.multichase:
        _init_session_logging(mode="cli:--multichase")
        try:
            _handle_action("Run all Google Multichase tests", {"action": "run_multichase_suite"})
        finally:
            _close_session_logging()
        return
    if args.compare_colleague:
        _init_session_logging(mode="cli:--compare-colleague")
        try:
            _handle_action("Compare both files", {"action": "compare_laptops"})
        finally:
            _close_session_logging()
        return
    if args.report:
        _init_session_logging(mode="cli:--report")
        try:
            _handle_action("Launch the HTML report", {"action": "generate_report"})
        finally:
            _close_session_logging()
        return
    if args.scorecard:
        _init_session_logging(mode="cli:--scorecard")
        try:
            _handle_action("Give me scorecard in HTML format", {"action": "performance_scorecard"})
        finally:
            _close_session_logging()
        return
    if args.gpu:
        _init_session_logging(mode="cli:--gpu")
        try:
            _handle_action("Detect GPU capabilities", {"action": "gpu_diagnostics"})
        finally:
            _close_session_logging()
        return

    log_path = _init_session_logging(mode="interactive")
    print("======================================")
    print("       AI BENCHMARK ASSISTANT")
    print("======================================")
    print("Connected model:", MODEL)
    print("Log file       :", log_path)
    print(_quick_menu_text())

    try:
        while True:
            try:
                user_input = input("\nYou: ").strip()

            except EOFError:
                print("\nExiting AI assistant.")
                break

            except KeyboardInterrupt:
                print("\nCancelled. Type 'help' for options or 'exit' to quit.")
                continue

            if user_input.lower() in {"exit", "quit", "q"}:
                print("Exiting AI assistant.")
                break

            if not user_input:
                continue

            logger.info("User input received | text=%s", user_input)

            try:
                # RAM diagnostics
                if any(phrase in user_input.lower() for phrase in (
                    "ram info",
                    "ram information",
                    "ram datasheet",
                    "ram manufacturer",
                    "ram specifications",
                    "ram details",
                    "ram make",
                    "ram model",
                    "ram specs",
                    "memory info",
                    "memory information",
                    "memory specifications",
                    "memory manufacturer",
                    "memory details",
                    "memory specs",
                    "which ram",
                    "ram brand",
                    "which company manufactured my ram",
                    "which memory module",
                    "make of ram",
                    "ram speed",
                    "ram capacity",
                    "ram type",
                    "memory module",
                    "manufacturer of ram",
                    "datasheet of ram",
                )):
                    logger.info(
                        "Request routed | source=local | action=ram_diagnostics"
                    )

                    show_ram_info()

                    logger.info("RAM diagnostics completed")
                    continue

                # Local command routing
                data = local_action_for_request(user_input)
                route_source = "local"

                # AI routing
                if data is None:
                    route_source = "ai"
                    data = ask_ai(user_input)

                # Validate action
                action = validate_action(data)

                # Log selected action
                logger.info(
                    "Request routed | source=%s | action=%s",
                    route_source,
                    json.dumps(action, separators=(",", ":"))
                )

                # Execute action
                _handle_action(user_input, action)

            except KeyboardInterrupt:
                logger.warning(
                    "Operation interrupted by user (KeyboardInterrupt)"
                )
                print(
                    "\nInterrupted current operation. Returning to prompt."
                )

            except json.JSONDecodeError:
                logger.error(
                    "AI returned invalid JSON during intent routing"
                )
                print(
                    "\nAI returned invalid JSON. Please try again."
                )

            except Exception as error:
                logger.exception(
                    "Unhandled error in interactive loop | error=%s",
                    error
                )
                print("\nError:", error)

    finally:
        _close_session_logging()


if __name__ == "__main__":
    main()
