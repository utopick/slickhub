Set fso = CreateObject("Scripting.FileSystemObject")
hubDir = fso.GetParentFolderName(fso.GetParentFolderName(WScript.ScriptFullName))
Set sh = CreateObject("WScript.Shell")
sh.Run "cmd /c cd /d """ & hubDir & """ && uv run uvicorn server:app --host 0.0.0.0 --port 8765", 0, False
