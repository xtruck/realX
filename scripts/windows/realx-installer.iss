; Inno Setup script to package dist\realx into a standard Windows Setup .exe
; Requires PyInstaller output in ..\..\dist\realx and Inno Setup (iscc.exe).

[Setup]
AppName=realX Studio
AppVersion=0.1.0
AppPublisher=realX
DefaultDirName={localappdata}\Programs\realX
DefaultGroupName=realX
PrivilegesRequired=lowest
OutputDir=..\..\dist
OutputBaseFilename=realX-Setup-0.1.0
Compression=lzma2
SolidCompression=yes
WizardStyle=modern

[Files]
Source: "..\..\dist\realx\*"; DestDir: "{app}"; Flags: ignoreversion recursesubdirs createallsubdirs

[Icons]
Name: "{group}\realX Studio"; Filename: "powershell.exe"; Parameters: "-NoProfile -ExecutionPolicy Bypass -WindowStyle Hidden -File ""{app}\realX-app.ps1"""; WorkingDir: "{app}"
Name: "{group}\realX Cloud GPU"; Filename: "powershell.exe"; Parameters: "-NoProfile -ExecutionPolicy Bypass -WindowStyle Hidden -File ""{app}\realX-app.ps1"" -Cloud"; WorkingDir: "{app}"
Name: "{autodesktop}\realX Studio"; Filename: "powershell.exe"; Parameters: "-NoProfile -ExecutionPolicy Bypass -WindowStyle Hidden -File ""{app}\realX-app.ps1"""; WorkingDir: "{app}"
Name: "{autodesktop}\realX Cloud GPU"; Filename: "powershell.exe"; Parameters: "-NoProfile -ExecutionPolicy Bypass -WindowStyle Hidden -File ""{app}\realX-app.ps1"" -Cloud"; WorkingDir: "{app}"
Name: "{group}\Uninstall realX Studio"; Filename: "{uninstallexe}"

[Run]
Filename: "{app}\realx.exe"; Parameters: "models fetch"; Description: "Download verified local tracking models"; Flags: postinstall skipifsilent
