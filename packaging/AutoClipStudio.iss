; AutoClip Studio — instalador Windows (Inno Setup 6). Gerado por packaging\build.py:
;   ISCC /DAppVersion=2.0.0 packaging\AutoClipStudio.iss
; Instala POR USUARIO (sem administrador) em %LOCALAPPDATA%\Programs\AutoClip Studio. Os dados de cada pessoa
; (projetos, configuracoes, modelos, logs) ficam em %LOCALAPPDATA%\AutoClip Studio e os videos em Videos\AutoClip Studio:
; a desinstalacao e as atualizacoes NUNCA mexem neles.

#ifndef AppVersion
  #define AppVersion "2.0.0"
#endif
#define AppName "AutoClip Studio"
#define AppExe "AutoClip Studio.exe"
; a mesma identidade que o app usa na barra de tarefas (app.py, APP_USER_MODEL_ID): fixar mostra a logo
#define AppUserModelID "AutoClipStudio.App"

[Setup]
; AppId fixo: a versao nova reconhece a instalada e atualiza no lugar (nao mude)
AppId={{5753DE58-564A-4A78-97D8-7DE1B664B0FA}
AppName={#AppName}
AppVersion={#AppVersion}
AppVerName={#AppName} {#AppVersion}
AppPublisher=Daniel Falcão
AppCopyright=Made by Daniel Falcão
VersionInfoVersion={#AppVersion}
VersionInfoDescription={#AppName} — instalador
PrivilegesRequired=lowest
PrivilegesRequiredOverridesAllowed=
DefaultDirName={autopf}\{#AppName}
DefaultGroupName={#AppName}
DisableProgramGroupPage=yes
DisableDirPage=auto
UsePreviousAppDir=yes
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible
MinVersion=10.0
OutputDir=..\build\installer
OutputBaseFilename=AutoClipStudio_Setup
SetupIconFile=..\assets\autoclip.ico
UninstallDisplayIcon={app}\{#AppExe}
UninstallDisplayName={#AppName}
WizardStyle=modern
Compression=lzma2/max
SolidCompression=yes
; 8 GB de RAM: dicionario de 32 MB e 1 thread (ultra64 com 4 threads estourava a memoria)
LZMADictionarySize=32768
LZMANumBlockThreads=1
CloseApplications=yes
RestartApplications=no

[Languages]
Name: "ptbr"; MessagesFile: "compiler:Languages\BrazilianPortuguese.isl"
Name: "en"; MessagesFile: "compiler:Default.isl"

[CustomMessages]
ptbr.DesktopIcon=Criar atalho na Área de Trabalho
en.DesktopIcon=Create a Desktop shortcut
ptbr.WebView2=Instalando o Microsoft Edge WebView2 (necessário para a janela do app)…
en.WebView2=Installing Microsoft Edge WebView2 (needed by the app window)…
ptbr.KeptData=Seus projetos, configurações e modelos continuam em %1 e os vídeos em %2. Apague essas pastas só se quiser remover tudo.
en.KeptData=Your projects, settings and models are still in %1 and your videos in %2. Delete those folders only if you want to remove everything.

[Tasks]
Name: "desktopicon"; Description: "{cm:DesktopIcon}"; Flags: checkedonce

[InstallDelete]
; atualizacao: tira os arquivos do PROGRAMA da versao anterior (nunca os dados da pessoa, que ficam em outra pasta)
Type: filesandordirs; Name: "{app}\_internal"

[Files]
Source: "..\dist\AutoClip Studio\*"; DestDir: "{app}"; Flags: ignoreversion recursesubdirs createallsubdirs
Source: "..\build\vendor\webview2\MicrosoftEdgeWebview2Setup.exe"; DestDir: "{tmp}"; Flags: deleteafterinstall; Check: NeedsWebView2

[Icons]
Name: "{userprograms}\{#AppName}"; Filename: "{app}\{#AppExe}"; WorkingDir: "{app}"; IconFilename: "{app}\{#AppExe}"; AppUserModelID: "{#AppUserModelID}"; Comment: "{#AppName} — Made by Daniel Falcão"
Name: "{userdesktop}\{#AppName}"; Filename: "{app}\{#AppExe}"; WorkingDir: "{app}"; IconFilename: "{app}\{#AppExe}"; AppUserModelID: "{#AppUserModelID}"; Comment: "{#AppName} — Made by Daniel Falcão"; Tasks: desktopicon

[Run]
Filename: "{tmp}\MicrosoftEdgeWebview2Setup.exe"; Parameters: "/silent /install"; StatusMsg: "{cm:WebView2}"; Flags: waituntilterminated; Check: NeedsWebView2
Filename: "{app}\{#AppExe}"; Description: "{cm:LaunchProgram,{#AppName}}"; Flags: nowait postinstall skipifsilent

[Code]
const
  WV2 = '{F3017226-FE2A-4295-8BDF-00C3A9A7E4C5}';

function HasWebView2(Root: Integer; Key: String): Boolean;
var
  Version: String;
begin
  Result := RegQueryStringValue(Root, Key, 'pv', Version) and (Version <> '') and (Version <> '0.0.0.0');
end;

function NeedsWebView2(): Boolean;
begin
  Result := not (HasWebView2(HKLM, 'SOFTWARE\WOW6432Node\Microsoft\EdgeUpdate\Clients\' + WV2) or
                 HasWebView2(HKLM, 'SOFTWARE\Microsoft\EdgeUpdate\Clients\' + WV2) or
                 HasWebView2(HKCU, 'Software\Microsoft\EdgeUpdate\Clients\' + WV2));
end;

procedure CurUninstallStepChanged(CurUninstallStep: TUninstallStep);
begin
  // os dados da pessoa nunca sao apagados pelo desinstalador: so avisar onde estao
  if (CurUninstallStep = usPostUninstall) and not UninstallSilent() then
    MsgBox(FmtMessage(CustomMessage('KeptData'), [ExpandConstant('{localappdata}\AutoClip Studio'),
      ExpandConstant('{%USERPROFILE}\Videos\AutoClip Studio')]), mbInformation, MB_OK);
end;
