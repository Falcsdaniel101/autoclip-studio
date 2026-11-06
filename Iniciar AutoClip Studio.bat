@echo off
rem Abre o AutoClip Studio (janela do aplicativo). Se o serviço já estiver rodando (ex.: iniciado pelo Claude via MCP),
rem a janela se conecta a ele.
cd /d "%~dp0"
start "" "%~dp0.venv\Scripts\pythonw.exe" "%~dp0app.py"
