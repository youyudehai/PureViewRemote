# PureView Remote 安卓控制端 · v1.9

[下载签名 APK · v1.9](https://github.com/youyudehai/PureViewRemote/releases/download/v1.9/PureViewRemote.apk) · [下载 Windows x64 被控端 · v1.9.1](https://github.com/youyudehai/PureViewRemote/releases/download/v1.9.1/PureViewRemote.exe) · [安卓 v1.9 发布页](https://github.com/youyudehai/PureViewRemote/releases/tag/v1.9)

v1.9.1 仅更新 Windows。已安装安卓 v1.9 的手机可继续使用，无需重装 APK。若电脑启动时反复出现系统提示，可在电脑的[节点设置中检查权限](../pureview-remote/README.md#启动权限与系统提示)。

适用于 Android 8.0 及以上的 ARM64 手机。手机只作控制端。首次使用建议在电脑旁完成配对，然后关闭手机 Wi-Fi，试一次流量连接。只控制自己的电脑或已获授权的设备。

## 最快连接方式

1. 从托盘退出旧版 Windows 程序，更新 EXE 后重新打开。确保被控服务和 EasyTier 已启动。离开电脑前，如需无人值守，先在电脑上设置独立的连接密码。
2. 在电脑端点「扫码」，用流量时选「手机流量 · 内置组网」。手机端点「扫码配对」，或通过可信渠道粘贴配对链接。电脑和手机在同一可信网络时可以选「局域网」。有多张网卡时，请切换到手机能访问的地址。
3. 核对设备码，输入连接密码或当前授权码，点「连接电脑」。按电脑端设置确认。跨网二维码只包含访问地址、设备码、组网标记和 TLS 公钥指纹。局域网二维码还可能含配对令牌，请勿公开。
4. 横屏便于查看。轻点点击、长按右键、单指拖动、双指滚动。点「直接触控」切换为触控板，点「键盘」输入文字。底部工具栏可左右滑动。返回、断开或切到后台会停止控制和内置组网。

## 画面流畅度与恢复

v1.9 在收到首帧后每秒更新一次标题栏。连续滚动网页或拖动窗口，观察 **FPS** 和 **收帧到解码** 两个读数。

| 读数 | 含义 |
| --- | --- |
| FPS | 手机画面纹理实际更新的频率。网络收到的帧或已交给解码器的帧不一定都出现在画面里。 |
| 收帧到解码 | 手机上的视频帧从接收、排队到解码输出的耗时。没有新画面或时间戳无法匹配时显示「—」。不含电脑采集、编码、网络传输和屏幕刷新。 |

网络恢复后若多帧集中到达，手机会跳过部分已经解码的过时画面，尽量显示新画面。解码前的队列超时或缺少参考帧时，会丢弃受影响的旧帧并尝试请求关键帧。持续收到视频但解码器停止输出时，手机会尝试重建本机解码器。短时间内再次失败会提示切换兼容模式。

1. **先保持清晰度。** 停帧时点 **画质 → 重新同步画面**。自动和手动请求关键帧共用 1.5 秒间隔，无需连续点击。
2. **仍然卡顿或解码失败**，点 **画质 → 兼容模式**，切到 H.264、4:2:0、最高 720p、30 FPS、6 Mbps。连续 6 Mbps 视频每小时约用 2.7 GB，实际流量还包含传输开销。
3. **恢复原画**，点 **画质 → 被控端原画**。所有观看者共享这台电脑的视频编码器。切换可能短暂停帧，只调串流，不改电脑显示模式。

手机使用加密 WebSocket。原生 NVENC 动态调码率仅在 Windows 原生 UDP 控制端单独观看时可用。安卓 v1.9 没有电脑端的 [HDR 校色开关](../pureview-remote/README.md#hdr-画面发白或过曝)和 [F8 诊断面板](../pureview-remote/README.md#画质与延迟)。手机读数不能直接与电脑的网络 RTT 或本机处理 P95 比较。手机加入已有 Windows 会话时，被控端可能切换到兼容的视频封装。

## 我的设备

电脑上启用「我的设备 → 账号同步」，核对目录并确认列表中有本机。希望从手机列表直接选电脑时，请在**每台要连接的电脑**上点「同步手机配对」并确认。该操作可选，默认不会上传配对信息。等待 OneDrive 上传完成。手机端按以下对应关系选入口。

| Windows 来源 | 安卓「我的设备」入口 |
| --- | --- |
| 本机 OneDrive 目录 | 选择 OneDrive 文件，或登录微软账号后选「Windows OneDrive 目录」 |
| 登录微软账号 | 登录同一微软个人账号、使用同一个客户端 ID，选「应用专属目录」 |

### 无需注册应用

在「选择 OneDrive 文件」中，进入账号根目录的 `PureView Remote - Account`，多选全部 `.pvlist` 列表与 `.pvlink` 配对文件。刷新时重读这些文件。新增电脑后请重新选择完整文件集，以免遗漏重命名或删除记录。

系统文件选择器是否能显示 OneDrive、支持长期只读授权，取决于手机和文件提供方。若不支持，请先将这些文件下载到同一手机目录再选择。下载的副本不会随云端自动更新，需要重新下载。取消关联只释放本应用申请的文件读取权限。

### 应用内微软登录

你需要一个公开的 Microsoft Entra 应用程序（客户端）ID。该 APK 没有预设第三方应用 ID。没有注册时可以继续扫码或选择文件。

1. 参考 [Windows 注册指南](../pureview-remote/ONEDRIVE.md#client-id)，创建支持个人微软账号的应用。两端共用一个应用时保留桌面平台和 `http://localhost`。
2. 在该应用的「身份验证 → 添加平台」添加 Android，包名为 `io.pureview.remote`。官方 APK 使用的签名哈希为 `oJj4iZCCNcDnuKcRyXqj9Uh+n88=`。此值是公开的证书摘要。门户据此生成以 `msauth://io.pureview.remote/` 开头的重定向 URI。
3. 在 Microsoft Graph 中选择所需的**委托权限**。Windows 默认根目录方式需要 `Files.Read`，该权限允许读取整个网盘，本应用仅访问指定账号目录。希望限制文件权限时，可使用上面的文件选择器。应用专属目录方式需要 `Files.ReadWrite.AppFolder`，Windows 可读写应用目录，手机只读取设备文件。登录还会请求 `offline_access` 以便刷新登录。
4. 手机点「我的设备 → 登录微软账号」，填写自己创建或信任的公开客户端 ID，选择对应目录。核对系统浏览器上的应用名称、账号和授权范围。在微软网页完成登录后返回应用。不要填写或发送客户端密钥、授权回调、验证码或令牌。
5. 打开列表时会刷新，也可手动刷新。退出登录会清理本应用的登录缓存。若要彻底撤销权限，请在微软账号中撤销应用授权。

手机读取账号列表，不上传手机信息，也不支持电脑的密钥同步模式。设备可见不代表在线或获得远控权限。列表内没有配对信息时可以扫码，或由被控电脑确认同步配对信息。指纹变化后请在电脑旁核对并重新扫码。不要共享该 OneDrive 目录，拥有写权限的人可以替换配对文件。停用配对时可在 OneDrive 中删除相应的 `pvm1-设备码.pvlink`。如果远控凭据可能泄露，还需在被控电脑更改密码或撤销授权。

## 连接范围与验证

- 手机走加密 WebSocket 视频和控制通道。跨网时内置 EasyTier 仅用本机回环端口转发会话，无需系统 VPN、root 或其他组网应用。被控电脑需保留至少一个默认节点、默认虚拟地址 `10.126.126.1`、HTTPS 服务和可由本机环回访问的监听地址。手机端暂不提供电脑端的多中继选路和音频播放。
- 手机只在主动扫码时使用相机。上次连通的地址、设备码和证书指纹保存在应用私有空间，远控密码和授权码不保存。微软登录缓存由 Android Keystore 保护。可单独移除上次连接的电脑。
- 离线测试覆盖协议、视频格式、帧队列、解码恢复、账号文件与模拟传输。尚未在实际手机流量、不同品牌硬件解码器或真实个人微软账号上完成联测，也没有手机端 4K 流畅度的实测结论。跨网连通性和延迟受运营商 NAT、网络和中继影响。

## 从源码构建

Linux x64 环境需要 JDK 17、Gradle 8.11.1、Android SDK 35、Build Tools 35.0.0、NDK 28.2.13676358、rustup、Git、curl、unzip 和 C 编译器。设置 ANDROID_HOME 和 ANDROID_NDK_HOME，在本目录运行以下命令。

```bash
bash build-mesh.sh
gradle :app:testDebugUnitTest :app:lintRelease :app:assembleRelease
```

输出位于 `app/build/outputs/apk/release/app-release-unsigned.apk`，请用自己的 Android 发布证书通过 zipalign 与 apksigner 对齐、签名和验证。自签版本必须在 Entra 登记自己的签名哈希，并在编译时用 `-PandroidLoginSignature=...` 指定对应 Base64 值。请保管好签名私钥，不要上传到仓库。Windows 工作流只自动发布 EXE，APK 需另行签名发布。

[EasyTier v2.6.4 许可和修改说明](app/src/main/assets/easytier.txt) · [固定上游版本和重建脚本](build-mesh.sh) · [AppAuth](https://github.com/openid/AppAuth-Android) · [OkHttp](https://github.com/square/okhttp) · [Bouncy Castle](https://www.bouncycastle.org/) · [ZXing Android Embedded](https://github.com/journeyapps/zxing-android-embedded)
