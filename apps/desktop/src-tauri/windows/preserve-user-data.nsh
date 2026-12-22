; Refuse updates while the application or its worker has a locked executable.
!macro BC_CHECK_FILE file
  ${If} ${FileExists} "$INSTDIR\${file}"
    System::Call 'kernel32::CreateFileW(w "$INSTDIR\${file}", i 0x40000000, i 0, p 0, i 3, i 0, p 0) p .r8'
    ${If} $8 == -1
      MessageBox MB_ICONSTOP|MB_OK "BetterColab is running or locked. Finish your jobs and exit before continuing." /SD IDOK
      SetErrorLevel 32
      Quit
    ${EndIf}
    System::Call 'kernel32::CloseHandle(p r8)'
  ${EndIf}
!macroend

!macro BC_REQUIRE_EXIT
  !insertmacro BC_CHECK_FILE "bettercolab.exe"
  !insertmacro BC_CHECK_FILE "bettercolab-backend.exe"
!macroend

 ; Run before the interactive reinstall page can offer to invoke a legacy uninstaller.
!define MUI_CUSTOMFUNCTION_GUIINIT BC_BeforePages
Function BC_BeforePages
  !insertmacro BC_REQUIRE_EXIT
FunctionEnd

!macro NSIS_HOOK_PREINSTALL
  !insertmacro BC_REQUIRE_EXIT
  !insertmacro BC_CHECK_FILE "uninstall.exe"
!macroend

; The full setup must refresh the uninstaller as well as both binaries.
!macro NSIS_HOOK_POSTINSTALL
  ClearErrors
  GetDLLVersion "$INSTDIR\bettercolab.exe" $0 $1
  GetDLLVersion "$INSTDIR\uninstall.exe" $2 $3
  ReadRegStr $4 SHCTX "${UNINSTKEY}" "DisplayVersion"
  ${If} $4 != "${VERSION}"
    ; Retry a stale version only for this exact current-user installation.
    ReadRegStr $6 SHCTX "${UNINSTKEY}" "InstallLocation"
    ${If} $6 == '$\"$INSTDIR$\"'
      WriteRegStr SHCTX "${UNINSTKEY}" "DisplayVersion" "${VERSION}"
      ReadRegStr $4 SHCTX "${UNINSTKEY}" "DisplayVersion"
    ${EndIf}
  ${EndIf}
  ReadRegStr $5 SHCTX "${UNINSTKEY}" "UninstallString"
  ${If} ${Errors}
  ${OrIf} $0 != $2
  ${OrIf} $1 != $3
  ${OrIf} $4 != "${VERSION}"
  ${OrIf} $5 != '$\"$INSTDIR\uninstall.exe$\"'
    MessageBox MB_ICONSTOP|MB_OK "The uninstall entry or binary version does not match. Close BetterColab and rerun the full setup." /SD IDOK
    SetErrorLevel 13
    Quit
  ${EndIf}
!macroend

; The pinned Tauri CLI's default NSIS uninstaller recursively removes both
; per-user bundle data directories when the data checkbox or /DELETEAPPDATA
; is set. Outputs/backups may be inside either tree or behind a junction.
; Never allow generic recursive data removal. Use in-app guarded maintenance.
!macro NSIS_HOOK_PREUNINSTALL
  !insertmacro BC_REQUIRE_EXIT
  StrCpy $DeleteAppDataCheckboxState 0
  DetailPrint "BetterColab keeps user data and generated output folders."
!macroend
