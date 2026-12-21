Option Explicit

Dim shell
Dim fso
Dim baseDir
Dim command
Dim executable
Dim python
Dim environment
Dim runtimeReady

Set shell = CreateObject("WScript.Shell")
Set fso = CreateObject("Scripting.FileSystemObject")

baseDir = fso.GetParentFolderName(WScript.ScriptFullName)
shell.CurrentDirectory = baseDir
Set environment = shell.Environment("PROCESS")
environment("YARA_PROJECT_ROOT") = baseDir
environment("YARA_BASE_DIR") = baseDir
If Not fso.FileExists(environment("YARA_PYTHON")) Then environment("YARA_PYTHON") = ""
python = fso.BuildPath(baseDir, ".venv\Scripts\python.exe")
runtimeReady = False
If fso.FolderExists(fso.BuildPath(baseDir, ".runtime")) Then
    If fso.FileExists(fso.BuildPath(baseDir, ".runtime\python.exe")) Then
        command = Chr(34) & fso.BuildPath(baseDir, ".runtime\python.exe") & Chr(34) & " -I -B " & Chr(34) & fso.BuildPath(baseDir, "scripts\check_runtime.py") & Chr(34)
        On Error Resume Next
        runtimeReady = (shell.Run(command, 0, True) = 0)
        If Err.Number <> 0 Then runtimeReady = False
        On Error GoTo 0
    End If
    If Not runtimeReady Then RunInstaller
End If
If runtimeReady Then
    environment("YARA_PYTHON") = fso.BuildPath(baseDir, ".runtime\python.exe")
    environment("PYTHONNOUSERSITE") = "1"
    environment("PLAYWRIGHT_BROWSERS_PATH") = fso.BuildPath(baseDir, ".playwright-browsers")
ElseIf environment("YARA_PYTHON") = "" And fso.FileExists(python) Then
    environment("YARA_PYTHON") = python
ElseIf environment("YARA_PYTHON") = "" And fso.FileExists(fso.BuildPath(baseDir, "Install.bat")) Then
    RunInstaller
End If

Sub RunInstaller
    If Not fso.FileExists(fso.BuildPath(baseDir, "Install.bat")) Then
        WScript.Echo "Install.bat is missing. Extract the full TikTok Heart archive."
        WScript.Quit 1
    End If
    command = Chr(34) & shell.ExpandEnvironmentStrings("%ComSpec%") & Chr(34) & " /d /s /c " & Chr(34) & Chr(34) & fso.BuildPath(baseDir, "Install.bat") & Chr(34) & Chr(34)
    shell.Run command, 1, False
    WScript.Quit 0
End Sub

executable = fso.BuildPath(baseDir, "TikTok Heart.exe")
If Not fso.FileExists(executable) Then executable = fso.BuildPath(baseDir, "src-tauri\target\release\yara-control.exe")
If Not fso.FileExists(executable) Then executable = fso.BuildPath(baseDir, "src-tauri\target\debug\yara-control.exe")
If fso.FileExists(executable) Then
    shell.Run Chr(34) & executable & Chr(34), 1, False
Else
    command = Chr(34) & shell.ExpandEnvironmentStrings("%ComSpec%") & Chr(34) & " /d /s /c " & Chr(34) & Chr(34) & fso.BuildPath(baseDir, "start_app.bat") & Chr(34) & Chr(34)
    shell.Run command, 0, False
End If
