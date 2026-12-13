; magnetifier's Windows setup. windows/build.py stages the files and compiles
; this with Inno Setup:  ISCC /DAppVersion=0.6.0 /DStageDir=... /DOutputDir=... magnetifier.iss
;
; It installs for the current user only (no administrator), into
; %LOCALAPPDATA%\Programs\magnetifier, in the repository's layout with Python
; and magnetifier's own Transmission beside it. What happens around the copy
; is in [Code] below and in windows/setup_steps.py; the tray is windows/tray.pyw.

#ifndef AppVersion
  #error Give the version: /DAppVersion=x.y.z
#endif
#ifndef StageDir
  #error Give the staged files: /DStageDir=folder
#endif
#ifndef OutputDir
  #define OutputDir "..\dist"
#endif

[Setup]
AppId={{1C1BD76B-8066-4DAC-8059-E655F1DB4F5A}
AppName=magnetifier
AppVersion={#AppVersion}
AppVerName=magnetifier {#AppVersion}
AppPublisherURL=https://github.com/booyaga/magnetifier
AppSupportURL=https://github.com/booyaga/magnetifier/issues
VersionInfoVersion={#AppVersion}
DefaultDirName={autopf}\magnetifier
PrivilegesRequired=lowest
DisableProgramGroupPage=yes
OutputDir={#OutputDir}
OutputBaseFilename=magnetifier-{#AppVersion}-setup
SetupIconFile={#StageDir}\windows\icons\running.ico
UninstallDisplayIcon={app}\magnetifier.exe
UninstallDisplayName=magnetifier
Compression=lzma2/max
SolidCompression=yes
WizardStyle=modern
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible
MinVersion=10.0
ChangesEnvironment=yes
RestartApplications=no
SetupLogging=yes

[Messages]
FinishedLabelNoIcons=Setup has finished installing [name] on your computer.%n%nThe first time it runs, Windows may ask whether python.exe and transmission-daemon.exe may accept connections. Allowing them lets other peers reach you; downloading works either way.
FinishedLabel=Setup has finished installing [name] on your computer. It is in the notification area while it runs; a right-click opens its menu.%n%nThe first time it runs, Windows may ask whether python.exe and transmission-daemon.exe may accept connections. Allowing them lets other peers reach you; downloading works either way.

[Tasks]
Name: autostart; Description: "Start magnetifier when I sign in to Windows"
Name: startmenu; Description: "Add magnetifier to the Start menu"
Name: desktopicon; Description: "Put a magnetifier icon on the desktop"; Flags: unchecked
Name: path; Description: "Add the magnetifier command to PATH (for a terminal)"; Flags: unchecked

[InstallDelete]
Type: files; Name: "{autoprograms}\magnetifier.lnk"; Tasks: not startmenu
Type: files; Name: "{autodesktop}\magnetifier.lnk"; Tasks: not desktopicon

[Files]
Source: "{#StageDir}\*"; DestDir: "{app}"; Flags: recursesubdirs createallsubdirs ignoreversion

[Icons]
Name: "{autoprograms}\magnetifier"; Filename: "{app}\magnetifier.exe"; WorkingDir: "{app}"; Tasks: startmenu
Name: "{autodesktop}\magnetifier"; Filename: "{app}\magnetifier.exe"; WorkingDir: "{app}"; Tasks: desktopicon

[Run]
Filename: "{app}\python\python.exe"; Parameters: "{code:FinishParams}"; WorkingDir: "{app}"; StatusMsg: "Setting up magnetifier..."; Flags: runhidden waituntilterminated
Filename: "{app}\magnetifier.exe"; WorkingDir: "{app}"; Description: "Start magnetifier now"; Flags: nowait postinstall skipifsilent

[UninstallRun]
Filename: "{app}\magnetifier.exe"; Parameters: "--quit"; WorkingDir: "{app}"; Flags: runhidden waituntilterminated; RunOnceId: "QuitTray"
Filename: "{app}\python\python.exe"; Parameters: """{app}\windows\setup_steps.py"" uninstall"; WorkingDir: "{app}"; Flags: runhidden waituntilterminated; RunOnceId: "UninstallSteps"

[Code]
var
  WebPage: TInputOptionWizardPage;
  HadSettings: Boolean;      // rules.toml was there before: an update, whose settings stay
  TasksSet: Boolean;

function AppFile(Name: String): String;
begin
  Result := ExpandConstant('{app}\') + Name;
end;

function AutostartIsOn: Boolean;
var
  Value: String;
begin
  Result := RegQueryStringValue(HKCU, 'Software\Microsoft\Windows\CurrentVersion\Run', 'magnetifier', Value)
            and SameText(Value, AddQuotes(AppFile('magnetifier.exe')));
end;

procedure InitializeWizard;
begin
  WebPage := CreateInputOptionPage(wpSelectDir, 'The page',
    'Where may magnetifier''s page be opened?',
    'magnetifier shows what it finds and downloads on a page in your browser. ' +
    'You can change this later in rules.toml ("web" under [magnetifier]).', True, False);
  WebPage.Add('Only on this PC (http://127.0.0.1:5190/)');
  WebPage.Add('Also from other devices on my network (port 5190; Windows may ask whether to allow it)');
  WebPage.SelectedValueIndex := 0;
end;

function ShouldSkipPage(PageID: Integer): Boolean;
begin
  Result := (PageID = WebPage.ID) and FileExists(AppFile('rules.toml'));
end;

procedure CurPageChanged(CurPageID: Integer);
begin
  // An update starts from "Start with Windows" as it is now (the tray can change it too),
  // also when silent, so a silent update keeps it.
  if (CurPageID = wpSelectTasks) and not TasksSet then begin
    TasksSet := True;
    if FileExists(AppFile('rules.toml')) then begin
      if AutostartIsOn then
        WizardSelectTasks('autostart')
      else
        WizardSelectTasks('!autostart');
    end;
  end;
end;

function PrepareToInstall(var NeedsRestart: Boolean): String;
var
  Code: Integer;
begin
  Result := '';
  HadSettings := FileExists(AppFile('rules.toml'));
  // An older copy: stop its tray (and so its run) in order, back up the store and rules.toml.
  if FileExists(AppFile('magnetifier.exe')) then
    Exec(AppFile('magnetifier.exe'), '--quit', ExpandConstant('{app}'), SW_HIDE, ewWaitUntilTerminated, Code);
  if HadSettings then begin
    if FileExists(AppFile('python\python.exe')) then
      Exec(AppFile('python\python.exe'), '"' + AppFile('magnetifier.py') + '" -c "' + AppFile('rules.toml') + '" backup',
           ExpandConstant('{app}'), SW_HIDE, ewWaitUntilTerminated, Code);
    ForceDirectories(AppFile('backups'));
    FileCopy(AppFile('rules.toml'), AppFile('backups\rules.toml.before-{#AppVersion}'), False);
  end;
  // The list of the older copy's files: setup_steps.py removes what this one no longer has.
  if FileExists(AppFile('.package-files')) then begin
    DeleteFile(AppFile('.package-files.old'));
    RenameFile(AppFile('.package-files'), AppFile('.package-files.old'));
  end;
end;

function OnOff(Task: String): String;
begin
  if WizardIsTaskSelected(Task) then Result := 'on' else Result := 'off';
end;

function FinishParams(Param: String): String;
begin
  Result := AddQuotes(AppFile('windows\setup_steps.py')) + ' finish --autostart ' + OnOff('autostart')
            + ' --path ' + OnOff('path');
  if not HadSettings then begin
    if WebPage.SelectedValueIndex = 1 then
      Result := Result + ' --web 0.0.0.0:5190'
    else
      Result := Result + ' --web 127.0.0.1:5190';
  end;
end;

procedure CurUninstallStepChanged(CurUninstallStep: TUninstallStep);
var
  Dir: String;
begin
  if CurUninstallStep = usPostUninstall then begin
    Dir := ExpandConstant('{app}');
    if DirExists(Dir) and (SuppressibleMsgBox(
         'magnetifier is removed. Your data is still in ' + Dir + ': rules.toml (your settings and rules), ' +
         'the list of torrents it found, its backups and logs, and what it downloaded into that folder ' +
         '(library and transmission\downloads).' + #13#10#13#10 +
         'Delete all of that too? This cannot be undone. Downloads that went to a folder elsewhere are not touched.',
         mbConfirmation, MB_YESNO or MB_DEFBUTTON2, IDNO) = IDYES) then
      DelTree(Dir, True, True, True);
  end;
end;
