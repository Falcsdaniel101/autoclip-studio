# Contributing to AutoClip Studio

Thank you for your interest in contributing to AutoClip Studio! Bug reports, documentation improvements, and pull requests are welcome.

## Development Setup (Windows 10/11)

1. Install **Python 3.10 (64-bit)**, **Git**, and **FFmpeg 6+ "full"** on `PATH` (`winget install Gyan.FFmpeg`). Install **Node.js** if you are working on the timeline integration.
2. Fork and clone the repository, then create a virtual environment:

```powershell
git clone https://github.com/Falcsdaniel101/autoclip-studio.git
cd autoclip-studio
py -3.10 -m venv .venv
.venv\Scripts\python.exe -m pip install -r requirements-lock.txt
```

*(If any pinned wheel fails to install on your environment, install `requirements.txt` and then `pip install mcp onnxruntime`.)*

## Running the Test Suite

Run the full `pytest` suite (uses synthetic fixtures in `tests/fixtures/` and isolated temporary homes, so your personal configuration is never touched):

```powershell
.venv\Scripts\python.exe -m pytest tests -q
```

To run faster unit tests only (skipping end-to-end FFmpeg/Whisper/UI tests marked `slow`):

```powershell
.venv\Scripts\python.exe -m pytest tests -m "not slow" -q
```

You can also verify the MCP server entrypoint without starting the background service:

```powershell
.venv\Scripts\python.exe mcp_server.py --check
```

## Opening an Issue

- Check existing issues first to avoid duplicates.
- Include your Windows version, Python version, FFmpeg version, and steps to reproduce.
- If reporting a processing or export failure, attach the relevant error message or anonymized diagnostic output (never include personal API keys or private paths).

## Submitting a Pull Request

1. Create a focused branch from `main` (e.g., `fix/caption-alignment` or `docs/mcp-setup`).
2. Keep changes scoped to one problem or feature and follow the existing code style.
3. Run `.venv\Scripts\python.exe -m pytest tests -q` and make sure all tests pass before opening the PR.
4. Describe what changed, why, and how you tested it in the pull request description.
