# Android Google 授权桥

**路径**：系统 Google Play 服务的 AuthorizationClient → 官方账号选择/权限同意界面 → 受 Android 管理的 PendingIntent 结果 → 应用内 Rust。不是在 WebView 中收集账号密码，也不模仿桌面客户端。Drive 另行要求的 Google HTTPS 同意页面在外部浏览器打开。手机不需要申请 GCP 项目、安装桌面 CLI 或导入其 OAuth 文件。

**发布条件，而非用户操作**：发布者须在自己的 Google 项目中注册 Android 客户端（包名 `dev.bettercolab.desktop` + 实际分发 APK 的签名证书 SHA-1），且 Google 必须允许该客户端请求应用所需权限，包括 Colab Runtime 权限。如果服务端拒绝客户端/范围、账号受 Workspace 策略限制、或设备缺少 Google Play 服务，应显示原因，不能保证登录可用。即使拿到了身份也不等于能分配 GPU。没有使用 Google CLI/VS Code 扩展的客户端身份，没有模拟安卓回环、冒用深链或复制登录令牌。代理字段只影响 BetterColab 自己发出的 HTTP 请求；系统账户同意页和 Play 服务由 Android 网络策略、系统代理或 VPN 管理。

**签名**：GitHub Actions 未配置发布密钥时仍走原开发签名路径；每次重新生成的测试证书不构成固定 OAuth 身份。维护者可配置这四个 GitHub Actions secrets：`BETTERCOLAB_ANDROID_KEYSTORE_B64`、`BETTERCOLAB_ANDROID_KEYSTORE_PASSWORD`、`BETTERCOLAB_ANDROID_KEY_ALIAS`、`BETTERCOLAB_ANDROID_KEY_PASSWORD`。非完整配置直接失败。不要将密钥或密码提交到仓库。Play 分发时请注册 Play **应用签名证书**，不是上传证书。可用 `apksigner verify --print-certs app.apk` 核对证书。

**安全边界**：Google Play 服务管理用户授权，短效令牌经进程内桥返回给 Rust，不经 React、本地 HTTP、日志或配置文件。已验证绑定信息可以使用 Android Keystore AES-GCM 加密，落在应用的 no-backup 私有目录。登出仅解除 BetterColab 本地绑定；不移除手机上的 Google 账号，不冒充已全局撤销授权。再次显式绑定会请求账号选择。应用没有导出回调 Activity，也没有任意深链 intent-filter：Google 原生授权通过收到的 PendingIntent/ActivityResult 关联请求；新增自定义 scheme 反而扩大攻击面。Kotlin 插件位于常驻源码目录，由 Tauri 插件构建脚本自动加入每次 freshly generated 的 Android 工程。

**人工验收（需要真实 Android 设备和已注册、获准使用该范围的签名包）**
1. 确认同一包名/签名已注册；安装 APK，点击「绑定」；应弹出系统同意或账号选择页。拒绝/返回时界面不应进入已登录状态。
2. 同意全部所需权限后，检查绑定状态与打码邮箱；重启后仅恢复同一绑定。退出后应清除本地绑定，切换应重新出现账号选择。无 Google Play 服务、系统代理离线、错误签名、拒绝 Colab 权限分别必须给出可理解的错误。
3. 在明确允许消耗 CU 后，检查真实选卡/Drive 挂载，随后主动断开并确认资源释放。端到端成功要另附设备、APK 指纹、时间与匿名化结果，不可以只凭编译或 Mock 宣称通过。

参考：[Google Android 授权](https://developer.android.com/identity/authorization)、[Android 客户端证书](https://developers.google.com/android/guides/client-auth)、[Android loopback 退役](https://developers.google.com/identity/protocols/oauth2/resources/loopback-migration)、[Google Android Keystore](https://developer.android.com/privacy-and-security/keystore)、[Tauri mobile plugins](https://v2.tauri.app/develop/plugins/develop-mobile/)。
