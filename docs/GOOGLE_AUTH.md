# 绑定 Google Colab、代理与验收

**Google 身份登录不等于 Colab 实例权限。** BetterColab 不内置、不复制官方 Colab CLI 或 VS Code 扩展的 OAuth 客户端秘密，不读取它们的浏览器 Cookie、凭据文件或钥匙串。也不把授权流程转发给自建远程服务。

## Windows / Linux 桌面：官方 Google Cloud CLI（ADC）

1. 从 [Google 官方安装指南](https://cloud.google.com/sdk/docs/install)安装 Google Cloud CLI，并重新打开 BetterColab，使其找到系统 PATH 上的 `gcloud`。
2. 在「绑定 Google 账号」选择默认方式或「Google Cloud CLI」，在系统浏览器同意授权。如果有多个 Google 账号，选择有 Colab 权限且要连接 Drive 的账号。BetterColab 使用专用的 Google CLI 配置目录，并经由 CLI 获取短期访问令牌；不会借用或覆盖其他项目的全局 ADC 配置。Python sidecar 用系统钥匙串保存授权；纯 Rust 桌面回退使用官方 CLI 自己的应用专用私有目录保存 ADC，不把令牌送进前端。
3. 绑定时只读检查 Google 身份和 Colab 实例列表权限，不申请实例。Windows 若使用 Python sidecar，连接还需要本机 OpenSSH 的 `ssh`、`ssh-keygen` 和 `ssh-keyscan`。之后选择算力卡连接才会申请 runtime，可能消耗计算单元。退出 BetterColab 不会退出浏览器或其他 Google CLI 应用。

重启 Windows 的 Python sidecar 后，显示已打码的历史邮箱并不表示本次会话已绑定。点一次「确认绑定」：有效的系统凭据库记录会非交互刷新，随后重新只读验证 Google 身份和 Colab 实例列表，不打开新同意页，也不申请 GPU。若登录已被撤销、凭据库不可用或服务拒绝访问，界面仍不算绑定；请根据错误提示处理。退出账号会清除本应用保存的凭据和该账号的 CU 缓存。

这一方案依据 [Google Colab CLI 支持的 ADC 接入](https://github.com/googlecolab/google-colab-cli#global-options)、[官方授权命令](https://cloud.google.com/sdk/gcloud/reference/auth/application-default/login)和[官方令牌命令](https://cloud.google.com/sdk/gcloud/reference/auth/application-default/print-access-token)。Colab CLI 文档列出的 ADC scopes 为 `openid`、`cloud-platform`、`userinfo.email` 与 `colaboratory`；不应把普通 Google 登录或默认 ADC 权限当成等效方案。官方 CLI 自带的远程复制授权码流程不被 BetterColab 模仿。可用性仍取决于 Google 是否批准实际账号的权限及该环境的网络。

**高级选项（桌面）**：仅对已获 Colab scope 许可的桌面 OAuth client 有用。把 Google 提供的客户端 JSON 安装在该应用状态目录的 `google-oauth-client.json`，或设置 `BETTERCOLAB_GOOGLE_OAUTH_CONFIG` 指向自有文件，再选择自定义客户端。客户端 ID 或凭据不得提交到仓库。官方 [Colab VS Code 扩展的贡献指南](https://github.com/googlecolab/colab-vscode/blob/main/docs/contributing.md)也要求开发者使用配置的客户端；下载源码不会获得扩展成品的授权客户端身份。旧版自建项目即使能打开同意页，也可能被 Google 拒绝 `colaboratory`。

## Android：Google Play 服务系统授权

Android 不能套用桌面的回环地址或假冒已批准的桌面应用。这是 [Google 的原生应用回调限制](https://developers.google.com/identity/protocols/oauth2/resources/loopback-migration)。原生桥接使用系统授权组件，不在 WebView 收集账号密码。正式使用前，维护者必须用发布包的真实包名与签名指纹注册 Android OAuth 客户端，并确认 Google 对 Colab scope 的许可；临时签名 APK 或系统缺少 Google Play 服务的设备不能据此宣称可完成绑定。

## 代理

- “网络代理地址”留空时，后端遵守其 HTTP 客户端支持的系统/环境代理设置（例如 `HTTP_PROXY`/`HTTPS_PROXY`、`NO_PROXY`）。也可显式填写 `http://127.0.0.1:7890`（手机上的 127.0.0.1 指手机本身）；设置接受不含认证信息、路径、查询或片段的 HTTP(S) 地址。
- 应用到 127.0.0.1 本地后端、本地 OAuth 回调、推理隧道的请求不应走外部代理。系统浏览器和 Android 系统授权遵循设备自己的网络配置，需要在设备上也能打开 Google 授权页面；应用内代理不会更改系统浏览器。Android 的 Wi-Fi PAC/代理自动发现未验证；必要时使用明确的应用 HTTP(S) 代理，并用设备网络设置或 VPN 覆盖系统授权页。
- Hugging Face 权重从 Colab VM 拉取；本地代理不是 Colab 上可用的网络代理。不得把本地代理或登录令牌下发到 Colab。Colab VM 对上游的可达性仍须单独验证。

## 发版必测

1. 在真实 Windows 安装包和用已注册证书签名的 Android APK 分别绑定、取消、退出、换账号，检查代理和凭据隔离。模拟授权测试不能替代真实 Google 调用。
2. 确认 Colab 所有权限和设备地域可用；单独获准使用实例后，再从选卡、Drive 授权、权重下载/校验、六阶段部署、推理到回传逐项实测。
3. 浏览器打开或身份可见不是实测 GPU 成功；写回作品并确认 GPU 释放后，才接受该模型、变体、任务和卡档的测试收据。
