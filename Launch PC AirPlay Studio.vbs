Option Explicit

Dim fso, sh, projectDir, pythonw, entryPyw, cmd
Set fso = CreateObject("Scripting.FileSystemObject")
Set sh  = CreateObject("WScript.Shell")

projectDir = fso.GetParentFolderName(WScript.ScriptFullName)
entryPyw   = fso.BuildPath(projectDir, "AirPlay.pyw")
pythonw    = fso.BuildPath(projectDir, ".venv\Scripts\pythonw.exe")

If Not fso.FileExists(entryPyw) Then
    MsgBox "Could not find AirPlay.pyw in:" & vbCrLf & projectDir, vbCritical, "PC AirPlay Studio"
    WScript.Quit 1
End If

sh.CurrentDirectory = projectDir

If fso.FileExists(pythonw) Then
    cmd = Chr(34) & pythonw & Chr(34) & " " & Chr(34) & entryPyw & Chr(34)
    sh.Run cmd, 0, False
Else
    On Error Resume Next
    cmd = "pythonw.exe " & Chr(34) & entryPyw & Chr(34)
    sh.Run cmd, 0, False
    If Err.Number <> 0 Then
        Err.Clear
        MsgBox "Python virtual environment (.venv) was not found in:" & vbCrLf & projectDir & vbCrLf & vbCrLf & _
               "Run PC-AirPlay-Studio-Setup.exe or create .venv first (see README.md).", _
               vbExclamation, "PC AirPlay Studio"
        WScript.Quit 1
    End If
    On Error GoTo 0
End If
