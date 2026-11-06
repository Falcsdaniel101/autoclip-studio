"""Real end-to-end validation through the AutoClip Studio MCP server (official SDK client over stdio).

    .venv\\Scripts\\python.exe tools\\mcp_e2e.py [--home DIR] [--out DIR]

Uses a disposable app home (default tests/output_e2e/home) so the user's real settings are never touched,
configures 5 avatar profiles + 5 folders (tests/fixtures/avatars), processes them via MCP, polls until done,
then exercises cancel / retry / failure / path-security and writes tests/output_e2e/mcp_e2e_result.json."""
from __future__ import annotations

import argparse
import asyncio
import base64
import json
import os
import shutil
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
FIXTURES = ROOT / "tests" / "fixtures" / "avatars"

PROFILES = {
    "Avatar 1": {"captions": {"style": "tiktok", "highlight_color": "#FFE500", "stroke": 6, "stroke_color": "#000000",
                              "position": {"y": 0.62}},
                 "headline": {"enabled": True, "text": "Ninguém te contou isso 😴\nSono e fome", "bg_color": "#FFFFFF",
                              "text_color": "#000000"},
                 "transitions": {"order": ["dissolve"]}, "arrow": {"enabled": True, "mode": "last", "last_seconds": 4}},
    "Avatar 2": {"captions": {"style": "karaoke", "highlight_color": "#2BD96B", "stroke": 4, "position": {"y": 0.70}},
                 "headline": {"enabled": True, "text": "Stop scrolling 💸", "bg_color": "#FFE500", "text_color": "#000000"},
                 "transitions": {"order": ["slideleft", "flash"]}, "export": {"speed": 1.2},
                 "arrow": {"enabled": True, "mode": "first", "first_seconds": 3}},
    "Avatar 3": {"format": {"orientation": "vertical", "fit_mode": "blur"},
                 "captions": {"style": "box", "highlight_color": "#FF3B5C", "position": {"y": 0.66}},
                 "headline": {"enabled": True, "text": "3 erros comuns ⚠️", "bg_color": "#FF3B5C", "text_color": "#FFFFFF"},
                 "transitions": {"order": ["zoomin", "zoomout"]}, "cut": {"preset": "aggressive"},
                 "arrow": {"enabled": True, "mode": "custom", "custom_ranges": "2-4, 8-10"}},
    "Avatar 4": {"format": {"orientation": "horizontal"},
                 "captions": {"style": "word", "text_color": "#FFFFFF", "stroke": 8, "position": {"y": 0.80}},
                 "headline": {"enabled": False}, "transitions": {"order": ["hblur", "slideup"]},
                 "arrow": {"enabled": True, "mode": "entire"}},
    "Avatar 5": {"captions": {"style": "classic", "case": "none", "stroke": 3, "position": {"y": 0.75}},
                 "headline": {"enabled": True, "text": "Ordem natural dos takes 🎬", "bg_color": "", "text_color": "#FFFFFF"},
                 "transitions": {"order": ["cut"]}, "cut": {"preset": "conservative"}, "arrow": {"enabled": False}},
}
FOLDERS = {"Avatar1": ("Avatar 1", ""), "Avatar2": ("Avatar 2", "en"), "Avatar3": ("Avatar 3", ""),
           "Avatar4": ("Avatar 4", "en"), "Avatar5": ("Avatar 5", "")}


def log(msg: str) -> None:
    print(time.strftime("%H:%M:%S"), msg, flush=True)


async def main(home: Path, out: Path) -> int:
    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client

    for d in (home, out):
        if d.exists():
            shutil.rmtree(d)
        d.mkdir(parents=True)
    (home / "config").mkdir()
    (home / "config" / "app_config.json").write_text(json.dumps({
        "mcp_allowed_roots": [str(ROOT)], "output_dir": str(out / "videos"), "ui_language": "pt-BR",
        "engine": "whisper", "whisper_model": "base", "backend_idle_minutes": 10}, ensure_ascii=False), encoding="utf-8")
    (out / "videos").mkdir()
    (out / "empty_folder").mkdir()
    env = {**os.environ, "AUTOCLIP_HOME": str(home), "TAKECUT_HOME": str(home), "HF_HUB_OFFLINE": "1",
           "PYTHONUTF8": "1", "AUTOCLIP_NO_SHELL_OPEN": "1", "AUTOCLIP_CAPCUT_DISABLE": "1"}
    params = StdioServerParameters(command=sys.executable, args=[str(ROOT / "mcp_server.py")], env=env, cwd=str(ROOT))
    result: dict = {"home": str(home), "out": str(out), "steps": []}
    errlog = open(out / "mcp_server_stderr.log", "w", encoding="utf-8")

    async with stdio_client(params, errlog=errlog) as (read, write):
        async with ClientSession(read, write) as s:
            init = await s.initialize()
            tools = sorted(t.name for t in (await s.list_tools()).tools)
            log(f"initialize OK: {init.server_info.name} {init.server_info.version}; {len(tools)} tools")
            result["server"] = {"name": init.server_info.name, "version": init.server_info.version, "tools": tools}

            async def call(name: str, args: dict | None = None, *, expect_error: bool = False, timeout: float = 240):
                r = await s.call_tool(name, args or {}, read_timeout_seconds=timeout)
                sc = r.structured_content
                if r.is_error != expect_error:
                    text = r.content[0].text if r.content else ""
                    raise RuntimeError(f"{name} is_error={r.is_error} (esperado {expect_error}): {sc or text}")
                result["steps"].append({"tool": name, "args": args or {}, "is_error": r.is_error,
                                        "result": sc if sc is not None else [c.type for c in r.content]})
                return r

            st = (await call("get_app_status")).structured_content
            log(f"backend: mode={st.get('mode')} pid={st.get('pid')} engine={st.get('engine')}")
            for name, patch in PROFILES.items():
                await call("create_or_update_profile", {"name": name, "settings_patch": patch, "base": "defaults"})
            for folder, (profile, lang) in FOLDERS.items():
                await call("add_video_folder", {"path": str(FIXTURES / folder)})
                await call("assign_profile", {"folder": folder, "profile": profile})
                await call("set_folder_language", {"folder": folder, "language": lang})
            await call("update_app_settings", {"settings_patch": {"audio": {"language": "pt"}}})
            folders = (await call("list_video_folders")).structured_content
            result["folders"] = folders
            await call("get_app_settings")
            await call("list_profiles")
            prev = await call("preview_video_settings", {"folder": "Avatar1"})
            for c in prev.content:
                if c.type == "image":
                    (out / "preview_Avatar1.png").write_bytes(base64.b64decode(c.data))
            log("preview saved")

            started = (await call("process_all_videos")).structured_content
            jobs = [j["id"] for j in (started.get("jobs") or [])]
            dup = (await call("process_video_folder", {"folder": "Avatar1"})).structured_content
            result["duplicate_check"] = dup
            log(f"started {len(jobs)} jobs: {jobs}")
            final: dict[str, dict] = {}
            t0 = time.time()
            while len(final) < len(jobs) and time.time() - t0 < 3600:
                for jid in jobs:
                    if jid in final:
                        continue
                    j = (await call("get_job_status", {"job_id": jid, "wait_seconds": 10})).structured_content
                    job = j.get("job") or j
                    if job.get("state") in ("done", "failed", "cancelled"):
                        final[jid] = job
                        log(f"{job.get('name')}: {job.get('state')} -> {job.get('output')} {job.get('error') or ''}")
            result["jobs"] = final
            result["list_jobs"] = (await call("list_jobs", {"limit": 20})).structured_content
            result["logs_sample"] = (await call("get_job_logs", {"job_id": jobs[0], "tail": 40})).structured_content
            result["outputs"] = (await call("list_outputs", {"limit": 20})).structured_content

            # cancel: queue the same folder twice (force) and cancel the queued one
            a = (await call("process_video_folder", {"folder": "Avatar5", "force": True})).structured_content
            b = (await call("process_video_folder", {"folder": "Avatar4", "force": True})).structured_content
            bid = (b.get("job") or b)["id"]
            result["cancel"] = (await call("cancel_job", {"job_id": bid})).structured_content
            aid = (a.get("job") or a)["id"]
            while True:
                j = (await call("get_job_status", {"job_id": aid, "wait_seconds": 15})).structured_content
                if (j.get("job") or j).get("state") in ("done", "failed", "cancelled"):
                    break
            result["retry"] = (await call("retry_job", {"job_id": bid})).structured_content
            rid = (result["retry"].get("job") or result["retry"])["id"]
            while True:
                j = (await call("get_job_status", {"job_id": rid, "wait_seconds": 15})).structured_content
                if (j.get("job") or j).get("state") in ("done", "failed", "cancelled"):
                    result["retry_final"] = j.get("job") or j
                    break

            # failure: empty folder inside the allowed roots
            r = await s.call_tool("add_video_folder", {"path": str(out / "empty_folder")})
            result["empty_folder_add"] = {"is_error": r.is_error, "result": r.structured_content}
            if not r.is_error:
                p = await s.call_tool("process_video_folder", {"folder": str(out / "empty_folder")})
                result["empty_folder_process"] = {"is_error": p.is_error, "result": p.structured_content}

            # security
            sec = {}
            for label, path in {"outside_roots": "C:\\Windows", "traversal": str(ROOT / ".." / ".." / "Windows"),
                                "unc": "\\\\server\\share\\videos", "missing": str(ROOT / "nao_existe_xyz")}.items():
                r = await s.call_tool("add_video_folder", {"path": path})
                sec[label] = {"is_error": r.is_error, "error": (r.structured_content or {}).get("error") or
                              (r.content[0].text if r.content else "")}
            r = await s.call_tool("update_app_settings", {"app_patch": {"ffmpeg_path": "C:\\evil.exe"}})
            sec["ffmpeg_path_blocked"] = {"is_error": r.is_error}
            r = await s.call_tool("cancel_all_jobs", {})
            sec["cancel_all_without_confirm"] = {"is_error": r.is_error}
            result["security"] = sec
            result["open_output_folder"] = (await call("open_output_folder")).structured_content
            st = (await call("get_app_status")).structured_content
            result["backend_pid"] = st.get("pid")

    errlog.close()
    (out / "mcp_e2e_result.json").write_text(json.dumps(result, ensure_ascii=False, indent=1, default=str), encoding="utf-8")
    ok = sum(1 for j in result["jobs"].values() if j.get("state") == "done")
    log(f"done: {ok}/{len(result['jobs'])} jobs done; result -> {out / 'mcp_e2e_result.json'}")
    return 0 if ok == len(FOLDERS) else 1


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--home", default=str(ROOT / "tests" / "output_e2e" / "home"))
    ap.add_argument("--out", default=str(ROOT / "tests" / "output_e2e" / "run"))
    a = ap.parse_args()
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    sys.exit(asyncio.run(main(Path(a.home), Path(a.out))))
