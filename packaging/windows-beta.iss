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

[Code]
function InstalledAppRunning(): Boolean;
var
  Path: String;
  Locator, Service, Found: Variant;
begin
  Path := ExpandConstant('{app}\{#Binary}');
  if not FileExists(Path) then
  begin
    Result := False;
    exit;
  end;
  try
    StringChangeEx(Path, '\', '\\', True);
    StringChangeEx(Path, '''', '\''', True);
    Locator := CreateOleObject('WbemScripting.SWbemLocator');
    Service := Locator.ConnectServer('.', 'root\CIMV2');
    Found := Service.ExecQuery('SELECT ProcessId FROM Win32_Process WHERE ExecutablePath = ''' + Path + '''');
    Result := Found.Count > 0;
  except
    { Unknown: the program's own stop command checks for a running instance. }
    Result := True;
  end;
end;

function PrepareToInstall(var NeedsRestart: Boolean): String;
var
  Code: Integer;
begin
  Result := '';
  if not InstalledAppRunning() then
    exit;
  if SuppressibleMsgBox('«{#Name}» сейчас запущен. Установщик завершит его так же, как кнопка «Завершить приложение»: '
      + 'текущая загрузка остановится, её прогресс сохранится, и после обновления её можно продолжить.'#13#10#13#10
      + 'Завершить приложение и продолжить установку?', mbConfirmation, MB_YESNO, IDYES) <> IDYES then
  begin
    Result := 'Установка отменена: «{#Name}» запущен. Завершите его кнопкой «Завершить приложение» '
      + 'внизу страницы архива и запустите установку снова.';
    exit;
  end;
  { The new program stops the old one through its quit command and waits until its file is released. }
  ExtractTemporaryFile('{#Binary}');
  if not Exec(ExpandConstant('{tmp}\{#Binary}'), '--installer-stop "' + ExpandConstant('{app}\{#Binary}') + '"',
      '', SW_HIDE, ewWaitUntilTerminated, Code) or (Code <> 0) then
    Result := 'Не удалось завершить «{#Name}». Завершите его кнопкой «Завершить приложение» внизу страницы архива '
      + 'и запустите установку снова. Архивы не затронуты.';
end;
