#!/usr/bin/env python3
"""Zero-dependency Stdio MCP (Model Context Protocol) Server for harness-loop v2.

Supports both standard newline-delimited JSON-RPC 2.0 and LSP-style Content-Length framing
so Claude Code, Codex, Antigravity, Cursor, OpenCode, and custom MCP clients can connect directly.
"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path
from typing import Any, BinaryIO, Optional

import exit_policy as ep_mod
import coordinator_ops as cop_mod
import harness_registry as hr
import live_server as ls_mod
import scenes_handoff as sh_mod
import workflow_board as wb
import workspace_ops as wops


SERVER_INFO = {"name": "harness-loop", "version": "2.0.0"}
SUPPORTED_PROTOCOL_VERSION = "2024-11-05"
LOOPCTL_PATH = Path(__file__).resolve().parent / "loopctl.py"


def _resolve_active_run(repo: Path, run_id: str = "") -> tuple[Path, dict[str, Any]]:
    loop_dir = repo / ".agent-loop"
    if run_id:
        rd = loop_dir / run_id
    else:
        latest_file = loop_dir / "latest_run.txt"
        cur_file = loop_dir / "CURRENT"
        if latest_file.exists():
            rid = latest_file.read_text(encoding="utf-8").strip()
            rd = loop_dir / rid
        elif cur_file.exists():
            rid = cur_file.read_text(encoding="utf-8").strip()
            rd = loop_dir / rid
        else:
            rd = loop_dir / "default"
    manifest_file = rd / "manifest.json"
    if manifest_file.exists():
        manifest = json.loads(manifest_file.read_text(encoding="utf-8"))
        return rd, manifest
    raise ValueError(f"No active harness-loop run found under {loop_dir}; run `loopctl.py init` first")


def build_tool_catalog() -> list[dict[str, Any]]:
    return [
        {
            "name": "hl_status",
            "description": "Inspect current harness-loop run status, circuit breaker, jobs, and task board counts.",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "repo": {"type": "string", "description": "Repository path (defaults to server repo)"},
                    "run_id": {"type": "string", "description": "Optional explicit run_id"},
                },
            },
        },
        {
            "name": "hl_harness_scan",
            "description": "Scan local PATH and app paths to discover available CLI/ACP coding agents (15+ built-in).",
            "inputSchema": {"type": "object", "properties": {}},
        },
        {
            "name": "hl_cast",
            "description": "Invoke another coding agent using a declarative scene (plan/check/work/review/ask) with tamper guard.",
            "inputSchema": {
                "type": "object",
                "required": ["scene", "task"],
                "properties": {
                    "scene": {"type": "string", "description": "Scene id: plan, check, work, review, ask, or custom"},
                    "repo": {"type": "string"},
                    "task": {"type": "string"},
                    "to": {"type": "string", "description": "Comma-separated member name(s)"},
                    "me": {"type": "string", "description": "Current host member to skip"},
                    "diff_base": {"type": "string", "description": "Optional git base ref or HEAD"},
                    "model": {"type": "string"},
                    "effort": {"type": "string"},
                },
            },
        },
        {
            "name": "hl_worktree",
            "description": "Manage isolated Git worktrees: create, list, diff, compare (Arena), merge, cleanup.",
            "inputSchema": {
                "type": "object",
                "required": ["action"],
                "properties": {
                    "action": {"type": "string", "enum": ["create", "list", "diff", "compare", "merge", "cleanup"]},
                    "repo": {"type": "string"},
                    "name": {"type": "string"},
                    "names": {"type": "array", "items": {"type": "string"}},
                    "base_ref": {"type": "string"},
                    "check_cmd": {"type": "string"},
                    "strategy": {"type": "string", "enum": ["merge", "ff-only", "no-ff"]},
                    "delete_branch": {"type": "boolean"},
                },
            },
        },
        {
            "name": "hl_checkpoint",
            "description": "Save, list, diff, or restore non-polluting hidden Git Ref checkpoints.",
            "inputSchema": {
                "type": "object",
                "required": ["action"],
                "properties": {
                    "action": {"type": "string", "enum": ["save", "list", "diff", "restore"]},
                    "repo": {"type": "string"},
                    "run_id": {"type": "string"},
                    "label": {"type": "string"},
                    "ref": {"type": "string"},
                    "from_ref": {"type": "string"},
                    "to_ref": {"type": "string"},
                },
            },
        },
        {
            "name": "hl_handoff",
            "description": "Build a token-budgeted cross-harness Portable Handoff packet (e.g. Claude -> Codex).",
            "inputSchema": {
                "type": "object",
                "required": ["to_harness"],
                "properties": {
                    "repo": {"type": "string"},
                    "run_id": {"type": "string"},
                    "from_job_id": {"type": "string"},
                    "to_harness": {"type": "string"},
                    "instruction": {"type": "string"},
                    "token_budget": {"type": "integer", "default": 16000},
                },
            },
        },
        {
            "name": "hl_task_board",
            "description": "Manage Task DAG board, line-level review findings, rework briefs, and cross-run learnings.",
            "inputSchema": {
                "type": "object",
                "required": ["action"],
                "properties": {
                    "action": {
                        "type": "string",
                        "enum": ["add", "list", "ready", "move", "finding_add", "finding_resolve", "rework_brief", "retro", "search_learnings"],
                    },
                    "repo": {"type": "string"},
                    "run_id": {"type": "string"},
                    "title": {"type": "string"},
                    "task_id": {"type": "string"},
                    "column": {"type": "string"},
                    "depends_on": {"type": "array", "items": {"type": "string"}},
                    "assignee": {"type": "string"},
                    "file_path": {"type": "string"},
                    "line": {"type": "integer"},
                    "severity": {"type": "string"},
                    "root_cause": {"type": "string"},
                    "summary": {"type": "string"},
                    "finding_id": {"type": "string"},
                    "status": {"type": "string"},
                    "resolution": {"type": "string"},
                    "query": {"type": "string"},
                },
            },
        },
        {
            "name": "hl_evaluate_exit",
            "description": "Evaluate the 6-rule deterministic exit policy and three-state circuit breaker.",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "repo": {"type": "string"},
                    "run_id": {"type": "string"},
                },
            },
        },
        {
            "name": "hl_consult",
            "description": "Run read-only cross-harness consultation via loopctl.py consult --json.",
            "inputSchema": {
                "type": "object",
                "required": ["from_harness", "to_harness", "prompt"],
                "properties": {
                    "repo": {"type": "string"},
                    "from_harness": {"type": "string"},
                    "to_harness": {"type": "string"},
                    "prompt": {"type": "string"},
                    "reasoning_effort": {"type": "string"},
                    "review_scope": {"type": "string"},
                },
            },
        },
        {
            "name": "hl_delegate",
            "description": "Delegate an isolated write task into tmux via loopctl.py delegate --json.",
            "inputSchema": {
                "type": "object",
                "required": ["from_harness", "prompt"],
                "properties": {
                    "repo": {"type": "string"},
                    "workdir": {"type": "string"},
                    "from_harness": {"type": "string"},
                    "to_harness": {"type": "string"},
                    "wave": {"type": "string"},
                    "label": {"type": "string"},
                    "prompt": {"type": "string"},
                },
            },
        },
        {
            "name": "hl_context_size",
            "description": "Measure live Claude/Codex session context sizes and flag 250k/400k rotation thresholds.",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "repo": {"type": "string"},
                    "hours": {"type": "number"},
                    "over": {"type": "integer"},
                },
            },
        },
        {
            "name": "hl_slot",
            "description": "Request, release, or inspect machine-wide heavy-work resource slots (FIFO queue + dead-PID reclaim).",
            "inputSchema": {
                "type": "object",
                "required": ["action"],
                "properties": {
                    "action": {"type": "string", "enum": ["request", "release", "status"]},
                    "repo": {"type": "string"},
                    "owner": {"type": "string"},
                    "command": {"type": "string"},
                    "capacity": {"type": "integer"},
                },
            },
        },
        {
            "name": "hl_git_guard",
            "description": "Validate whether a shell/git command complies with worker branch safety guardrails.",
            "inputSchema": {
                "type": "object",
                "required": ["cmd"],
                "properties": {
                    "cmd": {"type": "string"},
                    "worker_branch": {"type": "string"},
                    "base_branch": {"type": "string"},
                    "allow_push_own_branch": {"type": "boolean"},
                },
            },
        },
        {
            "name": "hl_wrapup_check",
            "description": "Run acceptance wrap-up check (file allowlist, secret scan, slot cleanliness, base drift, blocking findings).",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "repo": {"type": "string"},
                    "run_id": {"type": "string"},
                    "workdir": {"type": "string"},
                    "base_ref": {"type": "string"},
                    "allowlist": {"type": "array", "items": {"type": "string"}},
                },
            },
        },
        {
            "name": "hl_scene",
            "description": "Inspect spoken scene triggers, configure per-scene default member/model/effort, create custom user scenes, or match spoken intent.",
            "inputSchema": {
                "type": "object",
                "required": ["action"],
                "properties": {
                    "action": {"type": "string", "enum": ["show", "set", "new", "match"]},
                    "scene_id": {"type": "string"},
                    "me": {"type": "string"},
                    "first": {"type": "string"},
                    "order": {"type": "string"},
                    "for_member": {"type": "string"},
                    "model": {"type": "string"},
                    "effort": {"type": "string"},
                    "name": {"type": "string"},
                    "access": {"type": "string", "enum": ["read", "write"]},
                    "when": {"type": "string"},
                    "say": {"type": "string"},
                    "body": {"type": "string"},
                    "text": {"type": "string"},
                },
            },
        },
    ]


class MCPServer:
    def __init__(self, default_repo: Optional[Path] = None) -> None:
        self.default_repo = (default_repo or Path.cwd()).resolve()

    def _repo(self, args: dict[str, Any]) -> Path:
        raw = str(args.get("repo") or "").strip()
        return Path(raw).expanduser().resolve() if raw else self.default_repo

    def handle_tool_call(self, name: str, args: dict[str, Any]) -> dict[str, Any]:
        repo = self._repo(args)
        run_id = str(args.get("run_id") or "")

        if name == "hl_status":
            rd, _ = _resolve_active_run(repo, run_id)
            return ls_mod.collect_dashboard_state(repo, rd)

        if name == "hl_harness_scan":
            res = hr.scan_local_harnesses()
            res.pop("registry", None)
            return res

        if name == "hl_cast":
            to_raw = str(args.get("to") or "").strip()
            to_list = [x.strip() for x in to_raw.split(",") if x.strip()] if to_raw else None
            return sh_mod.run_cast(
                str(args["scene"]),
                repo,
                str(args["task"]),
                to_members=to_list,
                me=args.get("me"),
                diff_base=args.get("diff_base"),
                model=str(args.get("model") or ""),
                effort=str(args.get("effort") or ""),
            )

        if name == "hl_worktree":
            act = str(args["action"])
            if act == "create":
                return wops.create_worktree(repo, str(args["name"]), base_ref=str(args.get("base_ref") or "HEAD"))
            if act == "list":
                return wops.list_worktrees(repo)
            if act == "diff":
                return wops.diff_worktree(repo, str(args["name"]), base_ref=args.get("base_ref"))
            if act == "compare":
                return wops.compare_worktrees(
                    repo,
                    list(args.get("names") or []),
                    base_ref=args.get("base_ref"),
                    check_cmd=str(args.get("check_cmd") or ""),
                )
            if act == "merge":
                return wops.merge_worktree(repo, str(args["name"]), strategy=str(args.get("strategy") or "merge"))
            if act == "cleanup":
                return wops.cleanup_worktree(
                    repo, str(args["name"]), delete_branch=bool(args.get("delete_branch", False))
                )
            raise ValueError(f"Unsupported worktree action: {act}")

        if name == "hl_checkpoint":
            act = str(args["action"])
            if act == "save":
                rid = run_id or "mcp"
                return wops.save_checkpoint(repo, rid, str(args.get("label") or "snapshot"))
            if act == "list":
                return wops.list_checkpoints(repo, run_id=run_id or None)
            if act == "diff":
                return wops.diff_checkpoints(repo, str(args["from_ref"]), str(args["to_ref"]))
            if act == "restore":
                return wops.restore_checkpoint(repo, str(args["ref"]), run_id=run_id or "restore")
            raise ValueError(f"Unsupported checkpoint action: {act}")

        if name == "hl_handoff":
            rd, manifest = _resolve_active_run(repo, run_id)
            open_findings = wb.list_open_findings(rd)
            learnings = wb.search_learnings(repo, str(args.get("instruction") or manifest.get("slug") or ""))
            return sh_mod.build_portable_handoff(
                repo,
                rd,
                manifest,
                to_harness=str(args["to_harness"]),
                from_job_id=str(args.get("from_job_id") or ""),
                instruction=str(args.get("instruction") or ""),
                token_budget=int(args.get("token_budget") or sh_mod.DEFAULT_HANDOFF_TOKEN_BUDGET),
                open_findings=open_findings,
                learnings=learnings,
            )

        if name == "hl_task_board":
            act = str(args["action"])
            if act == "search_learnings":
                return {"ok": True, "learnings": wb.search_learnings(repo, str(args.get("query") or ""))}
            rd, manifest = _resolve_active_run(repo, run_id)
            if act == "add":
                return wb.add_task(
                    rd,
                    str(args["title"]),
                    task_id=str(args.get("task_id") or ""),
                    depends_on=list(args.get("depends_on") or []),
                    assignee=str(args.get("assignee") or ""),
                    column=str(args.get("column") or "todo"),
                )
            if act == "list":
                return wb.list_board(rd)
            if act == "ready":
                return wb.get_ready_tasks(rd)
            if act == "move":
                return wb.move_task(
                    rd,
                    str(args["task_id"]),
                    str(args["column"]),
                    assignee=args.get("assignee"),
                )
            if act == "finding_add":
                return wb.add_finding(
                    rd,
                    file_path=str(args["file_path"]),
                    line=int(args.get("line") or 0),
                    severity=str(args.get("severity") or "BLOCKING"),
                    summary=str(args["summary"]),
                    root_cause=str(args.get("root_cause") or ""),
                    task_id=str(args.get("task_id") or ""),
                )
            if act == "finding_resolve":
                return wb.resolve_finding(
                    rd,
                    str(args["finding_id"]),
                    status=str(args.get("status") or "fixed"),
                    resolution=str(args.get("resolution") or ""),
                )
            if act == "rework_brief":
                return wb.build_rework_brief(rd, task_id=str(args.get("task_id") or ""))
            if act == "retro":
                return wb.run_retro(repo, rd, manifest)
            raise ValueError(f"Unsupported task_board action: {act}")

        if name == "hl_evaluate_exit":
            rd, manifest = _resolve_active_run(repo, run_id)
            return ep_mod.evaluate_exit_policy(rd, manifest)

        if name == "hl_consult":
            cmd = [
                sys.executable,
                "-B",
                str(LOOPCTL_PATH),
                "consult",
                "--repo",
                str(repo),
                "--from",
                str(args["from_harness"]),
                "--to",
                str(args["to_harness"]),
                "--prompt",
                str(args["prompt"]),
                "--no-tmux",
                "--json",
            ]
            if args.get("reasoning_effort"):
                cmd += ["--reasoning-effort", str(args["reasoning_effort"])]
            if args.get("review_scope"):
                cmd += ["--review-scope", str(args["review_scope"])]
            proc = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=1800)
            try:
                return json.loads(proc.stdout)
            except ValueError:
                return {"ok": proc.returncode == 0, "rc": proc.returncode, "stdout": proc.stdout, "stderr": proc.stderr}

        if name == "hl_delegate":
            cmd = [
                sys.executable,
                "-B",
                str(LOOPCTL_PATH),
                "delegate",
                "--repo",
                str(repo),
                "--from",
                str(args["from_harness"]),
                "--prompt",
                str(args["prompt"]),
                "--json",
            ]
            if args.get("workdir"):
                cmd += ["--workdir", str(args["workdir"])]
            if args.get("to_harness"):
                cmd += ["--to", str(args["to_harness"])]
            if args.get("wave"):
                cmd += ["--wave", str(args["wave"])]
            if args.get("label"):
                cmd += ["--label", str(args["label"])]
            proc = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=120)
            try:
                return json.loads(proc.stdout)
            except ValueError:
                return {"ok": proc.returncode == 0, "rc": proc.returncode, "stdout": proc.stdout, "stderr": proc.stderr}

        if name == "hl_context_size":
            return cop_mod.scan_context_sizes(
                repo,
                hours=float(args.get("hours") or 3.0),
                over=args.get("over"),
            )

        if name == "hl_slot":
            act = str(args["action"])
            if act == "request":
                return cop_mod.slot_request(
                    repo,
                    str(args["owner"]),
                    command=str(args.get("command") or ""),
                    capacity=args.get("capacity"),
                )
            if act == "release":
                return cop_mod.slot_release(repo, str(args["owner"]))
            if act == "status":
                return cop_mod.slot_status(repo)
            raise ValueError(f"Unsupported slot action: {act}")

        if name == "hl_git_guard":
            res = cop_mod.check_git_policy(
                str(args["cmd"]),
                worker_branch=str(args.get("worker_branch") or ""),
                base_branch=str(args.get("base_branch") or ""),
                allow_push_own_branch=bool(args.get("allow_push_own_branch", False)),
            )
            return {"ok": res["allowed"], **res}

        if name == "hl_wrapup_check":
            rd: Optional[Path] = None
            try:
                rd, _ = _resolve_active_run(repo, run_id)
            except ValueError:
                rd = None
            return cop_mod.run_wrapup_check(
                repo,
                rd,
                workdir=Path(str(args["workdir"])) if args.get("workdir") else None,
                base_ref=str(args.get("base_ref") or ""),
                allowlist=list(args.get("allowlist") or []) or None,
            )

        if name == "hl_scene":
            act = str(args["action"])
            if act == "show":
                return sh_mod.render_spoken_guide(hr.load_registry(auto_scan=True), me=args.get("me"))
            if act == "set":
                return sh_mod.set_scene_config(
                    str(args["scene_id"]),
                    first=args.get("first"),
                    order=args.get("order"),
                    for_member=args.get("for_member"),
                    model=args.get("model"),
                    effort=args.get("effort"),
                )
            if act == "new":
                return sh_mod.create_user_scene(
                    str(args["scene_id"]),
                    name=str(args["name"]),
                    access=str(args.get("access") or "read"),
                    when=str(args.get("when") or ""),
                    body=str(args["body"]),
                    say=str(args.get("say") or ""),
                )
            if act == "match":
                return sh_mod.match_spoken_scene(str(args.get("text") or ""))
            raise ValueError(f"Unsupported scene action: {act}")

        raise ValueError(f"Unknown tool: {name}")

    def handle_request(self, msg: dict[str, Any]) -> Optional[dict[str, Any]]:
        req_id = msg.get("id")
        method = str(msg.get("method") or "")
        params = msg.get("params") or {}

        # Notifications have no id and expect no reply
        if req_id is None:
            return None

        try:
            if method == "initialize":
                client_proto = str(params.get("protocolVersion") or SUPPORTED_PROTOCOL_VERSION)
                return {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {
                        "protocolVersion": client_proto,
                        "capabilities": {"tools": {}, "resources": {}},
                        "serverInfo": SERVER_INFO,
                    },
                }
            if method == "ping":
                return {"jsonrpc": "2.0", "id": req_id, "result": {}}
            if method == "tools/list":
                return {"jsonrpc": "2.0", "id": req_id, "result": {"tools": build_tool_catalog()}}
            if method == "tools/call":
                tname = str(params.get("name") or "")
                targs = params.get("arguments") or {}
                res = self.handle_tool_call(tname, targs)
                return {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {
                        "content": [{"type": "text", "text": json.dumps(res, ensure_ascii=False, indent=2)}],
                        "isError": not bool(res.get("ok", True)),
                    },
                }
            if method == "resources/list":
                return {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {
                        "resources": [
                            {
                                "uri": "harness-loop://latest",
                                "name": "Current Run Ledger (LATEST.md)",
                                "mimeType": "text/markdown",
                            },
                            {
                                "uri": "harness-loop://board",
                                "name": "Current Run Task Board (board.json)",
                                "mimeType": "application/json",
                            },
                        ]
                    },
                }
            if method == "resources/read":
                uri = str(params.get("uri") or "")
                if uri == "harness-loop://latest":
                    p = self.default_repo / ".agent-loop" / "LATEST.md"
                    txt = p.read_text(encoding="utf-8", errors="replace") if p.exists() else ""
                    return {
                        "jsonrpc": "2.0",
                        "id": req_id,
                        "result": {"contents": [{"uri": uri, "mimeType": "text/markdown", "text": txt}]},
                    }
                if uri == "harness-loop://board":
                    rd, _ = _resolve_active_run(self.default_repo)
                    txt = json.dumps(wb.list_board(rd), ensure_ascii=False, indent=2)
                    return {
                        "jsonrpc": "2.0",
                        "id": req_id,
                        "result": {"contents": [{"uri": uri, "mimeType": "application/json", "text": txt}]},
                    }
                raise ValueError(f"Unknown resource URI: {uri}")
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "error": {"code": -32601, "message": f"Method not found: {method}"},
            }
        except Exception as exc:
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "error": {"code": -32000, "message": str(exc)},
            }

    def serve_stdio(self, stdin: Optional[BinaryIO] = None, stdout: Optional[BinaryIO] = None) -> int:
        in_stream = stdin or sys.stdin.buffer
        out_stream = stdout or sys.stdout.buffer
        use_content_length = False

        while True:
            first_line = in_stream.readline()
            if not first_line:
                break
            stripped = first_line.strip()
            if not stripped:
                continue

            if stripped.lower().startswith(b"content-length:"):
                use_content_length = True
                try:
                    content_len = int(stripped.split(b":", 1)[1].strip())
                except ValueError:
                    continue
                # Consume headers until empty line
                while True:
                    hdr = in_stream.readline()
                    if not hdr or hdr in (b"\r\n", b"\n"):
                        break
                raw = in_stream.read(content_len)
            else:
                raw = stripped

            try:
                msg = json.loads(raw.decode("utf-8"))
            except ValueError:
                continue
            if not isinstance(msg, dict):
                continue
            resp = self.handle_request(msg)
            if resp is None:
                continue
            encoded = json.dumps(resp, ensure_ascii=False).encode("utf-8")
            if use_content_length:
                frame = f"Content-Length: {len(encoded)}\r\n\r\n".encode("ascii") + encoded
                out_stream.write(frame)
            else:
                out_stream.write(encoded + b"\n")
            out_stream.flush()
        return 0


def main() -> int:
    repo = Path(sys.argv[1]).resolve() if len(sys.argv) > 1 else Path.cwd()
    return MCPServer(repo).serve_stdio()


if __name__ == "__main__":
    raise SystemExit(main())
