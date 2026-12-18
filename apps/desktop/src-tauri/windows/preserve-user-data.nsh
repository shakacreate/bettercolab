; The pinned Tauri CLI's default NSIS uninstaller recursively removes both
; per-user bundle data directories when the data checkbox or /DELETEAPPDATA
; is set. Outputs/backups may be inside either tree or behind a junction.
; Never allow generic recursive data removal. Use in-app guarded maintenance.
!macro NSIS_HOOK_PREUNINSTALL
  StrCpy $DeleteAppDataCheckboxState 0
  DetailPrint "BetterColab keeps user data and generated output folders."
!macroend
