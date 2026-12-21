Option Explicit

Dim shell
Dim fso
Dim baseDir
Dim repoRoot
Dim scriptPath
Dim command
Dim exitCode
Dim extraArgs
Dim index

Set shell = CreateObject("WScript.Shell")
Set fso = CreateObject("Scripting.FileSystemObject")

baseDir = fso.GetParentFolderName(WScript.ScriptFullName)
repoRoot = fso.GetParentFolderName(fso.GetParentFolderName(baseDir))
scriptPath = fso.BuildPath(baseDir, "start_worker.ps1")
extraArgs = ""
For index = 0 To WScript.Arguments.Count - 1
    Select Case LCase(CStr(WScript.Arguments(index)))
        Case "--boot-force", "-bootforce", "--bootforce"
            extraArgs = extraArgs & " -BootForce"
        Case "--self-test", "-selftest", "--selftest"
            extraArgs = extraArgs & " -SelfTest"
        Case "--no-browser", "-nobrowser", "--nobrowser"
            extraArgs = extraArgs & " -NoBrowser"
        Case Else
            ' PowerShell can silently accept an unknown flag as an extra positional argument.
            ' Never turn a misspelled self-test into a normal scheduled run.
            WScript.Quit 2
    End Select
Next

command = "powershell.exe -NoProfile -ExecutionPolicy Bypass -WindowStyle Hidden -File " & Chr(34) & scriptPath & Chr(34) & extraArgs

shell.CurrentDirectory = repoRoot
exitCode = shell.Run(command, 0, True)
WScript.Quit exitCode
