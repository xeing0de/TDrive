[Setup]
AppId=TDrive
AppName=TDrive
AppVersion={#AppVersion}
DefaultDirName={localappdata}\Programs\TDrive
DisableProgramGroupPage=yes
PrivilegesRequired=lowest
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible
OutputDir=..\build
SetupIconFile=..\build\TDrive.ico
UninstallDisplayIcon={app}\TDrive.exe
Compression=lzma2/fast
SolidCompression=yes
WizardStyle=modern
LicenseFile=..\build\app\TDrive\LICENSE.txt

[Languages]
Name: "english"; MessagesFile: "compiler:Default.isl"
Name: "russian"; MessagesFile: "compiler:Languages\Russian.isl"

[Tasks]
Name: "desktopicon"; Description: "{cm:CreateDesktopIcon}"; Flags: unchecked

[Files]
Source: "..\build\app\TDrive\*"; DestDir: "{app}"; Flags: ignoreversion recursesubdirs createallsubdirs

[Icons]
Name: "{userprograms}\TDrive"; Filename: "{app}\TDrive.exe"; WorkingDir: "{app}"
Name: "{userdesktop}\TDrive"; Filename: "{app}\TDrive.exe"; WorkingDir: "{app}"; Tasks: desktopicon

[Run]
Filename: "{app}\TDrive.exe"; Description: "{cm:LaunchProgram,TDrive}"; Flags: nowait postinstall skipifsilent
