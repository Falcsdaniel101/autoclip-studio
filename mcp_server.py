"""AutoClip Studio MCP server launcher (stdio). Registered in Claude Code by tools/register_mcp.ps1.

Usage: <venv python> mcp_server.py           -> speaks MCP over stdin/stdout
       <venv python> mcp_server.py --check   -> verifies the installation and exits"""
import os
import sys

ROOT = os.path.dirname(os.path.abspath(__file__))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)
os.environ.setdefault("PYTHONUTF8", "1")  # child processes (the headless backend) inherit UTF-8 mode
for _stream in (sys.stdout, sys.stderr):  # this interpreter: accents in --check/--help even without PYTHONUTF8
    try:
        _stream.reconfigure(encoding="utf-8", errors="replace")
    except (AttributeError, ValueError):
        pass

from takecut.mcp_server import main  # noqa: E402

if __name__ == "__main__":
    sys.exit(main())
