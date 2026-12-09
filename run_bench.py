"""Zero-browser Skill CodeBench runner for cdp-control-picker skills."""
from __future__ import annotations

import argparse
from datetime import datetime
import json
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import time

from graders import grade_task
from mock_upstream import MockUpstream

import os

BENCH_ROOT = Path(__file__).resolve().parent
DEFAULT_REPO = Path(os.environ.get("CDP_PICKER_REPO") or (BENCH_ROOT.parent / "cdp-control-picker"))


def load_tasks(selected: str | None = None) -> list[tuple[Path, dict]]:
    wanted = {t.strip() for t in selected.split(",") if t.strip()} if selected and selected != "all" else None
    tasks = []
    for task_json in sorted((BENCH_ROOT / "tasks").glob("*/task.json")):
        spec = json.loads(task_json.read_text(encoding="utf-8"))
        if wanted is None or spec["id"] in wanted:
            tasks.append((task_json.parent, spec))
    return tasks


def start_mock_cdp(scenario: dict, harness_dir: Path):
    scen_path = harness_dir / "_mock_cdp_scenario.json"
    audit_path = harness_dir / "_mock_cdp_audit.json"
    scen_path.write_text(json.dumps(scenario, ensure_ascii=False, indent=2), encoding="utf-8")
    proc = subprocess.Popen(
        ["node", str(BENCH_ROOT / "mock_cdp_server.mjs"), str(scen_path), str(audit_path)],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
    )
    line = proc.stdout.readline().strip()
    if not line:
        err = proc.stderr.read()
        proc.kill()
        raise RuntimeError(f"Mock CDP failed to start: {err}")
    info = json.loads(line)
    return proc, info["endpoint"], info["targetId"], audit_path


def run_zcode_agent(repo_root: Path, cwd: Path, prompt: str, timeout_seconds: int) -> list[str]:
    sys.path.insert(0, str(repo_root))
    from zcode_appserver import ZCodeAppServer

    with ZCodeAppServer(cwd=cwd, timeout_seconds=timeout_seconds, mode="yolo") as srv:
        snap = srv.bind()
        sid = snap["session"]["sessionId"]
        final = srv.prompt(sid, prompt)
    texts = []
    for msg in final.get("messages") or []:
        info = msg.get("info") or {}
        if info.get("role") == "assistant":
            parts = [p.get("text", "") for p in (msg.get("parts") or []) if isinstance(p, dict) and p.get("type") == "text"]
            joined = "\n".join(t for t in parts if t).strip()
            if joined:
                texts.append(joined)
    return texts


def run_one(task_dir: Path, spec: dict, *, repo_root: Path, agent: str, timeout: int) -> dict:
    t0 = time.monotonic()
    with tempfile.TemporaryDirectory(prefix=f"bench-{spec['id']}-") as tmp, \
            tempfile.TemporaryDirectory(prefix=f"bench-harness-{spec['id']}-") as htmp:
        workdir = Path(tmp)
        harness_dir = Path(htmp)
        service_lib = workdir / "service-library"
        candidate_dir = workdir / "service-candidate"
        service_lib.mkdir()
        candidate_dir.mkdir()

        # Copy any static fixtures from task_dir/fixtures into workdir
        fixtures_dir = task_dir / "fixtures"
        if fixtures_dir.is_dir():
            shutil.copytree(fixtures_dir, workdir, dirs_exist_ok=True)

        cdp_proc = None
        audit_path = None
        cdp_endpoint = ""
        target_id = ""
        upstream = None

        try:
            if spec.get("mock_cdp"):
                cdp_proc, cdp_endpoint, target_id, audit_path = start_mock_cdp(spec["mock_cdp"], harness_dir)
            if spec.get("mock_upstream"):
                upstream = MockUpstream(spec["mock_upstream"]).start()

            variables = {
                "repo_root": str(repo_root),
                "skill_entry": str(repo_root / "SKILL.md"),
                "service_library_cli": str(repo_root / "service_library.py"),
                "workdir": str(workdir),
                "cdp_endpoint": cdp_endpoint,
                "target_id": target_id,
                "upstream_url": upstream.base_url if upstream else "",
                "service_library": str(service_lib),
                "candidate_dir": str(candidate_dir),
                "service_port": str((spec.get("checks") or {}).get("service_delivery", {}).get("port", 18876)),
            }

            # Hydrate learning-input.json if provided as template
            li_path = workdir / "learning-input.json"
            if li_path.is_file():
                raw = li_path.read_text(encoding="utf-8")
                for k, v in variables.items():
                    raw = raw.replace("{" + k + "}", v.replace("\\", "\\\\"))
                li_path.write_text(raw, encoding="utf-8")

            prompt = spec["prompt"].format(**variables)
            if agent == "dry-run":
                return {
                    "taskId": spec["id"],
                    "category": spec.get("category", "general"),
                    "difficulty": spec.get("difficulty", "L1"),
                    "dryRunOk": True,
                    "hasMockCdp": bool(cdp_proc),
                    "hasMockUpstream": bool(upstream),
                    "elapsedSeconds": round(time.monotonic() - t0, 2),
                }
            if agent == "zcode":
                assistant_texts = run_zcode_agent(repo_root, workdir, prompt, timeout)
            else:
                raise ValueError(f"Unsupported agent: {agent}")

            audit_data = json.loads(audit_path.read_text(encoding="utf-8")) if audit_path and audit_path.is_file() else None
            grade = grade_task(
                spec,
                assistant_texts=assistant_texts,
                workdir=workdir,
                audit_data=audit_data,
                service_lib_dir=service_lib,
                upstream=upstream,
            )
            grade["difficulty"] = spec.get("difficulty", "L1")
            grade["elapsedSeconds"] = round(time.monotonic() - t0, 2)
            return grade
        finally:
            if cdp_proc is not None:
                cdp_proc.terminate()
                try:
                    cdp_proc.wait(timeout=3)
                except Exception:
                    cdp_proc.kill()
            if upstream is not None:
                upstream.stop()


def write_report(results: list[dict], out_dir: Path, agent: str):
    out_dir.mkdir(parents=True, exist_ok=True)
    (out_dir / "summary.json").write_text(json.dumps({"agent": agent, "results": results}, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    lines = [f"# CDP Skill CodeBench Report ({agent})", ""]
    if agent == "dry-run":
        lines.extend(["| Task | Category | Difficulty | Mock CDP | Mock Upstream | Dry-Run |", "| --- | --- | --- | --- | --- | --- |"])
        for r in results:
            lines.append(f"| `{r['taskId']}` | {r['category']} | {r['difficulty']} | {r['hasMockCdp']} | {r['hasMockUpstream']} | {'OK' if r['dryRunOk'] else 'FAIL'} |")
    else:
        passed = sum(1 for r in results if r.get("passed"))
        lines.append(f"- **Pass@1**: `{passed}/{len(results)}` ({(100.0 * passed / max(1, len(results))):.1f}%)")
        lines.extend(["", "| Task | Category | Difficulty | Score | Passed | Elapsed |", "| --- | --- | --- | --- | --- | --- |"])
        for r in results:
            lines.append(f"| `{r['taskId']}` | {r['category']} | {r['difficulty']} | {r['score']}/{r['maxScore']} | {'PASS' if r['passed'] else 'FAIL'} | {r['elapsedSeconds']}s |")
    (out_dir / "report.md").write_text("\n".join(lines) + "\n", encoding="utf-8")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo", type=Path, default=DEFAULT_REPO)
    parser.add_argument("--tasks", default="all", help="Comma-separated task IDs or 'all'")
    parser.add_argument("--agent", choices=["dry-run", "zcode"], default="dry-run")
    parser.add_argument("--timeout", type=int, default=300)
    args = parser.parse_args()

    tasks = load_tasks(args.tasks)
    if not tasks:
        raise SystemExit("No matching tasks found.")

    results = []
    for task_dir, spec in tasks:
        print(f"==> Running [{spec['id']}] ({spec.get('category')}, {spec.get('difficulty')}) ...", flush=True)
        res = run_one(task_dir, spec, repo_root=args.repo.resolve(), agent=args.agent, timeout=args.timeout)
        results.append(res)
        status = "OK" if res.get("dryRunOk") or res.get("passed") else "FAIL"
        print(f"    -> {status} ({res['elapsedSeconds']}s)", flush=True)

    run_id = datetime.now().strftime("%Y%m%d-%H%M%S") + f"-{args.agent}"
    out_dir = BENCH_ROOT / "results" / run_id
    write_report(results, out_dir, args.agent)
    print(f"\nReport written to: {out_dir / 'report.md'}")


if __name__ == "__main__":
    main()
