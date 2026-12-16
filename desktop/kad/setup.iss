; Compiled on the Windows runner with /DOfficeVersion and /SOffice.
[Setup]
AppId=SroOfficeKad
AppName=СРО Офис — КАД
AppPublisher=СРО Офис
AppVersion={#OfficeVersion}
VersionInfoVersion={#OfficeVersion}.0
PrivilegesRequired=lowest
ArchitecturesAllowed=x64compatible
MinVersion=10.0.19041
DefaultDirName={localappdata}\Programs\SroKad
UsePreviousAppDir=no
DisableDirPage=yes
DisableProgramGroupPage=yes
DisableWelcomePage=yes
DisableFinishedPage=yes
ShowLanguageDialog=no
CloseApplications=no
RestartApplications=no
SetupMutex=SroOfficeKadSetup
ChangesAssociations=yes
UninstallDisplayIcon={app}\SroKad.exe
SetupIconFile=out\icon.ico
OutputDir=out\feed
OutputBaseFilename=SroKadSetup-{#OfficeVersion}
Compression=lzma2/fast
SolidCompression=yes
SignTool=Office
SignedUninstaller=yes

[Languages]
Name: "ru"; MessagesFile: "compiler:Languages\Russian.isl"

[Files]
Source: "out\bin\SRO KAD-win32-x64\SroKad.exe"; DestDir: "{app}"; Flags: ignoreversion sign
Source: "out\bin\SRO KAD-win32-x64\*"; Excludes: "\SroKad.exe,\AppxManifest.xml,\Assets\*"; DestDir: "{app}"; Flags: ignoreversion recursesubdirs

[Icons]
Name: "{userdesktop}\СРО Офис — КАД"; Filename: "{app}\SroKad.exe"
Name: "{userprograms}\СРО Офис — КАД"; Filename: "{app}\SroKad.exe"

[Registry]
Root: HKCU; Subkey: "Software\Classes\srokad"; ValueType: string; ValueData: "URL:СРО Офис — КАД"; Flags: uninsdeletekey
Root: HKCU; Subkey: "Software\Classes\srokad"; ValueType: string; ValueName: "URL Protocol"; ValueData: ""
; This is a fixed shortcut. No URL or command-line arguments reach Electron.
Root: HKCU; Subkey: "Software\Classes\srokad\shell\open\command"; ValueType: string; ValueData: """{app}\SroKad.exe"""

[Run]
Filename: "{app}\SroKad.exe"; WorkingDir: "{app}"; Flags: nowait skipifsilent; BeforeInstall: ReleaseFlag

[Code]
var
  Flag: Integer;

function OpenFileHandle(Name: String; Access, Sharing, Security, Disposition,
  Attributes, Template: LongWord): Integer;
  external 'CreateFileW@kernel32.dll stdcall';
function CloseFileHandle(Handle: Integer): Boolean;
  external 'CloseHandle@kernel32.dll stdcall';

procedure ReleaseFlag;
begin
  if (Flag <> 0) and (Flag <> -1) then CloseFileHandle(Flag);
  Flag := 0;
end;

procedure DeinitializeSetup;
begin
  ReleaseFlag;
end;

function Available(Name: String): Boolean;
var
  Handle, ErrorCode: Integer;
begin
  { GENERIC_WRITE, exclusive, OPEN_EXISTING. Never modify the probed file. }
  Handle := OpenFileHandle(ExpandConstant(Name), $40000000, 0, 0, 3, 0, 0);
  if Handle = -1 then
  begin
    ErrorCode := DLLGetLastError;
    Result := (ErrorCode = 2) or (ErrorCode = 3);
  end
  else
    Result := CloseFileHandle(Handle);
end;

function PrepareToInstall(var NeedsRestart: Boolean): String;
var
  Existing, Directory: String;
  Installed, Incoming: Int64;
  Attempt: Integer;
begin
  Result := '';
  if RegKeyExists(HKCU, 'Software\Classes\srokad') then
    if not RegQueryStringValue(HKCU, 'Software\Classes\srokad\shell\open\command', '', Existing)
      or (CompareText(Existing, ExpandConstant('"{app}\SroKad.exe"')) <> 0) then
    begin
      Result := 'Ссылка КАД уже настроена для другого приложения.';
      Exit;
    end;
  if RegQueryStringValue(HKCU,
    'Software\Microsoft\Windows\CurrentVersion\Uninstall\SroOfficeKad_is1',
    'DisplayVersion', Existing) then
    if StrToVersion(Existing, Installed) and StrToVersion('{#OfficeVersion}', Incoming) then
      if ComparePackedVersion(Installed, Incoming) > 0 then
        Result := 'У вас уже установлена более новая версия КАД-помощника.';
  if Result <> '' then Exit;

  Directory := ExpandConstant('{localappdata}\SroKad-Updates');
  Result := 'Не удалось начать установку КАД-помощника. Попробуйте позже.';
  if not ForceDirectories(Directory) then Exit;
  { CREATE_NEW and FILE_FLAG_DELETE_ON_CLOSE also release the flag on crashes. }
  Flag := OpenFileHandle(Directory + '\installing.flag', $40000000, 7, 0, 1, $04000000, 0);
  if Flag = -1 then Exit;
  for Attempt := 1 to 100 do
  begin
    if Available('{app}\SroKad.exe') and Available('{app}\resources\app.asar') then
    begin
      Result := '';
      Exit;
    end;
    Sleep(100);
  end;
  ReleaseFlag;
  Result := 'Закройте КАД-помощник и повторите установку.';
end;
