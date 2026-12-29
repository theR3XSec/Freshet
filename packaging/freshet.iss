; The Windows installer. packaging/build_windows.py runs this.
[Setup]
AppId={{6F0C1B52-8C0E-4B7B-9C53-0D5B3E0B7A41}
AppName=Freshet
AppVersion={#Version}
AppVerName=Freshet {#Version}
VersionInfoVersion={#Version}
DefaultDirName={autopf}\Freshet
; For this person only, so no administrator password is needed.
PrivilegesRequired=lowest
DisableProgramGroupPage=yes
DisableDirPage=auto
MinVersion=10.0
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible
SetupIconFile=freshet.ico
UninstallDisplayIcon={app}\Freshet.exe
WizardStyle=modern
Compression=lzma2/max
SolidCompression=yes
; We stop Freshet ourselves, below, so that it saves its downloads first.
CloseApplications=no
OutputBaseFilename=Freshet-Setup-{#Version}

[Tasks]
Name: autostart; Description: "Start Freshet with Windows, so browser downloads always reach it"
Name: desktopicon; Description: "Put an icon on the desktop"; Flags: unchecked

[InstallDelete]
; Parts of an older version that the new one may not have.
Type: filesandordirs; Name: "{app}\_internal"

[Files]
Source: "..\build\Freshet\*"; DestDir: "{app}"; Flags: ignoreversion recursesubdirs

[Icons]
Name: "{autoprograms}\Freshet"; Filename: "{app}\Freshet.exe"
Name: "{autodesktop}\Freshet"; Filename: "{app}\Freshet.exe"; Tasks: desktopicon

[Registry]
Root: HKCU; Subkey: "Software\Microsoft\Windows\CurrentVersion\Run"; ValueType: string; ValueName: "Freshet"; ValueData: """{app}\Freshet.exe"" --no-window"; Flags: uninsdeletevalue; Tasks: autostart

[Run]
Filename: "{app}\Freshet.exe"; Description: "Start Freshet"; Flags: postinstall nowait skipifsilent
Filename: "{app}\Freshet.exe"; Parameters: "--setup-extension"; Description: "Add Freshet to my browser (opens a short step-by-step guide)"; Flags: postinstall nowait skipifsilent

[UninstallRun]
Filename: "{app}\Freshet.exe"; Parameters: "--quit"; RunOnceId: "Quit"

[Code]
function PrepareToInstall(var NeedsRestart: Boolean): String;
var
  Code: Integer;
begin
  Result := '';
  if FileExists(ExpandConstant('{app}\Freshet.exe')) then
    Exec(ExpandConstant('{app}\Freshet.exe'), '--quit', '', SW_HIDE, ewWaitUntilTerminated, Code);
end;
