#define Name "Архив ЖЖ Бета"
#define Binary "LiveJournalArchive.exe"
[Setup]
AppId=JournalArchive.Beta
AppName={#Name}
AppVersion={#AppVersion}
AppPublisher=Journal Archive
AppPublisherURL=https://github.com/vladfedin/journal-archive
PrivilegesRequired=lowest
ArchitecturesAllowed=x64compatible
DefaultDirName={localappdata}\Programs\JournalArchiveBeta
DisableDirPage=yes
DisableProgramGroupPage=yes
UsePreviousAppDir=no
UninstallDisplayIcon={app}\{#Binary}
SetupIconFile=..\ljarchive\static\favicon.ico
WizardStyle=modern
OutputDir=..\release
OutputBaseFilename=JournalArchive-{#AppVersion}-windows-x64-setup
Compression=none
CloseApplications=no
RestartApplications=no

[Languages]
Name: "russian"; MessagesFile: "compiler:Languages\Russian.isl"

[Registry]
Root: HKCU; Subkey: "Software\JournalArchive\Beta"; ValueType: string; ValueName: "InstallerDirectory"; ValueData: "{src}"; Flags: uninsdeletevalue uninsdeletekeyifempty

[Tasks]
Name: "desktopicon"; Description: "Создать ярлык на рабочем столе"; Flags: unchecked

[Files]
Source: "..\dist\{#Binary}"; DestDir: "{app}"; Flags: ignoreversion
Source: "..\extension\*"; DestDir: "{app}\LJ-Reader-Chrome"; Flags: ignoreversion
Source: "..\docs\licenses\*"; DestDir: "{app}\licenses"; Flags: ignoreversion

[Icons]
Name: "{userprograms}\{#Name}\{#Name}"; Filename: "{app}\{#Binary}"
Name: "{userprograms}\{#Name}\Расширение для Chrome"; Filename: "{app}\LJ-Reader-Chrome"
Name: "{userdesktop}\{#Name}"; Filename: "{app}\{#Binary}"; Tasks: desktopicon

[Run]
Filename: "{app}\{#Binary}"; Description: "Запустить {#Name}"; Flags: nowait postinstall skipifsilent
