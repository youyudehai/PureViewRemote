# PureView Remote

Windows x64 远程桌面和串流工具。单文件 EXE 内置 EasyTier、FFmpeg 和 SDL2。

**[下载最新正式版 PureViewRemote.exe](https://github.com/youyudehai/PureViewRemote/releases/latest/download/PureViewRemote.exe)** · [全部版本与 SHA-256 校验值](https://github.com/youyudehai/PureViewRemote/releases)

## v1.5.1 节点测速与远程窗口线路显示

在「节点设置」点击「节点测速」，查看本机到各入口的往返延迟和心跳丢包率。可以先勾选上海电信测试，再决定是否保存。远程窗口标题栏显示当前出站中继。看到「中继（上海电信 225284.xyz:11010）」表示控制端已经走上海入口。[如何看测速结果](pureview-remote/README.md#节点测速)

如果两端均已安装 v1.5，只需升级控制端即可使用这两项功能。上海节点要在两端启用并保存后重新连接，才能参与共同选路。

## 最近连接、明暗模式与中继选路

两端先从托盘退出旧版再更新。沿用原设备码、连接密码和长期授权。右上角可切换浅色或暗黑模式，F8 面板同步切换。关闭远程画面会断开本次连接，关闭主窗口仍保留托盘服务。

**最近连接**支持加密记住密码。首次用设备码登录时勾选「在这台电脑上记住密码」，成功后即可点「连接」或双击记录重连。仅建议在私人电脑使用。[保存和删除凭据](pureview-remote/README.md#最近连接)

**跨网连接**优先 P2P。两端接入多个共同中继时，EasyTier 在同等跳数的可用路径中优先选择累计延迟较低的路径。两端可在「节点设置」添加自建节点或试用上海电信公共中继。该节点未承诺带宽，默认关闭。[中继选路与画质](pureview-remote/README.md#中继选路)

## 连接与画面设置

- **常用设备**用授权码首次连接时，在被控端核对请求，选「允许并长期授权」。以后同一设备凭有效授权码可免确认重连，可在「长期授权」中逐台撤销。
- **无人值守**可用连接密码。先断开所有远程连接，在被控电脑本机点「设置连接密码」。控制端选择「连接密码」登录。设置密码会重置授权码、二维码和长期授权。
- **HDR** 默认只检测并提示。画面发白时点「开启 HDR → SDR」，按 F8 或在网页「画质设置」查看实际转换状态。[查看兼容模式](pureview-remote/README.md#hdr-画面发白或过曝)

**请在被控电脑旁升级两端，验证能重新连接后再离开。** v1.2、v1.3 主动开启的随机长码直连会保留，直到关闭或改用密码。v1.1 及更早版本的默认直连会恢复为逐次确认。只在可信网络内使用。程序可收进托盘，重启电脑后需登录 Windows 并重新打开程序。

- [使用说明、无人值守与延迟排查](pureview-remote/README.md)
- [源码与测试](pureview-remote/)
- [Windows 一键打包脚本](pureview-remote/3-一键打包发送给其他电脑.bat)

## 发布新版本

在 [Windows build and release](https://github.com/youyudehai/PureViewRemote/actions/workflows/windows.yml) 页面点击 **Run workflow**，选择 `main`，在 `version` 填写未使用的版本号，例如 `v1.5.2` 或 `v1.6`，再点击 **Run workflow**。留空只做构建检查。

也可从本地推送对应版本标签，指向准备发布的提交。以下两条命令与网页发布方式二选一。

```bash
git tag v1.5.2
git push origin refs/tags/v1.5.2
```

普通代码提交到 main 会按路径触发测试和构建。发布时，GitHub Actions 会在 Windows 上运行离线测试、打包、检查内置组件并运行 EXE 自检。全部通过后，独立的发布任务会核对 SHA-256，上传 EXE 至草稿并核对上传结果，再公开 Release。Actions 临时构建保留 7 天，Release 附件不受这项期限限制。

已发布的同名版本或同名草稿不会被覆盖。若中途失败，请检查 Actions 日志和 Releases 草稿，核对版本标签所指提交。修正代码后用新版本号发布。
