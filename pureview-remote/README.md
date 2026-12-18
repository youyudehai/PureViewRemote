# PureView Remote

Windows 双端远程桌面工具。桌面版使用 SDL2、PyAV 和 UDP，浏览器端使用 WebCodecs 或 MSE。仅在自己拥有或获准控制的设备上使用。

## 升级前检查

- 请先退出两端程序。若设备配置或私钥曾被分享，请在能现场操作设备时更换身份。先确保有其他方式访问被控电脑，避免失去连接。
- 单文件版通常把配置保存在 `%APPDATA%\PureViewRemote`。若该目录不可写，依次检查 EXE 同级的 `PureViewRemote_Data` 和 `%USERPROFILE%\PureViewRemote`。源码版使用本目录。
- 如需更换身份，请先把旧的 `config.json` 和 `certs` 文件夹移到安全的离线备份位置。重新启动后程序会生成新设备码、授权码、配对令牌、组网密钥和 TLS 证书。**直接替换 EXE 会沿用本机已有配置。** 请重新配对，不要恢复旧凭据。已在其他地方复用的授权码也应一并更换。
- 请勿上传配置、证书、私钥或日志。仅从当前分支移除文件不会清除 Git 历史。

## 使用成品

1. 在两台 Windows x64 电脑上分别打开 `PureViewRemote.exe`。EXE 包含 EasyTier、FFmpeg、SDL2 和 Python 运行环境，无需单独安装。硬件加速需要兼容的显卡和驱动。
2. 两台电脑默认都会启动被控服务。建议勾选「新连接需本机弹窗同意」。只用来控制其他电脑的一端可以点击「暂停服务」。
3. 在控制端右侧输入对方设备码和授权码。请通过私密渠道传递凭据。局域网直连请使用可信网络，避免直接把控制端口暴露在公网。
4. 手机或平板可通过主界面的二维码打开网页。独立的移动设备如需跨网加入 EasyTier 网络，仍需配置它自己的网络连接。

| 快捷键 | 功能 |
| --- | --- |
| F8 或 Ctrl+Shift+S | 打开画质、显示器、声音与快捷控制面板 |
| F11 或 Alt+Enter | 切换全屏 |
| Ctrl+Shift+L | 切换鼠标锁定 |
| Ctrl+Shift+M | 切换本地声音 |

### 画质与延迟

- 标题栏的网络 RTT 是往返时间。画面延迟还包括采集、编码、排队、解码和显示。请在相同分辨率、帧率、网络路径下比较。
- 已识别的中继连接会在启动时限制码率，持续拥堵时再下调。临时设置作用于当前共享的视频流，最后一台设备断开后恢复默认值。局域网和 P2P 直连不使用该中继保护。路径识别以打开观看窗口时的状态为准。
- 更改编码参数时，切换到新关键帧前可能短暂停顿。单独切换声音、重复应用相同参数不会重启视频编码器。改动 EasyTier 节点会重载网络，可能暂时中断连接。
- 在同一条线路上，可先试 1080p、60 FPS、4:2:0。如果 RTT 随画面运动显著升高，可逐步降低码率。RTT 平稳但帧率下降时，检查编码器、解码器和显卡负载。

## 从源码生成 EXE

仅构建电脑需要带 Tcl/Tk 的 **Python 3.12 x64**。请使用 Windows，保留仓库自带的 `bin/easytier` 与 `web`。双击 `3-一键打包发送给其他电脑.bat`，脚本会创建虚拟环境、安装锁定版本的构建依赖并打包。也可以手动运行以下 PowerShell 命令。

```powershell
py -3.12 -m venv .venv
.\.venv\Scripts\python.exe -m pip install --only-binary=:all: -r requirements-build.txt
.\.venv\Scripts\python.exe pack_portable.py
```

输出为 `dist\PureViewRemote.exe` 和 `dist\PureView-Remote-双端便携包.zip`。便携包仅包含新构建的 EXE 和中文说明。旧版依赖复制被控端配置的脚本已移除，控制端改用主界面输入设备码和授权码。

开发时可用 `python gui_app.py` 打开主界面，或用 `python start.py` 单独运行命令行服务端。可选的下载与防火墙脚本不属于正常启动步骤。

## 离线回归测试

安装构建依赖后，在此目录使用虚拟环境的 Python 运行以下命令。测试不需要连接真实设备，覆盖 SDL 事件队列、配置保存、音视频热切换、UDP 帧重组及合成画面的 FFmpeg 编解码。

```powershell
.\.venv\Scripts\python.exe -m unittest tests.test_offline_legacy tests.test_settings_io tests.test_video_settings tests.test_viewer_events tests.test_stream_switch
```

原有的 `tests/test_suite.py` 还包含依赖 Windows 设备、显卡及网络的集成测试，应在专用测试环境中运行。
