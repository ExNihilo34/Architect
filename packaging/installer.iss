; Inno Setup script for Oracle (per-user install, no admin rights needed).
; Build after PyInstaller, from the repository root:
;   iscc /DAppVersion=2.2.0 packaging\installer.iss
; Output: dist\Oracle-Setup-v<version>.exe

#ifndef AppVersion
  #define AppVersion "2.2.0"
#endif

[Setup]
AppId={{6F1C2B7E-4D3A-4E8B-9C51-0A7D2E9F3B64}
AppName=Oracle
AppVersion={#AppVersion}
AppVerName=Oracle {#AppVersion}
AppPublisher=ExNihilo34
AppPublisherURL=https://github.com/ExNihilo34/Oracle
AppSupportURL=https://github.com/ExNihilo34/Oracle
VersionInfoVersion={#AppVersion}
DefaultDirName={localappdata}\Programs\Oracle
DisableDirPage=yes
DisableProgramGroupPage=yes
DisableReadyPage=yes
PrivilegesRequired=lowest
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible
MinVersion=10.0
OutputDir=..\dist
OutputBaseFilename=Oracle-Setup-v{#AppVersion}
SetupIconFile=oracle.ico
UninstallDisplayIcon={app}\Oracle.exe
UninstallDisplayName=Oracle
WizardStyle=modern
Compression=lzma2/ultra64
SolidCompression=yes
; Setup closes a running Oracle itself before files are replaced: see StopOracle in [Code].
; Deliberately no AppMutex: with it Setup (and the uninstaller) would stop at "Oracle is
; currently running. Please close all instances of it now", before any of this script runs,
; and Oracle's only window is its icon next to the clock. CloseApplications stays as a second
; line of defence for anything else that holds a file open.
CloseApplications=force
RestartApplications=no

[Languages]
Name: "english"; MessagesFile: "compiler:Default.isl"

[Tasks]
Name: "desktopicon"; Description: "Create a desktop shortcut"; GroupDescription: "Shortcuts:"

[Files]
Source: "..\dist\Oracle\*"; DestDir: "{app}"; Flags: ignoreversion recursesubdirs createallsubdirs

[InstallDelete]
; Remove files of the previous version so old modules never linger.
Type: filesandordirs; Name: "{app}\_internal"

[Icons]
Name: "{userprograms}\Oracle"; Filename: "{app}\Oracle.exe"; Comment: "Your private AI"
Name: "{userdesktop}\Oracle"; Filename: "{app}\Oracle.exe"; Comment: "Your private AI"; Tasks: desktopicon

[Registry]
; Oracle registers "start with Windows" itself (Settings → General). Remove it on uninstall.
Root: HKCU; Subkey: "Software\Microsoft\Windows\CurrentVersion\Run"; ValueType: none; ValueName: "Oracle"; Flags: uninsdeletevalue

[Run]
Filename: "{app}\Oracle.exe"; Description: "Open Oracle now"; Flags: nowait postinstall skipifsilent
; Oracle updating itself (oracle/selfupdate.py) runs this Setup with /VERYSILENT /RELAUNCH=window
; (the owner clicked "Install") or /RELAUNCH=tray (installed by itself while Oracle wasn't busy):
; start the new Oracle again, with its window or quietly next to the clock.
Filename: "{app}\Oracle.exe"; Flags: nowait; Check: RelaunchWanted('window')
Filename: "{app}\Oracle.exe"; Parameters: "--no-window"; Flags: nowait; Check: RelaunchWanted('tray')

[UninstallRun]
; Entries run in this order, before any file is removed.
; Stop Oracle (and with it llama.cpp) before its files are removed: first ask it to quit, as
; "Quit Oracle" does (it saves what it was doing; returns once it has gone, or after 20 seconds),
; then make sure. taskkill does nothing when Oracle has already gone.
Filename: "{app}\Oracle.exe"; Parameters: "--quit"; Flags: runhidden waituntilterminated skipifdoesntexist; RunOnceId: "QuitOracle"
Filename: "{sys}\taskkill.exe"; Parameters: "/IM Oracle.exe /F"; Flags: runhidden waituntilterminated; RunOnceId: "StopOracle"
; Then (so a running Oracle can't share itself again) remove the Tailscale Serve share that remote
; access set up: it outlives Oracle. Oracle.exe removes it only if it points at Oracle's own port
; (never anything else shared through Tailscale) and does nothing if Tailscale isn't installed.
; Its exit code is ignored: the uninstall goes on either way.
Filename: "{app}\Oracle.exe"; Parameters: "--cleanup-remote"; Flags: runhidden waituntilterminated skipifdoesntexist; RunOnceId: "RemoveTailscaleShare"

; Your chats, settings and downloaded models stay in %LOCALAPPDATA%\Oracle and the
; Hugging Face cache, so reinstalling keeps them. Delete those folders to remove them.

[Code]
const
  { The mutex a running Oracle holds (oracle/winsys.py, single_instance). }
  OracleMutex = 'Local\OracleLocalAI';

function OracleRunning(): Boolean;
begin
  Result := CheckForMutexes(OracleMutex);
end;

{ Waits until the running Oracle has gone, for Seconds at most. }
procedure WaitUntilOracleStops(Seconds: Integer);
var
  I: Integer;
begin
  for I := 1 to Seconds * 10 do
  begin
    if not OracleRunning() then
      Break;
    Sleep(100);
  end;
end;

{ Oracle starts with Windows and lives next to the clock, so it is nearly always running when
  a newer Setup is started. Close it for the owner: ask it to quit, as "Quit Oracle" does
  (Oracle.exe --quit returns once it has gone, or after 20 seconds), then make sure with
  taskkill, which also covers version 1.0.0 (it doesn't know --quit). Ending Oracle ends
  llama.cpp with it. }
procedure StopOracle();
var
  Exe: String;
  ResultCode: Integer;
begin
  if not OracleRunning() then
    Exit;
  Exe := ExpandConstant('{app}\Oracle.exe');
  if FileExists(Exe) then
    Exec(Exe, '--quit', '', SW_HIDE, ewWaitUntilTerminated, ResultCode);
  WaitUntilOracleStops(2);
  if not OracleRunning() then
    Exit;
  Exec(ExpandConstant('{sys}\taskkill.exe'), '/IM Oracle.exe /F', '', SW_HIDE, ewWaitUntilTerminated, ResultCode);
  WaitUntilOracleStops(10);
end;

var
  { Set once the new files are in place (the [Run] entries then start Oracle). }
  FilesInstalled: Boolean;
  { Setup closed a running Oracle (so it must start one again, whatever happens). }
  StoppedOracle: Boolean;

{ /RELAUNCH=window or /RELAUNCH=tray: Oracle started this Setup to update itself. }
function RelaunchWanted(How: String): Boolean;
begin
  Result := CompareText(ExpandConstant('{param:relaunch|}'), How) = 0;
end;

{ Runs after "Install" is clicked and before any file is replaced. }
function PrepareToInstall(var NeedsRestart: Boolean): String;
begin
  StoppedOracle := OracleRunning();
  StopOracle();
  Result := '';
end;

procedure CurStepChanged(CurStep: TSetupStep);
begin
  if CurStep = ssPostInstall then
    FilesInstalled := True;
end;

{ Safe rollback for self-updates: when Setup stops before the new files are in place (Inno Setup
  then puts the old files back), start the Oracle that was there before, so an update that fails
  never leaves the owner without Oracle. }
procedure DeinitializeSetup();
var
  Exe: String;
  Params: String;
  ResultCode: Integer;
begin
  if FilesInstalled or not StoppedOracle then
    Exit;
  if not (RelaunchWanted('window') or RelaunchWanted('tray')) then
    Exit;
  Exe := ExpandConstant('{app}\Oracle.exe');
  if not FileExists(Exe) then
    Exit;
  Params := '';
  if RelaunchWanted('tray') then
    Params := '--no-window';
  Exec(Exe, Params, '', SW_SHOWNORMAL, ewNoWait, ResultCode);
end;
