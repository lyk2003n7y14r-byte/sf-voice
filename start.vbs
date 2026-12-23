Set fso = CreateObject("Scripting.FileSystemObject")
dir = fso.GetParentFolderName(WScript.ScriptFullName)
Set WshShell = CreateObject("WScript.Shell")
WshShell.CurrentDirectory = dir
WshShell.Run """pythonw.exe"" """ & dir & "\sf_voice.py""", 0, False
