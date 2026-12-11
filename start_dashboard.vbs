Set WshShell = CreateObject("WScript.Shell")
WshShell.CurrentDirectory = "C:\Users\Admin\.claude\Dashboard"
' Skip launching if something's already listening on 8000 (avoids stacking
' duplicate uvicorn instances if this runs more than once per session).
cmdLine = "cmd /c ""netstat -ano | findstr :8000 >nul || (.venv\Scripts\python.exe -m uvicorn app.main:app --host 127.0.0.1 --port 8000 >> data\server.log 2>&1)"""
WshShell.Run cmdLine, 0, True
