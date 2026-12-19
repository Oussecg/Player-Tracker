[Setup]
AppId={{8D6B4B74-4E12-4A9E-9A5C-3E8F21B7C901}
AppName=Squad Score & Join Tracker
AppVersion=1.0
AppPublisher=Squad Tracker
SetupIconFile=icon.ico
UninstallDisplayIcon={app}\SquadTracker.exe
DefaultDirName={autopf}\SquadTracker
DefaultGroupName=Squad Tracker
OutputDir=installer_output
OutputBaseFilename=SquadTracker_Setup
Compression=lzma2
SolidCompression=yes
WizardStyle=modern

[Tasks]
Name: "desktopicon"; Description: "Create a &Desktop shortcut"; GroupDescription: "Additional shortcuts:"; Flags: unchecked

[Files]
Source: "dist\SquadTracker.exe"; DestDir: "{app}"; Flags: ignoreversion

[Icons]
Name: "{group}\Squad Score & Join Tracker"; Filename: "{app}\SquadTracker.exe"; IconFilename: "{app}\SquadTracker.exe"
Name: "{group}\Uninstall Squad Tracker"; Filename: "{uninstallexe}"
Name: "{autodesktop}\Squad Score & Join Tracker"; Filename: "{app}\SquadTracker.exe"; IconFilename: "{app}\SquadTracker.exe"; Tasks: desktopicon

[Run]
Filename: "{app}\SquadTracker.exe"; Description: "Launch Squad Score & Join Tracker"; Flags: nowait postinstall skipifsilent