# 续签台 · Renewal Desk

续签台是一个用 SwiftUI 编写的 macOS 应用，用来管理一台已配对 iPhone 上的开发签名应用。它可以预览 IPA、重新签名、通过 USB 或 Wi-Fi 安装，并在 Mac 上按计划检查到期时间。退出窗口或完全退出应用后，定时续签由当前用户的 LaunchAgent 执行。

## 日常使用

| 操作 | 用途 |
| --- | --- |
| 安装 IPA | 选择或拖入本地 IPA，预览版本、目标标识和设备，确认后签名、安装并加入管理。 |
| 刷新（⌘R） | 立即核对 iPhone 上的应用列表：自动探测并纳管同一开发团队签名的应用（读取真机描述文件有效期、扩展与应用图标），同时将确认已卸载的应用移出列表（原 IPA 保留）。设备离线或查询结果不完整时保留记录。 |
| 手动续签全部（⇧⌘R） | 立即执行签名检查。支持完整 IPA 重签安装，也支持自动发现应用的描述文件续期。 |
| 后台计划 | 设置每天的开始时间和检查间隔，或暂停定时续签。后台仅在签名进入到期前三天时尝试更新。 |

应用列表由用户手动刷新。打开或重新激活窗口只读取 Mac 上的记录。每次导入、刷新或手动续签结束后，界面显示本次结果。已取消跟踪的应用可以重新导入。

## 构建和安装

需要 macOS 14 或更新版本、含 `devicectl` 的完整 Xcode、可用的 Apple Development 签名身份，以及已与 Xcode 配对并启用开发者模式的 iPhone。Wi-Fi 连接须先在 Xcode 中配对并确认 Mac 能通过网络看到手机。签名受所用 Apple 开发者账户的期限和额度限制。

完整的手动刷新会通过 `pymobiledevice3` 再次核对安装状态。安装其支持异步设备查询的版本，使启动脚本位于 `/opt/homebrew/bin/pymobiledevice3` 或 `/usr/local/bin/pymobiledevice3`。可以使用下面的命令检查本机工具和设备。

```sh
xcrun devicectl list devices
security find-identity -v -p codesigning
command -v pymobiledevice3
```

首次配置时，在 Xcode 中取得 iPhone 的硬件 UDID 和开发者团队的 Team ID，替换下方引号中的值。命令将配置写入当前用户的 Application Support 目录。旧版已有的管理记录可以沿用。

```sh
/usr/bin/python3 -B Backend/signing_target.py --device '你的 iPhone 硬件 UDID' --team '你的 10 位 Team ID'
./build.sh
mkdir -p "$HOME/Applications"
ditto "build/续签台.app" "$HOME/Applications/续签台.app"
open "$HOME/Applications/续签台.app"
```

首次打开会安装后台组件并向 launchd 注册用户任务。导入支持未加密的 iPhone 真机 IPA；包中的扩展、签名权限与描述文件须满足目标开发团队的要求。确认目标应用、版本和更新方式后再执行安装。

## 后台运行

计划按 Mac 的本地时间每天重新计算。例如从 00:00 开始、间隔 600 分钟，会在 00:00、10:00 和 20:00 检查。launchd 根据日历触发短时进程；两次检查之间没有续签台常驻工作进程。登录时可补查，睡眠期间错过的检查会在唤醒后合并处理。签名更新还需要 iPhone 可达，且 Xcode 能取得满足要求的描述文件。

| 本机位置 | 内容 |
| --- | --- |
| `~/Library/Application Support/SignWatch/` | 本机签名目标、计划、事件、受管 IPA 与后台组件 |
| `~/Library/LaunchAgents/local.signwatch.refresh.plist` | 用户级定时任务 |

可以在终端查看已安装版本的状态或触发与界面等价的手动刷新。

```sh
worker="$HOME/Library/Application Support/SignWatch/Runtime/service.py"
/usr/bin/python3 -B "$worker" status
/usr/bin/python3 -B "$worker" refresh
```

## 资源占用实测

在 Apple M5、16 GB 内存的 Mac 上，以 Wi-Fi 连接一台管理了两个应用的 iPhone。续签台 1.3 完全退出后，连续观察 125 秒，64 个样本中均无界面或后台工作进程，launchd 启动次数增量为 0。旧版在同一台 Mac 的 100 秒观察期内启动了 2 次。

| 操作 | 耗时 | CPU 时间 | 峰值物理内存占用 | 估算 CPU 能耗 |
| --- | ---: | ---: | ---: | ---: |
| 手动通过 Wi-Fi 刷新两个应用 | 1.54 秒 | 0.60 秒 | 84.6 MiB | 1.98 J |
| 定时检查两个仍有效、未进入续签期的签名 | 约 0.04 秒 | 0.037 秒 | 11.6 MiB | 0.18 J |
| 在本机解包、重新签名并验证一个 12 MiB 的 IPA | 0.23 秒 | 0.20 秒 | 25.2 MiB | 0.73 J |

前两项为 5 次测量的中位数，签名为 3 次。CPU 时间包含用户态和内核态，内存与 CPU 能量统计可观测的工作进程及其子进程。签名测量复用已有描述文件，完整续签还会消耗申领描述文件、传输和真机安装所需的资源。测试时 Mac 接电，空闲窗口内整机输入功率为 4.89–5.14 W；这些数值无法直接推算电池续航。

## 开发与测试

`Sources/` 是 SwiftUI 界面，`Backend/` 实现设备查询、签名和调度，`Tools/install_runtime.py` 安装版本化后台组件。运行下列命令可执行回归测试，构建应用并验证 Mac 应用签名。

```sh
/usr/bin/python3 -B -m unittest discover -s Tests -q
./build.sh
codesign --verify --deep --strict "build/续签台.app"
```
