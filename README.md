# PureView Remote

Windows x64 远程桌面和串流工具。单文件 EXE 内置 EasyTier、FFmpeg 和 SDL2。

**[下载最新正式版 PureViewRemote.exe](https://github.com/youyudehai/PureViewRemote/releases/latest/download/PureViewRemote.exe)** · [全部版本与 SHA-256 校验值](https://github.com/youyudehai/PureViewRemote/releases)

## v1.3 色彩转换

被控端开启 HDR 时，若控制端画面发白或高光过曝，在控制端按 **F8 → 开启 HDR → SDR**。默认关闭，支持桌面和网页端。转换仅在当前共享视频流中生效，不改变 Windows 显示设置。[使用说明与兼容模式](pureview-remote/README.md#hdr-画面发白或过曝)

## 从 v1.1 或更早版本升级

点主窗口的 × 可收到系统托盘。双击图标恢复窗口，右键可暂停服务或退出。

**请在能现场操作被控电脑时升级。** 旧版默认直连的配置会恢复为逐次确认。需要无人值守时，请先断开远程连接，在被控电脑本机勾选「无人值守」并确认，用新授权码重新配对。若曾公开设备配置或私钥，请先按[升级说明](pureview-remote/README.md#升级前检查)更换设备身份和证书。

- [使用说明、无人值守与延迟排查](pureview-remote/README.md)
- [源码与测试](pureview-remote/)
- [Windows 一键打包脚本](pureview-remote/3-一键打包发送给其他电脑.bat)

## 发布新版本

在 [Windows build and release](https://github.com/youyudehai/PureViewRemote/actions/workflows/windows.yml) 页面点击 **Run workflow**，选择 `main`，在 `version` 填写未使用的版本号，例如 `v1.4` 或 `v1.4.1`，再点击 **Run workflow**。留空只做构建检查。

也可从本地推送对应版本标签，指向准备发布的提交。以下两条命令与网页发布方式二选一。

```bash
git tag v1.4
git push origin refs/tags/v1.4
```

普通代码提交到 main 会按路径触发测试和构建。发布时，GitHub Actions 会在 Windows 上运行离线测试、打包、检查内置组件并运行 EXE 自检。全部通过后，独立的发布任务会核对 SHA-256，上传 EXE 至草稿并核对上传结果，再公开 Release。Actions 临时构建保留 7 天，Release 附件不受这项期限限制。

已发布的同名版本或同名草稿不会被覆盖。若中途失败，请检查 Actions 日志和 Releases 草稿，核对版本标签所指提交。修正代码后用新版本号发布。
