# ADB Data Manager

> 电脑端的安卓文件管理器 —— 用 ADB 连接手机，提供 **双栏文件管理**、目录书签、递归搜索、Apk 导出，并支持访问可调试应用的 `/data/data` 私有目录。
![界面预览](shot_dual.png)

---

## ✨ 特性

- **双栏文件管理**：左右两个独立面板，路径即输即进；支持右键「复制到另一侧 / 移动到另一侧」。**跨权限区（如 `/data/data/<pkg>` ↔ 普通目录）的复制/移动在手机内部通过 tar 管道完成，不经过电脑中转**，速度快且支持文件与目录。
- **自动权限路由**：按当前路径自动选择访问方式，无需手动切模式：
  - `/data/data/<包名>`、`/data/user/0/<包名>` → 自动 `adb shell run-as`（可调试应用）
  - 普通路径（`/storage/emulated/0`、`/data/local/tmp`、`/system` …） → 普通 `adb shell` / `pull` / `push`
  - 勾选 `root(su)` 后可走 `su -c`，访问 `/data/app` 等需要 root 的目录
- **递归搜索**：在每个面板当前目录下按文件名搜索（不区分大小写），私有目录内也能搜。
- **应用 / APK 管理**：列出全部已安装应用及其 APK 路径，一键导出 APK（**无需 root**）。
- **书签 + 最近路径**：常用目录收藏，双击跳转。
- **可靠传输**：下载/上传/导出均走二进制安全通道（`exec-out` / `adb pull` / `adb push`），大文件流式写盘不占内存；整目录可打包导出为 `tar`。
- **免黑框**：所有 adb 子进程使用 `CREATE_NO_WINDOW`，浏览时不会弹 cmd 窗口。
- **设置持久化**：adb 路径、双栏目录、书签、可调试缓存等保存在 `settings.ini`，下次自动恢复。
- **多设备 / 无线**：支持多台设备切换与。

---

## 📸 截图

| 双栏主界面 | 应用 / APK 列表 |
|---|---|
| ![dual](shot_dual.png) | ![apk](shot_apk.png) |

---

## 🚀 快速开始

### 方式一：直接下载发布版（推荐给普通用户）

到 [Releases](../../releases) 下载 `ADBDataManager-win64.zip`，解压后双击 `ADBDataManager.exe`。
> 发布包**已内置 adb**（`platform-tools\` 子目录），解压即用，无需另行安装。若系统里另有 adb，也可在右上角「设置 adb 路径」指定（会记住）。

### 方式二：从源码运行

```bash
git clone https://github.com/<你的用户名>/<仓库名>.git
cd <仓库名>

# 1) 建虚拟环境并装依赖（Windows）
py -m venv .venv
.venv\Scripts\python -m pip install -r requirements.txt

# 2) 运行
.venv\Scripts\python app.py
```

> 也可双击 `install.bat` 一键装依赖，之后双击 `run.bat` 或 `start.vbs` 启动。

**前置条件**：Python 3.9+；已安装 adb（Platform-Tools）；手机开启「开发者选项 → USB 调试」并授权。

---

## 📖 使用说明

- **左右两栏**各自独立：顶部路径框可下拉选常用路径或手输绝对路径，**回车/选择即进入**。
- 双击文件夹进入、双击文件下载；`↑` 回上级、`⟳` 刷新本栏。
- **搜索**：每栏顶部搜索框输入关键字回车，在当前目录递归查找；点「清除」恢复普通视图。
- 顶部按钮作用于**当前活动栏**（点一下某栏即设为活动栏）：
  新建文件夹 / 重命名 / 删除 / 导出 tar / 复制到另一侧 / 移动到另一侧 / 应用(APK)… / 刷新两侧。
- 右键菜单：下载、上传到本栏、加书签、复制完整路径等。

### 关于 `/data/app`（重要）

`/data/app` 权限是 `system:system 771`，普通 adb shell（uid 2000）**只能穿越、不能列目录**；无 root 时任何工具都无法真正 `ls /data/app`。
在部分手机管理器里看到的 `~~xxxxxxxx==` 条目，其实是 **PackageManager 报告的应用安装路径**（`pm list packages -f` 输出 `/data/app/~~hash==/包名-hash==/base.apk` 的父目录），并非文件系统目录列表。

本程序用相同方式实现「**应用(APK)…**」，可列出全部应用并直接导出 APK（无需 root）。若手机已 root 且 `adb shell su -c id` 返回 `uid=0(root)`，勾选 `root(su)` 后即可真正浏览 `/data/app`。

---

## 🔧 从源码打包成 exe

本项目用 [PyInstaller](https://pyinstaller.org/) 打包。已提供 `ADBDataManager.spec` 风格的等价命令行：

```bash
# 在已装好依赖的虚拟环境里
.venv\Scripts\python -m pip install pyinstaller

# 方式 A：文件夹版（onedir，启动快，推荐）
.venv\Scripts\pyinstaller --noconfirm --clean --windowed --name ADBDataManager --onedir app.py
# 产物：dist\ADBDataManager\ADBDataManager.exe （连同 _internal 整个文件夹分发）

# 方式 B：单文件版（onefile，单个 exe，启动略慢、体积更大）
.venv\Scripts\pyinstaller --noconfirm --clean --windowed --name ADBDataManager --onefile app.py
# 产物：dist\ADBDataManager.exe
```

注意：
- 打出的 exe 默认**不含 adb**；如需开箱即用，把 `adb.exe`、`AdbWinApi.dll`、`AdbWinUsbApi.dll`（及 `NOTICE.txt`）放进 exe 同级的 `platform-tools\` 目录，程序会自动探测使用。
- 分发给他人时请把整个 `dist\ADBDataManager\` 目录打包成 zip；运行前**不要**把 `settings.ini`（含个人路径）一起发出去。
- 未做代码签名，首次运行可能触发 Windows SmartScreen 提示，点「更多信息 → 仍要运行」即可。

### 减小体积（可选）

完整 `PySide6` 约 646 MB，本项目只用 `QtCore/QtGui/QtWidgets`，可用 **Essentials** 打包显著瘦身：

```bash
# 用一个只装 Essentials 的干净环境打包
py -m venv .venv_build
.venv_build\Scripts\python -m pip install "PySide6-Essentials==6.12.1" pyinstaller
.venv_build\Scripts\pyinstaller --noconfirm --clean --windowed --name ADBDataManager --onedir ^
  --exclude-module PySide6.QtQml --exclude-module PySide6.QtQuick --exclude-module PySide6.QtQuickWidgets ^
  --exclude-module PySide6.QtQuickControls2 --exclude-module PySide6.QtPrintSupport ^
  --exclude-module PySide6.QtOpenGLWidgets --exclude-module PySide6.QtSql --exclude-module PySide6.QtTest ^
  --exclude-module PySide6.QtXml --exclude-module PySide6.QtDBus --exclude-module PySide6.QtHelp ^
  --exclude-module PySide6.QtUiTools --exclude-module PySide6.QtAxContainer ^
  --exclude-module PySide6.QtMultimedia --exclude-module PySide6.QtCharts ^
  --exclude-module PySide6.QtDataVisualization app.py

# 再删掉纯软件 OpenGL（无显卡/RDP 场景才需要，一般可删）与多余翻译
del dist\ADBDataManager\_internal\PySide6\opengl32sw.dll
for %f in (dist\ADBDataManager\_internal\PySide6\translations\*.qm) do @if not "%f:zh_CN=%"=="%f" del "%f"
```

实测：完整包 113 MB → 精简后 **66 MB**（zip 约 26 MB）。

---

## ❓ 常见问题

- **提示「未找到 adb.exe」**：右上角「设置 adb 路径」选中 `adb.exe`（会记住）。
- **某目录「Permission denied」**：需要更高权限；若手机无 root 则无法访问，属系统限制。
- **应用私有数据打不开**：该应用不是 debuggable（release 包），无 root 无法访问，属预期。
- **保存提示没有权限**：Windows「受控文件夹访问」会拦截写桌面/文档等目录；程序默认存到自身 `downloads\`，被拦会自动改存到该处。可把 `pythonw.exe`/`adb.exe` 加入允许列表。
- **双击 .bat 报「不是内部或外部命令」**：脚本需为 ASCII + CRLF；直接用 `start.vbs` 或发布版 exe 更稳。
- **双击 exe 弹出「无法验证发布者 / 打开文件-安全警告」**：这是 Windows 对「来自网络的文件」或「**非系统物理硬盘上的未签名程序**」的例行提示，与程序无关。解决方式任选：
  1. **把程序放到系统盘所在的物理硬盘**（通常 `C:` 或同一块盘上的 `D:`）——最省事；
  2. 解除锁定：`Get-ChildItem -Path '<程序目录>' -Recurse -File | Unblock-File`，或右键 exe → 属性 → 勾选「解除锁定」；
  3. Internet 选项 → 安全 → 自定义级别 →「启动应用程序和不安全文件」→ 启用。

---

## 🙏 致谢

- 基于 [Qt for Python (PySide6)](https://doc.qt.io/qtforpython/) 构建 GUI（LGPL）；
- 感谢所有 issue / PR 贡献者。

## 📦 第三方组件

本项目的发布包（Release）**内置了 Android SDK Platform-Tools 中的 `adb`**，位于程序目录的 `platform-tools\` 下：

- `adb.exe`、`AdbWinApi.dll`、`AdbWinUsbApi.dll` 版权归 **Google LLC / Android Open Source Project** 所有；
- 随包附带原始许可文件 `platform-tools\NOTICE.txt`，分发时请勿删除；
- 使用须遵守 [Android SDK 许可条款](https://developer.android.com/studio/terms)。若你不希望随包分发 adb，可删除该 `platform-tools\` 目录，程序会自动改用系统 PATH 或你手动指定的 `adb.exe`。

本项目自身代码以 [MIT](LICENSE) 许可发布；上述第三方二进制不受本项目 MIT 许可覆盖，各自遵循其原始许可。

## 📄 License

[MIT](LICENSE)
