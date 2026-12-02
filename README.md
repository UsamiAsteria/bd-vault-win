# BD-VAULT · Windows 蓝光跨盘纠删码冷备控制台

面向 Windows 10/11 与蓝光刻录机（25GB BD-R SL / 50GB BD-R DL / 100GB BDXL TL）的冷数据长期归档桌面控制台。采用 **无压缩流式分卷 + 跨盘 PAR2 纠删码冗余 + 可选单盘 dvdisaster RS03 扇区护甲 + 全盘真实 SHA256 读回校验** 架构，允许任意损坏或丢失最多 $P$ 张整盘仍可 100% 原样恢复全部数据。

---

## 核心特性

- **跨盘 RAID 级 PAR2 纠删码归档**：
  - 使用 `tar --format=pax` 无压缩纯存储流式切分（避免压缩包单字节损坏引发雪崩），调用 `par2cmdline-turbo` / `MultiPar (par2j64)` 生成跨盘恢复卷（`DISC_D01..Dn` 数据盘 + `DISC_P01..Pm` 独立校验盘）。
  - 每张光盘自动附带 `_RECOVERY_TOOLS/` 多平台离线自救工具胶囊（Windows / Linux / 源码包）、`SHA256SUMS_DISC.txt`、`MANIFEST_ALL.txt` 与中英双语恢复指南 `README_RECOVERY.txt`。
- **ImgBurn 硬件级直刻优化与实时遥测**：
  - 自动配置 `UDF 2.50` 标准文件系统，支持一键关闭蓝光硬件备用区（Disable Hardware Spare Area，释放完整物理容量并突破 2x 限速跑满 6x 写入），自动抑制欠刻模态弹窗阻塞。
  - 通过 Win32 `GetProcessIoCounters` 与 IMAPI2 探测实现零硬件冲突的实时刻录速率（MB/s & 倍速）、双层盘 L0/L1 层位及剩余时间监控；刻录/读盘期间自动锁闭硬件探测防止外置 USB 光驱掉盘。
- **全盘真实 SHA256 校验（支持断点续验与离线自校验）**：
  - 采用对 USB 光驱友好的 `2 MiB` 顺序分块读取逐文件核验 SHA256，支持随时暂停与逐文件断点续验。
  - **离线光盘自校验**：即便本地源分卷目录已删除释放空间，仍可直接读取盘内 `SHA256SUMS_DISC.txt` 并交叉核验归档台账预期文件列表完成全盘自检。
- **灵活盘位管理与安全急停**：
  - 支持多本地/网络归档目录自动发现、跨盘符外挂盘位绑定（如将大容量 PAR2 校验盘暂存于另一块 SSD）、手动切换已刻状态及模拟毁盘灾备恢复演练。
  - 内置右上角 **二次点击确认「强制终止一切」** 紧急停止按钮，一键安全回收所有后台任务与受管外部工具进程树。
- **Windows 11 原生暗色桌面窗口**：
  - 基于系统内置 `Edge WebView2` 渲染纯黑沉浸式原生窗口（无命令行黑框、无浏览器标签栏），支持一键打包为脱离 Python 独立运行的 `BD-VAULT.exe`。

---

## 环境依赖

- **操作系统**：Windows 10 / Windows 11 (x64)
- **外部刻录工具**：[ImgBurn 2.5.8.0](https://www.imgburn.com/)（可通过 `winget install LIGHTNINGUK.ImgBurn --silent` 安装）
- **内置/可选工具**：
  - 仓库 `tools/` 已内置便携版 `par2cmdline-turbo 1.5.0`（`par2.exe`）与 `dvdisaster 0.79.10-pl6`（`dvdisaster.exe`）
  - 可选安装 `MultiPar`（自动识别 `par2j64.exe`）：`winget install YutakaSawada.MultiPar`
  - 使用 Windows 10/11 系统自带 `tar.exe`

---

## 快速开始

### 方式一：直接下载安装版 / 免安装便携版（推荐，无需配置 Python）

前往 [GitHub Releases](https://github.com/UsamiAsteria/bd-vault-win/releases) 下载最新发布包：

- **Windows 安装版（`BD-VAULT-Setup-v*-win64.exe`）**：支持当前用户或全机安装、自动创建开始菜单与桌面快捷方式、支持标准控制面板卸载；运行配置与断点状态存放于 `%LOCALAPPDATA%\BD-VAULT\state`，覆盖升级不丢配置。
- **绿色便携版（`BD-VAULT-Portable-v*-win64.zip`）**：解压即用，内置 `portable.flag`，所有配置与日志保存在程序同级 `state/` 目录内。

### 方式二：源码 Web 控制台模式（零第三方 Python 依赖）
仅需本机安装 Python 3.10+，无需 `pip install` 任何第三方包，直接双击运行：

```bat
start_bdvault_win.bat
```

或命令行启动：

```powershell
python app/server.py
```

默认监听 `http://127.0.0.1:18080/`。

### 方式三：从源码构建独立 `BD-VAULT.exe` 与 Windows 安装包

1. 安装桌面窗口与打包依赖（如需编译 Setup 安装包，还需安装 [Inno Setup 6](https://jrsoftware.org/isinfo.php)：`winget install JRSoftware.InnoSetup`）：
   ```powershell
   pip install -r requirements.txt
   ```
2. 直接以原生窗口运行：
   ```powershell
   python app/launcher.py
   ```
3. 一键构建独立可执行程序（`dist\BD-VAULT\BD-VAULT.exe`）及 Release 安装包/便携包（`dist\release\`）：
   ```powershell
   powershell -ExecutionPolicy Bypass -File .\build_installer.ps1 -Version 1.0.0
   ```

---

## 目录结构

```text
bd-vault-win/
├── app/
│   ├── launcher.py      # Edge WebView2 原生暗色桌面窗口入口（单实例防冲突）
│   ├── server.py        # 零依赖多线程 HTTP 服务端与 REST API
│   ├── engine.py        # 流式分卷、PAR2 纠删码、RS03 护甲与毁盘演练核心引擎
│   ├── win_platform.py  # Win32 硬件探测、IMAPI2 安全锁、进程树管理与实时速率遥测
│   ├── win_burner.py    # ImgBurn CLI 驱动、注册表调优与 2MiB 断点/离线全盘 SHA256 校验
│   ├── cli.py           # 命令行入口（plan / create / burn / verify / drill）
│   ├── bdvault.ico      # 应用图标
│   └── static/
│       └── index.html   # 单文件暗色高对比前端界面
├── installer/           # Inno Setup 6 安装向导脚本与简体中文界面包
├── tools/               # 内置便携版 par2cmdline-turbo 与 dvdisaster CLI
├── capsule/             # 随盘刻录的多平台离线恢复工具包 (_RECOVERY_TOOLS)
├── start_bdvault_win.bat
├── build_exe.ps1
├── build_installer.ps1
└── requirements.txt
```
