; Only app is the installer's property. Keep the selected root, data, config
; and logs out of electron-builder's recursive replacement/removal path.
; The page functions precede the generated language table (2052 = zh-CN).
!ifdef BUILD_UNINSTALLER
  Var aimRemoveHint
  !define MUI_WELCOMEPAGE_TEXT "$aimRemoveHint"
!else
  Var aimFolderHint
  !define MUI_DIRECTORYPAGE_TEXT_TOP "$aimFolderHint"
!endif

!macro customInstallMode
  ; initMultiUser already chose the account. Skip the machine-wide option.
  Abort
!macroend

!macro customInit
  ${If} $installMode != "CurrentUser"
  ${OrIf} $hasPerMachineInstallation == "1"
  ${OrIf} ${isDeleteAppData}
    MessageBox MB_ICONSTOP|MB_OK "Install for the current user without deleting application data." /SD IDOK
    SetErrorLevel 2
    Quit
  ${EndIf}
  ${If} $LANGUAGE == 2052
    StrCpy $aimFolderHint "请选择当前用户可写的安装目录。程序安装在 app 文件夹，新知识库默认保存在 data 文件夹。升级和卸载都会保留知识库、配置和日志。"
  ${Else}
    StrCpy $aimFolderHint "Choose a writable folder. The program goes in app and new libraries go in data. Updates and uninstall keep your library, settings and logs."
  ${EndIf}

  ; InstallLocation points at app, whereas the directory page shows its parent.
  ReadRegStr $R0 HKCU "${INSTALL_REGISTRY_KEY}" "AIMRoot"
  ${If} $R0 != ""
  ${AndIf} "$R0\app" == "$INSTDIR"
    StrCpy $INSTDIR "$R0"
  ${EndIf}
  ${If} ${Silent}
    Call aimSelectProgramFolder
  ${EndIf}
!macroend

!macro aimCheckFolder folder
  System::Call 'kernel32::GetFileAttributesW(w "${folder}") i .r0'
  ${If} $0 != -1
    ; FILE_ATTRIBUTE_DIRECTORY, never a reparse point or a regular file.
    IntOp $0 $0 & 0x410
    ${If} $0 != 16
      Goto aimInvalid
    ${EndIf}
    ClearErrors
    GetTempFileName $R3 "${folder}"
    IfErrors aimInvalid
    Delete "$R3"
    IfErrors aimInvalid
  ${EndIf}
!macroend

!macro customPageAfterChangeDir
  ; The stock instFilesPre appends a product name even to an explicitly
  ; typed path. Keep it for bare drives, honour full paths verbatim.
  !undef MUI_PAGE_CUSTOMFUNCTION_PRE
  !define MUI_PAGE_CUSTOMFUNCTION_PRE aimSelectProgramFolder
  Function aimSelectProgramFolder
    ; NSIS GetFullPathName needs the target to exist. The wizard permits
    ; typing a new path, while /D has already created the directory.
    ClearErrors
    CreateDirectory "$INSTDIR"
    IfErrors aimInvalid
    GetFullPathName $INSTDIR "$INSTDIR"
    IfErrors aimInvalid
    ${GetRoot} "$INSTDIR" $R0
    ${If} "$INSTDIR" == "$R0\"
    ${OrIf} "$INSTDIR" == "$R0"
      Call instFilesPre
    ${EndIf}

    ReadRegStr $R0 HKCU "${INSTALL_REGISTRY_KEY}" "InstallLocation"
    ReadRegStr $R1 HKCU "${INSTALL_REGISTRY_KEY}" "AIMRoot"
    ; Each edition has its own registration. A sibling application's
    ; uninstaller can replace its whole program tree, including any nested
    ; library. Check the chosen directory and all ancestors for both /D and
    ; the directory page. Only our own registered flat upgrade is exempt.
    StrCpy $R4 "$INSTDIR"
  aimCheckAncestor:
    System::Call 'kernel32::GetFileAttributesW(w "$R4") i .r0'
    IntOp $0 $0 & 0x400
    ${If} $0 != 0
      Goto aimInvalid
    ${EndIf}
    ${If} $R4 != $INSTDIR
      IfFileExists "$R4\app\resources\app.asar" aimInvalid
    ${EndIf}
    ${If} $R4 != $INSTDIR
    ${OrIf} $R4 != $R0
    ${OrIf} $R1 != ""
      IfFileExists "$R4\resources\app.asar" aimInvalid
    ${EndIf}
    ${GetParent} "$R4" $R5
    ${If} $R5 != ""
    ${AndIf} $R5 != $R4
      StrCpy $R4 "$R5"
      Goto aimCheckAncestor
    ${EndIf}
    ${If} $R0 != ""
      ; Older one-click builds removed their entire program directory. Only
      ; reuse a flat installation if it holds no user storage. Do this check
      ; even when /D selects a different root, before invoking that uninstaller.
      ${If} $R1 == ""
        IfFileExists "$R0\data" aimLegacyData
        IfFileExists "$R0\.data" aimLegacyData
        IfFileExists "$R0\config" aimLegacyData
        IfFileExists "$R0\logs" aimLegacyData
        IfFileExists "$R0\.env" aimLegacyData
      ${ElseIf} "$R0" != "$R1\app"
        Goto aimInvalid
      ${EndIf}
      StrLen $R2 "$R0\"
      StrCpy $R3 "$INSTDIR\" $R2
      ${If} $R3 == "$R0\"
        ${If} $R1 != ""
        ${OrIf} $R0 != $INSTDIR
          Goto aimInvalid
        ${EndIf}
      ${EndIf}
    ${EndIf}

    StrCpy $R2 "$INSTDIR\app"
    System::Call 'kernel32::GetFileAttributesW(w "$R2") i .r0'
    ${If} $0 != -1
      IntOp $0 $0 & 0x410
      ${If} $0 != 16
      ${OrIf} $R0 != $R2
      ${OrIf} $R1 != $INSTDIR
        Goto aimInvalid
      ${EndIf}
    ${EndIf}

    !insertmacro aimCheckFolder "$INSTDIR"
    !insertmacro aimCheckFolder "$INSTDIR\data"
    !insertmacro aimCheckFolder "$INSTDIR\config"
    !insertmacro aimCheckFolder "$INSTDIR\logs"
    StrCpy $INSTDIR "$R2"
    Return

  aimLegacyData:
    ${If} $LANGUAGE == 2052
      MessageBox MB_OK|MB_ICONSTOP "旧版程序目录中发现用户数据。为防止旧版卸载器删除数据，升级已停止。请先将数据移出旧版程序目录并备份。" /SD IDOK
    ${Else}
      MessageBox MB_OK|MB_ICONSTOP "Upgrade stopped to protect files inside the old program directory. Back up and move user data out of that folder before upgrading." /SD IDOK
    ${EndIf}
    SetErrorLevel 2
    Quit
  aimInvalid:
    ${If} $LANGUAGE == 2052
      MessageBox MB_OK|MB_ICONSTOP "请选择可写的独立目录。请勿选择现有应用的安装目录、其子目录或链接。" /SD IDOK
    ${Else}
      MessageBox MB_OK|MB_ICONSTOP "Select a writable folder outside other installation trees. Avoid links and unrelated app subfolders." /SD IDOK
    ${EndIf}
    SetErrorLevel 2
    Quit
  FunctionEnd
!macroend

; An automatic update renames existing links without changing the old tooltip.
; Only replace our previous default description. Preserve user arguments, custom
; descriptions and the choice to remove either shortcut.
!include Win\COM.nsh
!macro aimRefreshLink link
  ${If} ${FileExists} "${link}"
    !insertmacro ComHlpr_CreateInProcInstance ${CLSID_ShellLink} ${IID_IShellLink} r0 ""
    ${If} $0 P<> 0
      ${IUnknown::QueryInterface} $0 '("${IID_IPersistFile}",.r1)'
      ${If} $1 P<> 0
        ${IPersistFile::Load} $1 '("${link}",0).r2'
        ${If} $2 = 0
          ${IShellLink::GetPath} $0 '(.r3,${NSIS_MAX_STRLEN},0,4).r5'
          ${IShellLink::GetDescription} $0 '(.r4,${NSIS_MAX_STRLEN}).r6'
          ${If} $5 = 0
          ${AndIf} $6 = 0
          ${AndIf} $3 == "$appExe"
          ${AndIf} $4 == "$oldShortcutName"
            ${IShellLink::SetDescription} $0 '("${APP_DESCRIPTION}").r2'
            ${If} $2 = 0
              ${IPersistFile::Save} $1 '("${link}",1)'
            ${EndIf}
          ${EndIf}
        ${EndIf}
        ${IUnknown::Release} $1 ""
      ${EndIf}
      ${IUnknown::Release} $0 ""
    ${EndIf}
  ${EndIf}
!macroend

!macro customInstall
  ${GetParent} "$INSTDIR" $R0
  WriteRegStr HKCU "${INSTALL_REGISTRY_KEY}" "AIMRoot" "$R0"
  CreateDirectory "$R0\data"
  CreateDirectory "$R0\config"
  CreateDirectory "$R0\logs"
  ${If} $keepShortcuts == "true"
  ${AndIf} $oldShortcutName != "${SHORTCUT_NAME}"
    !insertmacro aimRefreshLink "$newDesktopLink"
    !insertmacro aimRefreshLink "$newStartMenuLink"
  ${EndIf}
!macroend

!macro customUnInit
  ${If} $LANGUAGE == 2052
    StrCpy $aimRemoveHint "将卸载 ${PRODUCT_NAME} 程序并移除快捷方式。$\r$\n$\r$\n本机知识库、配置和日志都会保留。重新安装时请选择原安装目录，即可继续使用。"
  ${Else}
    StrCpy $aimRemoveHint "Setup will remove the program and its shortcuts. Your library, settings and logs will stay on this computer. Select the same folder to use them again when reinstalling."
  ${EndIf}
  ; Fail closed on missing registration, unexpected paths or junctions.
  ReadRegStr $R0 HKCU "${INSTALL_REGISTRY_KEY}" "AIMRoot"
  System::Call 'kernel32::GetFileAttributesW(w "$INSTDIR") i .r0'
  IntOp $0 $0 & 0x410
  ${If} $installMode != "CurrentUser"
  ${OrIf} $R0 == ""
  ${OrIf} "$INSTDIR" != "$R0\app"
  ${OrIf} $0 != 16
  ${OrIf} ${isDeleteAppData}
    SetErrorLevel 2
    Quit
  ${EndIf}
!macroend
