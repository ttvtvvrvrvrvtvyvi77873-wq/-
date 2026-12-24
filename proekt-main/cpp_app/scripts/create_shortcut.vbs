' Creates the "FaceAccess FaceID" shortcut on the Windows Desktop
If WScript.Arguments.Count < 2 Then
    WScript.Echo "Usage: create_shortcut.vbs <exe_path> <workdir>"
    WScript.Quit 1
End If

Dim exePath, workDir
exePath = WScript.Arguments(0)
workDir = WScript.Arguments(1)

Dim shell, desktopPath, shortcutPath, lnk
Set shell = CreateObject("WScript.Shell")
desktopPath = shell.SpecialFolders("Desktop")
shortcutPath = desktopPath & "\FaceAccess FaceID.lnk"

Set lnk = shell.CreateShortcut(shortcutPath)
lnk.TargetPath = exePath
lnk.WorkingDirectory = workDir
lnk.Description = "FaceAccess FaceID Desktop App (C++17 + Python ML)"
lnk.IconLocation = exePath & ",0"
lnk.Save

WScript.Echo "Shortcut created: " & shortcutPath
