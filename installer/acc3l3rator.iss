; Inno Setup script: wraps dist\acc3l3rator\ (made by tools/acc3l3rator.spec)
; into dist\acc3l3rator-setup-<version>.exe. Built on Windows, by CI on a tag:
;
;   iscc /DAppVersion=0.2.0 installer\acc3l3rator.iss
;
; Installs for the current user only (no admin prompt) under
; %LOCALAPPDATA%\Programs\acc3l3rator. The app updates itself by running a
; newer one of these with /VERYSILENT /SUPPRESSMSGBOXES /NORESTART: the
; [Run] entry below starts the new version when that's done. Runs (in
; Documents) and settings (in %LOCALAPPDATA%\acc3l3rator) are not touched by
; installing, updating or uninstalling.

#ifndef AppVersion
  #error Pass the version: iscc /DAppVersion=X.Y.Z installer\acc3l3rator.iss
#endif

[Setup]
; Never change AppId: it is how an update finds the copy it replaces.
AppId={{620D4952-4CF1-4476-8F52-3078C0436D67}
AppName=acc3l3rator
AppVersion={#AppVersion}
AppVerName=acc3l3rator {#AppVersion}
PrivilegesRequired=lowest
DefaultDirName={autopf}\acc3l3rator
DisableDirPage=yes
DisableProgramGroupPage=yes
DisableReadyPage=yes
OutputDir=..\dist
OutputBaseFilename=acc3l3rator-setup-{#AppVersion}
Compression=lzma2
SolidCompression=yes
WizardStyle=modern
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible
UninstallDisplayIcon={app}\acc3l3rator.exe
UninstallDisplayName=acc3l3rator
; If the app is somehow still open when an update runs, close it.
CloseApplications=force
RestartApplications=no
SetupLogging=yes

[Tasks]
Name: "desktopicon"; Description: "{cm:CreateDesktopIcon}"; GroupDescription: "{cm:AdditionalIcons}"

[InstallDelete]
; Clear the old bundle, so no file from an older version lingers in it.
Type: filesandordirs; Name: "{app}\_internal"

[Files]
Source: "..\dist\acc3l3rator\*"; DestDir: "{app}"; Flags: ignoreversion recursesubdirs createallsubdirs

[Icons]
Name: "{autoprograms}\acc3l3rator"; Filename: "{app}\acc3l3rator.exe"
Name: "{autodesktop}\acc3l3rator"; Filename: "{app}\acc3l3rator.exe"; Tasks: desktopicon

[Run]
; A checkbox on the last page of an interactive install; run unasked after a
; silent one (an update), which opens the new version.
Filename: "{app}\acc3l3rator.exe"; Description: "{cm:LaunchProgram,acc3l3rator}"; Flags: nowait postinstall
