#ifndef AppVersion
  #define AppVersion "1.0.0"
#endif

[Setup]
AppId={{8F9E7D4A-4B2C-4C19-9D5E-6A1F3B20E471}
AppName=PuthiPress
AppVersion={#AppVersion}
AppVerName=PuthiPress {#AppVersion}
AppPublisher=PuthiPress
AppSupportURL=https://github.com/shmbd/puthipress
AppUpdatesURL=https://github.com/shmbd/puthipress/releases
DefaultDirName={autopf}\PuthiPress
DisableDirPage=no
DefaultGroupName=PuthiPress
DisableProgramGroupPage=yes
PrivilegesRequired=lowest
PrivilegesRequiredOverridesAllowed=dialog
OutputDir=..\release_out
OutputBaseFilename=PuthiPress-{#AppVersion}-Windows-Setup
SetupIconFile=..\puthipress\static\icon.ico
UninstallDisplayIcon={app}\PuthiPress.exe
Compression=lzma2/max
SolidCompression=yes
WizardStyle=modern
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible

[Languages]
Name: "english"; MessagesFile: "compiler:Default.isl"

[Tasks]
Name: "desktopicon"; Description: "{cm:CreateDesktopIcon}"; GroupDescription: "{cm:AdditionalIcons}"; Flags: unchecked

[Files]
Source: "..\dist\PuthiPress\*"; DestDir: "{app}"; Flags: ignoreversion recursesubdirs createallsubdirs
Source: "..\README.md"; DestDir: "{app}"; Flags: ignoreversion
Source: "..\LICENSE"; DestDir: "{app}"; Flags: ignoreversion

[Icons]
Name: "{autoprograms}\PuthiPress"; Filename: "{app}\PuthiPress.exe"; IconFilename: "{app}\PuthiPress.exe"; Comment: "Bangla & English PDF to EPUB 3 Studio"
Name: "{autodesktop}\PuthiPress"; Filename: "{app}\PuthiPress.exe"; IconFilename: "{app}\PuthiPress.exe"; Tasks: desktopicon; Comment: "Bangla & English PDF to EPUB 3 Studio"

[Run]
Filename: "{app}\PuthiPress.exe"; Description: "{cm:LaunchProgram,PuthiPress}"; Flags: nowait postinstall skipifsilent
