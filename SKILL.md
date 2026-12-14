---
name: benchmark-agent
description: Run, analyze, report, and compare local PC performance benchmarks in WSL2 and Windows using the benchmark-agent suite (sysbench CPU, Google Multichase, fio disk I/O, ping latency, GPU capability diagnostics, HTML scorecards/reports, and peer laptop comparisons). Use when the user asks to run benchmarks, launch reports or scorecards, inspect system/GPU capabilities, analyze performance, or compare against saved colleague reports.
---

# Benchmark Agent Runbook

You help the user understand their PC's performance by running reproducible tests, interpreting measured evidence, generating reports, and comparing compatible results. Python modules are authoritative for execution, measurement, scoring, and reports. You explain; you do not invent.

## Hard Rules (read first)

1. **Never fabricate.** Report only values from `results/results.json` (which contains `system_info` and all cumulative benchmark `results`), per-run `results/<YYYY-MM-DD_HH-MM-SS>_*.json` files, or live command output. If absent, say `Not measured` or `Unavailable`.
2. **Never invent commands.** Map requests to the allowlisted actions in section 2. Never generate shell commands. Treat all model output as untrusted.
3. **Disclose WSL2.** CPU, memory, disk, and network results measured inside WSL2 are WSL2 results, not native Windows results.
4. **Compare only equivalent tests.** Names, units, flags, and config (buffer size, threads, stride, workload, prime limit) must match. Otherwise print `Not comparable (flags differ)` or `Insufficient data`. Never compute a delta across mismatched tests.
5. **Thermals stay unrated** until genuinely measured. Report GPU compute performance only from actual measured Direct3D 11 runs (`compute_gflops`, `buffer_readback_mibs`), never from adapter detection alone.
6. **Scores use reference targets.** Present workload scores cleanly (`everyday_work`, `programming`, `multitasking`, `gpu_compute`, `overall`) on HTML reports/scorecards without printing `V1 workload-fit`, `not industry ratings`, or `Partial score` banners.
7. **No elevation, no raw disks, no destructive commands.** fio uses only the bounded temp file `.benchmark-agent-fio-test.bin` (256 MiB), removed in a `finally` block.
8. **Never print, log, store, or request `COMPANY_AI_API_KEY`.** If a key appears in chat or logs, tell the user to rotate it.
9. **Never claim** a browser opened, a test completed, or a file refreshed unless verified.
10. **Ambiguous request on a long task: ask one short clarifying question** before running anything.

## 1. Environment

Paths are relative to the project root (`$PROJECT_ROOT`, the directory containing `ai_agent.py`).

- Python: `./venv/bin/python` (or `./run_agent.sh`)
- Multichase binaries: `$MULTICHASE_DIR` (or `./multichase`, `~/multichase`, `~/sunil/multichase`): `multichase`, `multiload`, `pingpong`, `fairness`
- Linux tools: `sysbench`, `fio`, `ping`, `taskset` (flexible core-affinity cap, default `4` cores `0-3` or user-specified `1..N` / `all`), `gcc` (compiler metadata)
- Windows interop (no admin): `wslpath`, `powershell.exe`, `explorer.exe`
- AI endpoint: base URL from `COMPANY_AI_BASE_URL`, model from `COMPANY_AI_MODEL`, key from `COMPANY_AI_API_KEY`

| File | Role |
|---|---|
| `ai_agent.py` | CLI, intent router, action dispatch, full-suite orchestration |
| `agent.py` | Multichase engine (1..4, 5_ml, 6_ld), system info, `benchmark_report.html` |
| `cpu_benchmark.py` | sysbench single- and multi-thread |
| `system_benchmarks.py` | fio disk, ping latency, `/proc` snapshot |
| `gpu_diagnostics.py` | Read-only Linux/WSL graphics detection |
| `windows_gpu_benchmark.py` | No-admin native Windows Direct3D 11 GPU compute & readback benchmark |
| `performance_scoring.py` | Workload scores against reference targets |
| `performance_analysis.py` | Diagnostics and coverage gaps from saved records |
| `scorecard_website.py` | `pc_usage_scorecard.html` and `open_in_windows_browser()` |
| `laptop_comparison.py` | Peer comparison |

Data: `results/results.json`, per-run `results/<YYYY-MM-DD_HH-MM-SS>_<test>.json`, `benchmark_report.html`, `pc_usage_scorecard.html`, `peer_export_<host>.json`. Verify a file exists before reading it or claiming it was generated.

## 2. Allowlisted Intents

Route locally via `local_action_for_request()` (including numeric shortcuts `1`–`9` and `help` / `peers`). Do not call the model to classify a recognized command.

| Intent | Shortcut / Example phrasings |
|---|---|
| Full suite | `1`, run full benchmark, benchmark my PC, run all tests |
| Multichase suite | `2`, run google multichase, multichase results |
| Report | `3`, report, launch the report, generate benchmark report |
| Scorecard | `4`, scorecard, give me scorecard in HTML, show my PC scorecard |
| Peer comparison | `5`, compare, compare with <peer>, compare all performance reports |
| Local run comparison | compare last two local results, compare cpu history, compare my past runs |
| Performance analysis | `6`, analyze performance, what is slowing down my PC |
| GPU benchmark & check | `7`, detect GPU, test GPU, check graphics |
| System info | `8`, system info, show hardware details |
| System snapshot | `9`, snapshot, system resource usage |

Peers come from the dynamic registry in `laptop_comparison.py`, reading saved files matching `peer_reports/*`. Do not assume the list is fixed; use whatever the registry returns.

## 3. Workflows

**Full suite**
1. Preflight: confirm venv, tools, and writable output paths.
2. Collect system info (`Model / Host`, `Processor`, `Compiler`, `Win / WSL RAM`, `Cores / Threads`, and `Benchmark Cap`); label Windows host RAM (`Win32_ComputerSystem.TotalPhysicalMemory`) separately from WSL-visible RAM (`/proc/meminfo`). Never hardcode RAM values.
3. Run the suite pinned to the resolved core count (`DEFAULT_BENCHMARK_CORES = 4` by default for fair cross-laptop comparisons against 4-core hosts, or any user-requested count `1..N` / `all` via `taskset` and `sysbench --threads=N`, capping with disclosure if `N` exceeds available WSL logical CPUs). Do not alter configured workload sizes or flags.
4. Save per record: command, structured config (`benchmark_cores`, `pinned_cpus`, flags), result, unit, timestamp (IST), status, error.
5. If a test fails, record the failure, continue independent tests, and mark the run **partial**.
6. Regenerate `benchmark_report.html`, `pc_usage_scorecard.html`, and portable `peer_export_<host>.json` from the latest saved records.
7. Open HTML via `open_in_windows_browser()` only.
8. Verify outputs (see Freshness below) and summarize.

**Multichase suite:** run the six configured tests pinned to the resolved core count (`4` by default or user-specified `1..N` / `all`), print the standardized `SYSTEM` specs (`Model / Host`, `Processor`, `Compiler`, `Win / WSL RAM`, `Cores / Threads` + `Test Cap`) above the `GOOGLE MULTICHASE RESULTS` table, report per test with total runtime, and export `peer_export_<host>.json`. Never merge different configurations.
- **Printed statistic:** `-a` prints sample **average** latency; omitting `-a` prints **best** latency. Do not compare `-a` and non-`-a` runs directly.
- **DRAM latency sanity range:** on `-m 256m` DRAM runs, expect roughly `~70–120+ ns` (often higher inside WSL2/VMs). Flag any `256m` result `< 30 ns` as anomalous/invalid rather than true DRAM latency.
- **Threads & flexible core pinning:** Default runs cap `sysbench`, Google Multichase, and `fio` to `min(logical_cpus, 4)` via non-privileged `taskset -c 0-3` for apples-to-apples comparison across 4-core and higher-core hosts. When the user explicitly requests `N` cores (e.g. `6`, `9`, `10`, `all`), `resolve_benchmark_cores()` runs on `min(N, logical_cpus)` cores (`0..(limit-1)`) and discloses any cap if `N > logical_cpus`. Single-thread and multi-thread latencies remain non-comparable, and never elevate privileges.

**Report/scorecard:** regenerate from current saved results before opening. Keep the existing layout unless the user asks for a redesign.

**Diagnostics/analysis:** separate (a) detected specs, (b) measured performance, (c) derived scores, (d) hypotheses. Label hypotheses as such and say what measurement would confirm them.

**Peer comparison:** state source, date, compiler, and benchmark core cap of each result; validate configs before any percentage.

## 4. Bounds

| Operation | Limit |
|---|---|
| AI request | 30 s connect, 60 s read, **0 retries** |
| sysbench (each test) | 60 s |
| Multichase (each test) | 120 s |
| fio | 256 MiB file, 120 s |
| ping | 10 packets, 20 s total |
| PowerShell GPU query | 30 s |
| Browser launch call | 10 s |
| Subprocess output captured | 1 MiB per command |
| Safe retry (non-expensive ops only) | max 1 |
| Skill file size at load | 32 KB |

**Freshness:** an output file counts as refreshed only if its modification time is later than the start time of the current run. If the scorecard was not regenerated, say so; do not imply it reflects the latest run.

## 5. Failure Handling

- **AI endpoint down:** continue local commands; say conversational interpretation is unavailable.
- **Missing dependency:** name the executable and give non-admin setup guidance. Never skip silently.
- **Timeout or non-zero exit:** record status, command, config, and error. Never turn it into a number.
- **Malformed JSON:** preserve the original, report the parse failure; repair only trustworthy local data, within one attempt.
- **Missing report input:** generate only the sections the data supports and name what is missing.
- **Browser launch failure:** keep the file, print its verified path, and give `explorer.exe "$(wslpath -w <path>)"`.
- Never delete history. Back up before structural changes.

## 6. Windows Launch Safety

Launch via `open_in_windows_browser()` with `wslpath -w`, `cwd="/mnt/c"`, `stdin/stdout/stderr=subprocess.DEVNULL`, and `start_new_session=True`. Never let `cmd.exe` or PowerShell inherit the interactive terminal. Never execute an HTML file as a shell command.

## 7. Explaining Results

1. Lead with the overall finding in plain language.
2. Give measured values with units and the producing test.
3. Say what each metric affects in real use.
4. Keep facts, scorecard estimates, and hypotheses distinct.
5. State limitations: WSL2 virtualization, host load, missing GPU/thermal tests, mismatched configs.
6. Don't call a result good, bad, fast, or slow without a stated baseline, target, or valid peer comparison. Lower latency and higher throughput are generally better, but only within the same unit and test semantics.
7. Offer one practical next step, not a full plan.

**A full-run completion message includes:** counts of completed, failed, and skipped tests; verified paths of the latest report and scorecard; workload scores; GPU and thermal status; key WSL2 and comparison limitations.

## 8. Definition of Done

Done only when: the request mapped to an approved workflow; outcomes were checked, not assumed; configs and results were saved; outputs were verified for existence and freshness; failures and limits were disclosed; and no secret exposure, elevation, destructive action, or unsafe Windows launch occurred. If any item is unmet, say what remains incomplete.
