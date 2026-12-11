; Inno Setup script for Architect (per-user install, no admin rights needed).
; Build after PyInstaller, from the repository root:
;   iscc /DAppVersion=0.2.1 packaging\installer.iss
; Output: dist\Architect-Setup-v<version>.exe

#ifndef AppVersion
  #define AppVersion "0.2.1"
#endif

[Setup]
AppId={{6F1C2B7E-4D3A-4E8B-9C51-0A7D2E9F3B64}
AppName=Architect
AppVersion={#AppVersion}
AppVerName=Architect {#AppVersion}
AppPublisher=ExNihilo34
AppPublisherURL=https://github.com/ExNihilo34/Architect
AppSupportURL=https://github.com/ExNihilo34/Architect
VersionInfoVersion={#AppVersion}
DefaultDirName={localappdata}\Programs\Architect
DisableDirPage=yes
DisableProgramGroupPage=yes
DisableReadyPage=yes
PrivilegesRequired=lowest
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible
MinVersion=10.0
OutputDir=..\dist
OutputBaseFilename=Architect-Setup-v{#AppVersion}
SetupIconFile=architect.ico
UninstallDisplayIcon={app}\Architect.exe
UninstallDisplayName=Architect
WizardStyle=modern
Compression=lzma2/ultra64
SolidCompression=yes
; Setup closes a running Architect itself before files are replaced: see StopArchitect in [Code].
; Deliberately no AppMutex: with it Setup (and the uninstaller) would stop at "Architect is
; currently running. Please close all instances of it now", before any of this script runs,
; and Architect's only window is its icon next to the clock. CloseApplications stays as a second
; line of defence for anything else that holds a file open.
CloseApplications=force
RestartApplications=no

[Languages]
Name: "english"; MessagesFile: "compiler:Default.isl"

[Tasks]
Name: "desktopicon"; Description: "Create a desktop shortcut"; GroupDescription: "Shortcuts:"

[Files]
Source: "..\dist\Architect\*"; DestDir: "{app}"; Flags: ignoreversion recursesubdirs createallsubdirs

[InstallDelete]
; Remove files of the previous version so old modules never linger.
Type: filesandordirs; Name: "{app}\_internal"

[Icons]
Name: "{userprograms}\Architect"; Filename: "{app}\Architect.exe"; Comment: "Your private AI"
Name: "{userdesktop}\Architect"; Filename: "{app}\Architect.exe"; Comment: "Your private AI"; Tasks: desktopicon

[Registry]
; Architect registers "start with Windows" itself (Settings → General). Remove it on uninstall.
Root: HKCU; Subkey: "Software\Microsoft\Windows\CurrentVersion\Run"; ValueType: none; ValueName: "Architect"; Flags: uninsdeletevalue

[Run]
Filename: "{app}\Architect.exe"; Description: "Open Architect now"; Flags: nowait postinstall skipifsilent
; Architect updating itself (architect/selfupdate.py) runs this Setup with /VERYSILENT /RELAUNCH=window
; (the owner clicked "Install") or /RELAUNCH=tray (installed by itself while Architect wasn't busy):
; start the new Architect again, with its window or quietly next to the clock.
Filename: "{app}\Architect.exe"; Flags: nowait; Check: RelaunchWanted('window')
Filename: "{app}\Architect.exe"; Parameters: "--no-window"; Flags: nowait; Check: RelaunchWanted('tray')

[UninstallRun]
; Entries run in this order, before any file is removed.
; Stop Architect (and with it llama.cpp) before its files are removed: first ask it to quit, as
; "Quit Architect" does (it saves what it was doing; returns once it has gone, or after 20 seconds),
; then make sure. taskkill does nothing when Architect has already gone.
Filename: "{app}\Architect.exe"; Parameters: "--quit"; Flags: runhidden waituntilterminated skipifdoesntexist; RunOnceId: "QuitArchitect"
Filename: "{sys}\taskkill.exe"; Parameters: "/IM Architect.exe /F"; Flags: runhidden waituntilterminated; RunOnceId: "StopArchitect"
; Then (so a running Architect can't share itself again) remove the Tailscale Serve share that remote
; access set up: it outlives Architect. Architect.exe removes it only if it points at Architect's own port
; (never anything else shared through Tailscale) and does nothing if Tailscale isn't installed.
; Its exit code is ignored: the uninstall goes on either way.
Filename: "{app}\Architect.exe"; Parameters: "--cleanup-remote"; Flags: runhidden waituntilterminated skipifdoesntexist; RunOnceId: "RemoveTailscaleShare"

; Your chats, settings and downloaded models stay in %LOCALAPPDATA%\Architect and the
; Hugging Face cache, so reinstalling keeps them. Delete those folders to remove them.

[Code]
const
  { The mutex a running Architect holds (architect/winsys.py, single_instance). }
  ArchitectMutex = 'Local\ArchitectLocalAI';

function ArchitectRunning(): Boolean;
begin
  Result := CheckForMutexes(ArchitectMutex);
end;

{ Waits until the running Architect has gone, for Seconds at most. }
procedure WaitUntilArchitectStops(Seconds: Integer);
var
  I: Integer;
begin
  for I := 1 to Seconds * 10 do
  begin
    if not ArchitectRunning() then
      Break;
    Sleep(100);
  end;
end;

{ Architect starts with Windows and lives next to the clock, so it is nearly always running when
  a newer Setup is started. Close it for the owner: ask it to quit, as "Quit Architect" does
  (Architect.exe --quit returns once it has gone, or after 20 seconds), then make sure with
  taskkill, which also covers version 1.0.0 (it doesn't know --quit). Ending Architect ends
  llama.cpp with it. }
procedure StopArchitect();
var
  Exe: String;
  ResultCode: Integer;
begin
  if not ArchitectRunning() then
    Exit;
  Exe := ExpandConstant('{app}\Architect.exe');
  if FileExists(Exe) then
    Exec(Exe, '--quit', '', SW_HIDE, ewWaitUntilTerminated, ResultCode);
  WaitUntilArchitectStops(2);
  if not ArchitectRunning() then
    Exit;
  Exec(ExpandConstant('{sys}\taskkill.exe'), '/IM Architect.exe /F', '', SW_HIDE, ewWaitUntilTerminated, ResultCode);
  WaitUntilArchitectStops(10);
end;

var
  { Set once the new files are in place (the [Run] entries then start Architect). }
  FilesInstalled: Boolean;
  { Setup closed a running Architect (so it must start one again, whatever happens). }
  StoppedArchitect: Boolean;

{ /RELAUNCH=window or /RELAUNCH=tray: Architect started this Setup to update itself. }
function RelaunchWanted(How: String): Boolean;
begin
  Result := CompareText(ExpandConstant('{param:relaunch|}'), How) = 0;
end;

{ Runs after "Install" is clicked and before any file is replaced. }
function PrepareToInstall(var NeedsRestart: Boolean): String;
begin
  StoppedArchitect := ArchitectRunning();
  StopArchitect();
  Result := '';
end;

procedure CurStepChanged(CurStep: TSetupStep);
begin
  if CurStep = ssPostInstall then
    FilesInstalled := True;
end;

{ Safe rollback for self-updates: when Setup stops before the new files are in place (Inno Setup
  then puts the old files back), start the Architect that was there before, so an update that fails
  never leaves the owner without Architect. }
procedure DeinitializeSetup();
var
  Exe: String;
  Params: String;
  ResultCode: Integer;
begin
  if FilesInstalled or not StoppedArchitect then
    Exit;
  if not (RelaunchWanted('window') or RelaunchWanted('tray')) then
    Exit;
  Exe := ExpandConstant('{app}\Architect.exe');
  if not FileExists(Exe) then
    Exit;
  Params := '';
  if RelaunchWanted('tray') then
    Params := '--no-window';
  Exec(Exe, Params, '', SW_SHOWNORMAL, ewNoWait, ResultCode);
end;
