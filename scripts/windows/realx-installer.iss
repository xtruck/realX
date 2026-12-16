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
Name: "{group}\realX Studio"; Filename: "msedge.exe"; Parameters: "--app=http://127.0.0.1:8765"
Name: "{autodesktop}\realX Studio"; Filename: "{app}\realx.exe"; Parameters: "serve"
Name: "{group}\Uninstall realX Studio"; Filename: "{uninstallexe}"

[Run]
Filename: "{app}\realx.exe"; Parameters: "models fetch"; Description: "Download verified local tracking models"; Flags: postinstall skipifsilent
