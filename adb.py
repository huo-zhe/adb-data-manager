# -*- coding: utf-8 -*-
"""
AdbClient —— 文件访问核心层，支持两种模式：

  1) 应用私有数据模式（pkg 非空）：`adb shell run-as <pkg> ...`
     仅对 android:debuggable=true 的应用有效，用于访问 /data/data/<pkg>。

  2) 普通目录模式（pkg=None）：裸 `adb shell` / `adb pull` / `adb push`
     用于访问 /sdcard、/storage/emulated/0、/data/local/tmp、/system 等普通路径。

二进制读写走 `adb exec-out` / `adb pull` / `adb push`，避免 pty 把 \n 变成 \r\n 损坏文件。
"""
from __future__ import annotations

import os
import re
import subprocess
import sys
from dataclasses import dataclass
from shutil import which
from typing import List, Optional


# Windows 下 adb.exe 是控制台程序，被 subprocess 调用会弹黑框；加此标志可完全不显示窗口。
_NO_WINDOW = {}
if os.name == "nt":
    _NO_WINDOW = {"creationflags": 0x08000000}  # CREATE_NO_WINDOW


class AdbError(RuntimeError):
    pass


def shq(s: str) -> str:
    """POSIX shell 单引号转义（设备端 toybox sh 使用）。"""
    return "'" + str(s).replace("'", "'\\''") + "'"


def _app_dir() -> str:
    """exe/脚本所在目录（打包成 exe 后取 exe 所在目录）。"""
    if getattr(sys, "frozen", False):
        return os.path.dirname(sys.executable)
    return os.path.dirname(os.path.abspath(__file__))


def locate_adb() -> Optional[str]:
    """自动探测 adb.exe：环境变量 / 内置 platform-tools / PATH / 常见 SDK 路径。"""
    env = os.environ

    # 1) 显式环境变量优先
    adb_path = env.get("ADB_PATH")
    if adb_path and os.path.isfile(adb_path):
        return adb_path

    here = _app_dir()

    # 2) 程序自带的 platform-tools（随发布包分发，优先使用以保证版本一致）
    bundled = [
        os.path.join(here, "platform-tools", "adb.exe"),
        os.path.join(here, "_internal", "platform-tools", "adb.exe"),
    ]
    for c in bundled:
        if os.path.isfile(c):
            return c

    # 3) 系统 PATH
    w = which("adb")
    if w:
        return w

    # 4) 常见 SDK 路径
    candidates: List[str] = []
    for key in ("ANDROID_HOME", "ANDROID_SDK_ROOT"):
        v = env.get(key)
        if v:
            candidates.append(os.path.join(v, "platform-tools", "adb.exe"))
    local = env.get("LOCALAPPDATA")
    if local:
        candidates.append(os.path.join(local, "Android", "Sdk", "platform-tools", "adb.exe"))
    candidates.append(r"C:\platform-tools\adb.exe")
    candidates.append(os.path.join(here, "platform-tools", "adb.exe"))

    for c in candidates:
        if c and os.path.isfile(c):
            return c
    return None


@dataclass
class Entry:
    name: str
    is_dir: bool
    is_link: bool = False
    size: int = 0
    mtime: str = ""
    link_target: str = ""


class AdbClient:
    def __init__(self, adb_path: Optional[str] = None):
        self.adb_path = adb_path or locate_adb()
        self.use_root = False   # True 时普通目录命令用 su -c 执行（读 /data/app 等需要）
        if not self.adb_path:
            raise AdbError(
                "未找到 adb.exe。请安装 Android SDK platform-tools，或在设置里手动指定 adb 路径。"
            )

    # ------------------------------------------------------------------ 基础
    def _base(self, serial: Optional[str]) -> List[str]:
        base = [self.adb_path]
        if serial:
            base += ["-s", serial]
        return base

    def _run(self, args: List[str], timeout: int = 120,
             input_bytes: Optional[bytes] = None) -> subprocess.CompletedProcess:
        try:
            return subprocess.run(args, capture_output=True, timeout=timeout,
                                  input=input_bytes, **_NO_WINDOW)
        except subprocess.TimeoutExpired:
            raise AdbError("adb 命令超时：%s" % " ".join(args))
        except FileNotFoundError:
            raise AdbError("adb 可执行文件不存在：%s" % args[0])

    @staticmethod
    def _decode(b: bytes) -> str:
        return b.decode("utf-8", "replace")

    def _shell_args(self, serial: Optional[str], pkg: Optional[str], inner: str) -> List[str]:
        """构造执行 inner 命令的参数：pkg 非空则包一层 run-as；root 模式则 su -c；否则普通 shell。"""
        if pkg:
            return self._base(serial) + ["shell", "run-as", shq(pkg), "sh", "-c", shq(inner)]
        if self.use_root:
            return self._base(serial) + ["shell", "su", "-c", shq(inner)]
        return self._base(serial) + ["shell", "sh", "-c", shq(inner)]

    def _exec_out_args(self, serial: Optional[str], pkg: Optional[str],
                       argv: List[str]) -> List[str]:
        """exec-out（无 pty，二进制安全）。

        argv 是「命令 + 参数」列表；exec-out 会保留参数边界，无需 shell 引号，
        因此 pkg / 路径即使含空格也不会被拆开。
        root 模式需要 su -c 接收单个字符串，此处才做一次 shell 引用。
        """
        if pkg:
            return self._base(serial) + ["exec-out", "run-as", pkg] + list(argv)
        if self.use_root:
            cmd = " ".join(shq(a) for a in argv)
            return self._base(serial) + ["exec-out", "su", "-c", cmd]
        return self._base(serial) + ["exec-out"] + list(argv)

    # ------------------------------------------------------------------ 设备
    def list_devices(self) -> List[dict]:
        proc = self._run([self.adb_path, "devices", "-l"], timeout=30)
        out = self._decode(proc.stdout)
        devices = []
        for line in out.splitlines():
            line = line.strip()
            if not line or line.startswith("List of devices"):
                continue
            parts = line.split()
            if len(parts) < 2:
                continue
            serial, state = parts[0], parts[1]
            model = ""
            for p in parts[2:]:
                if p.startswith("model:"):
                    model = p[len("model:"):]
            devices.append({"serial": serial, "state": state, "model": model})
        return devices

    def connect(self, hostport: str) -> str:
        proc = self._run([self.adb_path, "connect", hostport], timeout=20)
        return self._decode(proc.stdout) + self._decode(proc.stderr)

    def disconnect(self, hostport: str = "") -> str:
        args = [self.adb_path, "disconnect"] + ([hostport] if hostport else [])
        proc = self._run(args, timeout=20)
        return self._decode(proc.stdout)

    # ------------------------------------------------------------------ 包
    def list_packages(self, serial: str, third_party_only: bool = False) -> List[str]:
        args = self._base(serial) + ["shell", "pm", "list", "packages"]
        if third_party_only:
            args.append("-3")
        proc = self._run(args, timeout=60)
        out = self._decode(proc.stdout)
        pkgs = []
        for line in out.splitlines():
            line = line.strip()
            if line.startswith("package:"):
                pkgs.append(line[len("package:"):].strip())
        pkgs.sort()
        return pkgs

    def is_debuggable(self, serial: str, pkg: str) -> bool:
        args = self._base(serial) + ["shell", "run-as", pkg, "true"]
        proc = self._run(args, timeout=20)
        return proc.returncode == 0

    def su_available(self, serial: str) -> bool:
        """检测设备是否有可用的 root(su)。"""
        if not serial:
            return False
        proc = self._run(self._base(serial) + ["shell", "su", "-c", "id"], timeout=15)
        out = (self._decode(proc.stdout) + self._decode(proc.stderr)).lower()
        return proc.returncode == 0 and "uid=0" in out

    def list_packages_f(self, serial: str):
        """返回 [(包名, apk路径), ...]，用 pm list packages -f。无需 root。"""
        proc = self._run(self._base(serial) + ["shell", "pm", "list", "packages", "-f"], timeout=60)
        out = self._decode(proc.stdout)
        rows = []
        for line in out.splitlines():
            line = line.strip()
            if not line.startswith("package:"):
                continue
            body = line[len("package:"):]
            if "=" not in body:
                continue
            path, pkg = body.rsplit("=", 1)
            rows.append((pkg.strip(), path.strip()))
        rows.sort()
        return rows

    def download_raw(self, serial: str, abs_path: str, local_path: str):
        """用 exec-out cat 直接读任意可读文件（如 /data/app 下的 base.apk，无需 root）。"""
        args = self._base(serial) + ["exec-out", "cat", abs_path]
        parent = os.path.dirname(os.path.abspath(local_path)) or "."
        os.makedirs(parent, exist_ok=True)
        tmp = local_path + ".part"
        with open(tmp, "wb") as f:
            proc = subprocess.Popen(args, stdout=f, stderr=subprocess.PIPE, **_NO_WINDOW)
            _, err = proc.communicate()
        if proc.returncode != 0:
            try:
                os.remove(tmp)
            except OSError:
                pass
            raise AdbError("读取失败：%s" % self._decode(err).strip())
        os.replace(tmp, local_path)

    # ------------------------------------------------------------------ 列目录
    def list_dir(self, serial: str, pkg: Optional[str], abs_path: str) -> List[Entry]:
        inner = "ls -la %s" % shq(abs_path)
        proc = self._run(self._shell_args(serial, pkg, inner), timeout=60)
        if proc.returncode != 0:
            err = self._decode(proc.stderr).strip() or self._decode(proc.stdout).strip()
            raise AdbError("无法读取目录 %s\n%s" % (abs_path, err or "权限不足或路径不存在"))
        return self._parse_ls(self._decode(proc.stdout))

    @staticmethod
    def _parse_ls(text: str) -> List[Entry]:
        entries: List[Entry] = []
        pat_full = re.compile(
            r"^([-dl])([rwxsStT\-]{9})\s+\d+\s+\S+\s+\S+\s+([\d,]+)\s+"
            r"(\d{4}-\d{2}-\d{2})\s+(\d{2}:\d{2})\s+(.*)$"
        )
        pat_lite = re.compile(
            r"^([-dl])([rwxsStT\-]{9})\s+\d+\s+\S+\s+\S+\s+([\d,]+)\s+(.+)$"
        )
        for raw in text.splitlines():
            line = raw.rstrip("\n")
            if not line or line.startswith("total "):
                continue
            m = pat_full.match(line)
            if m:
                flag, _perm, size, date, tm, name = m.groups()
                mtime = "%s %s" % (date, tm)
            else:
                m = pat_lite.match(line)
                if not m:
                    continue
                flag, _perm, size, rest = m.groups()
                mdate = re.match(
                    r"^(\d{4}-\d{2}-\d{2}\s+\d{2}:\d{2}|\S+\s+\d+\s+\d{2}:\d{2})\s+(.*)$", rest)
                if mdate:
                    mtime, name = mdate.group(1), mdate.group(2)
                else:
                    mtime, name = "", rest
            name = name.strip()
            if name in (".", "..") or name == "":
                continue
            is_link = flag == "l"
            link_target = ""
            if is_link and " -> " in name:
                name, link_target = name.split(" -> ", 1)
            try:
                sz = int(size.replace(",", ""))
            except ValueError:
                sz = 0
            entries.append(Entry(
                name=name, is_dir=(flag == "d"), is_link=is_link,
                size=sz, mtime=mtime, link_target=link_target,
            ))
        entries.sort(key=lambda e: (not e.is_dir, e.name.lower()))
        return entries

    # ------------------------------------------------------------------ 搜索
    def search(self, serial: str, pkg: Optional[str], abs_path: str,
               keyword: str, max_results: int = 800):
        """在 abs_path 下递归按文件名搜索（不区分大小写），返回 [(abs, is_dir), ...]。"""
        pat = "*%s*" % keyword
        inner = (
            "find %s -iname %s 2>/dev/null | head -n %d | "
            "while IFS= read -r p; do "
            "if [ -d \"$p\" ]; then echo \"D|$p\"; else echo \"F|$p\"; fi; done"
            % (shq(abs_path), shq(pat), int(max_results))
        )
        proc = self._run(self._shell_args(serial, pkg, inner), timeout=180)
        out = self._decode(proc.stdout)
        rows = []
        for line in out.splitlines():
            if len(line) < 3 or line[1] != "|":
                continue
            flag, path = line[0], line[2:]
            if not path:
                continue
            rows.append((path, flag == "D"))
        return rows

    # ------------------------------------------------------------------ 下载
    def download_file(self, serial: str, pkg: Optional[str], abs_path: str, local_path: str):
        """run-as / root 用 exec-out cat（二进制安全）；普通目录用 adb pull（也支持目录）。"""
        if pkg or self.use_root:
            args = self._exec_out_args(serial, pkg, ["cat", abs_path])
            parent = os.path.dirname(os.path.abspath(local_path)) or "."
            os.makedirs(parent, exist_ok=True)
            tmp = local_path + ".part"
            with open(tmp, "wb") as f:
                proc = subprocess.Popen(args, stdout=f, stderr=subprocess.PIPE, **_NO_WINDOW)
                _, err = proc.communicate()
            if proc.returncode != 0:
                try:
                    os.remove(tmp)
                except OSError:
                    pass
                raise AdbError("下载失败：%s" % self._decode(err).strip())
            os.replace(tmp, local_path)
            return
        # 普通目录：adb pull
        parent = os.path.dirname(os.path.abspath(local_path)) or "."
        os.makedirs(parent, exist_ok=True)
        proc = self._run(self._base(serial) + ["pull", abs_path, local_path], timeout=1800)
        if proc.returncode != 0:
            raise AdbError("下载失败：%s" % self._decode(proc.stderr).strip())

    # ------------------------------------------------------------------ 上传
    def upload_file(self, serial: str, pkg: Optional[str], local_path: str, dest_abs: str):
        if not pkg and not self.use_root:
            proc = self._run(self._base(serial) + ["push", local_path, dest_abs], timeout=1800)
            if proc.returncode != 0:
                raise AdbError("上传失败：%s" % self._decode(proc.stderr).strip())
            return
        # run-as / root：先 push 到 /data/local/tmp，再以目标身份写入（二进制安全）
        tmp = "/data/local/tmp/_adfdm_%d_%s" % (os.getpid(), os.path.basename(local_path))
        p = self._run(self._base(serial) + ["push", local_path, tmp], timeout=1800)
        if p.returncode != 0:
            raise AdbError("上传到临时目录失败：%s" % self._decode(p.stderr).strip())
        try:
            inner = "cat %s > %s" % (shq(tmp), shq(dest_abs))
            r = self._run(self._shell_args(serial, pkg, inner), timeout=1800)
            if r.returncode != 0:
                raise AdbError("写入目标失败：%s" % (self._decode(r.stderr).strip() or
                                                    self._decode(r.stdout).strip()))
        finally:
            self._run(self._base(serial) + ["shell", "rm", "-f", tmp], timeout=30)

    # ------------------------------------------------------------------ 设备内复制/移动
    def cp(self, serial: str, pkg: Optional[str], src_abs: str, dst_abs: str):
        r = self._run(self._shell_args(serial, pkg, "cp -rf %s %s" % (shq(src_abs), shq(dst_abs))))
        if r.returncode != 0:
            raise AdbError("复制失败：%s" % (self._decode(r.stderr).strip() or
                                            self._decode(r.stdout).strip()))

    def mv(self, serial: str, pkg: Optional[str], src_abs: str, dst_abs: str):
        r = self._run(self._shell_args(serial, pkg, "mv -f %s %s" % (shq(src_abs), shq(dst_abs))))
        if r.returncode != 0:
            raise AdbError("移动失败：%s" % (self._decode(r.stderr).strip() or
                                            self._decode(r.stdout).strip()))

    def copy_device(self, serial: str, src_pkg: Optional[str], src_abs: str,
                    dst_pkg: Optional[str], dst_abs: str, move: bool = False):
        """在手机内部完成复制/移动（不经过电脑），支持文件与目录、跨权限区。

        策略：
          * 同一权限上下文 → 直接 cp/mv；
          * 跨上下文（如 /data/data/<pkg> ↔ 普通目录）→ 用 tar 管道：
              <src-tar> | <dst-tar>
            读端以源身份运行、写端以目标身份运行，数据全程在设备内流动。
        """
        src_abs = src_abs.rstrip("/")
        dst_abs = dst_abs.rstrip("/")
        src_dir, src_name = src_abs.rsplit("/", 1) if "/" in src_abs[1:] else ("/", src_abs.lstrip("/"))
        dst_dir = dst_abs.rsplit("/", 1)[0] if "/" in dst_abs[1:] else "/"

        if src_pkg == dst_pkg:
            verb = "mv -f" if move else "cp -rf"
            inner = "%s %s %s" % (verb, shq(src_abs), shq(dst_abs))
            r = self._run(self._shell_args(serial, src_pkg, inner), timeout=1800)
            if r.returncode != 0:
                raise AdbError("%s失败：%s" % ("移动" if move else "复制",
                                              self._decode(r.stderr).strip() or self._decode(r.stdout).strip()))
            return

        src_ctx = ("run-as %s " % shq(src_pkg)) if src_pkg else ""
        dst_ctx = ("run-as %s " % shq(dst_pkg)) if dst_pkg else ""
        inner = "%star cf - -C %s %s | %star xf - -C %s" % (
            src_ctx, shq(src_dir), shq(src_name), dst_ctx, shq(dst_dir))
        # tar 解包会还原成源文件名；若目标名不同，需要再改名
        dst_name = dst_abs.rsplit("/", 1)[-1]
        if dst_name and dst_name != src_name:
            inner += " && %smv -f %s %s" % (
                dst_ctx, shq(dst_dir.rstrip("/") + "/" + src_name), shq(dst_abs))
        r = self._run(self._shell_args(serial, None, inner), timeout=1800)
        if r.returncode != 0:
            raise AdbError("%s失败：%s" % ("移动" if move else "复制",
                                          self._decode(r.stderr).strip() or self._decode(r.stdout).strip()))
        if move:
            self._run(self._shell_args(serial, src_pkg, "rm -rf %s" % shq(src_abs)), timeout=300)

    # ------------------------------------------------------------------ 打包导出
    def export_tar(self, serial: str, pkg: Optional[str], abs_dir: str, local_tar: str):
        """把目录整体打包成 tar 流式保存到本地（不占内存）。两种模式都支持。"""
        args = self._exec_out_args(serial, pkg, ["tar", "cf", "-", "-C", abs_dir, "."])
        tmp = local_tar + ".part"
        with open(tmp, "wb") as f:
            proc = subprocess.Popen(args, stdout=f, stderr=subprocess.PIPE, **_NO_WINDOW)
            _, err = proc.communicate()
        if proc.returncode != 0:
            try:
                os.remove(tmp)
            except OSError:
                pass
            raise AdbError("导出 tar 失败：%s" % self._decode(err).strip())
        os.replace(tmp, local_tar)

    # ------------------------------------------------------------------ 增删改
    def mkdir(self, serial: str, pkg: Optional[str], abs_path: str):
        r = self._run(self._shell_args(serial, pkg, "mkdir -p %s" % shq(abs_path)))
        if r.returncode != 0:
            raise AdbError("新建文件夹失败：%s" % (self._decode(r.stderr).strip() or
                                                self._decode(r.stdout).strip()))

    def delete(self, serial: str, pkg: Optional[str], abs_path: str, is_dir: bool):
        inner = ("rm -rf %s" if is_dir else "rm -f %s") % shq(abs_path)
        r = self._run(self._shell_args(serial, pkg, inner))
        if r.returncode != 0:
            raise AdbError("删除失败：%s" % (self._decode(r.stderr).strip() or
                                           self._decode(r.stdout).strip()))

    def rename(self, serial: str, pkg: Optional[str], old_abs: str, new_abs: str):
        inner = "mv %s %s" % (shq(old_abs), shq(new_abs))
        r = self._run(self._shell_args(serial, pkg, inner))
        if r.returncode != 0:
            raise AdbError("重命名失败：%s" % (self._decode(r.stderr).strip() or
                                             self._decode(r.stdout).strip()))
