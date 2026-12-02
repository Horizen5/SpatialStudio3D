' Spatial Studio 3D launcher - starts the desktop app with a hidden console,
' so only the glass workbench window appears (no black cmd box).
' Double-click this file when the app is not already running in the tray.
Option Explicit
Dim fso, sh, root, py, script
Set fso = CreateObject("Scripting.FileSystemObject")
root = fso.GetParentFolderName(WScript.ScriptFullName)
py = root & "\.venv\Scripts\python.exe"
script = root & "\desktop_app.py"

If Not fso.FileExists(py) Then
  MsgBox "Python venv not found:" & vbCrLf & py, 16, "Spatial Studio 3D"
  WScript.Quit 1
End If

Set sh = CreateObject("WScript.Shell")
sh.CurrentDirectory = root
' 0 = hidden window, False = do not wait for exit
sh.Run """" & py & """ """ & script & """", 0, False
