Set ws = CreateObject("WScript.Shell")
baseDir = CreateObject("Scripting.FileSystemObject").GetParentFolderName(WScript.ScriptFullName)
ws.CurrentDirectory = baseDir
ws.Run "pythonw """ & baseDir & "\app.py""", 1, False
