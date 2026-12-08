Option Explicit
Dim fso, sh, base, pyw
Set fso = CreateObject("Scripting.FileSystemObject")
Set sh  = CreateObject("WScript.Shell")
base = fso.GetParentFolderName(WScript.ScriptFullName)
pyw  = base & "\.venv\Scripts\pythonw.exe"
If Not fso.FileExists(pyw) Then
    MsgBox "Not found: " & pyw & vbCrLf & "Please run install.bat first.", 48, "ADB Data Manager"
    WScript.Quit 1
End If
sh.CurrentDirectory = base
sh.Run """" & pyw & """ app.py", 0, False