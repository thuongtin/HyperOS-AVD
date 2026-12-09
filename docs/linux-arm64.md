# 在 Linux arm64 上运行

HyperOS-AVD 的镜像均为 arm64-v8a 客户机，与宿主系统无关。除 Apple Silicon Mac 外，也可以在 Linux arm64（aarch64）主机上安装和启动，例如 Ampere / Graviton 云服务器、NVIDIA DGX Spark、骁龙笔记本或树莓派 5。安装器、增量升级、备份回滚与 macOS 使用同一套流程。

## 环境要求

- **系统**：Linux aarch64，Python 3.9 或更新版本。
- **硬件加速**：建议提供可读写的 `/dev/kvm`。没有 KVM 时会自动改用软件模拟（TCG）并给出提示，系统可以启动，但速度很慢，首次开机可能需要一小时以上。
- **内存与磁盘**：默认配置需要 6 GiB 内存给手机实例，磁盘建议预留 60 GiB 以上。
- **系统工具**：
  ```sh
  sudo apt install python3 e2fsprogs lsof adb
  ```
  其他发行版请安装对应的 `e2fsprogs`、`lsof` 和 arm64 版 `adb`。

## 准备 Android SDK

Google 目前只为 macOS 和 x86_64 Linux 发布预编译的 Android Emulator 与 Platform-Tools，`sdkmanager` 无法直接下载 linux-aarch64 版本。请准备一个 SDK 目录，放入以下两部分：

1. **linux-aarch64 版 Emulator**，解压到 `SDK/emulator/`，其中应包含 `emulator`、`qemu-img` 和 `qemu/linux-aarch64/qemu-system-aarch64`。可从 AOSP `emu-master-dev` 源码自行编译，也可以使用社区编译版本，例如 [akexorcist/android-emulator-cli-linux-aarch64](https://github.com/akexorcist/android-emulator-cli-linux-aarch64)（Emulator 35.6.3，glibc 2.38 起）。社区版本不是 Google 官方构建，请自行核对来源和校验值。项目不会自动下载这些文件。
2. **arm64 版 adb**，放在 `SDK/platform-tools/adb`。可以直接复制发行版自带的 adb：
   ```sh
   mkdir -p ~/Android/Sdk/platform-tools
   cp "$(readlink -f "$(command -v adb)")" ~/Android/Sdk/platform-tools/adb
   ```
   请让这个 adb 与本机已在运行的 adb server 版本一致，避免互相重启。

默认 SDK 位置是 `~/Android/Sdk`，也可以通过 `ANDROID_SDK_ROOT` 指定其他目录。

## 安装与启动

```sh
git clone https://github.com/NEORUAA/HyperOS-AVD.git
cd HyperOS-AVD
./Install-Linux.sh
```

`Install-Linux.sh` 会打开与 macOS 相同的交互式安装器。也可以直接用命令行安装最新的手机版并启动：

```sh
python3 scripts/manage.py install --variant os4-official \
  --root "$HOME/HyperOS-AVD/instances/My_OS4" --name My_OS4 \
  --release latest --ram 6 --storage 32 --cores 4

"$HOME/HyperOS-AVD/instances/My_OS4/Start.sh"
```

实例目录中的 `Start.sh` 是 Linux 下的启动脚本，作用与 macOS 的 `Start.command` 相同。服务器或无桌面环境可以加 `--headless` 以无窗口方式运行：

```sh
python3 scripts/manage.py start --root "$HOME/HyperOS-AVD/instances/My_OS4" --headless
```

模拟器以独立会话在后台运行，关闭终端不会结束它。日志位于实例目录的 `logs/emulator-current.log`。需要关机时可在系统内关机，或执行 `adb -s emulator-<端口> emu kill`。

## 显卡与性能

- Linux 默认使用 `swiftshader_indirect`，由 CPU 完成 OpenGL ES 与 Vulkan 渲染，适用于没有 GPU 的服务器和虚拟机。
- 主机有可用的 GPU 驱动时，可以改用 `host` 模式：`HYPEROS_AVD_GPU=host ./Start.sh`，或直接运行 `launch.py --gpu host`。
- 有 KVM 时使用硬件虚拟化，速度明显快于软件模拟。没有 KVM 时，启动脚本会改用模拟 CPU（`-cpu max`）与 GICv3，把开机等待时间延长到 4 小时，并把单条 adb 命令的超时放大 10 倍。可通过 `HYPEROS_AVD_BOOT_TIMEOUT`（秒）和 `HYPEROS_AVD_TIMEOUT_SCALE`（1–100）调整。
- 手机 OS4 默认使用 Vulkan 渲染界面，Emulator 需要在宿主机上提供 Vulkan。部分社区构建没有附带 SwiftShader 的 Vulkan 库，日志中会出现 `Failed to initialize global Vulkan emulation`，此时系统界面全部由客户机 CPU 绘制，开机会慢很多。可以安装 Mesa 的 CPU Vulkan 驱动（lavapipe），再让 SDK 使用系统的 Vulkan loader：
  ```sh
  sudo apt install mesa-vulkan-drivers
  mkdir -p ~/Android/Sdk/emulator/lib64/vulkan
  ln -s /usr/lib/aarch64-linux-gnu/libvulkan.so.1 ~/Android/Sdk/emulator/lib64/vulkan/libvulkan.so
  cp /usr/share/vulkan/icd.d/lvp_icd.json ~/Android/Sdk/emulator/lib64/vulkan/vk_swiftshader_icd.json
  ```
  之后日志会显示 `Selecting Vulkan device: llvmpipe`。

### 没有 KVM 时的已知限制

HyperOS 内置的开机监控（BootMonitor）会在开机约 20 分钟仍未完成时重启系统。在 4 核 Ampere 云服务器上用软件模拟实测，内核约 1 分钟启动，adb 在 12–17 分钟上线，`system_server` 可以运行，SELinux 保持 Enforcing，但在开机监控的时限内无法完成首次开机，系统会反复重启。因此没有 KVM 的主机目前只适合验证安装流程和排查问题，日常使用请在提供 `/dev/kvm` 的主机上运行。

## 与 macOS 的差异

- sRGB 色彩校正、触控板双指手势和独立背屏窗口依赖 macOS 专用的窗口适配，Linux 下不会启用。
- 少数可选修复（例如为用户自行更新的 FindDevice 或 Flutter 应用重新签名、对齐 APK）需要 SDK Build-Tools 中的 `aapt2`、`zipalign`。Google 只提供 x86_64 Linux 版本，arm64 主机上执行这些可选步骤时会提示缺少工具，开机和其他功能不受影响。

## 旧版发行包

Phone r6.2、Pad r3.2 及更早的发行包内置的运行脚本只支持 macOS。安装器在 Linux 上会逐字节核对发行包中的补丁、模块、目录和配置文件，确认与安装器自身完全一致后，使用安装器的宿主适配层来安装和启动，固件逻辑保持不变。若两者的固件文件不一致，安装器会停止并提示换用对应版本的安装器或新的发行包。
