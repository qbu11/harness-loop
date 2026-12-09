#!/usr/bin/env python3
"""Unified multi-harness adapter layer: argv builders, reply/session parsers, live formatters.

Bridges `harness_registry.HarnessSpec` + `acp_bridge` with `loopctl.py` for:
- Built-in native trio: agy, claude, codex (100% backward compatible)
- Local multi-harness expansion: gemini, opencode, kimi, grok, zeroclaw
- Any Official ACP Registry preset or user/repo-configured ACP/CLI harness
"""

from __future__ import annotations

import json
import os
import shlex
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import acp_bridge as acp
import harness_registry as hreg

ACP_BRIDGE_PATH = Path(__file__).resolve().parent / "acp_bridge.py"


@dataclass
class InvocationPlan:
    """Resolved execution plan for a harness `consult` or `delegate` invocation."""

    harness: str
    transport: str  # native_cli | acp | acpx
    argv: list[str]
    readonly_enforcement: str  # cli_enforced | macos_sandbox_exec | acp_permission_and_sandbox | write
    env_unset: list[str] = field(default_factory=list)
    env_overrides: dict[str, str] = field(default_factory=dict)
    binary_path: str = ""
    fallback_note: str = ""


def _resolve_transport(spec: hreg.HarnessSpec, requested_transport: str | None) -> tuple[str, str]:
    """Return `(effective_transport, fallback_note)` validating against `spec.transports`."""
    req = str(requested_transport or "").strip().lower()
    if not req or req == "auto":
        eff = spec.default_transport
    else:
        if req not in hreg.VALID_TRANSPORTS:
            raise ValueError(f"Unsupported --transport {req!r}; choose from auto, native_cli, acp, acpx")
        if req not in spec.transports:
            raise ValueError(
                f"Harness {spec.id!r} does not support transport {req!r}; supported: {', '.join(spec.transports)}"
            )
        eff = req

    if eff == "acpx" and not hreg.detect_acpx_binary():
        if "acp" in spec.transports and (spec.acp_argv or spec.origin != "builtin"):
            return "acp", "acpx_not_installed_fallback_to_stdlib_acp"
        if "native_cli" in spec.transports:
            return "native_cli", "acpx_not_installed_fallback_to_native_cli"
        raise RuntimeError(f"Harness {spec.id!r} requested --transport acpx, but `acpx` is not installed")
    return eff, ""


def validate_harness_options(
    spec: hreg.HarnessSpec,
    *,
    mode: str,  # consult | delegate
    model: str = "",
    reasoning_effort: str = "",
    session_id: str = "",
    transport: str = "",
    allow_cooperative_readonly: bool = False,
) -> tuple[str, str]:
    """Fail-fast validation for harness trust, capabilities, and transport selection."""
    if not spec.trusted:
        raise PermissionError(
            f"Repo-defined harness {spec.id!r} is untrusted; pass `--trust-repo` or set "
            f"{hreg.TRUST_REPO_ENV}=1 to permit execution."
        )
    if mode == "delegate" and not spec.supports_write:
        raise ValueError(f"Harness {spec.id!r} is read-only and does not support write delegation")

    eff_transport, fb_note = _resolve_transport(spec, transport)

    # Strict fail-fast for options unsupported by `acpx` CLI (never silently drop!)
    if eff_transport == "acpx":
        if model:
            raise ValueError(f"`acpx` transport for {spec.id!r} does not support --model ({model!r}); use `--transport acp` or `--transport native_cli`")
        if reasoning_effort:
            raise ValueError(f"`acpx` transport for {spec.id!r} does not support --reasoning-effort ({reasoning_effort!r}); use `--transport acp` or `--transport native_cli`")

    # Strict fail-fast for explicit unsupported options on newly added/custom harnesses!
    if spec.id not in ("agy", "claude", "codex"):
        if model and not spec.supports_model:
            raise ValueError(f"Harness {spec.id!r} does not support explicit --model ({model!r})")
        if reasoning_effort and not spec.supports_reasoning_effort and eff_transport == "native_cli":
            raise ValueError(
                f"Harness {spec.id!r} does not support --reasoning-effort ({reasoning_effort!r}) on native_cli"
            )
        if session_id and not spec.supports_session_resume:
            raise ValueError(f"Harness {spec.id!r} does not support --session-id ({session_id!r}) resume")

    if mode == "consult" and eff_transport == "native_cli" and spec.readonly_tier == "sandbox_exec_required":
        if not acp.sandbox_exec_available() and not allow_cooperative_readonly:
            raise RuntimeError(
                f"Harness {spec.id!r} requires macOS sandbox-exec for read-only consult; "
                "pass --allow-cooperative-readonly to explicitly override on non-macOS hosts."
            )
    return eff_transport, fb_note


def _substitute_custom_argv(
    template: tuple[str, ...],
    *,
    binary: str,
    workdir: Path,
    prompt_text: str,
    model: str = "",
    session_id: str = "",
    reasoning_effort: str = "",
) -> list[str]:
    """Safe argv-element substitution for custom harnesses (ZERO shell interpolation!)."""
    mapping = {
        "{binary}": binary,
        "{workdir}": str(workdir),
        "{prompt}": prompt_text,
        "{model}": model,
        "{session_id}": session_id,
        "{reasoning_effort}": reasoning_effort,
    }
    argv: list[str] = [binary]
    for tok in template:
        if tok == "{binary}":
            continue
        replaced = tok
        for k, v in mapping.items():
            if k in replaced:
                replaced = replaced.replace(k, v)
        argv.append(replaced)
    return argv


def _build_acp_wrapper_argv(
    spec: hreg.HarnessSpec,
    binary: str,
    workdir: Path,
    prompt_text: str,
    *,
    readonly: bool,
    transport: str,
    session_id: str = "",
    model: str = "",
    reasoning_effort: str = "",
    timeout: int = 300,
    allow_cooperative_readonly: bool = False,
    extra_deny_write_paths: list[Path] | None = None,
    extra_deny_read_paths: list[Path] | None = None,
) -> list[str]:
    """Build supervised python `acp_bridge.py` CLI argv so ACP runs uniformly in consult, delegate, and tmux."""
    server_argv = [binary, *spec.acp_argv]
    argv = [
        sys.executable,
        str(ACP_BRIDGE_PATH),
        "--workdir",
        str(workdir),
        "--stream-jsonl",
        "--timeout",
        str(max(int(timeout or 300), 1)),
        "--cmd-json",
        json.dumps(server_argv, ensure_ascii=False),
        "--prompt",
        prompt_text,
    ]
    if readonly:
        argv.append("--readonly")
        for dp in extra_deny_write_paths or ():
            argv.extend(["--deny-write-path", str(dp)])
        for drp in extra_deny_read_paths or ():
            argv.extend(["--deny-read-path", str(drp)])
    if allow_cooperative_readonly:
        argv.append("--allow-cooperative-readonly")
    if session_id:
        argv.extend(["--session-id", session_id])
    if model:
        argv.extend(["--model", model])
    if reasoning_effort:
        argv.extend(["--reasoning-effort", reasoning_effort])
    if transport == "acpx" and spec.acpx_agent_name:
        argv.extend(["--acpx-agent", spec.acpx_agent_name])
        acpx_abs = hreg.detect_acpx_binary()
        if acpx_abs:
            argv.extend(["--acpx-bin", acpx_abs])
    return argv


def build_consult_invocation(
    spec: hreg.HarnessSpec,
    binary: str,
    workdir: Path,
    prompt_text: str,
    *,
    model: str = "",
    session_id: str = "",
    reasoning_effort: str = "",
    transport: str = "",
    timeout: int = 300,
    allow_cooperative_readonly: bool = False,
    extra_deny_write_paths: list[Path] | None = None,
    extra_deny_read_paths: list[Path] | None = None,
) -> InvocationPlan:
    """Build read-only consult invocation plan for any extended/ACP/custom harness."""
    eff_transport, fb_note = validate_harness_options(
        spec,
        mode="consult",
        model=model,
        reasoning_effort=reasoning_effort,
        session_id=session_id,
        transport=transport,
        allow_cooperative_readonly=allow_cooperative_readonly,
    )

    if eff_transport in ("acp", "acpx"):
        argv = _build_acp_wrapper_argv(
            spec,
            binary,
            workdir,
            prompt_text,
            readonly=True,
            transport=eff_transport,
            session_id=session_id,
            model=model,
            reasoning_effort=reasoning_effort,
            timeout=timeout,
            allow_cooperative_readonly=allow_cooperative_readonly,
            extra_deny_write_paths=extra_deny_write_paths,
            extra_deny_read_paths=extra_deny_read_paths,
        )
        return InvocationPlan(
            harness=spec.id,
            transport=eff_transport,
            argv=argv,
            readonly_enforcement="acp_permission_and_sandbox" if acp.sandbox_exec_available() else "acp_permission_only",
            env_unset=list(acp.GIT_INJECTION_ENV_VARS),
            binary_path=binary,
            fallback_note=fb_note,
        )

    # Native CLI builders for local non-trio harnesses + custom specs
    hid = spec.id
    raw_argv: list[str]
    if hid == "gemini":
        raw_argv = [binary, "-p", prompt_text, "-o", "stream-json", "--approval-mode", "plan", "--sandbox"]
        if model:
            raw_argv.extend(["-m", model])
        if session_id:
            raw_argv.extend(["-r", session_id])
        return InvocationPlan(
            harness=hid,
            transport="native_cli",
            argv=raw_argv,
            readonly_enforcement="cli_enforced",
            env_unset=list(acp.GIT_INJECTION_ENV_VARS),
            binary_path=binary,
            fallback_note=fb_note,
        )

    if hid == "kimi":
        # kimi 2.x forbids combining `-p` with `--plan`; wrap non-interactive consult in macOS sandbox-exec!
        raw_argv = [binary, "-p", prompt_text, "--output-format", "stream-json"]
        if model:
            raw_argv.extend(["-m", model])
        if session_id:
            raw_argv.extend(["-S", session_id])
        wrapped, enf = acp.wrap_readonly_sandbox_argv(
            raw_argv,
            workdir,
            allow_cooperative_readonly=allow_cooperative_readonly,
            extra_deny_write_paths=extra_deny_write_paths,
            extra_deny_read_paths=extra_deny_read_paths,
        )
        return InvocationPlan(
            harness=hid,
            transport="native_cli",
            argv=wrapped,
            readonly_enforcement=enf,
            env_unset=list(acp.GIT_INJECTION_ENV_VARS),
            binary_path=binary,
            fallback_note=fb_note,
        )

    if hid == "grok":
        raw_argv = [
            binary,
            "--cwd",
            str(workdir),
            "-p",
            prompt_text,
            "--output-format",
            "streaming-json",
            "--permission-mode",
            "plan",
        ]
        if model:
            raw_argv.extend(["-m", model])
        if reasoning_effort:
            raw_argv.extend(["--reasoning-effort", reasoning_effort])
        if session_id:
            raw_argv.extend(["-r", session_id])
        return InvocationPlan(
            harness=hid,
            transport="native_cli",
            argv=raw_argv,
            readonly_enforcement="cli_enforced",
            env_unset=list(acp.GIT_INJECTION_ENV_VARS),
            binary_path=binary,
            fallback_note=fb_note,
        )

    if hid == "opencode":
        raw_argv = [binary, "run", "--format", "json", "--dir", str(workdir), "--agent", "plan"]
        if model:
            raw_argv.extend(["-m", model])
        if reasoning_effort:
            raw_argv.extend(["--variant", reasoning_effort])
        if session_id:
            raw_argv.extend(["-s", session_id])
        raw_argv.extend(["--", prompt_text])
        wrapped, enf = acp.wrap_readonly_sandbox_argv(
            raw_argv,
            workdir,
            allow_cooperative_readonly=allow_cooperative_readonly,
            extra_deny_write_paths=extra_deny_write_paths,
            extra_deny_read_paths=extra_deny_read_paths,
        )
        return InvocationPlan(
            harness=hid,
            transport="native_cli",
            argv=wrapped,
            readonly_enforcement=enf,
            env_unset=list(acp.GIT_INJECTION_ENV_VARS),
            binary_path=binary,
            fallback_note=fb_note,
        )

    if hid == "zeroclaw":
        raw_argv = [binary, "agent", "-m", prompt_text]
        if model:
            raw_argv.extend(["--model", model])
        wrapped, enf = acp.wrap_readonly_sandbox_argv(
            raw_argv,
            workdir,
            allow_cooperative_readonly=allow_cooperative_readonly,
            extra_deny_write_paths=extra_deny_write_paths,
            extra_deny_read_paths=extra_deny_read_paths,
        )
        return InvocationPlan(
            harness=hid,
            transport="native_cli",
            argv=wrapped,
            readonly_enforcement=enf,
            env_unset=list(acp.GIT_INJECTION_ENV_VARS),
            binary_path=binary,
            fallback_note=fb_note,
        )

    if spec.custom_consult_argv:
        raw_argv = _substitute_custom_argv(
            spec.custom_consult_argv,
            binary=binary,
            workdir=workdir,
            prompt_text=prompt_text,
            model=model,
            session_id=session_id,
            reasoning_effort=reasoning_effort,
        )
        if spec.readonly_tier == "cli_enforced":
            return InvocationPlan(
                harness=hid,
                transport="native_cli",
                argv=raw_argv,
                readonly_enforcement="cli_enforced",
                env_unset=list(acp.GIT_INJECTION_ENV_VARS),
                binary_path=binary,
                fallback_note=fb_note,
            )
        wrapped, enf = acp.wrap_readonly_sandbox_argv(
            raw_argv,
            workdir,
            allow_cooperative_readonly=allow_cooperative_readonly,
            extra_deny_write_paths=extra_deny_write_paths,
            extra_deny_read_paths=extra_deny_read_paths,
        )
        return InvocationPlan(
            harness=hid,
            transport="native_cli",
            argv=wrapped,
            readonly_enforcement=enf,
            env_unset=list(acp.GIT_INJECTION_ENV_VARS),
            binary_path=binary,
            fallback_note=fb_note,
        )

    raise ValueError(f"Harness {hid!r} has no native_cli consult builder; use `--transport acp`")


def build_delegate_invocation(
    spec: hreg.HarnessSpec,
    binary: str,
    workdir: Path,
    prompt_text: str,
    *,
    model: str = "",
    session_id: str = "",
    reasoning_effort: str = "",
    sandbox: str = "workspace-write",
    transport: str = "",
    timeout: int = 600,
) -> InvocationPlan:
    """Build write delegation invocation plan for any extended/ACP/custom harness."""
    eff_transport, fb_note = validate_harness_options(
        spec,
        mode="delegate",
        model=model,
        reasoning_effort=reasoning_effort,
        session_id=session_id,
        transport=transport,
    )

    if eff_transport in ("acp", "acpx"):
        if sandbox != "danger-full-access":
            raise ValueError(
                f"Transport `{eff_transport}` for write delegation ({spec.id!r}) cannot enforce OS `workspace-write` "
                "sandboxing; pass `--sandbox danger-full-access` explicitly or use a natively sandboxed `--transport native_cli`."
            )
        argv = _build_acp_wrapper_argv(
            spec,
            binary,
            workdir,
            prompt_text,
            readonly=False,
            transport=eff_transport,
            session_id=session_id,
            model=model,
            reasoning_effort=reasoning_effort,
            timeout=timeout,
        )
        return InvocationPlan(
            harness=spec.id,
            transport=eff_transport,
            argv=argv,
            readonly_enforcement="write",
            binary_path=binary,
            fallback_note=fb_note,
        )

    hid = spec.id
    if hid == "gemini":
        approval = "yolo" if sandbox == "danger-full-access" else "auto_edit"
        raw_argv = [binary, "-p", prompt_text, "-o", "stream-json", "--approval-mode", approval]
        if sandbox != "danger-full-access":
            raw_argv.append("--sandbox")
        if model:
            raw_argv.extend(["-m", model])
        if session_id:
            raw_argv.extend(["-r", session_id])
        return InvocationPlan(harness=hid, transport="native_cli", argv=raw_argv, readonly_enforcement="write", binary_path=binary, fallback_note=fb_note)

    # Native non-trio write CLIs without OS workspace-write sandbox MUST NOT silently ignore `--sandbox workspace-write`!
    if sandbox != "danger-full-access":
        raise ValueError(
            f"Harness {hid!r} (`native_cli` delegate) has no OS-enforced `workspace-write` sandbox; "
            "pass `--sandbox danger-full-access` explicitly or use a natively sandboxed harness (codex/claude/agy/gemini)."
        )

    if hid == "kimi":
        raw_argv = [binary, "-p", prompt_text, "--output-format", "stream-json"]
        raw_argv.append("--auto" if sandbox == "danger-full-access" else "--yolo")
        if model:
            raw_argv.extend(["-m", model])
        if session_id:
            raw_argv.extend(["-S", session_id])
        return InvocationPlan(harness=hid, transport="native_cli", argv=raw_argv, readonly_enforcement="write", binary_path=binary, fallback_note=fb_note)

    if hid == "grok":
        pmode = "bypassPermissions" if sandbox == "danger-full-access" else "acceptEdits"
        raw_argv = [
            binary,
            "--cwd",
            str(workdir),
            "-p",
            prompt_text,
            "--output-format",
            "streaming-json",
            "--permission-mode",
            pmode,
        ]
        if model:
            raw_argv.extend(["-m", model])
        if reasoning_effort:
            raw_argv.extend(["--reasoning-effort", reasoning_effort])
        if session_id:
            raw_argv.extend(["-r", session_id])
        return InvocationPlan(harness=hid, transport="native_cli", argv=raw_argv, readonly_enforcement="write", binary_path=binary, fallback_note=fb_note)

    if hid == "opencode":
        raw_argv = [binary, "run", "--format", "json", "--dir", str(workdir)]
        if sandbox == "danger-full-access":
            raw_argv.append("--auto")
        if model:
            raw_argv.extend(["-m", model])
        if reasoning_effort:
            raw_argv.extend(["--variant", reasoning_effort])
        if session_id:
            raw_argv.extend(["-s", session_id])
        raw_argv.extend(["--", prompt_text])
        return InvocationPlan(harness=hid, transport="native_cli", argv=raw_argv, readonly_enforcement="write", binary_path=binary, fallback_note=fb_note)

    if hid == "zeroclaw":
        raw_argv = [binary, "agent", "-m", prompt_text]
        if model:
            raw_argv.extend(["--model", model])
        return InvocationPlan(harness=hid, transport="native_cli", argv=raw_argv, readonly_enforcement="write", binary_path=binary, fallback_note=fb_note)

    if spec.custom_delegate_argv:
        raw_argv = _substitute_custom_argv(
            spec.custom_delegate_argv,
            binary=binary,
            workdir=workdir,
            prompt_text=prompt_text,
            model=model,
            session_id=session_id,
            reasoning_effort=reasoning_effort,
        )
        return InvocationPlan(harness=hid, transport="native_cli", argv=raw_argv, readonly_enforcement="write", binary_path=binary, fallback_note=fb_note)

    raise ValueError(f"Harness {hid!r} has no native_cli delegate builder; use `--transport acp`")


def _extract_text_from_content_blocks(blocks: Any) -> str:
    if isinstance(blocks, str):
        return blocks
    if isinstance(blocks, dict):
        if isinstance(blocks.get("text"), str):
            return blocks["text"]
        if isinstance(blocks.get("content"), (str, list, dict)):
            return _extract_text_from_content_blocks(blocks["content"])
        return ""
    if isinstance(blocks, list):
        parts: list[str] = []
        for b in blocks:
            if isinstance(b, str):
                parts.append(b)
            elif isinstance(b, dict):
                btype = str(b.get("type") or "")
                if btype in ("text", "output_text", "") and isinstance(b.get("text"), str):
                    parts.append(b["text"])
        return "".join(parts)
    return ""


def extract_extended_reply_and_session(
    harness: str,
    stdout_text: str,
    *,
    reply_file: Path | None = None,
) -> tuple[str, str]:
    """Parse reply text and session_id from ACP JSONL or any of the 5 new local harnesses."""
    session_id = ""
    acp_result_text = ""
    acp_chunks: list[str] = []
    assistant_chunks: list[str] = []
    final_result_text = ""
    plain_lines: list[str] = []

    acp_failed = False
    structured_json_seen = False
    for raw_line in (stdout_text or "").split("\n"):
        line = raw_line.rstrip("\r").strip()
        if not line:
            continue
        if not line.startswith("{"):
            # Skip noisy Node warnings
            if line.startswith("(node:") or line.startswith("(Use `node") or "ExperimentalWarning" in line:
                continue
            plain_lines.append(line)
            continue
        try:
            obj = json.loads(line)
        except json.JSONDecodeError:
            # Never turn malformed/truncated JSONL structured frames into fabricated plain-text replies!
            continue
        if not isinstance(obj, dict):
            continue
        structured_json_seen = True

        # Capture session_id across all known schemas (ACP, gemini, opencode, kimi, grok)
        for skey in ("session_id", "sessionId", "sessionID", "thread_id", "conversation_id"):
            sv = obj.get(skey)
            if isinstance(sv, str) and sv.strip():
                session_id = sv.strip()
                break
        if not session_id and isinstance(obj.get("part"), dict):
            sv2 = obj["part"].get("sessionID") or obj["part"].get("session_id")
            if isinstance(sv2, str) and sv2.strip():
                session_id = sv2.strip()

        etype = str(obj.get("type") or "")
        # 1. Normalized ACP bridge events
        if etype == "acp_result":
            if obj.get("ok") is False:
                acp_failed = True
                acp_result_text = ""
                continue
            if isinstance(obj.get("text"), str) and obj["text"].strip():
                acp_result_text = obj["text"].strip()
            continue
        if etype == "acp_update":
            if obj.get("sessionUpdate") == "agent_message_chunk":
                txt = acp._extract_acp_update_text(obj.get("update") or {})
                if txt:
                    acp_chunks.append(txt)
            continue
        if etype == "acp_session":
            continue

        # 2. Gemini CLI stream-json: {"type": "message", "role": "assistant", "content": "...", "delta": true}
        #    or {"type": "result", "response": "..."}
        if etype == "message" and str(obj.get("role") or "") == "assistant":
            txt = _extract_text_from_content_blocks(obj.get("content"))
            if txt:
                assistant_chunks.append(txt)
            continue
        if etype == "result":
            for rk in ("result", "response", "text", "output"):
                rv = obj.get(rk)
                if isinstance(rv, str) and rv.strip():
                    final_result_text = rv.strip()
                    break
            continue

        # 3. OpenCode `run --format json`: {"type": "text", "part": {"type": "text", "text": "..."}}
        if etype == "text":
            part = obj.get("part") if isinstance(obj.get("part"), dict) else {}
            txt = str(part.get("text") or obj.get("text") or "")
            if txt:
                assistant_chunks.append(txt)
            continue

        # 4. Kimi / Grok / Claude-style stream-json:
        #    {"type": "assistant", "message": {"content": [...]}}
        #    or {"type": "content_block_delta", "delta": {"text": "..."}}
        if etype == "assistant":
            msg = obj.get("message") if isinstance(obj.get("message"), dict) else obj
            txt = _extract_text_from_content_blocks(msg.get("content") or msg.get("text"))
            if txt:
                assistant_chunks.append(txt)
            continue
        if etype in ("content_block_delta", "text_delta", "message_delta"):
            delta = obj.get("delta") if isinstance(obj.get("delta"), dict) else obj
            txt = str(delta.get("text") or "")
            if txt:
                assistant_chunks.append(txt)
            continue
        if etype == "item.completed":
            item = obj.get("item") if isinstance(obj.get("item"), dict) else {}
            if item.get("type") in ("agent_message", "assistant_message", "text") and isinstance(item.get("text"), str):
                assistant_chunks.append(item["text"])
            continue
        # Generic fallback: {"role": "assistant", "content": ...}
        if str(obj.get("role") or "") == "assistant":
            txt = _extract_text_from_content_blocks(obj.get("content") or obj.get("text"))
            if txt:
                assistant_chunks.append(txt)

    if acp_failed:
        return "", session_id
    if acp_result_text:
        return acp_result_text, session_id
    if acp_chunks:
        return "".join(acp_chunks).strip(), session_id
    if final_result_text:
        return final_result_text, session_id
    if assistant_chunks:
        joined = "".join(assistant_chunks).strip()
        if joined:
            return joined, session_id
    if reply_file and reply_file.exists():
        try:
            rf = reply_file.read_text(encoding="utf-8", errors="replace").strip()
            if rf:
                return rf, session_id
        except OSError:
            pass
    if structured_json_seen:
        return "", session_id
    return "\n".join(plain_lines).strip(), session_id


def format_extended_live_stream_line(harness: str, raw_line: str) -> str | None:
    """Render concise human-readable line for tmux panes across ACP & all 8 harnesses."""
    line = raw_line.strip()
    if not line:
        return None
    if not line.startswith("{"):
        return line[:220]
    try:
        obj = json.loads(line)
    except json.JSONDecodeError:
        return line[:220]
    if not isinstance(obj, dict):
        return None

    etype = str(obj.get("type") or "")
    if etype == "acp_session":
        return f"[{harness}:acp] session={obj.get('session_id', '')}"
    if etype == "acp_result":
        txt = str(obj.get("text") or "").strip().splitlines()
        preview = txt[0][:160] if txt else "done"
        return f"[{harness}:acp:done] {preview}"
    if etype == "acp_update":
        su = str(obj.get("sessionUpdate") or "")
        upd = obj.get("update") if isinstance(obj.get("update"), dict) else {}
        if su == "agent_message_chunk":
            t = acp._extract_acp_update_text(upd).strip()
            return f"[{harness}] {t[:180]}" if t else None
        if su in ("tool_call", "tool_call_update"):
            title = str(upd.get("title") or upd.get("kind") or "tool")
            status = str(upd.get("status") or "")
            return f"[{harness}:tool] {title} {status}".strip()[:180]
        return None
    if etype == "text":
        part = obj.get("part") if isinstance(obj.get("part"), dict) else {}
        t = str(part.get("text") or obj.get("text") or "").strip()
        return f"[{harness}] {t[:180]}" if t else None
    if etype in ("message", "assistant"):
        msg = obj.get("message") if isinstance(obj.get("message"), dict) else obj
        t = _extract_text_from_content_blocks(msg.get("content") or msg.get("text")).strip()
        return f"[{harness}] {t[:180]}" if t else None
    if etype == "result":
        for rk in ("result", "response", "text"):
            if isinstance(obj.get(rk), str) and obj[rk].strip():
                return f"[{harness}:done] {obj[rk].strip().splitlines()[0][:160]}"
    return None


def build_native_resume_command(spec: hreg.HarnessSpec, workdir: Path, session_id: str) -> str:
    """Generate shell-safe copy-pasteable native terminal resume command for any harness."""
    if not session_id:
        return ""
    wd_q = shlex.quote(str(workdir))
    sid_q = shlex.quote(str(session_id))
    hid = spec.id
    if hid == "agy":
        return f"cd {wd_q} && agy --resume {sid_q}"
    if hid == "claude":
        return f"cd {wd_q} && claude --resume {sid_q}"
    if hid == "codex":
        return f"cd {wd_q} && codex resume {sid_q}"
    if hid == "gemini":
        return f"cd {wd_q} && gemini -r {sid_q}"
    if hid == "opencode":
        return f"cd {wd_q} && opencode run -s {sid_q} --dir {wd_q}"
    if hid == "kimi":
        return f"cd {wd_q} && kimi -S {sid_q}"
    if hid == "grok":
        return f"cd {wd_q} && grok --cwd {wd_q} -r {sid_q}"
    if "acp" in spec.transports:
        return f"python3 {shlex.quote(str(ACP_BRIDGE_PATH))} --workdir {wd_q} --session-id {sid_q} ..."
    return ""
