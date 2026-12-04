; Inno Setup script for File Cleaner (Windows x64)
#ifndef AppVersion
  #define AppVersion "1.1.0"
#endif

[Setup]
AppId={{8F6E6E24-3A2C-4F54-9A1D-2B4C9E5B3F11}
AppName=File Cleaner
AppVersion={#AppVersion}
AppPublisher=nyco3d
DefaultDirName={autopf}\File Cleaner
DefaultGroupName=File Cleaner
DisableProgramGroupPage=yes
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible
Compression=lzma2
SolidCompression=yes
OutputDir=..\..\dist
OutputBaseFilename=File Cleaner Setup
WizardStyle=modern
UninstallDisplayIcon={app}\File Cleaner.exe

[Languages]
Name: "english"; MessagesFile: "compiler:Default.isl"

[Tasks]
Name: "desktopicon"; Description: "{cm:CreateDesktopIcon}"; GroupDescription: "{cm:AdditionalIcons}"; Flags: unchecked

[Files]
Source: "..\..\dist\File Cleaner\*"; DestDir: "{app}"; Flags: ignoreversion recursesubdirs createallsubdirs
Source: "..\..\dist\Imaginy 3D Preview\*"; DestDir: "{app}\Imaginy 3D Preview"; Flags: ignoreversion recursesubdirs createallsubdirs

[Icons]
Name: "{group}\File Cleaner"; Filename: "{app}\File Cleaner.exe"
Name: "{group}\Imaginy 3D Preview"; Filename: "{app}\Imaginy 3D Preview\Imaginy 3D Preview.exe"
Name: "{group}\Uninstall File Cleaner"; Filename: "{uninstallexe}"
Name: "{autodesktop}\File Cleaner"; Filename: "{app}\File Cleaner.exe"; Tasks: desktopicon

[Run]
Filename: "{app}\File Cleaner.exe"; Description: "{cm:LaunchProgram,File Cleaner}"; Flags: nowait postinstall skipifsilent
