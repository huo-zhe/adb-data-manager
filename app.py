# -*- coding: utf-8 -*-
"""
ADB Data Manager —— 电脑端双栏文件管理器，通过 adb 管理安卓手机文件。

自动路由：
  * /data/data/<pkg>、/data/user/0/<pkg>  → 自动用 `adb shell run-as <pkg>`（仅可调试应用）
  * 其它路径 → 普通 `adb shell` / `adb pull` / `adb push`
  * 勾选 root(su) 后，普通目录命令改走 `su -c`，可读 /data/app 等需要 root 的目录

启动： python app.py
"""
from __future__ import annotations

import json
import os
import re
import sys
import tempfile
import traceback

from PySide6.QtCore import QObject, QRunnable, QSettings, QThreadPool, Qt, QTimer, Signal
from PySide6.QtWidgets import (
    QApplication, QCheckBox, QComboBox, QDialog, QDockWidget, QFileDialog,
    QHBoxLayout, QHeaderView, QInputDialog, QLabel, QLineEdit, QListWidget,
    QListWidgetItem, QMainWindow, QMenu, QMessageBox, QProgressDialog,
    QPushButton, QSplitter, QStyle, QTableWidget, QTableWidgetItem,
    QVBoxLayout, QWidget,
)

from adb import AdbClient, AdbError, Entry, locate_adb

APP_NAME = "ADB Data Manager"
ROLE_ABS = Qt.ItemDataRole.UserRole

RE_PKG_PATH = re.compile(r"^/(?:data/data|data/user/0)/([^/]+)")
DATA_ROOTS = {"/data/data", "/data/user/0"}

PRESETS = [
    "/storage/emulated/0",
    "/storage/emulated/0/Download",
    "/storage/emulated/0/DCIM",
    "/data/data",
    "/data/local/tmp",
    "/data/app",
    "/system",
    "/",
]


class _Signals(QObject):
    done = Signal(object)
    error = Signal(str)


class _Task(QRunnable):
    def __init__(self, fn, args, kwargs, signals: _Signals):
        super().__init__()
        self.fn, self.args, self.kwargs, self.signals = fn, args, kwargs, signals
        self.setAutoDelete(True)

    def run(self):
        try:
            result = self.fn(*self.args, **self.kwargs)
        except Exception as exc:  # noqa: BLE001
            self.signals.error.emit(str(exc))
            return
        self.signals.done.emit(result)


def fmt_size(n: int) -> str:
    if n < 1024:
        return "%d B" % n
    units = ["KB", "MB", "GB", "TB"]
    v = float(n)
    for u in units:
        v /= 1024.0
        if v < 1024:
            return "%.1f %s" % (v, u)
    return "%.1f PB" % v


if getattr(sys, "frozen", False):
    APP_DIR = os.path.dirname(sys.executable)
else:
    APP_DIR = os.path.dirname(os.path.abspath(__file__))
APP_DOWNLOAD_DIR = os.path.join(APP_DIR, "downloads")


def default_save_dir() -> str:
    """优先用程序目录下的 downloads（不受 Windows 受控文件夹访问限制），保证可写。"""
    try:
        os.makedirs(APP_DOWNLOAD_DIR, exist_ok=True)
        probe = os.path.join(APP_DOWNLOAD_DIR, ".wtest")
        with open(probe, "w") as f:
            f.write("x")
        os.remove(probe)
        return APP_DOWNLOAD_DIR
    except Exception:
        pass
    home = os.path.expanduser("~")
    for name in ("Downloads", "Desktop", "Documents"):
        p = os.path.join(home, name)
        if os.path.isdir(p):
            return p
    return home


def sanitize_name(name: str) -> str:
    """把安卓文件名里 Windows 不允许的字符替换掉，避免本地创建失败。"""
    name = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", name).strip().strip(".")
    return name or "download"


# ====================================================================== Pane
class Pane(QWidget):
    def __init__(self, win, side_label: str):
        super().__init__()
        self.win = win
        self.side_label = side_label
        self.cur = ""
        self.entries: list = []
        self._search_mode = False

        lay = QVBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(4)

        self.header = QWidget()
        bar = QHBoxLayout(self.header)
        bar.setContentsMargins(4, 2, 4, 2)
        bar.addWidget(QLabel(side_label))
        self.btn_up = QPushButton("↑")
        self.btn_up.setFixedWidth(34)
        self.btn_up.clicked.connect(lambda: self.win.go_up(self))
        bar.addWidget(self.btn_up)
        self.path_combo = QComboBox()
        self.path_combo.setEditable(True)
        self.path_combo.addItems(PRESETS)
        self.path_combo.activated.connect(self._on_path)
        self.path_combo.lineEdit().returnPressed.connect(self._on_path)
        bar.addWidget(self.path_combo, 1)
        self.btn_refresh = QPushButton("⟳")
        self.btn_refresh.setFixedWidth(34)
        self.btn_refresh.clicked.connect(lambda: self.win.load_pane(self))
        bar.addWidget(self.btn_refresh)
        lay.addWidget(self.header)

        # 搜索栏
        sbar = QWidget()
        sl = QHBoxLayout(sbar)
        sl.setContentsMargins(4, 0, 4, 2)
        self.search_edit = QLineEdit()
        self.search_edit.setPlaceholderText("在当前位置下搜索文件名（回车搜索）")
        self.search_edit.returnPressed.connect(lambda: self.win.search_pane(self))
        sl.addWidget(self.search_edit, 1)
        b_s = QPushButton("搜索")
        b_s.clicked.connect(lambda: self.win.search_pane(self))
        sl.addWidget(b_s)
        b_c = QPushButton("清除")
        b_c.clicked.connect(lambda: self.win.clear_search(self))
        sl.addWidget(b_c)
        lay.addWidget(sbar)

        self.table = QTableWidget(0, 3)
        self.table.setHorizontalHeaderLabels(["名称", "大小", "修改时间"])
        self.table.verticalHeader().setVisible(False)
        self.table.setSelectionBehavior(QTableWidget.SelectionBehavior.SelectRows)
        self.table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        self.table.setTextElideMode(Qt.TextElideMode.ElideMiddle)
        self.table.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.table.customContextMenuRequested.connect(self._menu)
        self.table.itemDoubleClicked.connect(self._double_click)
        self.table.itemSelectionChanged.connect(self.win.set_active_and_refresh_style)
        self.table.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self._icon_dir = self.style().standardIcon(QStyle.StandardPixmap.SP_DirIcon)
        self._icon_file = self.style().standardIcon(QStyle.StandardPixmap.SP_FileIcon)
        hdr = self.table.horizontalHeader()
        hdr.setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        hdr.setSectionResizeMode(1, QHeaderView.ResizeMode.ResizeToContents)
        hdr.setSectionResizeMode(2, QHeaderView.ResizeMode.ResizeToContents)
        lay.addWidget(self.table, 1)

    # ---- 路径 ----
    def _on_path(self, *_):
        text = self.path_combo.currentText().strip()
        if text:
            self.win.navigate(self, text)

    def set_path_text(self, path: str):
        self.path_combo.blockSignals(True)
        self.path_combo.setCurrentText(path)
        self.path_combo.blockSignals(False)

    # ---- 渲染 ----
    def render(self, path: str, entries: list):
        self.cur = path
        self.entries = entries
        self._search_mode = False
        self.set_path_text(path)
        t = self.table
        t.setRowCount(0)
        for e in entries:
            row = t.rowCount()
            t.insertRow(row)
            name_item = QTableWidgetItem(e.name)
            name_item.setIcon(self._icon_dir if e.is_dir else self._icon_file)
            name_item.setToolTip(e.name)
            name_item.setData(ROLE_ABS, {
                "abs": path.rstrip("/") + "/" + e.name,
                "is_dir": e.is_dir,
                "name": e.name,
            })
            t.setItem(row, 0, name_item)
            t.setItem(row, 1, QTableWidgetItem("" if e.is_dir else fmt_size(e.size)))
            t.setItem(row, 2, QTableWidgetItem(e.mtime))

    def render_error(self, path: str, msg: str):
        self.cur = path
        self.entries = []
        self._search_mode = False
        self.set_path_text(path)
        t = self.table
        t.setRowCount(0)
        t.insertRow(0)
        t.setSpan(0, 0, 1, 3)
        it = QTableWidgetItem("⚠ 无法读取：%s" % msg.splitlines()[0])
        it.setForeground(Qt.GlobalColor.darkRed)
        t.setItem(0, 0, it)

    def render_search(self, base: str, results: list):
        """results: [(abs_path, is_dir), ...]"""
        self._search_mode = True
        self.entries = []
        t = self.table
        t.setRowCount(0)
        prefix = base.rstrip("/") + "/"
        for abspath, is_dir in results:
            row = t.rowCount()
            t.insertRow(row)
            rel = abspath[len(prefix):] if abspath.startswith(prefix) else abspath
            it = QTableWidgetItem(rel)
            it.setIcon(self._icon_dir if is_dir else self._icon_file)
            it.setToolTip(abspath)
            it.setData(ROLE_ABS, {
                "abs": abspath,
                "is_dir": is_dir,
                "name": os.path.basename(abspath.rstrip("/")) or abspath,
            })
            t.setItem(row, 0, it)
            t.setItem(row, 1, QTableWidgetItem(""))
            t.setItem(row, 2, QTableWidgetItem(""))

    # ---- 选择 ----
    def selected(self):
        rows = sorted({ix.row() for ix in self.table.selectedIndexes()})
        out = []
        for r in rows:
            it = self.table.item(r, 0)
            if it:
                d = it.data(ROLE_ABS)
                if d:
                    out.append(d)
        return out

    # ---- 交互 ----
    def _double_click(self, item):
        d = self.table.item(item.row(), 0).data(ROLE_ABS)
        if not d:
            return
        if d["is_dir"]:
            self.win.navigate(self, d["abs"])
        else:
            self.win.download_entry(self, d["abs"])

    def _menu(self, pos):
        self.win.set_active(self)
        menu = QMenu(self)
        a_dl = menu.addAction("下载")
        a_up = menu.addAction("上传到本栏")
        menu.addSeparator()
        a_mk = menu.addAction("新建文件夹")
        a_rn = menu.addAction("重命名")
        a_rm = menu.addAction("删除")
        menu.addSeparator()
        a_cp = menu.addAction("复制到另一侧")
        a_mv = menu.addAction("移动到另一侧")
        menu.addSeparator()
        a_bm = menu.addAction("本目录加书签")
        a_p = menu.addAction("复制完整路径")
        act = menu.exec(self.table.viewport().mapToGlobal(pos))
        if act == a_dl:
            self.win.download_selected()
        elif act == a_up:
            self.win.upload_files()
        elif act == a_mk:
            self.win.make_dir()
        elif act == a_rn:
            self.win.rename_selected()
        elif act == a_rm:
            self.win.delete_selected()
        elif act == a_cp:
            self.win.copy_to_other(False)
        elif act == a_mv:
            self.win.copy_to_other(True)
        elif act == a_bm:
            self.win.add_bookmark()
        elif act == a_p:
            s = self.selected()
            if s:
                QApplication.clipboard().setText(s[0]["abs"])


# ====================================================================== ApkDialog
class ApkDialog(QDialog):
    """列出已安装应用及其 APK 路径，可导出 APK（无需 root）。"""

    def __init__(self, win, rows):
        super().__init__(win)
        self.win = win
        self.rows = rows
        self.setWindowTitle("已安装应用 / 导出 APK")
        self.resize(860, 560)
        lay = QVBoxLayout(self)

        top = QHBoxLayout()
        top.addWidget(QLabel("过滤:"))
        self.filter = QLineEdit()
        self.filter.setPlaceholderText("输入包名关键字")
        self.filter.textChanged.connect(self._apply_filter)
        top.addWidget(self.filter, 1)
        lay.addLayout(top)

        self.table = QTableWidget(0, 2)
        self.table.setHorizontalHeaderLabels(["应用包名", "APK 路径"])
        self.table.verticalHeader().setVisible(False)
        self.table.setSelectionBehavior(QTableWidget.SelectionBehavior.SelectRows)
        self.table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        h = self.table.horizontalHeader()
        h.setSectionResizeMode(0, QHeaderView.ResizeMode.ResizeToContents)
        h.setSectionResizeMode(1, QHeaderView.ResizeMode.Stretch)
        lay.addWidget(self.table, 1)

        btns = QHBoxLayout()
        self.info = QLabel("共 %d 个应用" % len(rows))
        btns.addWidget(self.info)
        btns.addStretch(1)
        b = QPushButton("导出选中 APK")
        b.clicked.connect(self._export)
        btns.addWidget(b)
        b = QPushButton("关闭")
        b.clicked.connect(self.accept)
        btns.addWidget(b)
        lay.addLayout(btns)

        self._fill(rows)

    def _fill(self, rows):
        self.table.setRowCount(0)
        for pkg, path in rows:
            r = self.table.rowCount()
            self.table.insertRow(r)
            it = QTableWidgetItem(pkg)
            it.setData(ROLE_ABS, path)
            self.table.setItem(r, 0, it)
            self.table.setItem(r, 1, QTableWidgetItem(path))

    def _apply_filter(self, text):
        text = text.strip().lower()
        rows = [x for x in self.rows if text in x[0].lower()] if text else self.rows
        self._fill(rows)
        self.info.setText("共 %d 个应用" % len(rows))

    def _export(self):
        sel = sorted({ix.row() for ix in self.table.selectedIndexes()})
        if not sel:
            QMessageBox.information(self, "提示", "请先选择要导出的应用。")
            return
        items = []
        for r in sel:
            it = self.table.item(r, 0)
            items.append((it.text(), it.data(ROLE_ABS)))
        folder = QFileDialog.getExistingDirectory(self, "选择保存文件夹", default_save_dir())
        if not folder:
            return
        adb = self.win.adb
        serial = self.win.serial

        def work():
            out = []
            for pkg, path in items:
                dst = os.path.join(folder, pkg + ".apk")
                adb.download_raw(serial, path, dst)
                out.append(dst)
            return out

        def done(out):
            QMessageBox.information(self, "完成", "已导出 %d 个 APK 到:\n%s" % (len(out), folder))

        self.win.run_task(work, done)


# ====================================================================== Window
class MainWindow(QMainWindow):
    def __init__(self):
        super().__init__()
        self.setWindowTitle(APP_NAME)
        self.resize(1320, 820)
        self.settings = QSettings(
            os.path.join(APP_DIR, "settings.ini"),
            QSettings.Format.IniFormat,
        )

        self.adb: AdbClient | None = None
        self.serial = ""
        self._syncing = False
        self._dbg_cache: dict = {}
        self.bookmarks: list = []
        self.recent: list = []

        self._load_state()
        self._init_adb()
        self._build_ui()
        self._apply_state()
        self.reload_devices()
        self.statusBar().showMessage("就绪")

    # ------------------------------------------------------------------ 状态
    @staticmethod
    def _norm_paths(raw) -> list:
        """把历史版本可能存成 dict 的路径列表，统一成字符串列表。"""
        out = []
        if not isinstance(raw, list):
            return out
        for it in raw:
            if isinstance(it, dict):
                p = it.get("path") or ""
            else:
                p = str(it)
            p = p.strip()
            if p:
                out.append(p)
        # 去重保序
        seen = set()
        uniq = []
        for p in out:
            if p not in seen:
                seen.add(p)
                uniq.append(p)
        return uniq

    def _load_state(self):
        try:
            self.bookmarks = self._norm_paths(json.loads(self.settings.value("bookmarks", "[]") or "[]"))
        except Exception:
            self.bookmarks = []
        try:
            self.recent = self._norm_paths(json.loads(self.settings.value("recent", "[]") or "[]"))
        except Exception:
            self.recent = []
        self._saved_adb = self.settings.value("adb_path", "") or ""
        self._debug_only_pref = str(self.settings.value("debug_only", "0")) in ("1", "true", "True")
        self._root_pref = str(self.settings.value("use_root", "0")) in ("1", "true", "True")
        self._left_pref = self.settings.value("pane_left", "/storage/emulated/0") or "/storage/emulated/0"
        self._right_pref = self.settings.value("pane_right", "/data/data") or "/data/data"

    def _save_state(self):
        self.settings.setValue("bookmarks", json.dumps(self.bookmarks, ensure_ascii=False))
        self.settings.setValue("recent", json.dumps(self.recent, ensure_ascii=False))
        self.settings.setValue("adb_path", self.adb.adb_path if self.adb else self._saved_adb)
        chk = getattr(self, "chk_debug_only", None)
        self.settings.setValue("debug_only", "1" if (chk and chk.isChecked()) else "0")
        rc = getattr(self, "chk_root", None)
        self.settings.setValue("use_root", "1" if (rc and rc.isChecked()) else "0")
        if hasattr(self, "left"):
            self.settings.setValue("pane_left", self.left.cur or "/storage/emulated/0")
            self.settings.setValue("pane_right", self.right.cur or "/data/data")
        self.settings.sync()

    def _init_adb(self):
        path = self._saved_adb or locate_adb()
        try:
            self.adb = AdbClient(path)
            self.adb.use_root = self._root_pref
        except AdbError as exc:
            self.adb = None
            self._adb_error = str(exc)

    def _get_dbg_cache(self, serial: str):
        if serial in self._dbg_cache:
            return self._dbg_cache[serial]
        raw = self.settings.value("dbgcache_" + serial, "") or ""
        if raw:
            try:
                self._dbg_cache[serial] = json.loads(raw)
            except Exception:
                self._dbg_cache[serial] = None
        else:
            self._dbg_cache[serial] = None
        return self._dbg_cache[serial]

    def _set_dbg_cache(self, serial: str, pkgs: list):
        self._dbg_cache[serial] = list(pkgs)
        self.settings.setValue("dbgcache_" + serial, json.dumps(list(pkgs), ensure_ascii=False))
        self.settings.sync()

    # ------------------------------------------------------------------ UI
    def _build_ui(self):
        # 顶部设备行
        top = QWidget()
        tl = QHBoxLayout(top)
        tl.setContentsMargins(8, 6, 8, 2)
        tl.addWidget(QLabel("设备:"))
        self.device_combo = QComboBox()
        self.device_combo.setMinimumWidth(230)
        self.device_combo.currentIndexChanged.connect(self._on_device_changed)
        tl.addWidget(self.device_combo)
        b = QPushButton("刷新")
        b.clicked.connect(self.reload_devices)
        tl.addWidget(b)
        tl.addSpacing(10)
        tl.addWidget(QLabel("无线:"))
        self.wifi_edit = QLineEdit()
        self.wifi_edit.setPlaceholderText("ip:端口 如 192.168.1.5:5555")
        self.wifi_edit.setMaximumWidth(180)
        tl.addWidget(self.wifi_edit)
        b = QPushButton("连接")
        b.clicked.connect(self._wifi_connect)
        tl.addWidget(b)
        tl.addStretch(1)
        self.adb_label = QLabel("adb: —")
        self.adb_label.setStyleSheet("color:#888;")
        tl.addWidget(self.adb_label)
        b = QPushButton("设置 adb 路径")
        b.clicked.connect(self._choose_adb)
        tl.addWidget(b)
        tl.addSpacing(8)
        self.chk_root = QCheckBox("root(su)")
        self.chk_root.setChecked(self._root_pref)
        self.chk_root.setToolTip("勾选后用 su -c 执行普通目录命令，可读 /data/app 等需要 root 的目录")
        self.chk_root.toggled.connect(self._on_root_toggled)
        tl.addWidget(self.chk_root)

        # 筛选行
        filt = QWidget()
        fl = QHBoxLayout(filt)
        fl.setContentsMargins(8, 0, 8, 2)
        self.chk_debug_only = QCheckBox("仅显示可调试")
        self.chk_debug_only.setChecked(self._debug_only_pref)
        self.chk_debug_only.setToolTip("只影响 /data/data 层的包名列表；首次扫描后缓存，按设备记忆")
        self.chk_debug_only.toggled.connect(self._on_debug_only_toggled)
        fl.addWidget(self.chk_debug_only)
        b = QPushButton("重新筛选")
        b.clicked.connect(self.rescan_debuggable)
        fl.addWidget(b)
        fl.addStretch(1)
        self.hint = QLabel("双击进入目录 / 文件下载；路径框输入后回车直接进入")
        self.hint.setStyleSheet("color:#999;")
        fl.addWidget(self.hint)

        # 动作行
        actw = QWidget()
        al = QHBoxLayout(actw)
        al.setContentsMargins(8, 2, 8, 4)
        acts = [
            ("📁 新建文件夹", self.make_dir),
            ("✏ 重命名", self.rename_selected),
            ("🗑 删除", self.delete_selected),
            ("📦 导出 tar", self.export_tar),
            ("📱 应用(APK)…", self.open_apk_browser),
            ("⟳ 刷新两侧", self.refresh_both),
        ]
        for text, slot in acts:
            b = QPushButton(text)
            b.clicked.connect(slot)
            al.addWidget(b)
        al.addStretch(1)

        # 主体：左右两栏
        self.split = QSplitter(Qt.Orientation.Horizontal)
        self.left = Pane(self, "左")
        self.right = Pane(self, "右")
        self.split.addWidget(self.left)
        self.split.addWidget(self.right)
        self.split.setSizes([660, 660])
        self.active = self.left

        central = QWidget()
        cl = QVBoxLayout(central)
        cl.setContentsMargins(0, 0, 0, 0)
        cl.setSpacing(0)
        cl.addWidget(top)
        cl.addWidget(filt)
        cl.addWidget(actw)
        cl.addWidget(self.split, 1)
        self.setCentralWidget(central)

        # 书签 / 最近 dock
        self.dock = QDockWidget("书签 / 最近", self)
        self.dock.setAllowedAreas(Qt.DockWidgetArea.RightDockWidgetArea | Qt.DockWidgetArea.LeftDockWidgetArea)
        dw = QWidget()
        dl = QVBoxLayout(dw)
        dl.setContentsMargins(4, 4, 4, 4)
        hl = QHBoxLayout()
        hl.addWidget(QLabel("书签"))
        hl.addStretch(1)
        b = QPushButton("+ 当前")
        b.clicked.connect(self.add_bookmark)
        hl.addWidget(b)
        b = QPushButton("−")
        b.clicked.connect(self.remove_bookmark)
        hl.addWidget(b)
        dl.addLayout(hl)
        self.bm_list = QListWidget()
        self.bm_list.itemDoubleClicked.connect(self._on_bookmark_activated)
        dl.addWidget(self.bm_list, 1)
        dl.addWidget(QLabel("最近"))
        self.recent_list = QListWidget()
        self.recent_list.itemDoubleClicked.connect(self._on_recent_activated)
        dl.addWidget(self.recent_list, 1)
        self.dock.setWidget(dw)
        self.addDockWidget(Qt.DockWidgetArea.RightDockWidgetArea, self.dock)

        self._update_adb_label()

    def _update_adb_label(self):
        if self.adb:
            self.adb_label.setText("adb: " + self.adb.adb_path)
            self.adb_label.setToolTip(self.adb.adb_path)
        else:
            self.adb_label.setText("adb: 未设置")

    def _apply_state(self):
        self._refresh_bookmark_view()
        self._refresh_recent_view()

    def set_active(self, pane: Pane):
        self.active = pane
        for p in (self.left, self.right):
            style = "font-weight:bold;" if p is pane else ""
            p.path_combo.setStyleSheet(style)

    def set_active_and_refresh_style(self):
        for p in (self.left, self.right):
            if p.table.hasFocus() or p.table.selectedIndexes():
                pass

    def other_pane(self) -> Pane:
        return self.right if self.active is self.left else self.left

    # ------------------------------------------------------------------ 路由
    def _pkg_for(self, path: str):
        if not path:
            return None
        m = RE_PKG_PATH.match(path.rstrip("/") or "/")
        return m.group(1) if m else None

    def _list_entries(self, abs_path: str) -> list:
        ap = abs_path.rstrip("/") or "/"
        if ap in DATA_ROOTS:
            pkgs = self.adb.list_packages(self.serial)
            if self.chk_debug_only.isChecked():
                cached = self._get_dbg_cache(self.serial)
                if cached is not None:
                    allowed = set(cached)
                    pkgs = [p for p in pkgs if p in allowed]
            return [Entry(name=p, is_dir=True) for p in pkgs]
        if ap == "/data/app":
            raise AdbError("该目录默认不可列（需要 root）。请点工具栏「应用(APK)…」查看并导出各应用 APK（无需 root）。")
        return self.adb.list_dir(self.serial, self._pkg_for(ap), ap)

    # ------------------------------------------------------------------ 异步
    def run_task(self, fn, on_done=None, on_error=None, *args, **kwargs):
        # 关键：必须持有 task/sig 的强引用，否则 PySide 会在完成前回收，
        # 导致 done 回调有时不触发（表现为“点很多次才出来一次”）。
        if not hasattr(self, "_jobs"):
            self._jobs = []
        sig = _Signals()
        task = _Task(fn, args, kwargs, sig)
        task.setAutoDelete(False)          # 生命周期由我们管理
        self._jobs.append((task, sig))

        def _cleanup(*_a):
            try:
                self._jobs.remove((task, sig))
            except ValueError:
                pass

        if on_done:
            sig.done.connect(on_done)
        sig.error.connect(on_error or self._show_error)
        sig.done.connect(lambda *_: self.statusBar().showMessage("就绪"))
        sig.done.connect(_cleanup)
        sig.error.connect(_cleanup)
        self.statusBar().showMessage("正在处理…")
        QThreadPool.globalInstance().start(task)

    def _show_error(self, msg: str):
        self.statusBar().showMessage("出错")
        # 记录到 error.log 便于排查
        try:
            import datetime
            log = os.path.join(APP_DIR, "error.log")
            with open(log, "a", encoding="utf-8") as f:
                f.write("[%s] %s\n" % (datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S"), msg))
        except Exception:
            pass
        QMessageBox.warning(self, "错误", msg)

    # ------------------------------------------------------------------ adb
    def _choose_adb(self):
        path, _ = QFileDialog.getOpenFileName(self, "选择 adb.exe", "", "adb (adb.exe);;所有文件 (*.*)")
        if not path:
            return
        try:
            use_root = self.adb.use_root if self.adb else self.chk_root.isChecked()
            self.adb = AdbClient(path)
            self.adb.use_root = use_root
        except AdbError as exc:
            QMessageBox.warning(self, "错误", str(exc))
            return
        self._save_state()
        self._update_adb_label()
        self.reload_devices()

    def _ensure_adb(self) -> bool:
        if self.adb:
            return True
        msg = getattr(self, "_adb_error", "未找到 adb")
        QMessageBox.warning(self, "缺少 adb",
                            "%s\n\n请点右上角「设置 adb 路径」指定 platform-tools 里的 adb.exe。" % msg)
        return False

    def _on_root_toggled(self, checked: bool):
        if not self.adb:
            self._save_state()
            return
        if checked and self.serial and not self.adb.su_available(self.serial):
            self.chk_root.blockSignals(True)
            self.chk_root.setChecked(False)
            self.chk_root.blockSignals(False)
            self.adb.use_root = False
            self._save_state()
            QMessageBox.information(
                self, "无 root",
                "检测到本机没有 su（未 root），root(su) 不可用，已自动关闭。\n"
                "如需查看/导出各应用 APK（含 /data/app 里的），请用工具栏「📱 应用(APK)…」，无需 root。",
            )
            return
        self.adb.use_root = checked
        self._save_state()

    # ------------------------------------------------------------------ 设备
    def reload_devices(self):
        if not self._ensure_adb():
            return
        try:
            devices = self.adb.list_devices()
        except Exception as exc:  # noqa: BLE001
            self._show_error(str(exc))
            return
        prev = self.serial
        self.device_combo.blockSignals(True)
        self.device_combo.clear()
        for d in devices:
            label = d["serial"] + ("  (%s)" % d["model"] if d["model"] else "")
            if d["state"] != "device":
                label += "  [%s]" % d["state"]
            self.device_combo.addItem(label, d["serial"])
        self.device_combo.blockSignals(False)
        if not devices:
            self.statusBar().showMessage("未检测到设备，请插线并开启 USB 调试。")
            return
        idx = self.device_combo.findData(prev)
        self.device_combo.setCurrentIndex(idx if idx >= 0 else 0)
        self._on_device_changed()

    def _wifi_connect(self):
        if not self._ensure_adb():
            return
        hp = self.wifi_edit.text().strip()
        if not hp:
            return
        try:
            out = self.adb.connect(hp)
        except Exception as exc:  # noqa: BLE001
            self._show_error(str(exc))
            return
        self.statusBar().showMessage(out.strip() or "已连接")
        self.reload_devices()

    def _on_device_changed(self):
        if self._syncing:
            return
        self.serial = self.device_combo.currentData() or ""
        if not self.serial:
            return
        # 若上次保存了 root(su) 但本机没有 su，自动关闭，避免所有命令失败
        if self.chk_root.isChecked() and self.adb and not self.adb.su_available(self.serial):
            self.chk_root.blockSignals(True)
            self.chk_root.setChecked(False)
            self.chk_root.blockSignals(False)
            self.adb.use_root = False
            self._save_state()
            self.statusBar().showMessage("本机无 root，已自动关闭 root(su)")
        self.navigate(self.left, self._left_pref or "/storage/emulated/0")
        self.navigate(self.right, self._right_pref or "/data/data")

    # ------------------------------------------------------------------ 导航
    def navigate(self, pane: Pane, abs_path: str):
        abs_path = abs_path.rstrip("/") or "/"
        self.set_active(pane)
        self.load_pane(pane, abs_path)
        self.add_recent(abs_path)
        # 首次进 /data/data 且勾选仅可调试但无缓存 → 自动扫描
        if (abs_path in DATA_ROOTS and self.chk_debug_only.isChecked() and self.serial
                and not getattr(self, "_scanning", False)
                and self._get_dbg_cache(self.serial) is None):
            QTimer.singleShot(0, self.rescan_debuggable)

    def load_pane(self, pane: Pane, abs_path: str = None):
        if not self._ensure_adb() or not self.serial:
            return
        path = abs_path or pane.path_combo.currentText().strip() or pane.cur
        if not path:
            return
        try:
            entries = self._list_entries(path)
        except Exception as exc:  # noqa: BLE001
            msg = str(exc)
            pane.render_error(path, msg)
            tip = msg.splitlines()[0]
            if self.adb and self.adb.use_root and ("inaccessible" in msg or "su:" in msg or "not found" in msg):
                tip += "  → 本机可能没有 root，请取消勾选右上角 root(su)"
            elif ("Permission denied" in msg or "权限" in msg) and self.adb and not self.adb.use_root:
                tip += "  → 该目录可能需要 root，可勾选右上角 root(su) 再试"
            self.statusBar().showMessage("无法读取：%s" % tip)
            return
        pane.render(path, entries)
        self.statusBar().showMessage("%s  ·  %d 项" % (path, len(entries)))

    def refresh_both(self):
        if self.left.cur:
            self.load_pane(self.left, self.left.cur)
        if self.right.cur:
            self.load_pane(self.right, self.right.cur)

    # ------------------------------------------------------------------ 搜索
    def search_pane(self, pane: Pane):
        kw = pane.search_edit.text().strip()
        if not kw:
            return
        if not self._ensure_adb() or not self.serial or not pane.cur:
            return
        base = pane.cur
        pkg = self._pkg_for(base)
        self.statusBar().showMessage("正在搜索：%s …" % kw)

        def work():
            return self.adb.search(self.serial, pkg, base, kw)

        def done(res):
            pane.render_search(base, res)
            self.statusBar().showMessage("搜索「%s」：%d 个结果（在 %s 下）" % (kw, len(res), base))
            if not res:
                QMessageBox.information(self, "搜索", "没有找到匹配「%s」的文件。" % kw)

        self.run_task(work, done)

    def clear_search(self, pane: Pane):
        pane.search_edit.clear()
        if pane._search_mode:
            self.load_pane(pane, pane.cur)

    def open_apk_browser(self):
        if not self._ensure_adb() or not self.serial:
            return

        def work():
            return self.adb.list_packages_f(self.serial)

        def done(rows):
            if not rows:
                self.statusBar().showMessage("没有应用。")
                return
            dlg = ApkDialog(self, rows)
            dlg.exec()

        self.run_task(work, done)

    def go_up(self, pane: Pane):
        if not pane.cur or pane.cur == "/":
            return
        parent = pane.cur.rstrip("/").rsplit("/", 1)[0] or "/"
        self.navigate(pane, parent)

    # ------------------------------------------------------------------ 筛选
    def _on_debug_only_toggled(self, checked: bool):
        self._save_state()
        if checked and self.serial and self._get_dbg_cache(self.serial) is None:
            self.rescan_debuggable()
        else:
            self._refresh_data_roots()

    def _refresh_data_roots(self):
        for p in (self.left, self.right):
            if p.cur.rstrip("/") in DATA_ROOTS:
                self.load_pane(p, p.cur)

    def rescan_debuggable(self, *_):
        if not self._ensure_adb() or not self.serial or getattr(self, "_scanning", False):
            return
        try:
            pkgs = self.adb.list_packages(self.serial)
        except Exception as exc:  # noqa: BLE001
            self._show_error(str(exc))
            return
        if not pkgs:
            return
        self._scanning = True
        try:
            res = self._scan_blocking(pkgs)
        finally:
            self._scanning = False
        if res is None:
            self.statusBar().showMessage("已取消筛选")
            return
        self._set_dbg_cache(self.serial, res)
        self.statusBar().showMessage("可调试应用 %d / %d，已缓存" % (len(res), len(pkgs)))
        self._refresh_data_roots()

    def _scan_blocking(self, pkgs):
        dlg = QProgressDialog("正在筛选可调试应用（首次较慢，之后用缓存）…", "取消", 0, len(pkgs), self)
        dlg.setWindowTitle("筛选可调试应用")
        dlg.setWindowModality(Qt.WindowModality.WindowModal)
        dlg.setMinimumDuration(0)
        res, canceled = [], False
        for i, p in enumerate(pkgs):
            if dlg.wasCanceled():
                canceled = True
                break
            dlg.setValue(i)
            dlg.setLabelText("正在检测 %s\n(%d / %d)" % (p, i + 1, len(pkgs)))
            QApplication.processEvents()
            try:
                if self.adb.is_debuggable(self.serial, p):
                    res.append(p)
            except Exception:  # noqa: BLE001
                pass
        dlg.setValue(len(pkgs))
        dlg.close()
        return None if canceled else res

    # ------------------------------------------------------------------ 下载
    def download_entry(self, pane: Pane, abs_path: str):
        raw = abs_path.rstrip("/").rsplit("/", 1)[-1] or "download"
        name = sanitize_name(raw)
        local, _ = QFileDialog.getSaveFileName(self, "保存到", os.path.join(default_save_dir(), name))
        if not local:
            return
        pkg = self._pkg_for(abs_path)

        def work():
            try:
                self.adb.download_file(self.serial, pkg, abs_path, local)
                return local
            except Exception as exc:  # noqa: BLE001
                msg = str(exc)
                low = msg.lower()
                # 本地写入失败（非法文件名/受控文件夹被拦/无写权限）→ 自动改存到程序 downloads 目录
                if ("cannot create" in low or "no such file" in low
                        or "permission denied" in low or "access is denied" in low):
                    fb = os.path.join(default_save_dir(), name)
                    self.adb.download_file(self.serial, pkg, abs_path, fb)
                    return fb + "  (原位置被系统拒绝，已改存到程序 downloads 目录)"
                raise

        self.run_task(work, lambda p: self.statusBar().showMessage("已下载: %s" % p))

    def download_selected(self):
        pane = self.active
        sel = pane.selected()
        if not sel:
            return
        files = [e for e in sel if not e["is_dir"]]
        if any(e["is_dir"] for e in sel):
            QMessageBox.information(self, "提示", "目录请用「导出 tar」整体打包；本次只下载文件。")
        if not files:
            return
        if len(files) == 1:
            self.download_entry(pane, files[0]["abs"])
            return
        folder = QFileDialog.getExistingDirectory(self, "选择保存文件夹", default_save_dir())
        if not folder:
            return

        def work():
            saved, failed = [], []
            for e in files:
                nm = sanitize_name(e["abs"].rstrip("/").rsplit("/", 1)[-1])
                try:
                    self.adb.download_file(self.serial, self._pkg_for(e["abs"]), e["abs"],
                                           os.path.join(folder, nm))
                    saved.append(nm)
                except Exception as exc:  # noqa: BLE001
                    failed.append("%s: %s" % (nm, str(exc).splitlines()[0]))
            return saved, failed

        def done(res):
            saved, failed = res
            msg = "已下载 %d 个到 %s" % (len(saved), folder)
            if failed:
                msg += "；失败 %d 个：\n%s" % (len(failed), "\n".join(failed[:8]))
            self.statusBar().showMessage("已下载 %d 个" % len(saved))
            if failed:
                QMessageBox.warning(self, "部分失败", msg)

        self.run_task(work, done)

    # ------------------------------------------------------------------ 上传
    def upload_files(self):
        pane = self.active
        if not pane.cur:
            return
        paths, _ = QFileDialog.getOpenFileNames(self, "选择要上传的文件")
        if not paths:
            return
        pkg = self._pkg_for(pane.cur)
        dest_dir = pane.cur

        def work():
            for p in paths:
                dest = dest_dir.rstrip("/") + "/" + os.path.basename(p)
                self.adb.upload_file(self.serial, pkg, p, dest)
            return len(paths)

        def done(n):
            self.load_pane(self.active, dest_dir)
            self.statusBar().showMessage("已上传 %d 个文件" % n)

        self.run_task(work, done)

    # ------------------------------------------------------------------ 增删改
    def make_dir(self):
        pane = self.active
        if not pane.cur:
            return
        name, ok = QInputDialog.getText(self, "新建文件夹", "名称:")
        if not ok or not name.strip():
            return
        dest = pane.cur.rstrip("/") + "/" + name.strip()
        pkg = self._pkg_for(pane.cur)

        def work():
            self.adb.mkdir(self.serial, pkg, dest)
            return True

        self.run_task(work, lambda _: self.load_pane(self.active, pane.cur))

    def rename_selected(self):
        pane = self.active
        sel = pane.selected()
        if len(sel) != 1:
            QMessageBox.information(self, "提示", "请选择单个文件或文件夹。")
            return
        d = sel[0]
        new_name, ok = QInputDialog.getText(self, "重命名", "新名称:", text=d["name"])
        if not ok or not new_name.strip():
            return
        parent = d["abs"].rstrip("/").rsplit("/", 1)[0]
        new_abs = parent + "/" + new_name.strip()
        pkg = self._pkg_for(d["abs"])

        def work():
            self.adb.rename(self.serial, pkg, d["abs"], new_abs)
            return True

        self.run_task(work, lambda _: self.load_pane(self.active, pane.cur))

    def delete_selected(self):
        pane = self.active
        sel = pane.selected()
        if not sel:
            return
        names = "\n".join(d["name"] for d in sel)
        if QMessageBox.question(self, "确认删除",
                                "确定删除以下 %d 项？不可撤销。\n\n%s" % (len(sel), names)) \
                != QMessageBox.StandardButton.Yes:
            return

        def work():
            for d in sel:
                self.adb.delete(self.serial, self._pkg_for(d["abs"]), d["abs"], d["is_dir"])
            return len(sel)

        def done(n):
            self.load_pane(self.active, pane.cur)
            self.statusBar().showMessage("已删除 %d 项" % n)

        self.run_task(work, done)

    # ------------------------------------------------------------------ 复制/移动
    def copy_to_other(self, move: bool):
        src = self.active
        dst = self.other_pane()
        sel = src.selected()
        if not sel:
            return
        if not dst.cur:
            return
        src_pkg = self._pkg_for(src.cur)
        dst_pkg = self._pkg_for(dst.cur)
        dst_dir = dst.cur

        def work():
            existing = {getattr(x, "name", None) for x in dst.entries}
            for e in sel:
                target = dst_dir.rstrip("/") + "/" + e["name"]
                if src.cur.rstrip("/") == dst_dir.rstrip("/"):
                    raise AdbError("源目录与目标目录相同，无法复制")
                if e["name"] in existing:
                    self.adb.delete(self.serial, dst_pkg, target, True)
                # 全程在手机内部完成（tar 管道），不经过电脑
                self.adb.copy_device(self.serial, src_pkg, e["abs"], dst_pkg, target, move)
            return len(sel)

        self.run_task(work, lambda n: (self.load_pane(src, src.cur), self.load_pane(dst, dst.cur),
                                       self.statusBar().showMessage("%s %d 项到另一侧" % ("已移动" if move else "已复制", n))))

    # ------------------------------------------------------------------ tar
    def export_tar(self):
        pane = self.active
        if not pane.cur:
            return
        tag = os.path.basename(pane.cur.rstrip("/")) or "root"
        local, _ = QFileDialog.getSaveFileName(self, "导出为 tar",
                                               os.path.join(default_save_dir(), "%s.tar" % tag), "tar (*.tar)")
        if not local:
            return
        abs_dir = pane.cur
        pkg = self._pkg_for(abs_dir)

        def work():
            self.adb.export_tar(self.serial, pkg, abs_dir, local)
            return local

        self.run_task(work, lambda p: QMessageBox.information(self, "完成", "已导出到:\n%s" % p))

    # ------------------------------------------------------------------ 书签 / 最近
    def add_bookmark(self):
        path = self.active.cur
        if not path:
            return
        if path not in self.bookmarks:
            self.bookmarks.append(path)
            self._refresh_bookmark_view()
            self._save_state()

    def remove_bookmark(self):
        row = self.bm_list.currentRow()
        if row < 0:
            return
        del self.bookmarks[row]
        self._refresh_bookmark_view()
        self._save_state()

    def _refresh_bookmark_view(self):
        self.bm_list.clear()
        for p in self._norm_paths(self.bookmarks):
            it = QListWidgetItem(str(p))
            it.setData(ROLE_ABS, p)
            self.bm_list.addItem(it)

    def _on_bookmark_activated(self, item):
        p = item.data(ROLE_ABS)
        if p:
            self.navigate(self.active, p)

    def add_recent(self, path: str):
        self.recent = [r for r in self.recent if r != path]
        self.recent.insert(0, path)
        self.recent = self.recent[:30]
        self._refresh_recent_view()
        self._save_state()

    def _refresh_recent_view(self):
        self.recent_list.clear()
        for p in self._norm_paths(self.recent):
            it = QListWidgetItem(str(p))
            it.setData(ROLE_ABS, p)
            self.recent_list.addItem(it)

    def _on_recent_activated(self, item):
        p = item.data(ROLE_ABS)
        if p:
            self.navigate(self.active, p)

    # ------------------------------------------------------------------ 关闭
    def closeEvent(self, event):
        self._save_state()
        super().closeEvent(event)


def main():
    app = QApplication(sys.argv)
    win = MainWindow()
    win.show()
    sys.exit(app.exec())


if __name__ == "__main__":
    try:
        main()
    except Exception:  # noqa: BLE001
        traceback.print_exc()
