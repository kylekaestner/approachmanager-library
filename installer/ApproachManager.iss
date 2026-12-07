; Inno Setup script for Approach Manager. Build with installer\build.ps1 (it passes AppVersion).
; Per-user install (no admin): %LOCALAPPDATA%\Programs\Approach Manager.
; Ships the program only - no approaches, no navdata, nothing from data\ or library\.

#ifndef AppVersion
  #define AppVersion "0.0.0"
#endif

[Setup]
AppId={{6B0C2F1E-7A4D-4C8B-9E52-3F1A9D7C4E10}
AppName=Approach Manager
AppVersion={#AppVersion}
AppVerName=Approach Manager {#AppVersion}
AppPublisher=Kyle Kaestner
DefaultDirName={autopf}\Approach Manager
DefaultGroupName=Approach Manager
DisableProgramGroupPage=yes
PrivilegesRequired=lowest
OutputDir=..\dist
OutputBaseFilename=ApproachManager-Setup-{#AppVersion}
UninstallDisplayIcon={app}\ApproachManager.exe
UninstallDisplayName=Approach Manager
Compression=lzma2
SolidCompression=yes
WizardStyle=modern
; the app holds this mutex so Setup/Uninstall ask the user to close it instead of failing to replace files
AppMutex=ApproachManagerRunning
CloseApplications=yes
RestartApplications=no

[Tasks]
Name: "desktopicon"; Description: "Create a &desktop shortcut"; GroupDescription: "Shortcuts:"; Flags: unchecked

[Dirs]
; the app looks for approaches here unless its settings point elsewhere (Library > Change...)
Name: "{app}\library"

[Files]
Source: "..\dist\ApproachManager\*"; DestDir: "{app}"; Flags: ignoreversion recursesubdirs createallsubdirs

[Icons]
Name: "{autoprograms}\Approach Manager"; Filename: "{app}\ApproachManager.exe"
Name: "{autodesktop}\Approach Manager"; Filename: "{app}\ApproachManager.exe"; Tasks: desktopicon

[Run]
Filename: "{app}\ApproachManager.exe"; Description: "Start Approach Manager"; Flags: nowait postinstall skipifsilent

[InstallDelete]
; older versions were one self-unpacking exe; the program folder replaces it
Type: filesandordirs; Name: "{app}\_internal"

[UninstallDelete]
; app settings only. Aircraft databases and their .bak-am-* backups are never touched, and a
; library folder that still holds approaches is left in place.
Type: filesandordirs; Name: "{userappdata}\ApproachManager"

[Code]
function InitializeUninstall(): Boolean;
begin
  Result := UninstallSilent or (MsgBox(
    'This removes the Approach Manager program and its settings.' + #13#10#13#10 +
    'Approaches already written into aircraft databases stay there. To take them out first, click No, ' +
    'open Approach Manager and use Backups... > Restore (or reinstall the AIRAC with Navigraph Hub).' + #13#10#13#10 +
    'Continue uninstalling?', mbConfirmation, MB_YESNO) = IDYES);
end;
