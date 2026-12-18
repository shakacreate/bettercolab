# Windows 卸载与数据保护

普通卸载只移除安装器登记的程序文件和快捷方式。程序卸载前，如需释放空间：在「设置 → 清理应用运行缓存」确认清理应用自己管理的运行缓存；使用「模型仓库 → 卸载 / 清理文件」单独选择权重和位置。不会注销 Google 账号，也不会删除 localOutputDir。卸载后保留其余个人数据，不要手动递归删除整个应用数据目录。

默认 Tauri NSIS 模板提供“Delete the application data”勾选项及 /DELETEAPPDATA 参数，会递归处理 %APPDATA% 与 %LOCALAPPDATA% 下的 dev.bettercolab.desktop。它无法区分缓存、用户自选成品路径、目录联接。配置中的 PREUNINSTALL 钩子因此关闭此分支，包括静默卸载；不会递归扫描数据目录，也不会根据扩展名猜测哪些文件可删除。Windows 发布配置只增补 sidecar，不覆盖此钩子。便携版不运行 NSIS。

升级 Tauri CLI 时复核其内置模板：DeleteAppDataCheckboxState 的初始化必须位于 NSIS_HOOK_PREUNINSTALL 之前，目录删除必须在钩子之后且受该变量控制。发行前在 Windows 虚拟机上以含哨兵作品的测试目录验证普通卸载、勾选移除数据及 /S /DELETEAPPDATA 三种流程。
