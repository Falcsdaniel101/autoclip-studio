@echo off
rem Inicia só o serviço do AutoClip Studio em segundo plano (sem janela). O Claude (MCP) se conecta a ele, e as
rem tarefas continuam mesmo depois que a conversa com o Claude termina. Ele encerra sozinho após 30 min sem uso.
cd /d "%~dp0"
start "" "%~dp0.venv\Scripts\pythonw.exe" "%~dp0app.py" --headless
