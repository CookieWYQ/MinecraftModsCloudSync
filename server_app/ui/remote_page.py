# -*- coding: utf-8 -*-
"""服务端 - 更新服务端页（C2S）：把服主制作的新客户端内容同步到服务端文件仓库。

流程：
1. 启动程序与每次上传后，自动读取服务端目录树（server_root）创建快照（本地保存，作为对比基线）；
2. 自动对比本地新客户端 vs 快照，展示「客户端有而服务端没有/不一致」的差异；
3. 差异树支持：排除规则（logs/cache 等）、同步范围（只扫挑出来的文件夹/文件）、搜索、排序（名称/大小/类型/时间）、右键复制与设置发送目标；
4. 发送目标：双端（只存服务端一份，客户端从服务端目录下载）/ 服务端 / 客户端 / 跳过；
   标注为「客户端模组」的文件默认只发客户端；同一文件绝不两边各存一份（重复副本会被列出清理）；
5. 人工追加需要上传的文件（从本地浏览 / 双击远程文件树）；
6. 发送：按目标执行 增加/替换/删除，完成后自动重建快照。
"""
import json
import os
import tempfile
from datetime import datetime

from PySide6.QtCore import QUrl, Qt
from PySide6.QtGui import QBrush, QColor, QDesktopServices
from PySide6.QtWidgets import (
    QAbstractItemView,
    QApplication,
    QCheckBox,
    QComboBox,
    QDialog,
    QFileDialog,
    QGroupBox,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QListWidget,
    QMenu,
    QPushButton,
    QTreeWidgetItem,
    QVBoxLayout,
    QWidget,
)

from app_common import mod_online, winutil
from app_common.auto_sync import sync_policy_server_files
from app_common.client_sources import update as update_client_sources
from app_common.file_hash import hash_file_cached, hash_remote_parallel
from app_common.history import HistoryStore
from app_common.logger import get_logger
from app_common.mcmod_link import add_mcmod_menu_actions, mod_display_name
from app_common.mod_links import add_store_pages_menu
from app_common.mod_env import (
    SIDE_UNKNOWN,
    enrich_online,
    env_target,
    jar_environment,
    side_label,
    side_summary,
)
from app_common.mod_identity import (
    is_junk_filename,
    jar_identifiers,
    mod_key,
)
from app_common.mod_version import (
    VER_AHEAD,
    VER_LATEST,
    VER_OUTDATED,
    VER_UNKNOWN,
    check_versions,
    jar_meta,
    status_text,
    tooltip_text,
)
from app_common.sftp import SFTPManager
from app_common.snapshot import (
    load_snapshot,
    update_snapshot,
    update_snapshot_scoped,
)
from app_common.tasks import TodoManifest
from app_common.worker import Worker, fmt_progress

from .remote_tree import RemoteTreeWidget, SelectTreeWidget, fmt_size

log = get_logger("server.remote_page")

# 变更状态文案：统一用「新增 / 修改 / 删除」表达，让用户一眼看出这次增删改了哪些文件。
# 与「发布待办（S2C）」页及客户端的标注保持一致。
STATUS_LABELS = {"new": "新增（上传）", "update": "修改（覆盖上传）",
                 "server": "服务端独有（可删除）",
                 "obsolete": "删除（旧版残留）", "junk": "删除（临时/备份）",
                 "same": "已一致", "rename": "改名（上传）",
                 "dup": "重复副本（清理）",
                 "dup_conflict": "重复副本（内容不同）"}
STATUS_COLORS = {"new": "#2e9e5b", "update": "#e08c3a", "rename": "#1e88e5",
                 "server": "#888888", "obsolete": "#e53935", "junk": "#e53935",
                 "dup": "#c07a1f", "dup_conflict": "#e53935"}
STATUS_TIPS = {
    "new": "本地有、服务器没有：上传后服务器新增该文件",
    "update": "两边都有但内容不同：上传后覆盖服务器上的旧内容",
    "rename": "内容相同、路径变了：按改名上传（并删除旧路径）",
    "server": "只有服务器上有：默认不处理，可勾选删除",
    "obsolete": "同一模组的旧版本：勾选后从服务器删除",
    "junk": "临时/备份文件：勾选后清理",
    "same": "两边内容一致，无需处理",
    "dup": "同一个文件在服务端 mods 与客户端仓库各存一份：勾选后删掉多余的那份，"
           "只保留一份（双端文件留服务端那份，客户端从服务端下载）",
    "dup_conflict": "重复副本的内容不一致（大小或哈希不同）：默认不勾选，请先人工核对"
                    "哪份才是最新的，避免误删",
}

# 「最新版本」列的状态配色：有新版本最需要引起注意，未查到保持灰色不喧宾夺主
_VERSION_COLORS = {
    VER_LATEST: "#4caf50",
    VER_OUTDATED: "#e08c3a",
    VER_AHEAD: "#5b9bd5",
    VER_UNKNOWN: "#888888",
}
TARGET_LABELS = {"both": "双端", "client": "客户端", "server": "服务端", "skip": "跳过"}

# 运行环境判定出来的发送目标 → 提示里的说明文字（unknown / none 也要讲清楚）
_TARGET_ENV_LABELS = {
    "both": "双端（只存服务端 mods 一份，客户端从服务端下载）",
    "client": "仅客户端（只发 client_files/mods）",
    "server": "仅服务端（只发服务端 mods）",
    "none": "两侧都不必装（不发送）",
    "unknown": "未判定（不确定，请自行确认）",
}
# 默认排除的顶层文件夹（非分发内容，可在「规则…」中修改）
DEFAULT_EXCLUDE = {"logs", "cache", "crash-reports", "backups"}


def _overlap_prefix(child: str, base: str) -> str | None:
    """child 相对 base 的子路径前缀（POSIX）；不在其下或相同返回 None。"""
    base = base.rstrip("/") or "/"
    child = child.rstrip("/")
    if child == base:
        return None
    if base == "/":
        return child.lstrip("/") or None
    if child.startswith(base + "/"):
        return child[len(base) + 1:]
    return None


def _norm_scope(entries) -> list[str]:
    """规范化同步范围：去空、去重、丢掉被父目录覆盖的子项（「mods」已含「mods/foo.jar」）。"""
    out: list[str] = []
    for e in sorted({str(x).strip("/") for x in entries if str(x).strip("/")}):
        if any(e == p or e.startswith(p + "/") for p in out):
            continue
        out.append(e)
    return out


class SyncScopeDialog(QDialog):
    """同步范围管理：查看/移除已挑的路径，或一键恢复全量同步。

    条目在「更新服务端」列表里右键添加（文件夹、文件都行），这里只做查看与调整，
    确定后由页面保存并只按新范围重新扫描。
    """

    def __init__(self, scope: list[str], parent=None):
        super().__init__(parent)
        self.setWindowTitle("同步范围（只扫描这些内容）")
        self.resize(620, 420)
        self._scope = _norm_scope(scope)
        lay = QVBoxLayout(self)
        lay.setContentsMargins(12, 12, 12, 12)
        lay.setSpacing(8)

        hint = QLabel(
            "范围为空 = 全量同步（整个客户端目录 ↔ 服务器仓库）。\n"
            "· 不设范围时会全量扫描，慢；只挑需要的会快很多。\n"
            "· 文件夹条目：其下所有文件（含子目录）都同步，改名 / 旧版残留也只有在文件夹条目下才会被检测。\n"
            "· 文件条目：只比对这一个文件。\n"
            "· 范围外的一切都不读取、不哈希、不参与对比，发送时也不会动它们。"
        )
        hint.setObjectName("muted")
        hint.setWordWrap(True)
        lay.addWidget(hint)

        self.lst = QListWidget()
        self.lst.addItems(self._scope)
        self.lst.setSelectionMode(QAbstractItemView.ExtendedSelection)
        lay.addWidget(self.lst, 1)

        row = QHBoxLayout()
        btn_remove = QPushButton("移除选中")
        btn_clear = QPushButton("恢复全量（清空范围）")
        btn_ok = QPushButton("确定")
        btn_ok.setObjectName("primary")
        btn_remove.clicked.connect(self._remove_selected)
        btn_clear.clicked.connect(self._clear)
        btn_ok.clicked.connect(self.accept)
        row.addWidget(btn_remove)
        row.addWidget(btn_clear)
        row.addStretch(1)
        row.addWidget(btn_ok)
        lay.addLayout(row)

    def _remove_selected(self):
        for item in self.lst.selectedItems():
            self.lst.takeItem(self.lst.row(item))

    def _clear(self):
        self.lst.clear()

    def scope(self) -> list[str]:
        """当前列表里的条目（已规范化）。列表为空 = 恢复全量。"""
        return _norm_scope([self.lst.item(i).text() for i in range(self.lst.count())])


class RemoteBrowserDialog(QDialog):
    """服务端文件仓库浏览子窗口：目录树展示服务器文件，可切换浏览根目录/服务器根，双击文件加入审核列表。"""

    def __init__(self, config, parent=None):
        super().__init__(parent)
        self.setWindowTitle("服务端文件仓库浏览（目录树）")
        self.resize(800, 580)
        self._selected_rel = ""
        lay = QVBoxLayout(self)
        lay.setContentsMargins(10, 10, 10, 10)

        root_bar = QHBoxLayout()
        root_bar.addWidget(QLabel("浏览位置："))
        self.cb_root = QComboBox()
        server_root = config.server_root
        files_dir = config.files_dir
        self.cb_root.addItem(f"服务端文件仓库（{server_root}）", server_root)
        self.cb_root.addItem(f"客户端文件目录（{files_dir}）", files_dir)
        if server_root != "/":
            self.cb_root.addItem("服务器根目录（/）", "/")
        self.cb_root.currentIndexChanged.connect(self._on_root_changed)
        root_bar.addWidget(self.cb_root, 1)
        lay.addLayout(root_bar)

        self.tree_widget = RemoteTreeWidget(config)
        self.tree_widget.file_activated.connect(self._on_activated)
        lay.addWidget(self.tree_widget, 1)
        btn_row = QHBoxLayout()
        hint = QLabel("双击文件：本地新客户端中有对应文件时，将加入审核列表（新增/更新）。")
        hint.setObjectName("muted")
        hint.setWordWrap(True)
        btn_row.addWidget(hint, 1)
        btn_close = QPushButton("关闭")
        btn_close.clicked.connect(self.accept)
        btn_row.addWidget(btn_close)
        lay.addLayout(btn_row)

        # 初始加载服务端文件仓库根目录
        self.tree_widget.reload(server_root, f"服务端文件仓库（{server_root}）")

    def _on_root_changed(self, _index: int):
        remote_dir = self.cb_root.currentData()
        if remote_dir == "/":
            label = "服务器根目录（/）"
        elif remote_dir == self.config.files_dir:
            label = f"客户端文件目录（{remote_dir}）"
        else:
            label = f"服务端文件仓库（{remote_dir}）"
        self.tree_widget.reload(remote_dir, label)

    def _on_activated(self, rel: str):
        self._selected_rel = rel
        self.accept()

    def selected_rel(self) -> str:
        return self._selected_rel


class RemoteFilePage(QWidget):
    def __init__(self, config, status_cb=None, parent=None):
        super().__init__(parent)
        self.config = config
        self.status_cb = status_cb
        self._worker = None
        self._snapshot_busy = False
        self._rows: list[dict] = []  # {rel, status, size, remote_size, mtime, target, manual, checked}
        self._server_dirs: set[str] = set()  # 服务端文件仓库根目录下实际存在的顶层目录（小写）
        self._server_dirs_ok = False  # 上面的集合是否成功读到（区分「读到但为空」与「没读到」）
        self._excludes = set(DEFAULT_EXCLUDE)
        self._client_keywords: list[str] = []
        self._overrides: dict[str, str] = {}  # 手动标注（持久化）：rel/文件夹前缀 → target
        self._auto_targets: dict[str, str] = {}  # 发送前环境检测自动纠正（持久化，可被覆盖）
        self._scope: list[str] = []           # 同步范围（持久化）：只扫这些文件夹/文件，空=全量
        self._env_results: dict[str, str] = {}   # 本次「分析模组环境」结果：文件名 → 发送目标
        self._env_sources: dict[str, str] = {}   # 文件名 → 判断来源说明
        self._env_summaries: dict[str, str] = {}  # 文件名 → 两侧状态摘要（客户端/服务端各自的要求）
        self._version_results: dict[str, dict] = {}  # 文件名 → 版本检查结果（本地是否为旧版）
        self._online_results: dict[str, dict] = {}  # rel → 联网核对结果（Modrinth / CurseForge）
        self._online_busy = False
        self._build()
        self._load_config()

    def showEvent(self, event):
        """回到本页时同步其它页面（文件管理）刚改过的手动标注，并按新标注重新检测。

        「文件管理（手动）」页的「差异审核：跳过」写入的就是本页的 target_overrides；
        不重新检测的话旧行还会留在列表里，看起来像没生效。
        """
        super().showEvent(event)
        try:
            overrides = dict(self.config.target_overrides)
            auto_targets = dict(self.config.auto_targets)
        except Exception:
            return
        if overrides == self._overrides and auto_targets == self._auto_targets:
            return
        self._overrides = overrides
        self._auto_targets = auto_targets
        self.lbl_status.setText("手动标注已更新，正在按新标记重新检测差异…")
        self._auto_detect()

    def _build(self):
        layout = QVBoxLayout(self)
        layout.setContentsMargins(16, 16, 16, 16)
        layout.setSpacing(10)

        # ---- 远程信息 + 快照时间 ----
        info_row = QHBoxLayout()
        self.lbl_remote = QLabel("")
        self.lbl_remote.setObjectName("muted")
        info_row.addWidget(self.lbl_remote, 1)
        self.lbl_snapshot = QLabel("")
        self.lbl_snapshot.setObjectName("muted")
        info_row.addWidget(self.lbl_snapshot)
        layout.addLayout(info_row)

        btn_row = QHBoxLayout()
        self.btn_scan = QPushButton("刷新（重新检测差异）")
        self.btn_scan.setObjectName("primary")
        self.btn_scan.setToolTip("手动刷新：重新读取服务端与本地目录，覆盖更新快照并重新对比差异\n"
                                 "（程序启动与每次发送后会自动检测，此处为手动触发）")
        self.btn_add_local = QPushButton("从本地添加文件…")
        self.btn_remove = QPushButton("移除选中")
        self.btn_browse_remote = QPushButton("浏览服务端文件仓库…")
        self.btn_analyze = QPushButton("分析模组环境…")
        self.btn_analyze.setToolTip("分析差异审核列表中本地 mods 下的各模组：\n"
                                    "· 运行环境（客户端需装 / 可选 / 无需，两侧各自独立；"
                                    "依据 jar 元数据与 MC 百科标注）\n"
                                    "· 最新版本（到 Modrinth / CurseForge 查最新版，"
                                    "标出「已是最新 / 有新版本」，避免更新时删错模组；\n"
                                    "  可在「服务器设置」页关闭联网版本检查）\n"
                                    "结果显示在「分析结果」「最新版本」列，"
                                    "确认后点「全部应用」生效（版本检查只作提示，不影响发送目标）")
        self.btn_tidy_mods = QPushButton("服务端模组归类…")
        self.btn_tidy_mods.setToolTip(
            "体检服务端 mods 目录：列出该目录下所有 .jar 模组，逐个分析运行环境\n"
            "（jar 元数据 + MC 百科标注；与本地同名模组先按「大小 + 哈希」确认内容是否一致，\n"
            "一致才用本地文件分析，否则从服务端下载到临时目录分析）\n"
            "确认后把判定为「仅客户端」的模组搬到客户端文件目录的 mods 下，\n"
            "并自动标注为「客户端」，避免下次发送又把它传回服务端 mods")
        self.btn_online = QPushButton("联网核对…")
        self.btn_online.setToolTip(
            "用 Modrinth / CurseForge 的项目文件列表核对「旧版残留」：\n"
            "· 服务端文件名精确出现在某模组项目的文件列表里 → 确认它属于该模组；\n"
            "· 按发布时间/版本号判断服务端那份是旧版还是**比本地更新**"
            "（服端更新会自动取消勾选，避免删了导致玩家降级）；\n"
            "· 还能发现文件名归一化漏掉的旧版（渠道文件列表里有、本地已有同一项目）。\n"
            "离线/查不到时只显示「未收录」，不会影响原本的勾选；"
            "结果缓存 7 天，第二次核对很快。")
        self.btn_apply_env = QPushButton("全部应用")
        self.btn_apply_env.setObjectName("primary")
        self.btn_apply_env.setToolTip("把本次分析结果写入标注（已手动标注的不覆盖）；\n"
                                      "「分析结果」列保留显示，便于区分「真双端」与「未检测到」")
        self.btn_apply_env.hide()
        self.btn_cancel_env = QPushButton("取消")
        self.btn_cancel_env.hide()
        self.cb_show_server = QCheckBox("显示服务端独有文件（可勾选删除）")
        self.cb_show_server.setToolTip("服务端有而本地没有的文件；勾选后发送时将从服务端删除")
        self.btn_history = QPushButton("历史版本…")
        self.btn_history.setToolTip(
            "查看 / 还原「更新服务端」删除或替换过的旧文件。\n"
            "可在对话框里开启「删除前备份」，并设置每条路径保留几个版本、"
            "历史目录最多占多少 MB。\n"
            "历史文件保存在服务器客户端文件目录下的 .mc-sync-history"
            "（隐藏目录，不参与同步与发布）。")
        self.btn_scope = QPushButton("同步范围…")
        btn_row.addWidget(self.btn_scan)
        btn_row.addWidget(self.btn_add_local)
        btn_row.addWidget(self.btn_remove)
        btn_row.addWidget(self.btn_browse_remote)
        btn_row.addWidget(self.btn_analyze)
        btn_row.addWidget(self.btn_online)
        btn_row.addWidget(self.btn_tidy_mods)
        btn_row.addWidget(self.btn_apply_env)
        btn_row.addWidget(self.btn_cancel_env)
        btn_row.addStretch(1)
        layout.addLayout(btn_row)

        # 第二行：同步范围 / 历史版本 / 显示服务端独有
        # （按钮较多，窄窗口下挤在一行会把右侧复选框截断，单独一行更稳）
        sub_row = QHBoxLayout()
        sub_row.addWidget(self.cb_show_server)
        sub_row.addStretch(1)
        sub_row.addWidget(self.btn_scope)
        sub_row.addWidget(self.btn_history)
        layout.addLayout(sub_row)

        # ---- 差异审核树 ----
        review_box = QGroupBox("差异审核（勾选发送；右键可复制 / 标注为双端、客户端或服务端）")
        rv = QVBoxLayout(review_box)
        rv.setSpacing(6)

        toolbar = QHBoxLayout()
        self.ed_search = QLineEdit()
        self.ed_search.setPlaceholderText("搜索名称（支持 * 通配）")
        self.ed_search.setClearButtonEnabled(True)
        toolbar.addWidget(self.ed_search, 1)
        toolbar.addWidget(QLabel("排序："))
        self.cb_sort = QComboBox()
        self.cb_sort.addItem("按名称", "name")
        self.cb_sort.addItem("按大小", "size")
        self.cb_sort.addItem("按类型", "type")
        self.cb_sort.addItem("按时间", "time")
        toolbar.addWidget(self.cb_sort)
        self.btn_sort_dir = QPushButton("↓ 正序")
        self.btn_sort_dir.setCheckable(True)
        self.btn_sort_dir.setToolTip("切换正序 / 倒序")
        toolbar.addWidget(self.btn_sort_dir)
        toolbar.addStretch(1)
        rv.addLayout(toolbar)

        self.review_tree = SelectTreeWidget()
        self.review_tree.setColumnCount(9)
        self.review_tree.setHeaderLabels(
            ["文件 / 文件夹", "状态", "目标", "大小", "类型", "时间", "分析结果",
             "最新版本", "联网核对"])
        self.review_tree.setRootIsDecorated(True)  # 保留展开三角标注
        self.review_tree.setSelectionMode(QAbstractItemView.ExtendedSelection)
        self.review_tree.setContextMenuPolicy(Qt.CustomContextMenu)
        self.review_tree.customContextMenuRequested.connect(self._on_review_menu)
        rh = self.review_tree.header()
        rh.setSectionsMovable(True)
        rh.setSectionResizeMode(0, QHeaderView.Stretch)
        for col in (1, 2, 3, 4, 5, 6, 7, 8):
            rh.setSectionResizeMode(col, QHeaderView.ResizeToContents)
        self.review_tree.setMinimumHeight(260)
        self.review_tree.itemChanged.connect(self._on_item_changed)
        rv.addWidget(self.review_tree, 1)
        layout.addWidget(review_box, 1)

        # ---- 差异统计提示（独立一行，避免与目录树区域重叠） ----
        summary_row = QHBoxLayout()
        self.lbl_summary = QLabel("")
        self.lbl_summary.setObjectName("muted")
        self.lbl_summary.setWordWrap(True)
        summary_row.addWidget(self.lbl_summary, 1)
        layout.addLayout(summary_row)

        # ---- 发送 ----
        send_row = QHBoxLayout()
        self.lbl_status = QLabel("")
        self.lbl_status.setObjectName("muted")
        send_row.addWidget(self.lbl_status, 1)
        self.btn_send = QPushButton("发送到服务器（上传/删除）")
        self.btn_send.setObjectName("primary")
        send_row.addWidget(self.btn_send)
        layout.addLayout(send_row)

        self.btn_scan.clicked.connect(self._auto_detect)
        self.btn_add_local.clicked.connect(self._add_local_files)
        self.btn_remove.clicked.connect(self._remove_rows)
        self.btn_browse_remote.clicked.connect(self._browse_remote)
        self.btn_analyze.clicked.connect(self._analyze_mods)
        self.btn_online.clicked.connect(self._online_verify)
        self.btn_tidy_mods.clicked.connect(self._tidy_server_mods)
        self.btn_scope.clicked.connect(self._open_scope_dialog)
        self.btn_history.clicked.connect(self._open_history)
        self.btn_apply_env.clicked.connect(self._apply_env_results)
        self.btn_cancel_env.clicked.connect(self._cancel_env_results)
        self.btn_send.clicked.connect(self._send)
        self.cb_show_server.toggled.connect(lambda _: self._refresh_tree())
        self.ed_search.textChanged.connect(lambda _: self._apply_filter())
        self.cb_sort.currentIndexChanged.connect(lambda _: self._re_sort())
        self.btn_sort_dir.toggled.connect(lambda _: self._re_sort())

    # ---------- 配置加载 ----------
    def _load_config(self):
        self._excludes = set(self.config.exclude_names) or set(DEFAULT_EXCLUDE)
        # 过滤空白关键词：空串会让 `"" in fname` 恒真，把所有模组都判成「仅客户端」
        self._client_keywords = [k.strip().lower() for k in self.config.client_mods if k.strip()]
        self._overrides = dict(self.config.target_overrides)
        self._auto_targets = dict(self.config.auto_targets)
        self._scope = list(self.config.sync_scope)
        self._update_scope_button()
        host = self.config.host()
        if host:
            self.lbl_remote.setText(
                f"服务端文件仓库：{self.config.server_root}"
                f"｜客户端文件：{self.config.files_dir}"
                f"（{host}:{self.config.port()}）")
        else:
            self.lbl_remote.setText("服务端文件仓库：未配置 SFTP（请先在「SFTP 设置」页填写）。")
        snap = load_snapshot(self.config.current_id())
        self.lbl_snapshot.setText(
            f"服务端快照：{snap.get('saved_at') or '无（尚未创建）'}"
            f"（{len(snap.get('files', {}))} 个文件）")
        # 启动/切换服务器时自动创建快照并对比差异
        self._auto_detect()

    def reload(self):
        """切换服务器后刷新界面。"""
        self._rows.clear()
        self._server_dirs = set()  # 换了服务器：等自动检测重新读取
        self._server_dirs_ok = False
        self._env_results.clear()  # 分析结果针对当前审核列表，切换后作废
        self._env_sources.clear()
        self._env_summaries.clear()
        self._version_results.clear()
        self._online_results.clear()
        self.btn_apply_env.hide()
        self.btn_cancel_env.hide()
        self.btn_analyze.show()
        self._refresh_tree()
        self._load_config()

    # ---------- 快照 + 差异检测 ----------
    def _auto_target_of(self, rel: str) -> str:
        """默认发送目标：不猜类别，按服务端文件仓库的**实际目录结构**判定。

        - mods 下的 .jar：命中「客户端模组」关键词 → 仅客户端，否则双端
          （客户端/服务端模组靠发送前的环境分析进一步纠正）；
        - 其它文件：顶层目录在服务端文件仓库里**实际存在** → 双端
          （服务端在用这个目录，例如 resourcepacks、config）；
          服务端**确实没有**这个目录 → 仅客户端，不要在服务端凭空建目录；
        - 根目录下的散文件、以及目录列表**读取失败**时 → 双端（后者会在状态栏告警）。
        """
        fname = rel.rsplit("/", 1)[-1].lower()
        if "/" not in rel:
            return "both"
        top = rel.split("/", 1)[0].lower()
        if top == "mods" and fname.endswith(".jar"):
            return "client" if any(k in fname for k in self._client_keywords) else "both"
        if not self._server_dirs_ok:
            return "both"  # 没读到目录列表（连接失败等）：保守按双端，并在状态栏告警
        return "both" if top in self._server_dirs else "client"

    def _in_scope(self, rel: str) -> bool:
        """rel 是否在同步范围内（范围为空 = 全量，全部命中）。

        文件夹条目命中其下所有文件（含子目录），文件条目只命中自身。
        """
        if not self._scope:
            return True
        rel = str(rel).strip("/")
        return any(rel == k or rel.startswith(k + "/") for k in self._scope)

    def _scope_text(self) -> str:
        """同步范围的一句话描述（底部统计栏用）。"""
        if not self._scope:
            return "同步范围：全量（整个客户端目录 ↔ 服务器仓库）"
        shown = "、".join(self._scope[:3]) + ("…" if len(self._scope) > 3 else "")
        return (f"同步范围：{len(self._scope)} 项（{shown}）"
                "——范围外不扫描、不对比、不发送")

    def _update_scope_button(self):
        """同步范围按钮文字/提示跟随当前范围（空=全量）。"""
        n = len(self._scope)
        self.btn_scope.setText("同步范围…" if not n else f"同步范围（{n}）…")
        self.btn_scope.setToolTip(
            "只扫描、只对比挑出来的文件夹/文件（范围外不读取、不哈希、不出现在列表）。\n"
            "· 在下方列表里右键文件夹或文件 →「只同步此项 / 加入同步范围」\n"
            "· 范围为空 = 全量同步（整个客户端目录 ↔ 服务器仓库）\n"
            "点此按钮可查看、移除条目或恢复全量。")

    def _override_target_of(self, rel: str) -> str | None:
        """手动标注的目标：文件精确匹配优先，其次文件夹前缀（最长优先）。"""
        if rel in self._overrides:
            return self._overrides[rel]
        best: str | None = None
        for key, target in self._overrides.items():
            if key and rel.startswith(key.rstrip("/") + "/"):
                if best is None or len(key) > len(best):
                    best = key
        return self._overrides[best] if best else None

    def _auto_record_of(self, rel: str) -> str | None:
        """发送前环境检测自动纠正的目标：文件精确匹配优先，其次文件夹前缀（最长优先）。"""
        if rel in self._auto_targets:
            return self._auto_targets[rel]
        best: str | None = None
        for key in self._auto_targets:
            if key and rel.startswith(key.rstrip("/") + "/"):
                if best is None or len(key) > len(best):
                    best = key
        return self._auto_targets[best] if best else None

    def _effective_target(self, rel: str) -> tuple[str, bool]:
        """实际发送目标与是否手动标注：(target, manual)。

        优先级：手动标注 > 发送前环境检测的自动纠正 > 自动判定。
        「分析模组环境」的结果只显示在「分析结果」列，点「全部应用」后才写入手动标注。
        """
        ov = self._override_target_of(rel)
        if ov:
            return ov, True
        au = self._auto_record_of(rel)
        if au:
            return au, False
        return self._auto_target_of(rel), False

    def _is_skipped(self, rel: str) -> bool:
        """该路径是否被标注为「跳过」（忽略）。

        被跳过的目录/文件在扫描阶段就排除：本地不读、不算哈希；
        服务端不递归该目录、不列入对比。等同于旧版「忽略」语义。
        """
        return self._override_target_of(rel) == "skip"

    def _auto_detect(self):
        """创建服务端快照并自动对比本地差异（加载时/上传后/手动触发）。"""
        if self._snapshot_busy:
            return
        if not self.config.host():
            self.lbl_status.setText("未配置 SFTP（请先在「SFTP 设置」页填写）。")
            return
        root = self.config.local_mc_dir
        if not root or not os.path.isdir(root):
            self.lbl_status.setText("未选择本地新客户端根目录，暂不检测差异。")
            return
        self._snapshot_busy = True
        self.btn_scan.setEnabled(False)
        self.btn_add_local.setEnabled(False)
        self.lbl_status.setText("正在读取服务端目录树并创建快照…")
        worker = Worker(self._snapshot_scan_worker)
        worker.progress.connect(self._on_scan_progress)
        worker.done.connect(self._on_snapshot_scan_done)
        self._worker = worker
        worker.start()

    def _snapshot_scan_worker(self, progress_cb=None) -> str:
        """读取服务端文件仓库 + 客户端文件目录 → 计算需要确认的远程哈希 → 更新快照 → 对比本地差异。

        快照统一以「相对服务端文件仓库根目录」的键保存：
        - 服务端文件 → 相对 server_root 的路径（files_dir 位于其下时自动剔除，避免重复）
        - 客户端文件 → files_dir 的内容统一以 client_files/ 前缀并入
        （files_dir 可以是服务器上任意绝对位置，不再要求位于 server_root 之下）

        设了同步范围时只读范围里的路径：本地只走这些文件夹/文件，服务端也只列
        对应的那几个位置，范围外的一律不读、不哈希、不对比（挑几个模组同步就不必全量扫描）。

        哈希一律在远程直接计算（SFTP check-file 快速哈希，不下载文件内容）：
        「本地与远程大小相同」的候选总是重新确认，防止服务端文件被替换
        但大小不变时漏检；「本地新增 ↔ 远程独有」的改名候选也一并计算用于匹配。
        """
        excludes = list(self._excludes) or list(DEFAULT_EXCLUDE)
        # 标注为「跳过」的顶层目录加入排除集合：服务端扫描时直接不递归进去
        skip_dirs = {k.split("/", 1)[0] for k, v in self._overrides.items()
                     if v == "skip" and k}
        excludes = list(set(excludes) | skip_dirs)
        server_root = self.config.server_root
        files_dir = self.config.files_dir
        local_root = self.config.local_mc_dir

        def on_scan_progress(dirs: int, entries: int):
            if progress_cb:
                progress_cb(dirs, 0,
                            f"正在读取服务端目录树…（已读 {dirs} 个目录 / {entries} 个条目）")

        local = self._collect_local(local_root)
        with SFTPManager(self.config.host(), self.config.port(),
                         self.config.username(), self.config.password()) as sftp:
            files: dict[str, dict] = {}
            if self._scope:
                # 只扫范围内：服务端仓库与客户端文件目录各自的对应位置
                for i, entry in enumerate(self._scope, 1):
                    if progress_cb:
                        progress_cb(i, len(self._scope), f"正在扫描同步范围：{entry}")
                    self._scan_remote_entry(sftp, files, entry)
            else:
                overlap = _overlap_prefix(files_dir, server_root)
                for rel, size in sftp.list_files_recursive_with_size(
                        server_root, excludes=excludes, skip_system=True,
                        max_workers=getattr(self.config, "scan_conns", 4),
                        progress_cb=on_scan_progress):
                    if overlap and (rel == overlap or rel.startswith(overlap + "/")):
                        continue  # 属于客户端文件目录，避免重复计入
                    files[rel] = {"size": size, "hash": None}
                for rel, size in sftp.list_files_recursive_with_size(
                        files_dir, excludes=excludes, skip_system=False,
                        max_workers=getattr(self.config, "scan_conns", 4),
                        progress_cb=on_scan_progress):
                    files[f"client_files/{rel}"] = {"size": size, "hash": None}
            # 记录服务端文件仓库根目录下**实际存在**的顶层目录（含空目录，
            # 用一次目录列举拿到），供默认发送目标判定：服务端没在用这个目录时，
            # 该类别默认只发客户端文件仓库，不在服务端凭空建目录。
            try:
                self._server_dirs = {
                    name.lower() for name, is_dir_, _s, _m
                    in sftp.list_entries(server_root) if is_dir_}
                self._server_dirs_ok = True
            except Exception as exc:
                log.warning("读取服务端根目录失败，默认目标暂按双端处理: %s", exc)
                self._server_dirs = set()
                self._server_dirs_ok = False
            if not self._scope:
                overlap = _overlap_prefix(files_dir, server_root)
                if overlap:
                    # 客户端文件目录若位于服务端仓库下，不算作「服务端在用的目录」
                    self._server_dirs.discard(overlap.split("/", 1)[0].lower())
            log.info("服务端根目录 %s 下存在的顶层目录：%s",
                     server_root, "、".join(sorted(self._server_dirs)) or "（无）")
            # 兜底：标注为「跳过」的文件（含单个文件、深层路径）从对比集合移除，
            # 不参与哈希计算与差异展示（excludes 只跳过目录，文件级 skip 靠这里兜底）。
            for k in list(files):
                rel = k[len("client_files/"):] if k.startswith("client_files/") else k
                if self._is_skipped(rel):
                    del files[k]
            # 大小相同一律重新远程计算哈希确认内容（快速哈希，不下载文件），
            # 不再从旧快照继承哈希，防止服务端文件被外部改动且大小不变时漏检。
            self._fill_remote_hashes(sftp, files, local, progress_cb)
        if self._scope:
            # 范围外的旧快照条目保留（发布待办会复用 client_files/ 的读数）
            snap = update_snapshot_scoped(self.config.current_id(), files, self._scope)
        else:
            snap = update_snapshot(self.config.current_id(), files)
        rows = self._diff_local(files, local)
        return json.dumps({"saved_at": snap.get("saved_at", ""),
                           "changed": snap.get("changed", False),
                           "aged": snap.get("aged", False),
                           "dirs_ok": self._server_dirs_ok,
                           "scope": list(self._scope),
                           "rows": rows, "repo_count": len(files)},
                          ensure_ascii=False)

    def _scan_remote_entry(self, sftp, files: dict, entry: str) -> None:
        """范围扫描：读一个范围条目在服务端仓库与客户端文件目录里的对应位置。

        文件夹条目递归列举其下所有文件；文件条目只取自身大小（不递归、不看同目录其它文件）。
        范围内标注为「跳过」的目录也一并排除。
        """
        excludes = list(self._excludes or [])
        skip_dirs = {k.split("/", 1)[0] for k, v in self._overrides.items()
                     if v == "skip" and k}
        excludes = list(set(excludes) | skip_dirs) or None
        for base, prefix in ((self.config.server_root, ""),
                             (self.config.files_dir, "client_files/")):
            remote = SFTPManager.join(base, entry)
            if sftp.is_dir(remote):
                for rel, size in sftp.list_files_recursive_with_size(
                        remote, excludes=excludes, skip_system=False,
                        max_workers=getattr(self.config, "scan_conns", 4)):
                    files[f"{prefix}{entry}/{rel}"] = {"size": size, "hash": None}
            elif sftp.exists(remote):
                files[f"{prefix}{entry}"] = {"size": sftp.file_size(remote), "hash": None}

    def _local_files(self, root: str):
        """按同步范围产出本地文件绝对路径（范围为空 = 整个客户端目录）。

        范围里的文件夹递归遍历（排除规则、隐藏项照旧跳过），文件只取自身；
        范围里的路径本地不存在时直接跳过（例如刚删掉的旧模组）。
        """
        excludes = self._excludes or set(DEFAULT_EXCLUDE)
        for entry in self._scope or [""]:
            full = os.path.join(root, *entry.split("/")) if entry else root
            if os.path.isfile(full):
                yield full
                continue
            for dirpath, dirnames, filenames in os.walk(full):
                dirnames[:] = [d for d in dirnames
                               if not d.startswith(".") and d.lower() not in excludes]
                for fn in filenames:
                    if fn.startswith("."):
                        continue
                    yield os.path.join(dirpath, fn)

    def _collect_local(self, root: str) -> dict:
        """收集本地新客户端文件：{rel: {"size", "mtime", "hash"}}（本地直接计算 MD5）。

        被标注为「跳过」的目录/文件直接排除，不读、不算哈希；
        临时/备份文件（.bak/.temp/.new/.old/.disabled.<时间戳>）也排除，
        它们本来就不该参与同步（服务端若已有，会作为「临时/备份」列出可清理）。
        """
        local: dict[str, dict] = {}
        for full in self._local_files(root):
            rel = os.path.relpath(full, root).replace("\\", "/")
            if self._is_skipped(rel):
                continue
            if is_junk_filename(rel.rsplit("/", 1)[-1]):
                continue
            try:
                info = {"size": os.path.getsize(full),
                        "mtime": os.path.getmtime(full),
                        "hash": hash_file_cached(full)}
            except OSError:
                continue
            local[rel] = info
        return local

    def _fill_remote_hashes(self, sftp, files: dict, local: dict,
                            progress_cb=None) -> int:
        """远程计算哈希并回填 files，返回计算数量（快速哈希优先，多线程并行）。

        只处理需要检测的文件：只对标注为 client / server / both 且大小相同的候选
        重新确认内容，防止服务端文件被替换但大小不变时漏检。
        （local 只含同步范围内的文件，范围外本来就不在这里。）
        """
        need: list[str] = []
        for rel, linfo in local.items():
            target, _ = self._effective_target(rel)
            for k in self._remote_keys_of(rel, target):
                meta = files.get(k)
                if (meta is not None and meta["size"] == linfo["size"]):
                    need.append(k)
        # 单份存储：历史遗留的重复副本（同一文件在两个位置各一份）要清理时，
        # 必须确认两份内容一致才安全删除多余的那份 → 顺手把「另一个位置」的
        # 同大小副本也纳入哈希计算（只针对确实存在双份的路径，开销很小）。
        for rel, linfo in local.items():
            target, _ = self._effective_target(rel)
            if target == "skip":
                continue
            expected = set(self._remote_keys_of(rel, target))
            for k in (rel, f"client_files/{rel}"):
                if k in expected or k in need:
                    continue
                meta = files.get(k)
                if meta is not None and meta["size"] == linfo["size"]:
                    need.append(k)
        new_rels = [r for r in local
                    if not any(k in files for k in
                               self._remote_keys_of(r, self._effective_target(r)[0]))]
        server_only_sizes: dict[int, list[str]] = {}
        for k, meta in files.items():
            if k in local:
                continue
            if k.startswith("client_files/"):
                if k[len("client_files/"):] in local:
                    continue
            if is_junk_filename(k.rsplit("/", 1)[-1]):
                continue  # 临时/备份文件不参与改名配对，不必算哈希
            server_only_sizes.setdefault(meta["size"], []).append(k)
        for y in new_rels:
            for k in server_only_sizes.get(local[y]["size"], []):
                if k not in need:
                    need.append(k)
        if not need:
            return 0

        def on_progress(done: int, total: int, key: str):
            if progress_cb:
                progress_cb(done, total, f"计算哈希 {key}")

        tasks = []
        for k in need:
            if k.startswith("client_files/"):
                root, rel = self.config.files_dir, k[len("client_files/"):]
            else:
                root, rel = self.config.server_root, k
            tasks.append((k, TodoManifest.remote_source_path(sftp, root, rel)))
        hashes = hash_remote_parallel(
            sftp, self.config.host(), self.config.port(),
            self.config.username(), self.config.password(),
            tasks, on_progress,
            workers=getattr(self.config, "scan_conns", 4))
        for k, h in hashes.items():
            files[k] = {**files[k], "hash": h}
        return len(hashes)

    def _on_scan_progress(self, current, total, message):
        """快照扫描进度：实时更新状态文本，避免看起来像卡死（目录树扫描无总进度）。"""
        self.lbl_status.setText(fmt_progress(current, total, message, "扫描进度"))

    def _remote_keys_of(self, rel: str, target: str) -> tuple[str, ...]:
        """文件在服务端快照中的**应有位置**（单份存储）：

        - ``client`` → 只在客户端文件仓库 ``client_files/rel``；
        - ``server`` / ``both`` → 只在服务端运行目录 ``rel``。

        「双端」不再两边各存一份：服务端必须加载它，所以放服务端目录；
        客户端改从服务端目录直接下载（待办清单里记录绝对路径）。
        另一个位置上的同名文件属于「重复副本」，由 ``_diff_local`` 单独列出来清理。
        """
        if target == "client":
            return (f"client_files/{rel}",)
        return (rel,)
    def _diff_status(self, rel: str, target: str, size: int, hash_val: str | None,
                     snapshot_files: dict) -> tuple[str | None, int]:
        """对比文件在快照中的状态：None=已同步 / new=需要上传 / update=需要更新。

        判定条件组合（大小 + 哈希双条件）：
        - 任一约定位置存在且大小一致，且（快照无哈希或哈希一致）→ 已同步；
        - 所有约定位置都不存在 → new；
        - 存在但大小不同，或大小相同但哈希不同 → update。
        返回 (状态, 远程大小)。
        """
        found = [(k, snapshot_files[k]) for k in self._remote_keys_of(rel, target)
                 if k in snapshot_files]
        if not found:
            return "new", 0
        remote_size = found[0][1]["size"]
        for _, meta in found:
            if meta["size"] != size:
                return "update", remote_size
            if meta.get("hash") and hash_val and meta["hash"] != hash_val:
                return "update", remote_size
        return None, remote_size

    def _diff_local(self, snapshot_files: dict, local: dict) -> list:
        """本地文件 vs 服务端快照对比：新增 / 更新 / 改名 / 旧版残留 / 仅服务器 / 重复副本。

        按目标类型找对应位置（单份存储）：客户端模组（client）对比 client_files/ 下，
        服务端/双端以服务端根目录为准；同一文件在两个位置各存一份的（历史遗留）
        单独列成「重复副本」清理，保证只留一份。
        本地新增文件与服务端独有文件内容相同（大小 + 哈希一致）→ 判定为「改名」。
        """
        rows = []
        for rel in sorted(local):
            info = local[rel]
            target, manual = self._effective_target(rel)
            if target == "skip":
                continue  # 手动标注为「跳过」的目录/文件：不对比、不显示（等同忽略）
            status, remote_size = self._diff_status(
                rel, target, info["size"], info.get("hash"), snapshot_files)
            if status is None:
                continue  # 目标位置均存在且内容一致 → 无需操作
            row = {"rel": rel, "status": status, "size": info["size"],
                   "remote_size": remote_size, "mtime": info["mtime"],
                   "target": target, "manual": manual}
            rows.append(row)

        # 改名配对：本地新增 Y ↔ 服务端独有 X（大小 + 哈希都相同 → 视为改名而非 新增+删除）
        matched = self._match_renames(snapshot_files, local)
        if matched:
            new_by_rel = {r["rel"]: r for r in rows if r["status"] == "new"}
            for y, x in matched.items():
                r = new_by_rel.get(y)
                if r is None:
                    continue
                r["status"] = "rename"
                r["old_rel"] = x
                r["remote_size"] = snapshot_files[x]["size"]

        # 旧版残留 / 临时备份：
        # - 本地 mods 下所有 jar（含 .disabled）归一化为「模组键」（mod_key），
        #   服务端 mods 与 client_files/mods 下同键、但本地没有的文件 → 旧版残留；
        # - 文件名带 .bak/.temp/.new/.old、或 .disabled.<时间戳> → 临时/备份文件，默认清理。
        # 只看文件名（服务端 jar 不下载）；mod_key 能把「版本号 + 加载器后缀 + 大小写/
        # 下划线/连字符」归一，解决 2.6.2b、copycats-3.0.9+mc… 这类旧版漏检。
        local_mod_keys: set[str] = set()
        for rel in local:
            if rel.split("/", 1)[0] != "mods":
                continue
            name = rel.rsplit("/", 1)[-1]
            low = name.lower()
            if is_junk_filename(name):
                continue
            if low.endswith(".jar") or low.endswith(".jar.disabled"):
                key = mod_key(name)
                if key:
                    local_mod_keys.add(key)
        flagged: set[str] = set()
        matched_old = set(matched.values())
        for rel in sorted(snapshot_files):
            if rel in matched_old:
                continue
            # 服务端仓库 mods/… 与客户端文件目录 client_files/mods/… 都要检测：
            # 「双端」旧版在 client_files 里还有一份副本，只删服务端那份会留下过期文件
            # （发布待办会把它当成客户端文件反复下发）；「仅客户端」旧版只存在于这里，
            # 不检测就永远清不掉。
            plain = rel[len("client_files/"):] if rel.startswith("client_files/") else rel
            if plain in local:
                continue  # 完全同名的文件在本地存在 → 已同步
            if plain.split("/", 1)[0] != "mods":
                continue
            name = plain.rsplit("/", 1)[-1]
            low = name.lower()
            if is_junk_filename(name):
                status = "junk"
            elif low.endswith(".jar") or low.endswith(".jar.disabled"):
                key = mod_key(name)
                status = "obsolete" if key and key in local_mod_keys else ""
            else:
                continue
            if not status:
                continue
            flagged.add(rel)
            rows.append({"rel": rel, "status": status, "size": 0,
                         "remote_size": snapshot_files[rel]["size"], "mtime": 0,
                         "target": ("client" if rel.startswith("client_files/")
                                    else "server"),
                         "manual": False})

        # 重复副本（历史遗留）：同一个模组文件在「服务端 mods」和「client_files/mods」
        # 里各存一份。单份存储的目标是每个文件只留一份：
        # - 目标为「客户端」→ 服务端那份是多余的（且会被服务端加载，风险更大）；
        # - 其余（服务端 / 双端）→ 客户端仓库那份多余，客户端改从服务端目录直接下载。
        # 已被旧版残留 / 改名 / 新增更新等行覆盖的路径不再单列（那些操作会各删一份）。
        handled = {r["rel"] for r in rows}
        dup_keys: set[str] = set()
        for key in sorted(snapshot_files):
            if not key.startswith("client_files/"):
                continue
            plain = key[len("client_files/"):]
            if plain not in snapshot_files or not plain.startswith("mods/"):
                continue
            name = plain.rsplit("/", 1)[-1].lower()
            if not (name.endswith(".jar") or name.endswith(".jar.disabled")):
                continue
            if plain in handled or key in handled:
                continue
            target, manual = self._effective_target(plain)
            if target == "skip" or self._is_skipped(plain):
                continue
            server_meta = snapshot_files[plain]
            client_meta = snapshot_files[key]
            side = "server" if target == "client" else "client"
            keep_meta = client_meta if side == "server" else server_meta
            drop_meta = server_meta if side == "server" else client_meta
            hash_known = bool(server_meta.get("hash") and client_meta.get("hash"))
            same_size = server_meta["size"] == client_meta["size"]
            same_hash = (not hash_known
                         or server_meta.get("hash") == client_meta.get("hash"))
            if same_size and same_hash:
                status = "dup"
                checked = True
            else:
                status = "dup_conflict"
                checked = False
            dup_keys.add(plain)
            dup_keys.add(key)
            rows.append({"rel": plain, "status": status,
                         "size": drop_meta["size"],
                         "remote_size": keep_meta["size"],
                         "mtime": 0, "target": target, "manual": manual,
                         "dup_side": side, "checked": checked})

        matched_x = set(matched.values())
        for rel in sorted(snapshot_files):
            if rel in local or rel in flagged or rel in matched_x:
                continue
            if rel in dup_keys:
                continue  # 重复副本已单独列行清理，不再列成「服务端独有」
            # client_files/ 下的文件对应本地同路径（去掉前缀），本地存在 → 已同步，不是服务端独有
            if rel.startswith("client_files/"):
                if rel[len("client_files/"):] in local:
                    continue
            # 保护服务端根目录下的顶层文件（start.sh、server.properties、eula.txt 等）：
            # 这些是服务端核心文件，绝不能被同步操作当作「服务端独有」删除。
            if "/" not in rel:
                continue
            if self._effective_target(rel)[0] == "skip":
                continue  # 标注为「跳过」的目录下的服务端独有文件也不显示
            row = {"rel": rel, "status": "server", "size": 0,
                   "remote_size": snapshot_files[rel]["size"], "mtime": 0,
                   "target": "both", "manual": False}
            rows.append(row)
        return rows

    def _match_renames(self, snapshot_files: dict, local: dict) -> dict:
        """匹配改名对：{本地新增 Y: 服务端独有 X}（大小 + 哈希都相同 → 判定为改名）。

        只匹配哈希已知的服务端文件（扫描时已按需下载计算）。
        """
        server_only: dict[tuple[int, str], list[str]] = {}
        for k, meta in snapshot_files.items():
            if k in local:
                continue
            if k.startswith("client_files/"):
                if k[len("client_files/"):] in local:
                    continue
            # 保护服务端根目录下的顶层文件：绝不能被当作改名的旧文件删除
            if "/" not in k:
                continue
            if is_junk_filename(k.rsplit("/", 1)[-1]):
                continue  # 临时/备份文件不参与改名配对，留给「临时/备份」清理
            if meta.get("hash"):
                server_only.setdefault((meta["size"], meta["hash"]), []).append(k)
        # 同名内容配对时优先服务端仓库那份：改名行显示「mods/旧名」更直观，
        # client_files 里的副本交给「旧版残留」检测删除。
        for v in server_only.values():
            v.sort(key=lambda k: (k.startswith("client_files/"), k))
        matched: dict[str, str] = {}
        used: set[str] = set()
        for y, info in sorted(local.items()):
            if any(k in snapshot_files for k in
                   self._remote_keys_of(y, self._effective_target(y)[0])):
                continue  # 远程已有对应位置，不是新增
            h = info.get("hash")
            if not h:
                continue
            for k in server_only.get((info["size"], h), []):
                if k not in used:
                    matched[y] = k
                    used.add(k)
                    break
        return matched

    def _on_snapshot_scan_done(self, ok: bool, msg: str):
        self._snapshot_busy = False
        self.btn_scan.setEnabled(True)
        self.btn_add_local.setEnabled(True)
        if not ok:
            self.lbl_status.setText("读取服务端快照失败 ✘")
            winutil.error(self, "读取失败", f"无法读取服务端目录树：\n{msg}")
            if self.status_cb:
                self.status_cb(False)
            return
        try:
            data = json.loads(msg or "{}")
        except Exception:
            data = {}
        saved_at = data.get("saved_at", "")
        rows = data.get("rows", [])
        repo_count = data.get("repo_count", 0)
        changed = data.get("changed", False)
        aged = data.get("aged", False)
        scope = data.get("scope") or []
        self.lbl_snapshot.setText(
            f"服务端快照：{saved_at or '—'}"
            f"（{'范围内' if scope else ''}{repo_count} 个文件）")
        self._rows = [dict(r, checked=r.get("checked", r["status"] != "server"))
                      for r in rows]
        self._refresh_tree()
        new_n = sum(1 for r in self._rows if r["status"] == "new")
        upd_n = sum(1 for r in self._rows if r["status"] == "update")
        rnm_n = sum(1 for r in self._rows if r["status"] == "rename")
        srv_n = sum(1 for r in self._rows if r["status"] == "server")
        obs_n = sum(1 for r in self._rows if r["status"] == "obsolete")
        junk_n = sum(1 for r in self._rows if r["status"] == "junk")
        if changed:
            snap_note = "快照已更新（服务端内容有变化）"
        elif aged:
            snap_note = "快照已自动刷新（距上次超过时限）"
        else:
            snap_note = "快照已刷新（内容未变化，仅更新时间）"
        if repo_count == 0 and not scope:
            self.lbl_status.setText(
                "警告：未读取到服务端文件仓库（server_root）的任何文件。\n"
                "扫描根目录时已自动跳过系统目录（usr、etc、proc、home 等）"
                "与「规则…」中的排除目录（logs、cache 等）。\n"
                "请检查「SFTP 设置」连接信息，或在本页「服务端版本根目录」处"
                "填写服务器文件实际所在根目录（默认 /）。")
        elif repo_count == 0:
            self.lbl_status.setText(
                "警告：同步范围里没有读到任何文件。\n"
                "请确认范围里的路径在本地与服务端确实存在（点「同步范围…」可移除或恢复全量）。")
        else:
            self.lbl_status.setText(
                f"对比完成：新增 {new_n}、更新 {upd_n}"
                f"{f'、改名 {rnm_n}' if rnm_n else ''}、"
                f"旧版残留 {obs_n}、临时/备份 {junk_n}、服务端独有 {srv_n} ✔"
                f"（{'范围内' if scope else '服务端仓库共'} {repo_count} 个文件，{snap_note}）"
                f"　｜　{self._scope_text()}")
        if obs_n and not self._online_busy:
            self.lbl_status.setText(
                self.lbl_status.text() + "　｜　可点「联网核对…」用 Modrinth / CurseForge "
                "文件列表确认旧版身份")
        if not data.get("dirs_ok", True):
            # 目录列表没读到 → 默认发送目标无法按目录结构判定，全部退化成「双端」
            self.lbl_status.setText(
                self.lbl_status.text() +
                "\n警告：未能读取服务端根目录的目录列表，默认发送目标暂时全部按「双端」，"
                "无法判断服务端在不在用某个目录。请检查连接后点「重新扫描」。")
            log.warning("未能读取服务端根目录的目录列表，默认发送目标已退化为「双端」")
        log.info("更新服务端对比完成: scope=%s new=%d update=%d rename=%d obsolete=%d server=%d repo=%d changed=%s aged=%s",
                 "、".join(scope) or "全量", new_n, upd_n, rnm_n, obs_n, srv_n,
                 repo_count, changed, aged)

    # ---------- 人工添加（本地浏览） ----------
    def _add_local_files(self):
        root = self.config.local_mc_dir
        if not root or not os.path.isdir(root):
            winutil.warn(self, "提示", "请先选择本地新客户端根目录。")
            return
        if not self.config.host():
            winutil.warn(self, "提示", "请先在「SFTP 设置」页填写服务器信息。")
            return
        paths, _ = QFileDialog.getOpenFileNames(self, "选择要上传到服务器的文件", root)
        if not paths:
            return
        existing = {r["rel"] for r in self._rows}
        rels = []
        for p in paths:
            try:
                rel = os.path.relpath(p, root).replace("\\", "/")
            except ValueError:
                continue
            if rel not in existing:
                rels.append(rel)
                existing.add(rel)
        if not rels:
            winutil.warn(self, "提示", "所选文件均已在审核列表中。")
            return
        self.btn_add_local.setEnabled(False)
        self.lbl_status.setText("正在核对服务器上的对应文件…")
        worker = Worker(self._stat_remote_worker, rels)
        worker.progress.connect(self._on_stat_progress)
        worker.done.connect(self._on_stat_done)
        self._worker = worker
        worker.start()

    def _on_stat_progress(self, current, total, message):
        self.lbl_status.setText(fmt_progress(current, total, message, "核对服务器文件"))

    def _stat_remote_worker(self, rels, progress_cb=None) -> str:
        """批量查询远程文件大小，返回 JSON [[rel, size], ...]（不存在为 -1）。

        按目标类型查对应位置：客户端模组查 client_files/ 下，其余查服务端根目录下。
        """
        with SFTPManager(self.config.host(), self.config.port(),
                         self.config.username(), self.config.password()) as sftp:
            server_root = self.config.server_root
            client_dir = self.config.files_dir
            out = []
            total = len(rels)
            for i, rel in enumerate(rels):
                target, _ = self._effective_target(rel)
                base = client_dir if target == "client" else server_root
                remote = TodoManifest.remote_source_path(sftp, base, rel)
                out.append([rel, sftp.file_size(remote)])
                if progress_cb:
                    progress_cb(i + 1, total, rel)
        return json.dumps(out, ensure_ascii=False)

    def _on_stat_done(self, ok: bool, msg: str):
        self.btn_add_local.setEnabled(True)
        if not ok:
            self.lbl_status.setText("核对失败 ✘")
            winutil.error(self, "核对失败", str(msg))
            return
        try:
            stats = json.loads(msg or "[]")
        except Exception:
            stats = []
        added = 0
        root = self.config.local_mc_dir
        added_rels = []
        for rel, rsize in stats:
            if not rel or rel in {r["rel"] for r in self._rows}:
                continue
            local = os.path.join(root, rel)
            try:
                lsize = os.path.getsize(local)
                mtime = os.path.getmtime(local)
            except OSError:
                continue
            if rsize < 0:
                status = "new"
            elif rsize == lsize:
                status = "same"
            else:
                status = "update"
            self._rows.append({"rel": rel, "status": status,
                               "size": lsize, "remote_size": max(rsize, 0),
                               "mtime": mtime, "target": self._auto_target_of(rel),
                               "manual": False,
                               "checked": status != "same"})
            added_rels.append(rel)
            added += 1
        self._ensure_in_scope(added_rels)  # 人工加入的文件并入同步范围，重扫后不会丢
        self._refresh_tree()
        self.lbl_status.setText(f"已人工添加 {added} 个文件 ✔" if added
                                else "没有可添加的新文件。")

    # ---------- 人工添加（远程仓库子窗口双击） ----------
    def _browse_remote(self):
        """打开独立子窗口浏览服务端文件仓库；双击文件可加入审核列表。"""
        dlg = RemoteBrowserDialog(self.config, self)
        if dlg.exec() == QDialog.Accepted and dlg.selected_rel():
            self._on_tree_file_activated(dlg.selected_rel())

    def _on_tree_file_activated(self, rel: str):
        root = self.config.local_mc_dir
        local = os.path.join(root, rel) if root else ""
        if not os.path.isfile(local):
            winutil.info(self, "仅服务器文件",
                         f"「{rel}」仅存在于服务器，本地新客户端中没有对应文件。\n\n"
                         "如需删除它，可勾选上方「显示服务端独有文件」后标记删除。")
            return
        for r in self._rows:
            if r["rel"] == rel:
                winutil.info(self, "已在列表中", f"「{rel}」已在审核列表中。")
                return
        try:
            lsize = os.path.getsize(local)
            mtime = os.path.getmtime(local)
        except OSError:
            return
        target, manual = self._effective_target(rel)
        row = {"rel": rel, "status": "update",
               "size": lsize, "remote_size": lsize,
               "mtime": mtime, "target": target,
               "manual": manual, "checked": True}
        self._ensure_in_scope([rel])  # 人工加入的文件并入同步范围，重扫后不会丢
        self._rows.append(row)
        self._refresh_tree()
        self.lbl_status.setText(f"已人工加入审核列表：{rel} ✔")

    # ---------- 差异审核树 ----------
    def _refresh_tree(self):
        """按 self._rows 重建差异审核树：目录层级、文件夹三态勾选、目标标注、排序、搜索过滤。"""
        expanded = self._collect_expanded()  # 重建前记录展开状态，标注后保持原样
        self.review_tree.blockSignals(True)
        self.review_tree.clear()
        root_name = os.path.basename(self.config.local_mc_dir.rstrip("/\\")) or "客户端根目录"
        root_item = QTreeWidgetItem([root_name, "", "", "", "", "", "", "", ""])
        root_item.setData(0, Qt.UserRole, {"rel": "", "kind": "dir"})
        root_item.setExpanded(True)
        self.review_tree.addTopLevelItem(root_item)

        show_server = self.cb_show_server.isChecked()
        nodes = {"": root_item}
        for r in self._rows:
            if r["status"] == "server" and not show_server:
                continue  # 服务端独有文件默认不展示，勾选开关后才显示（可删除）
            parts = r["rel"].split("/")
            parent_rel = ""
            parent_item = root_item
            for part in parts[:-1]:
                child_rel = f"{parent_rel}/{part}" if parent_rel else part
                node = nodes.get(child_rel)
                if node is None:
                    node = QTreeWidgetItem([part, "", "", "", "", "", "", "", ""])
                    node.setData(0, Qt.UserRole, {"rel": child_rel, "kind": "dir"})
                    parent_item.addChild(node)
                    nodes[child_rel] = node
                parent_rel = child_rel
                parent_item = node
            fname = parts[-1]
            ftype = fname.rsplit(".", 1)[-1].lower() if "." in fname else "文件"
            size = r["size"] if r.get("size") else r.get("remote_size", 0)
            mtime_text = (datetime.fromtimestamp(r["mtime"]).strftime("%Y-%m-%d %H:%M")
                          if r.get("mtime") else "—")
            env_text, env_tip = self._env_cell(r["rel"])
            status_text = STATUS_LABELS.get(r["status"], r["status"])
            node = QTreeWidgetItem([
                fname,
                status_text,
                TARGET_LABELS.get(r["target"], r["target"]),
                fmt_size(size) if size else "—",
                ftype,
                mtime_text,
                env_text,
                "",
                "",
            ])
            # 「状态」列用颜色加粗标注变更类型（新增/修改/删除），一眼可辨
            status_color = STATUS_COLORS.get(r["status"])
            if status_color:
                node.setForeground(1, QBrush(QColor(status_color)))
                status_font = node.font(1)
                status_font.setBold(True)
                node.setFont(1, status_font)
            status_tip = STATUS_TIPS.get(r["status"])
            if status_tip:
                node.setToolTip(1, status_tip)
            node.setData(0, Qt.UserRole, {
                "rel": r["rel"], "kind": "file", "status": r["status"],
                "target": r.get("target", "both"), "old_rel": r.get("old_rel", ""),
                "size": r.get("size", 0), "mtime": r.get("mtime", 0), "ftype": ftype,
                "dup_side": r.get("dup_side", "")})
            node.setToolTip(2, self._target_tooltip(r))  # 目标判断依据（手动标注）
            node.setToolTip(6, env_tip)  # 分析结果列：判断依据/未检测到提示
            self._paint_version(node, r["rel"])  # 最新版本列（文本 / 提示 / 配色）
            self._paint_online(node, r)  # 联网核对列（文本 / 提示 / 配色）
            if r.get("old_rel"):
                node.setToolTip(1, f"原名：{r['old_rel']}")
            parent_item.addChild(node)
            # 新增/更新/旧版残留/仅服务器：可勾选；旧版残留、仅服务器=删除
            if r["status"] in ("new", "update", "rename", "server", "obsolete",
                               "junk", "dup", "dup_conflict"):
                node.setFlags(node.flags() | Qt.ItemIsUserCheckable)
                node.setCheckState(0, Qt.Checked if r.get("checked") else Qt.Unchecked)
            else:
                node.setFlags(node.flags() & ~Qt.ItemIsUserCheckable)

        self._apply_dir_checks(root_item)
        self._apply_dir_target(root_item)
        self._sort_tree(root_item)
        # 排序会 removeChild/addChild 重建节点，展开状态需在排序后恢复
        self._restore_expanded(root_item, expanded)
        self.review_tree.blockSignals(False)
        self._apply_filter()
        self._update_summary()

    def _update_summary(self):
        """刷新底部差异统计提示（独立于树重建调用）。"""
        show_server = self.cb_show_server.isChecked()
        new_n = sum(1 for r in self._rows if r["status"] == "new")
        upd_n = sum(1 for r in self._rows if r["status"] == "update")
        checked_n = sum(1 for r in self._rows
                        if r.get("checked") and r["status"] != "skip")
        obs_n = sum(1 for r in self._rows if r["status"] == "obsolete")
        junk_n = sum(1 for r in self._rows if r["status"] == "junk")
        server_n = sum(1 for r in self._rows if r["status"] == "server")
        dup_rows = [r for r in self._rows if r["status"] == "dup"]
        dup_conflict_n = sum(1 for r in self._rows if r["status"] == "dup_conflict")
        dup_bytes = sum(int(r.get("size") or 0) for r in dup_rows)
        tip = ("，服务端独有已隐藏" if server_n and not show_server else
               f"，服务端独有 {server_n}（可勾选删除）" if show_server else "")
        self.lbl_summary.setText(
            f"共 {len(self._rows)} 项：新增上传 {new_n}、修改覆盖 {upd_n}"
            f"{f'、删除 {obs_n}（旧版残留，默认勾选）' if obs_n else ''}"
            f"{f'、删除 {junk_n}（临时/备份，默认勾选）' if junk_n else ''}"
            f"{f'、重复副本 {len(dup_rows)}（清理后只留一份，约 {fmt_size(dup_bytes)}）' if dup_rows else ''}"
            f"{f'、重复（内容不同）{dup_conflict_n}（需人工核对）' if dup_conflict_n else ''}"
            f"、待发送 {checked_n}{tip}"
            f"　｜　{self._scope_text()}"
            "（目标：双端=只存服务端一份、客户端从服务端下载；客户端=只进 "
            f"{self.config.files_dir}；服务端=只进服务端 mods。"
            "鼠标悬停「状态」「目标」列可看判定依据）")

    def _update_tree_targets(self):
        """标注后仅刷新目标列与文件夹目标，不重建树（保持展开/滚动状态）。"""
        root = self.review_tree.topLevelItem(0)
        if root is None:
            return
        by_rel = {r["rel"]: r for r in self._rows}
        stack = [root]
        while stack:
            item = stack.pop()
            d = item.data(0, Qt.UserRole) or {}
            if d.get("kind") == "file":
                row = by_rel.get(d.get("rel", ""))
                if row is not None:
                    item.setText(2, TARGET_LABELS.get(row["target"], row["target"]))
                    item.setToolTip(2, self._target_tooltip(row))
                    item.setData(0, Qt.UserRole, {**d, "target": row["target"]})
            for i in range(item.childCount()):
                stack.append(item.child(i))
        self._apply_dir_target(root)
        self._update_summary()

    def _target_tooltip(self, r: dict) -> str:
        """目标列提示：手动标注 / 自动纠正，或说明自动判定的依据（按服务端实际目录）。"""
        if r.get("manual"):
            return "手动标注（右键可恢复自动判定）"
        rel = r["rel"]
        auto_rec = self._auto_record_of(rel)
        if auto_rec:
            return "自动判定（上传前环境检测纠正）：按模组运行环境改到该去的位置\n" \
                   "（右键「恢复自动标注」可撤销）"
        if "/" not in rel:
            return ("自动判定：客户端根目录下的散文件 → 双端\n"
                    "双端只存服务端一份，客户端通过待办从服务端目录下载")
        fname = rel.rsplit("/", 1)[-1].lower()
        top = rel.split("/", 1)[0]
        if top.lower() == "mods" and fname.endswith(".jar"):
            if any(k in fname for k in self._client_keywords):
                return ("自动判定：文件名命中「客户端模组关键词」→ 仅客户端\n"
                        "发送前还会自动分析运行环境并纠正目标")
            return ("自动判定：未命中客户端模组关键词 → 双端\n"
                    "双端只存服务端 mods 一份（服务端要加载），客户端从服务端目录下载；\n"
                    "发送前会自动分析运行环境：判定为「仅客户端」的模组会改发客户端目录")
        if not self._server_dirs_ok:
            return ("自动判定：未能读取服务端根目录列表（连接异常）→ 暂按双端\n"
                    "请点「重新扫描」再试；本次不会按目录结构判定")
        if top.lower() in self._server_dirs:
            return (f"自动判定：服务端文件仓库里有 {top}/ 目录（服务端在用）→ 双端\n"
                    "双端只存服务端一份，客户端从服务端目录下载")
        return (f"自动判定：服务端文件仓库里没有 {top}/ 目录（服务端未在用）→ 仅客户端\n"
                f"（不在服务端凭空建目录；要同时发到服务端请右键改为「双端」）")

    def _env_cell(self, rel: str) -> tuple[str, str]:
        """「分析结果」列单元格：(文本, tooltip)。未分析/非模组 → ("", "")。

        文本给出「两侧各自的要求」（客户端需装/可选/无需/未判定 ｜ 服务端…），
        因为「运行环境」是模组固有属性、两侧独立，只报一个总结果会丢掉
        「客户端可选 + 服务端需装」这类信息。
        """
        key = rel.rsplit("/", 1)[-1].lower()
        summary = self._env_summaries.get(key)
        if not summary:
            return "", ""
        src = self._env_sources.get(key, "")
        target = self._env_results.get(key, "")
        tip = f"运行环境\n{summary}\n按当前设置发送到：{_TARGET_ENV_LABELS.get(target, target)}"
        if src:
            tip += f"\n判断依据：{src}"
        return summary, tip

    def _paint_version(self, item: QTreeWidgetItem, rel: str) -> None:
        """把版本检查结果写进「最新版本」列：文本 + 悬停说明 + 状态配色。

        版本检查只是提示（帮用户在更新时确认哪个文件才是旧版），不参与发送目标判定，
        所以这里不碰「目标」「状态」列。
        """
        info = self._version_results.get(rel.rsplit("/", 1)[-1].lower())
        if not info:
            return
        item.setText(7, status_text(info))
        item.setToolTip(7, tooltip_text(info))
        color = _VERSION_COLORS.get(info.get("status", VER_UNKNOWN))
        if color:
            item.setForeground(7, QBrush(QColor(color)))

    def _paint_online(self, item, row: dict) -> None:
        """把联网核对结果写进「联网核对」列：文本 + 悬停证据 + 状态配色。"""
        d = self._online_results.get(row.get("rel", ""))
        if not d:
            return
        item.setText(8, mod_online.verdict_label(d))
        item.setToolTip(8, mod_online.verdict_tooltip(d))
        color = {"older": "#4caf50", "newer": "#d9534f",
                 "same": "#888888", "unknown": "#888888"}.get(d.get("verdict"))
        if color:
            item.setForeground(8, QBrush(QColor(color)))
        if d.get("verdict") == mod_online.NEWER:
            old_tip = item.toolTip(1)
            item.setToolTip(1, (old_tip + "\n\n" if old_tip else "")
                            + "联网核对：服务端这份比本地新，已取消勾选，删除会导致玩家降级。")

    def _online_verify(self):
        """联网核对旧版文件（Modrinth / CurseForge 项目文件列表）。"""
        if self._online_busy:
            return
        rows = [r for r in self._rows if r["status"] in ("obsolete", "junk", "server")]
        if not rows:
            winutil.warn(self, "提示",
                         "当前没有需要核对的旧版 / 临时 / 服务端独有文件。\n\n"
                         "先点「刷新（重新检测差异）」生成差异列表。")
            return
        payload = self._collect_online_payload(rows)
        if not payload["items"] and not payload["discover"]:
            winutil.warn(self, "提示",
                         "没有找到与服务端旧版文件对应的本地模组（本地 mods 目录为空？）。")
            return
        self._online_busy = True
        self.btn_online.setEnabled(False)
        self.btn_scan.setEnabled(False)
        self.btn_send.setEnabled(False)
        self.lbl_status.setText(
            f"正在联网核对 {len(payload['items'])} 个本地模组的身份"
            "（Modrinth / CurseForge 文件列表，首次会慢一些）…")
        worker = Worker(self._online_worker, payload)
        worker.progress.connect(self._on_online_progress)
        worker.done.connect(self._on_online_done)
        self._worker = worker
        worker.start()

    def _on_online_progress(self, current, total, message):
        self.lbl_status.setText(fmt_progress(current, total, message, "联网核对"))

    def _collect_online_payload(self, rows) -> dict:
        """收集联网核对需要的本地模组项 + 服务端文件名 + 服务端独有文件。"""
        root = self.config.local_mc_dir
        mods_dir = os.path.join(root, "mods") if root else ""
        obsolete_keys = set()
        for r in rows:
            if r["status"] != "obsolete":
                continue
            name = r["rel"].rsplit("/", 1)[-1]
            low = name.lower()
            if low.endswith(".jar") or low.endswith(".jar.disabled"):
                key = mod_key(name)
                if key:
                    obsolete_keys.add(key)
        items: list[dict] = []
        if obsolete_keys and mods_dir and os.path.isdir(mods_dir):
            by_key: dict[str, list[str]] = {}
            for fn in sorted(os.listdir(mods_dir)):
                low = fn.lower()
                if not (low.endswith(".jar") or low.endswith(".jar.disabled")):
                    continue
                key = mod_key(fn)
                if key in obsolete_keys:
                    by_key.setdefault(key, []).append(fn)
            for files in by_key.values():
                # 同一模组同时有启用版与 .disabled 旧版时，用启用中的那份当基准
                files.sort(key=lambda f: f.lower().endswith(".disabled"))
                fn = files[0]
                path = os.path.join(mods_dir, fn)
                try:
                    version, loader = jar_meta(path)
                    ids = jar_identifiers(path)
                except Exception:
                    version, loader, ids = "", "", []
                items.append({
                    "file": fn, "name": mod_display_name(path, fn),
                    "modid": ids[1] if len(ids) > 1 else "",
                    "version": version, "loader": loader,
                })
        server_names: list[str] = []
        discover: list[dict] = []
        for r in rows:
            name = r["rel"].rsplit("/", 1)[-1]
            low = name.lower()
            if r["status"] in ("obsolete", "junk"):
                server_names.append(name)
            elif r["status"] == "server" and (low.endswith(".jar")
                                              or low.endswith(".jar.disabled")):
                discover.append({"rel": r["rel"], "name": name})
        return {"items": items, "server_names": server_names, "discover": discover}

    def _online_worker(self, payload: dict, progress_cb=None) -> str:
        """后台线程：调用 mod_online.verify（有整体超时与缓存，断网不影响原列表）。"""
        data = mod_online.verify(
            payload.get("items", []), payload.get("server_names", []),
            discover=payload.get("discover", ()),
            progress_cb=progress_cb)
        return json.dumps(data, ensure_ascii=False)

    def _on_online_done(self, ok: bool, msg: str):
        self._online_busy = False
        self.btn_online.setEnabled(True)
        self.btn_scan.setEnabled(True)
        self.btn_send.setEnabled(True)
        if not ok:
            self.lbl_status.setText("联网核对失败（不影响原有勾选，可重试）")
            winutil.warn(self, "联网核对失败",
                         f"联网核对时出错：\n{msg}\n\n"
                         "原有勾选保持不变；可检查网络后重试。")
            return
        try:
            data = json.loads(msg or "{}")
        except Exception:
            data = {}
        matches = data.get("matches") or {}
        stats = data.get("stats") or {}
        by_stem = {r["rel"]: r for r in self._rows}
        older = newer = same = unknown = 0
        for r in self._rows:
            if r["status"] not in ("obsolete", "junk"):
                continue
            stem = mod_online._file_stem(r["rel"].rsplit("/", 1)[-1])
            d = matches.get(stem)
            if not d:
                continue
            r["online"] = d
            self._online_results[r["rel"]] = d
            v = d.get("verdict")
            if v == mod_online.NEWER:
                newer += 1
                r["checked"] = False  # 服端更新：绝不默认删除（删了是降级）
            elif v == mod_online.OLDER:
                older += 1
            elif v == mod_online.SAME:
                same += 1
            else:
                unknown += 1
        # 服务端独有、但联网发现是「本地已有模组项目」的旧文件：追加为可删除的旧版残留
        added = 0
        for d in data.get("discovered") or []:
            rel = str(d.get("rel") or "")
            if not rel:
                continue
            v = d.get("verdict") or {}
            self._online_results[rel] = v
            old_row = by_stem.get(rel)
            if old_row is not None:
                # 原本是「服务端独有」：联网确认它其实是本地已有模组的旧版 → 改判为旧版残留
                if old_row.get("status") != "server":
                    continue
                old_row.update({"status": "obsolete", "checked": False,
                                "online": v, "discovered": True})
                added += 1
                continue
            self._rows.append({
                "rel": rel, "status": "obsolete", "size": 0,
                "remote_size": 0, "mtime": 0,
                "target": ("client" if rel.startswith("client_files/") else "server"),
                "manual": False, "checked": False, "online": v, "discovered": True,
            })
            added += 1
        if added:
            self._refresh_tree()
        else:
            self._update_online_columns()
        note = data.get("note") or ""
        parts = [f"联网核对完成：确认旧版 {older}"]
        if newer:
            parts.append(f"服端更新 {newer}（已取消勾选，避免降级）")
        if same:
            parts.append(f"同项目 {same}")
        if unknown:
            parts.append(f"未收录 {unknown}")
        if added:
            parts.append(f"发现文件名规则漏掉的旧版 {added} 个（未默认勾选，请核对）")
        if stats.get("requests"):
            parts.append(f"联网请求 {stats['requests']} 次"
                         f"{'（缓存命中 %d）' % stats['cache_hits'] if stats.get('cache_hits') else ''}")
        if note:
            parts.append(note)
        self.lbl_status.setText("；".join(parts) + "。")
        self._update_summary()

    def _update_online_columns(self):
        """仅刷新「联网核对」列，不重建树（保持展开/滚动状态）。"""
        root = self.review_tree.topLevelItem(0)
        if root is None:
            return
        by_rel = {r["rel"]: r for r in self._rows}
        stack = [root]
        while stack:
            item = stack.pop()
            d = item.data(0, Qt.UserRole) or {}
            if d.get("kind") == "file":
                row = by_rel.get(d.get("rel", ""))
                if row is not None:
                    item.setText(8, "")
                    item.setToolTip(8, "")
                    self._paint_online(item, row)
                    if row.get("status") in ("obsolete", "junk"):
                        item.setCheckState(0, Qt.Checked if row.get("checked")
                                           else Qt.Unchecked)
            for i in range(item.childCount()):
                stack.append(item.child(i))

    def _update_env_column(self):
        """仅刷新「分析结果」「最新版本」列，不重建树（保持展开/滚动状态）。"""
        root = self.review_tree.topLevelItem(0)
        if root is None:
            return
        stack = [root]
        while stack:
            item = stack.pop()
            d = item.data(0, Qt.UserRole) or {}
            if d.get("kind") == "file":
                rel = d.get("rel", "")
                env_text, env_tip = self._env_cell(rel)
                item.setText(6, env_text)
                item.setToolTip(6, env_tip)
                item.setText(7, "")
                item.setToolTip(7, "")
                self._paint_version(item, rel)
            for i in range(item.childCount()):
                stack.append(item.child(i))

    @staticmethod
    def _apply_dir_checks(item):
        """自底向上为文件夹节点计算三态勾选（√ 全部 / - 部分 / 空）。"""
        states = []
        for i in range(item.childCount()):
            c = item.child(i)
            d = c.data(0, Qt.UserRole) or {}
            if d.get("kind") == "file":
                if c.flags() & Qt.ItemIsUserCheckable:
                    states.append(c.checkState(0))
            elif d.get("kind") == "dir":
                RemoteFilePage._apply_dir_checks(c)
                states.append(c.checkState(0))
        item.setFlags(item.flags() | Qt.ItemIsUserCheckable)
        if states:
            if all(s == Qt.Checked for s in states):
                item.setCheckState(0, Qt.Checked)
            elif all(s == Qt.Unchecked for s in states):
                item.setCheckState(0, Qt.Unchecked)
            else:
                item.setCheckState(0, Qt.PartiallyChecked)
        else:
            item.setCheckState(0, Qt.Unchecked)

    def _apply_dir_target(self, item) -> str:
        """文件夹「目标」列：其下所有文件目标一致时显示统一类型，存在差异时留空。"""
        d = item.data(0, Qt.UserRole) or {}
        if d.get("kind") == "file":
            return d.get("target", "both")
        targets: set[str] = set()
        for i in range(item.childCount()):
            t = self._apply_dir_target(item.child(i))
            if t:
                targets.add(t)
        if len(targets) == 1:
            text = TARGET_LABELS.get(next(iter(targets)), "")
            item.setText(2, text)
            return next(iter(targets))
        item.setText(2, "")
        return ""

    def _collect_expanded(self) -> set[str]:
        """收集当前树中已展开的节点相对路径（供重建后恢复）。"""
        root = self.review_tree.topLevelItem(0)
        if root is None:
            return set()
        expanded: set[str] = set()
        stack = [root]
        while stack:
            item = stack.pop()
            if item.isExpanded():
                d = item.data(0, Qt.UserRole) or {}
                if d.get("rel"):
                    expanded.add(d["rel"])
            for i in range(item.childCount()):
                stack.append(item.child(i))
        return expanded

    def _restore_expanded(self, item, expanded: set[str]):
        """按记录的相对路径恢复子节点展开状态（保持标注前的目录结构）。"""
        for i in range(item.childCount()):
            c = item.child(i)
            d = c.data(0, Qt.UserRole) or {}
            if d.get("rel") in expanded:
                c.setExpanded(True)
            self._restore_expanded(c, expanded)

    def _sort_key(self, item):
        d = item.data(0, Qt.UserRole) or {}
        mode = self.cb_sort.currentData()
        if mode == "size":
            return d.get("size", 0)
        if mode == "type":
            return d.get("ftype", "")
        if mode == "time":
            return d.get("mtime", 0)
        return item.text(0).lower()

    def _sort_tree(self, item):
        """节点内排序：文件夹在前，文件按所选依据排序（名称/大小/类型/时间）。"""
        children = [item.child(i) for i in range(item.childCount())]
        dirs = [c for c in children
                if (c.data(0, Qt.UserRole) or {}).get("kind") == "dir"]
        files = [c for c in children
                 if (c.data(0, Qt.UserRole) or {}).get("kind") == "file"]
        dirs.sort(key=lambda c: c.text(0).lower())
        files.sort(key=self._sort_key)
        if self.btn_sort_dir.isChecked():
            dirs.reverse()
            files.reverse()
        for c in dirs + files:
            item.removeChild(c)
            item.addChild(c)
            if (c.data(0, Qt.UserRole) or {}).get("kind") == "dir":
                self._sort_tree(c)

    def _re_sort(self):
        root = self.review_tree.topLevelItem(0)
        if root is None:
            return
        self._sort_tree(root)

    def _apply_filter(self):
        text = self.ed_search.text().strip()
        root = self.review_tree.topLevelItem(0)
        if root is None:
            return
        if not text:
            self._set_visible_all(root, True)
            return
        self._filter_node(root, text)

    def _filter_node(self, item, text) -> bool:
        import fnmatch
        if fnmatch.fnmatch(item.text(0).lower(), text.lower()):
            self._set_visible_all(item, True)
            return True
        found = False
        for i in range(item.childCount()):
            if self._filter_node(item.child(i), text):
                found = True
        item.setHidden(not found)
        return found

    @staticmethod
    def _set_visible_all(item, visible: bool):
        item.setHidden(not visible)
        for i in range(item.childCount()):
            RemoteFilePage._set_visible_all(item.child(i), visible)

    # ---------- 勾选联动 ----------
    def _on_item_changed(self, item, column):
        if column != 0:
            return
        self.review_tree.blockSignals(True)
        try:
            state = item.checkState(0)
            self._set_children_check(item, state)
            self._update_parent_check(item)
        finally:
            self.review_tree.blockSignals(False)

    @staticmethod
    def _set_children_check(item, state):
        for i in range(item.childCount()):
            c = item.child(i)
            d = c.data(0, Qt.UserRole) or {}
            # 「服务端独有」的文件不参与父子勾选联动：勾父目录不会勾上它们，
            # 防止用户全选时把服务端独有的核心文件（lib、newforge 等）误删。
            if d.get("kind") == "file" and d.get("status") == "server":
                continue
            if c.flags() & Qt.ItemIsUserCheckable:
                c.setCheckState(0, state)
            RemoteFilePage._set_children_check(c, state)

    def _update_parent_check(self, item):
        parent = item.parent()
        if parent is None:
            return
        states = []
        for i in range(parent.childCount()):
            c = parent.child(i)
            if c.flags() & Qt.ItemIsUserCheckable:
                states.append(c.checkState(0))
        if states:
            if all(s == Qt.Checked for s in states):
                parent.setCheckState(0, Qt.Checked)
            elif all(s == Qt.Unchecked for s in states):
                parent.setCheckState(0, Qt.Unchecked)
            else:
                parent.setCheckState(0, Qt.PartiallyChecked)
        self._update_parent_check(parent)

    # ---------- 右键菜单 ----------
    def _on_review_menu(self, pos):
        item = self.review_tree.itemAt(pos)
        if item is None:
            return
        # 多选：右键落在选中项上时，对全部选中项统一标注
        selected = self.review_tree.selectedItems()
        if item not in selected:
            selected = [item]
        d = item.data(0, Qt.UserRole) or {}
        menu = QMenu(self)
        act_name = menu.addAction("复制名称")
        act_path = menu.addAction("复制相对路径")
        menu.addSeparator()
        keys = []
        for it in selected:
            keys.extend(self._keys_of(it.data(0, Qt.UserRole) or {}))
        # 同步范围：只扫/只对比挑出来的文件夹与文件，范围外不读取、不参与对比
        if not keys:
            act_scope = None
        elif self._scope:
            in_scope = all(self._in_scope(k) for k in keys)
            act_scope = menu.addAction("移出同步范围" if in_scope else "加入同步范围（只同步这些）")
            act_scope.setToolTip("同步范围里的文件夹/文件才会被扫描与对比；移出后不再扫描它们")
        else:
            act_scope = menu.addAction("只同步此项（设为同步范围）")
            act_scope.setToolTip(
                "把当前项设为同步范围：之后只扫描、只对比这几个文件夹/文件，\n"
                "范围外的内容不读取、不哈希、不出现在列表里（列表为空时扫描很慢）。\n"
                "右键其它项可继续加入范围；点「同步范围…」可查看或恢复全量。")
        menu.addSeparator()
        mark_menu = menu.addMenu("标注为" if len(selected) == 1
                                 else f"标注为（{len(selected)} 项）")
        for key, label in TARGET_LABELS.items():
            act = mark_menu.addAction(label)
            act.setData(key)
        act_auto = mark_menu.addAction("恢复自动标注")
        act_auto.setToolTip("按「客户端模组」关键词重新判定目标")
        act_auto.setData("auto")
        # 模组文件（.jar）：关联 MC 百科链接（详情页/搜索，功能移植自 PCL CE，署名 PCL CE）
        mcmod_key = ""
        act_mc_view = act_mc_search = act_mc_copy = None
        view_url = search_url = ""
        if d.get("kind") == "file" and item.text(0).lower().endswith(".jar"):
            # 差异审核树中的 jar 均为本地文件：优先读元数据模组名（不含版本号/加载器）
            rel = d.get("rel", "")
            local_path = os.path.join(self.config.local_mc_dir, rel) if rel else ""
            mcmod_key = mod_display_name(local_path, item.text(0))
            menu.addSeparator()
            act_mc_view, act_mc_search, act_mc_copy, view_url, search_url = \
                add_mcmod_menu_actions(menu, mcmod_key)
            # 追加 Modrinth / CurseForge 网页（命中项目 → 详情页，否则搜索页兜底）
            store = add_store_pages_menu(menu, item.text(0),
                                         display_name=mcmod_key)
            for store_act, store_url, site in store["open"]:
                store_act.setData(("store_link", store_url, site))
        act = menu.exec(self.review_tree.viewport().mapToGlobal(pos))
        if act is None:
            return
        payload = act.data()
        if isinstance(payload, tuple) and payload and payload[0] == "store_link":
            QDesktopServices.openUrl(QUrl(payload[1]))
            self.lbl_status.setText(f"已打开 {payload[2]}：{payload[1]}")
            return
        if act is act_name:
            QApplication.clipboard().setText(item.text(0))
            self.lbl_status.setText(f"已复制名称：{item.text(0)}")
        elif act is act_path:
            QApplication.clipboard().setText(d.get("rel", ""))
            self.lbl_status.setText(f"已复制相对路径：{d.get('rel', '')}")
        elif act is act_scope:
            self._toggle_scope(keys)
        elif act.parent() is mark_menu:
            # 标注分支先于百科分支：百科 action 的 parent 是主菜单，不会被误吞
            if act is act_auto:
                self._restore_auto(keys)
            else:
                self._mark_rows(keys, act.data())
        elif mcmod_key:
            if act is act_mc_view:
                QDesktopServices.openUrl(QUrl(view_url))
                self.lbl_status.setText(f"已打开 MC 百科：{mcmod_key}")
            elif act is act_mc_search:
                QDesktopServices.openUrl(QUrl(search_url))
                self.lbl_status.setText(f"已打开 MC 百科搜索：{mcmod_key}")
            elif act is act_mc_copy:
                QApplication.clipboard().setText(view_url)
                self.lbl_status.setText("已复制 MC 百科链接")

    def _keys_of(self, d: dict) -> list[str]:
        """标注键：文件 → 自身相对路径；文件夹 → 文件夹前缀（其下所有文件，含之后的）。"""
        if d.get("kind") == "file":
            return [d["rel"]]
        return [d["rel"]] if d.get("rel") else []

    def _apply_overrides(self) -> int:
        """把手动标注应用到当前差异行（target/manual），返回发生变化的行数。"""
        count = 0
        for r in self._rows:
            target, manual = self._effective_target(r["rel"])
            if r.get("target") != target or r.get("manual") != manual:
                r["target"] = target
                r["manual"] = manual
                count += 1
        return count

    def _mark_rows(self, keys: list[str], target: str):
        """把指定键（文件或文件夹前缀）标注为 target 并持久化，下次检测默认生效。

        只刷新目标列、不重建树，保持用户当前的展开状态。
        """
        for k in keys:
            self._overrides[k] = target
        self.config.target_overrides = dict(self._overrides)
        self._apply_overrides()
        affected = sum(1 for r in self._rows
                       if self._override_target_of(r["rel"]) is not None)
        self._update_tree_targets()
        if affected:
            self.lbl_status.setText(
                f"已标注「{TARGET_LABELS.get(target, target)}」，覆盖 {affected} 个文件"
                "（已保存，下次检测默认生效）")

    def _restore_auto(self, keys: list[str]):
        """移除手动标注与自动纠正记录并持久化，恢复按「客户端模组」关键词自动判定。

        只刷新目标列、不重建树，保持用户当前的展开状态。
        """
        for k in keys:
            self._overrides.pop(k, None)
            self._auto_targets.pop(k, None)
        self.config.target_overrides = dict(self._overrides)
        self.config.auto_targets = dict(self._auto_targets)
        changed = self._apply_overrides()
        self._update_tree_targets()
        if changed:
            self.lbl_status.setText(
                f"已恢复 {changed} 个文件/文件夹的自动标注 ✔（已保存）")

    def _toggle_scope(self, keys: list[str]):
        """右键「只同步此项 / 加入范围 / 移出范围」：改完范围立即按新范围重扫。"""
        if not self._scope:
            # 之前是全量：把选中项直接设为范围（范围外不再扫描）
            self._set_scope(keys, f"已切换为按范围同步：{'、'.join(keys)}（范围外不再扫描）")
            return
        in_scope = all(self._in_scope(k) for k in keys)
        if in_scope:
            remain = [k for k in self._scope
                      if not any(k == x or k.startswith(x + "/") for x in keys)]
            self._set_scope(remain, f"已移出同步范围：{'、'.join(keys)}")
        else:
            self._set_scope(list(self._scope) + keys,
                            f"已加入同步范围：{'、'.join(keys)}")

    def _set_scope(self, entries, message: str):
        """保存同步范围（持久化）并按新范围重新扫描。"""
        self._scope = _norm_scope(entries)
        self.config.sync_scope = list(self._scope)
        self._update_scope_button()
        self.lbl_status.setText(message + "，正在按新范围重新检测…")
        self._auto_detect()

    def _open_history(self):
        """「历史版本…」：查看 / 还原 / 清理删除或替换掉的旧文件。"""
        if not self.config.host():
            winutil.warn(self, "提示", "请先在「服务器设置」页填写 SFTP 信息。")
            return
        from app_common.history_dialog import HistoryDialog
        dlg = HistoryDialog(self, self.config)
        dlg.exec()
        if getattr(dlg, "changed", False):
            self.lbl_status.setText("历史版本有还原操作，正在重新检测差异…")
            self._auto_detect()

    def _open_scope_dialog(self):
        """「同步范围…」：查看/移除范围条目，或恢复全量。"""
        dlg = SyncScopeDialog(self._scope, self)
        if dlg.exec() != QDialog.Accepted:
            return
        new_scope = dlg.scope()
        if new_scope == self._scope:
            self.lbl_status.setText("同步范围未改动。")
            return
        self._set_scope(new_scope, "已恢复全量同步（扫描整个客户端目录）" if not new_scope
                        else f"同步范围已更新为 {len(new_scope)} 项")

    def _ensure_in_scope(self, rels: list[str]):
        """人工加入审核列表的文件并入同步范围，否则下次按范围扫描时会被丢掉。"""
        if not self._scope:
            return
        merged = _norm_scope(self._scope + list(rels))
        if merged != self._scope:
            self._scope = merged
            self.config.sync_scope = list(merged)
            self._update_scope_button()

    def _collect_actions(self):
        """收集发送动作：
        uploads=[(rel, target)]，deletes=[server_root 相对路径]，deletes_client=[files_dir 相对路径]，
        返回 (uploads, deletes, deletes_client, 旧版残留数量, 改名映射 {新 rel: 旧 rel})。
        改名 = 上传新文件 + 删除旧文件；client_files/ 前缀的删除走 files_dir。
        重复副本（dup / dup_conflict）：按 dup_side 决定删服务端那份还是客户端那份。
        """
        root = self.review_tree.topLevelItem(0)
        if root is None:
            return [], [], [], 0, {}
        uploads: list[tuple[str, str]] = []
        deletes: list[str] = []
        deletes_client: list[str] = []
        renames: dict[str, str] = {}
        obsolete_n = 0

        def walk(item):
            nonlocal obsolete_n
            d = item.data(0, Qt.UserRole) or {}
            if d.get("kind") == "file":
                if item.checkState(0) != Qt.Checked:
                    return
                status = d.get("status")
                if status in ("new", "update"):
                    if d.get("target") != "skip":
                        uploads.append((d["rel"], d.get("target", "both")))
                elif status == "rename":
                    # 改名 = 上传新文件（按目标）+ 删除旧文件（按原位置）
                    if d.get("target") != "skip":
                        uploads.append((d["rel"], d.get("target", "both")))
                    old = (d.get("old_rel") or "").strip("/")
                    if not old:
                        # 旧名为空说明数据不完整：宁可不删，也绝不退化成删除远程根目录
                        log.warning("改名项缺少原文件名，已跳过旧文件删除: %s", d.get("rel"))
                    else:
                        renames[d["rel"]] = old
                        if old.startswith("client_files/"):
                            deletes_client.append(old[len("client_files/"):])
                        else:
                            deletes.append(old)
                elif status in ("dup", "dup_conflict"):
                    # 重复副本：同一个文件在两个位置各存一份，勾选后删掉多余的那份
                    if d.get("dup_side") == "server":
                        deletes.append(d["rel"])
                    else:
                        deletes_client.append(d["rel"])
                elif status in ("server", "obsolete", "junk"):
                    rel = d["rel"]
                    if rel.startswith("client_files/"):
                        deletes_client.append(rel[len("client_files/"):])
                    else:
                        deletes.append(rel)
                    if status in ("obsolete", "junk"):
                        obsolete_n += 1
            else:
                for i in range(item.childCount()):
                    walk(item.child(i))

        walk(root)
        deletes = [r for r in deletes if r]
        deletes_client = [r for r in deletes_client if r]
        return uploads, deletes, deletes_client, obsolete_n, renames
    def _remove_rows(self):
        items = self.review_tree.selectedItems()
        if not items:
            winutil.warn(self, "提示",
                         "请先选中要移除的文件（或整个文件夹）。\n\n"
                         "· 按住 Ctrl 点击：单独多选\n"
                         "· 按住 Shift 点击：连续多选")
            return
        rels = set()
        for it in items:
            d = it.data(0, Qt.UserRole) or {}
            if d.get("kind") == "file":
                rels.add(d["rel"])
            elif d.get("kind") == "dir":
                prefix = d["rel"] + "/" if d["rel"] else ""
                for r in self._rows:
                    if r["rel"].startswith(prefix):
                        rels.add(r["rel"])
        before = len(self._rows)
        self._rows = [r for r in self._rows if r["rel"] not in rels]
        self._refresh_tree()
        self.lbl_status.setText(f"已移除 {before - len(self._rows)} 项。")

    # ---------- 模组运行环境分析 ----------
    def _analyze_mods(self):
        """分析差异审核列表中本地 mods 下的 .jar 模组运行环境（客户端/服务端/双端）。

        只分析审核树中列出的模组（新增/更新，即本地存在的文件），
        别的模组不在审核列表里选了也没意义。
        """
        root = self.config.local_mc_dir
        if not root or not os.path.isdir(root):
            winutil.warn(self, "提示",
                         "未找到本地新客户端的 mods 目录。\n\n"
                         "请在「服务器设置」页配置本地新客户端根目录。")
            return
        files = []
        for r in self._rows:
            if r["status"] not in ("new", "update"):
                continue  # 仅本地存在的文件可分析
            rel = r["rel"]
            if rel.split("/", 1)[0] != "mods" or not rel.rsplit("/", 1)[-1].lower().endswith(".jar"):
                continue
            p = os.path.join(root, rel)
            if os.path.isfile(p):
                files.append(p)
        if not files:
            winutil.warn(self, "提示",
                         "差异审核列表中没有本地 mods 下的模组（.jar）需要分析。")
            return
        self.btn_analyze.setEnabled(False)
        self.lbl_status.setText("正在分析模组运行环境…")
        worker = Worker(self._analyze_env_worker, files)
        worker.progress.connect(self._on_analyze_progress)
        worker.done.connect(self._on_analyze_done)
        self._worker = worker
        worker.start()

    def _on_analyze_progress(self, current, total, message):
        self.lbl_status.setText(fmt_progress(current, total, message, "分析模组环境"))

    def _analyze_env_worker(self, files, progress_cb=None) -> str:
        """分析给定 jar 列表：读 jar 元数据判运行环境 + （可选）查发布渠道最新版本。

        运行环境判不出的（Forge / NeoForge 等）再查 MC 百科；
        最新版本按设置页开关决定是否联网查 Modrinth / CurseForge。
        """
        results = []
        version_items = []
        total = len(files)
        for i, path in enumerate(files):
            fname = os.path.basename(path)
            c_state, s_state, source = jar_environment(path)
            local_version, loader = jar_meta(path)
            item = {"file": fname, "name": mod_display_name(path, fname),
                    "local_ver": local_version, "loader": loader}
            item.update(self._env_fields(c_state, s_state, source))
            results.append(item)
            version_items.append({"key": fname.lower(), "name": item["name"],
                                  "version": local_version, "loader": loader})
            if progress_cb:
                progress_cb(i + 1, total, f"正在分析 {fname}…")
        self._enrich_env(results)
        self._enrich_versions(results, version_items, progress_cb, total)
        return json.dumps(results, ensure_ascii=False)

    def _enrich_versions(self, results: list[dict], items: list[dict],
                         progress_cb=None, total: int = 0) -> None:
        """查发布渠道最新版本，判断本地是否为旧版（原地写 results 的 ver 字段）。

        走 mod_version.check_versions：条数上限 + 整体超时 + 连续失败提前放弃，
        断网时不会卡住界面。开关关掉时直接不查。
        """
        if not self.config.env_version_check or not items:
            return
        if progress_cb:
            progress_cb(total, total, "正在查询模组最新版本…")
        got = check_versions(items, enabled=True)
        hit = outdated = 0
        for r in results:
            info = got.get(r["file"].lower())
            if not info:
                continue
            r["ver"] = info
            if info.get("status") == VER_OUTDATED:
                outdated += 1
            elif info.get("status") != VER_UNKNOWN:
                hit += 1
        log.info("模组版本检查：共 %d 个（已是最新/本地更新 %d，有新版本 %d，未查到 %d）",
                 len(items), hit, outdated, len(items) - hit - outdated)

    def _env_switches(self) -> dict:
        """两个「可选也发」开关（设置页配置），供 env_target() 使用。"""
        return {"client_optional": self.config.env_client_optional,
                "server_optional": self.config.env_server_optional}

    def _env_fields(self, c_state: str, s_state: str, source: str) -> dict:
        """由两侧状态 + 开关算出结果项里的环境字段（env 为发送目标）。"""
        return {"c": c_state, "s": s_state, "source": source,
                "env": env_target(c_state, s_state, **self._env_switches())}

    def _enrich_env(self, results: list[dict]) -> None:
        """对本地判不出的模组批量查 MC 百科补齐两侧状态（原地修改 results）。

        走 enrich_online：有整体超时与条数上限，断网时提前放弃，不会卡住界面。
        """
        todo = [r["name"] for r in results
                if r.get("c") == SIDE_UNKNOWN and r.get("s") == SIDE_UNKNOWN and r.get("name")]
        if not todo:
            return
        got = enrich_online(todo, enabled=self.config.env_online)
        switches = self._env_switches()
        for r in results:
            hit = got.get(r.get("name"))
            if not hit or (hit[0] == SIDE_UNKNOWN and hit[1] == SIDE_UNKNOWN):
                continue  # 百科也没标注 → 保持未判定
            r["c"], r["s"], r["source"] = hit
            r["env"] = env_target(hit[0], hit[1], **switches)

    def _on_analyze_done(self, ok: bool, msg: str):
        self.btn_analyze.setEnabled(True)
        if not ok:
            self.lbl_status.setText("模组环境分析失败 ✘")
            winutil.error(self, "分析失败", str(msg))
            return
        try:
            results = json.loads(msg or "[]")
        except Exception:
            results = []
        # 保存本次分析结果，显示到「分析结果」列（不影响目标列，点「全部应用」才写入标注）
        self._env_results = {r["file"].lower(): r["env"] for r in results}
        self._env_sources = {r["file"].lower(): r["source"] for r in results}
        self._env_summaries = {r["file"].lower(): side_summary(r["c"], r["s"])
                               for r in results}
        self._version_results = {r["file"].lower(): r["ver"] for r in results if r.get("ver")}
        self._update_env_column()
        # 按钮切换为「全部应用 / 取消」，由用户确认是否采纳本次分析结果
        self.btn_analyze.hide()
        self.btn_apply_env.show()
        self.btn_cancel_env.show()
        unsure = sum(1 for r in results if r.get("env") == "unknown")
        known = len(results) - unsure
        outdated = sum(1 for info in self._version_results.values()
                       if info.get("status") == VER_OUTDATED)
        ver_note = (f"；版本检查：{len(self._version_results)} 个查到"
                    + (f"，其中 {outdated} 个有新版本（见「最新版本」列）" if outdated else "")
                    if self._version_results else "；版本检查已关闭")
        self.lbl_status.setText(
            f"分析完成：{known} 个已判定、{unsure} 个未标注（在「分析结果」列标出，"
            f"请自行判断）{ver_note}。确认后点击「全部应用」，或点「取消」放弃。")

    def _apply_env_results(self):
        """全部应用本次分析结果：写入持久化手动标注（右键「恢复自动标注」可撤销）。

        分析结果列保留显示，便于区分「真双端」与「未检测到」。
        """
        applied = 0
        for r in self._rows:
            rel = r["rel"]
            if rel.split("/", 1)[0] != "mods" or not rel.rsplit("/", 1)[-1].lower().endswith(".jar"):
                continue
            want = self._env_results.get(rel.rsplit("/", 1)[-1].lower())
            if want not in ("client", "server", "both"):
                continue  # 未判定 / 两侧都不必装的，不写入标注
            if self._override_target_of(rel):
                continue  # 已有手动标注不覆盖
            self._overrides[rel] = want
            applied += 1
        self.config.target_overrides = dict(self._overrides)
        # 标注写入后重算目标列（分析结果列保留显示）
        self._rows = [dict(r) for r in self._rows]
        for r in self._rows:
            target, manual = self._effective_target(r["rel"])
            r["target"], r["manual"] = target, manual
        self._update_tree_targets()
        self.btn_apply_env.hide()
        self.btn_cancel_env.hide()
        self.btn_analyze.show()
        self.lbl_status.setText(
            f"已应用 {applied} 个模组的运行环境标注（右键可恢复自动标注）✔")

    def _cancel_env_results(self):
        """放弃本次分析结果：清空「分析结果」「最新版本」列，恢复原目标。"""
        self._env_results.clear()
        self._env_sources.clear()
        self._env_summaries.clear()
        self._version_results.clear()
        self._update_env_column()
        self.btn_apply_env.hide()
        self.btn_cancel_env.hide()
        self.btn_analyze.show()
        self.lbl_status.setText("已取消本次模组环境分析。")

    # ---------- 服务端模组归类：把误传到服务端的客户端模组搬到客户端文件目录 ----------
    def _tidy_server_mods(self):
        """阶段 1：体检服务端 mods 目录（列出模组 → 分析运行环境 → 挑出「仅客户端」）。"""
        if not self.config.host():
            winutil.warn(self, "提示", "未配置 SFTP（请先在「服务器设置」页填写）。")
            return
        self.btn_tidy_mods.setEnabled(False)
        self.btn_send.setEnabled(False)
        self.lbl_status.setText("正在读取服务端 mods 目录…")
        worker = Worker(self._tidy_analyze_worker)
        worker.progress.connect(self._on_tidy_progress)
        worker.done.connect(self._on_tidy_analyze_done)
        self._worker = worker
        worker.start()

    def _on_tidy_progress(self, current, total, message):
        self.lbl_status.setText(fmt_progress(current, total, message, "服务端模组归类"))

    def _tidy_analyze_worker(self, progress_cb=None) -> str:
        """列出服务端 mods 下所有 .jar 并逐个判定运行环境，返回 JSON（只挑「仅客户端」）。

        远端模组与本地同名模组先做「大小 + 哈希」比对：内容一致才用本地文件分析
        （同名同大小不代表内容相同），否则从服务端下载到临时目录分析，用完即删。
        """
        mods_dir = SFTPManager.join(self.config.server_root, "mods")
        dst_dir = SFTPManager.join(self.config.files_dir, "mods")
        local_mods = (os.path.join(self.config.local_mc_dir, "mods")
                      if self.config.local_mc_dir else "")
        with tempfile.TemporaryDirectory(prefix="mc_sync_mods_") as tmp:
            with SFTPManager(self.config.host(), self.config.port(),
                             self.config.username(), self.config.password()) as sftp:
                if not sftp.is_dir(mods_dir):
                    return json.dumps({"error": f"服务端没有 mods 目录：{mods_dir}"},
                                      ensure_ascii=False)
                jars = [rel for rel in sftp.list_files_recursive(mods_dir)
                        if rel.lower().endswith(".jar")]
                if not jars:
                    return json.dumps({"error": f"服务端 {mods_dir} 下没有 .jar 模组。"},
                                      ensure_ascii=False)
                if progress_cb:
                    progress_cb(0, len(jars), f"共 {len(jars)} 个模组，正在与本地比对…")

                # ① 本地存在同名文件的，批量流水线取远程哈希做「大小 + 哈希」比对；
                #    内容一致才用本地文件分析，省下下载整个模组的流量
                candidates = []
                for rel in jars:
                    if not local_mods:
                        break
                    lp = os.path.join(local_mods, *rel.split("/"))
                    try:
                        if os.path.isfile(lp) and os.path.getsize(lp) > 0:
                            candidates.append((rel, lp))
                    except OSError:
                        continue
                same_local: dict[str, str] = {}
                if candidates:
                    hashes = hash_remote_parallel(
                        sftp, self.config.host(), self.config.port(),
                        self.config.username(), self.config.password(),
                        [(rel, SFTPManager.join(mods_dir, rel)) for rel, _ in candidates],
                        workers=getattr(self.config, "scan_conns", 4))
                    for rel, lp in candidates:
                        try:
                            if hashes.get(rel) and hashes[rel] == hash_file_cached(lp):
                                same_local[rel] = lp
                        except OSError:
                            continue
                log.info("服务端模组归类：模组 %d 个，本地同名 %d 个，"
                         "其中内容一致（哈希相同）%d 个",
                         len(jars), len(candidates), len(same_local))

                # ② 逐个读 jar 元数据判定运行环境（本地一致的读本地，否则下载到临时目录）
                metas: list[dict] = []
                for i, rel in enumerate(jars):
                    if progress_cb:
                        progress_cb(i, len(jars), f"分析 {rel}")
                    fname = rel.rsplit("/", 1)[-1]
                    path = same_local.get(rel)
                    origin = "本地一致"
                    if path is None:
                        path = os.path.join(tmp, *rel.split("/"))
                        origin = "下载分析"
                        try:
                            sftp.download(SFTPManager.join(mods_dir, rel), path)
                        except Exception as exc:
                            log.warning("下载服务端模组失败 %s: %s", rel, exc)
                            continue
                    c_state, s_state, source = jar_environment(path)
                    meta = {"rel": rel, "source": source, "origin": origin,
                            "name": mod_display_name(path, fname)}
                    meta.update(self._env_fields(c_state, s_state, source))
                    metas.append(meta)
                    if origin == "下载分析":
                        try:
                            os.remove(path)  # 元数据已读出，临时文件不再需要
                        except OSError:
                            pass

                # ③ Forge 等元数据不含环境字段的 → 查 MC 百科补齐标注（有超时保护）
                self._enrich_env(metas)

                # ④ 汇总：只挑「仅客户端」，并标明客户端目录里是否已有同名文件
                counts: dict[str, int] = {}
                for m in metas:
                    counts[m["env"]] = counts.get(m["env"], 0) + 1
                existing = set(sftp.list_files_recursive(dst_dir)) if sftp.is_dir(dst_dir) else set()
                client_items = []
                for m in metas:
                    if m["env"] != "client":
                        continue
                    m["exists"] = m["rel"] in existing
                    client_items.append(m)
                payload = {"total": len(jars), "scanned": len(metas),
                           "counts": counts, "client": client_items,
                           "mods_dir": mods_dir, "dst_dir": dst_dir}
        return json.dumps(payload, ensure_ascii=False)

    def _on_tidy_analyze_done(self, ok: bool, msg: str):
        self.btn_tidy_mods.setEnabled(True)
        self.btn_send.setEnabled(True)
        if not ok:
            self.lbl_status.setText("服务端模组归类失败 ✘")
            winutil.error(self, "读取失败", str(msg))
            return
        try:
            data = json.loads(msg or "{}")
        except Exception:
            data = {}
        if data.get("error"):
            self.lbl_status.setText(str(data["error"]))
            winutil.warn(self, "服务端模组归类", str(data["error"]))
            return
        c = data.get("counts", {})
        summary = (f"服务端 mods 共 {data.get('total', 0)} 个模组，已分析 "
                   f"{data.get('scanned', 0)} 个：仅客户端 {c.get('client', 0)} 个、"
                   f"服务端 {c.get('server', 0)} 个、双端 {c.get('both', 0)} 个、"
                   f"两侧都不必装 {c.get('none', 0)} 个、"
                   f"未判定 {c.get('unknown', 0)} 个。")
        items = data.get("client") or []
        if not items:
            self.lbl_status.setText(summary + "没有需要搬移的客户端模组。")
            winutil.info(self, "服务端模组归类",
                         summary + "\n\n没有判定为「仅客户端」的模组，无需搬移。")
            return
        lines = [f"{it['rel']}（{it['source']}）"
                 + ("［客户端目录已有，将覆盖］" if it.get("exists") else "")
                 for it in items]
        text = (f"{summary}\n\n以下 {len(items)} 个模组判定为「仅客户端」，将从\n"
                f"{data.get('mods_dir')}\n搬到\n{data.get('dst_dir')}/：")
        if not winutil.confirm_list(self, "确认搬移客户端模组", text, lines,
                                    ok_label="开始搬移"):
            self.lbl_status.setText("已取消服务端模组归类（未搬移任何文件）。")
            return
        self.btn_tidy_mods.setEnabled(False)
        self.btn_send.setEnabled(False)
        worker = Worker(self._tidy_move_worker, items)
        worker.progress.connect(self._on_tidy_progress)
        worker.done.connect(self._on_tidy_move_done)
        self._worker = worker
        worker.start()

    def _tidy_move_worker(self, items, progress_cb=None) -> str:
        """阶段 2：把确认的「仅客户端」模组从服务端 mods 搬到客户端文件目录（服务端内移动）。"""
        mods_dir = SFTPManager.join(self.config.server_root, "mods")
        dst_dir = SFTPManager.join(self.config.files_dir, "mods")
        moved: list[str] = []
        failed: list[str] = []
        with SFTPManager(self.config.host(), self.config.port(),
                         self.config.username(), self.config.password()) as sftp:
            sftp.mkdirs(dst_dir)
            for i, it in enumerate(items):
                rel = it["rel"]
                if progress_cb:
                    progress_cb(i, len(items), f"搬移 {rel}")
                dst = SFTPManager.join(dst_dir, rel)
                try:
                    parent = dst.rsplit("/", 1)[0]
                    if parent:
                        sftp.mkdirs(parent)  # 模组子目录（mods/子目录/xx.jar）保持原结构
                    sftp.move(SFTPManager.join(mods_dir, rel), dst)
                    moved.append(rel)
                except Exception as exc:
                    log.warning("搬移失败 %s: %s", rel, exc)
                    failed.append(f"{rel}：{exc}")
        if moved:
            try:
                update_client_sources(sftp, self.config.todo_dir,
                                      remove=[f"mods/{rel}" for rel in moved])
            except Exception as exc:
                log.warning("更新客户端分发清单失败: %s", exc)
        return json.dumps({"moved": moved, "failed": failed}, ensure_ascii=False)

    def _on_tidy_move_done(self, ok: bool, msg: str):
        self.btn_tidy_mods.setEnabled(True)
        self.btn_send.setEnabled(True)
        if not ok:
            self.lbl_status.setText("服务端模组归类失败 ✘")
            winutil.error(self, "搬移失败", str(msg))
            return
        try:
            data = json.loads(msg or "{}")
        except Exception:
            data = {}
        moved = data.get("moved") or []
        failed = data.get("failed") or []
        # 搬走的模组标注为「客户端」：下次发送只发客户端目录，不会再传回服务端 mods
        for rel in moved:
            self._overrides[f"mods/{rel}"] = "client"
        if moved:
            self.config.target_overrides = dict(self._overrides)
        log.info("服务端模组归类完成：搬移 %d 个，失败 %d 个", len(moved), len(failed))
        text = f"已把 {len(moved)} 个客户端模组搬到客户端文件目录的 mods 下，并标注为「客户端」。"
        if failed:
            text += f"\n\n失败 {len(failed)} 个：\n" + "\n".join(failed[:20])
            if len(failed) > 20:
                text += f"\n…另有 {len(failed) - 20} 个，详见日志。"
        self.lbl_status.setText(text.splitlines()[0])
        if failed:
            winutil.warn(self, "服务端模组归类", text)
        else:
            winutil.info(self, "服务端模组归类", text)
        if moved:
            self._auto_detect()  # 重新读取服务端目录树，刷新差异

    # ---------- 发送 ----------
    @staticmethod
    def _is_mod_jar(rel: str) -> bool:
        """是否 mods 目录下的模组 jar（上传前需要检测运行环境的对象）。"""
        return rel.split("/", 1)[0].lower() == "mods" and rel.lower().endswith(".jar")

    def _send(self):
        """发送入口：先对本次要上传的模组做一遍运行环境检测，再确认发送。

        检测的目的：确保客户端模组只进客户端文件目录（client_files/mods），
        服务端模组只进服务端 mods，不让客户端模组被误传进服务端 mods。
        """
        uploads, deletes, deletes_client, _obsolete, _renames = self._collect_actions()
        if not uploads and not deletes and not deletes_client:
            winutil.warn(self, "提示",
                         "没有勾选任何操作。\n\n勾选「新增/更新/改名」= 上传（按目标，改名同时删除旧文件）；\n"
                         "勾选「旧版残留/服务端独有」= 从服务端删除。")
            return
        mods = [rel for rel, _ in uploads if self._is_mod_jar(rel)]
        if not mods:
            self._confirm_and_send()
            return
        self.btn_send.setEnabled(False)
        self.btn_scan.setEnabled(False)
        self.lbl_status.setText(f"上传前检测：正在分析 {len(mods)} 个模组的运行环境…")
        worker = Worker(self._presend_env_worker, mods)
        worker.progress.connect(self._on_analyze_progress)
        worker.done.connect(self._on_presend_env_done)
        self._worker = worker
        worker.start()

    def _presend_env_worker(self, rels, progress_cb=None) -> str:
        """上传前检测：对本次要上传的 mods 下 .jar 逐个判定运行环境。

        先用本地 jar 元数据判定；元数据判不出的（Forge / NeoForge 等）再查 MC 百科
        （走 enrich_online，有整体超时，断网时不会卡住发送）。
        返回 JSON：[{"rel", "c", "s", "env", "source"}]，env 为按开关算出的发送目标。
        """
        root = self.config.local_mc_dir
        total = len(rels)
        results: list[dict] = []
        for i, rel in enumerate(rels):
            path = os.path.join(root, *rel.split("/"))
            fname = rel.rsplit("/", 1)[-1]
            if progress_cb:
                progress_cb(i, total, f"检测 {fname}")
            try:
                c_state, s_state, source = jar_environment(path)
            except Exception as exc:
                c_state, s_state, source = SIDE_UNKNOWN, SIDE_UNKNOWN, f"读取失败：{exc}"
            item = {"rel": rel, "name": mod_display_name(path, fname)}
            item.update(self._env_fields(c_state, s_state, source))
            results.append(item)

        if any(r["c"] == SIDE_UNKNOWN and r["s"] == SIDE_UNKNOWN for r in results):
            if progress_cb:
                progress_cb(total, total, "正在结合 MC 百科标注…")
            self._enrich_env(results)

        counts: dict[str, int] = {}
        for r in results:
            counts[r["env"]] = counts.get(r["env"], 0) + 1
        log.info("上传前模组环境检测：共 %d 个（仅客户端 %d / 仅服务端 %d / 双端 %d / "
                 "两侧都不必装 %d / 未判定 %d）",
                 total, counts.get("client", 0), counts.get("server", 0),
                 counts.get("both", 0), counts.get("none", 0), counts.get("unknown", 0))
        return json.dumps([{k: r[k] for k in ("rel", "c", "s", "env", "source")}
                           for r in results], ensure_ascii=False)

    def _apply_env_corrections(self, results: list[dict]) -> tuple[list[dict], list[dict]]:
        """按运行环境结果纠正模组目标，返回 (changes, unsure)。

        - 未手动标注：自动纠正并写进「自动纠正」记录（「仅客户端」→ 只发客户端目录；
          「仅服务端」→ 只发服务端），右键「恢复自动标注」可撤销；
          记录与手动标注分开存，下次检测仍可覆盖（不会把自动结果锁成手动标注）；
        - 已手动标注但与环境不符：不自动改，仅在返回里标出提醒（manual=True）；
        - unsure：运行环境没判定出来（或两侧都不必装）、却会被发到服务端 mods 的模组——
          正是「客户端模组可能被误传到服务端」的风险点，必须让用户在确认框里看到，
          不能静默放过。
        """
        by_rel = {r["rel"]: r for r in results}
        changes: list[dict] = []
        unsure: list[dict] = []
        for row in self._rows:
            info = by_rel.get(row["rel"])
            if not info:
                continue
            fname = row["rel"].rsplit("/", 1)[-1].lower()
            self._env_results[fname] = info["env"]
            self._env_sources[fname] = info["source"]
            self._env_summaries[fname] = side_summary(info["c"], info["s"])
            want = info["env"]
            if row.get("manual"):
                if want in ("client", "server", "both") and want != row.get("target"):
                    changes.append({"rel": row["rel"], "old": row.get("target", "both"),
                                    "new": want, "summary": side_summary(info["c"], info["s"]),
                                    "source": info["source"], "manual": True})
                continue
            if want not in ("client", "server", "both"):
                # 未判定 / 两侧都不必装：只有「即将发到服务端 mods」才有风险，需用户确认
                if row.get("target") in ("both", "server"):
                    unsure.append({"rel": row["rel"], "target": row.get("target", "both"),
                                   "summary": side_summary(info["c"], info["s"]),
                                   "source": info["source"]})
                continue
            if want == row.get("target"):
                continue
            changes.append({"rel": row["rel"], "old": row.get("target", "both"),
                            "new": want, "summary": side_summary(info["c"], info["s"]),
                            "source": info["source"], "manual": False})
            self._auto_targets[row["rel"]] = want
        if any(not c["manual"] for c in changes):
            self.config.auto_targets = dict(self._auto_targets)
            for row in self._rows:
                target, manual = self._effective_target(row["rel"])
                row["target"], row["manual"] = target, manual
        return changes, unsure

    def _on_presend_env_done(self, ok: bool, msg: str):
        """检测完成：先按结果纠正目标，再把检查结论并入发送确认。"""
        self.btn_send.setEnabled(True)
        self.btn_scan.setEnabled(True)
        if not ok:
            self.lbl_status.setText("上传前模组环境检测失败 ✘")
            winutil.error(self, "检测失败", str(msg))
            return
        try:
            results = json.loads(msg or "[]")
        except Exception:
            results = []
        changes, unsure = self._apply_env_corrections(results)
        self._refresh_tree()  # 目标列 / 分析结果列按纠正后的结果刷新
        corrected = [c for c in changes if not c["manual"]]
        conflicts = [c for c in changes if c["manual"]]
        if corrected:
            log.info("上传前已按运行环境纠正 %d 个模组目标：%s", len(corrected),
                     "；".join(f"{c['rel']} {c['old']}→{c['new']}" for c in corrected))
        if unsure:
            log.warning("上传前有 %d 个模组运行环境未判定，且目标含服务端：%s",
                        len(unsure), "；".join(u["rel"] for u in unsure))
        if not changes and not unsure:
            self.lbl_status.setText("上传前检查：模组运行环境与目标一致 ✔")
        elif not changes:
            self.lbl_status.setText(
                f"上传前检查：{len(unsure)} 个模组的运行环境未判定，"
                "将在确认框里列出（目标含服务端，请确认）")
        self._confirm_and_send(corrected, conflicts, unsure)

    def _confirm_and_send(self, corrected=None, conflicts=None, unsure=None):
        """收集勾选的操作 → 二次确认（含上传前检查结论）→ 开始发送。"""
        corrected = corrected or []
        conflicts = conflicts or []
        unsure = unsure or []
        uploads, deletes, deletes_client, obsolete_n, renames = self._collect_actions()
        if not uploads and not deletes and not deletes_client:
            winutil.warn(self, "提示",
                         "没有勾选任何操作。\n\n勾选「新增/更新/改名」= 上传（按目标，改名同时删除旧文件）；\n"
                         "勾选「旧版残留/服务端独有」= 从服务端删除。")
            return
        lines = []
        if uploads:
            server_n = sum(1 for _, t in uploads if t in ("server", "both"))
            client_n = sum(1 for _, t in uploads if t == "client")
            lines.append(f"【上传】共 {len(uploads)} 个文件")
            lines.append(f"· 服务端 {self.config.server_root}：{server_n} 个"
                         f"（双端只存这一份）")
            lines.append(f"· 客户端 {self.config.files_dir}：{client_n} 个")
            if renames:
                lines.append(f"· 其中改名 {len(renames)} 个（上传新文件名 + 删除旧文件）")
        del_n = len(deletes) + len(deletes_client)
        if del_n:
            if obsolete_n:
                lines.append(f"【删除】{del_n} 个文件（其中旧版残留 / 临时备份 {obsolete_n} 个）")
            else:
                lines.append(f"【删除】{del_n} 个服务端独有 / 改名旧文件 / 重复副本")
        dup_checked = [r for r in self._rows
                       if r.get("checked") and r["status"] == "dup"]
        dup_conflict_n = sum(1 for r in self._rows if r["status"] == "dup_conflict")
        if dup_checked:
            dup_bytes = sum(int(r.get("size") or 0) for r in dup_checked)
            lines.append(
                f"【清理重复副本】{len(dup_checked)} 个（同一文件不再两边各存一份，"
                f"约 {fmt_size(dup_bytes)}）")
        if dup_conflict_n:
            lines.append(
                f"注意：{dup_conflict_n} 个重复副本内容不一致，默认不勾选，"
                "请先人工核对哪份最新")
        if self.config.history_enabled:
            max_mb = self.config.history_max_mb
            lines.append(
                f"【历史版本】删除 / 替换前会先备份到服务器"
                f"（每条路径保留最近 {self.config.history_keep} 个，"
                f"上限 {max_mb if max_mb > 0 else '不限'} MB）")
        head = ""
        if corrected:
            head += (f"上传前检查：{len(corrected)} 个模组的目标与运行环境不符，"
                     f"已自动纠正为「该去的位置」：\n\n")
        if conflicts:
            head += (f"注意：{len(conflicts)} 个模组有手动标注，与运行环境不符，"
                     f"未自动修改（按手动标注发送）：\n\n")
        if unsure:
            head += (f"注意：{len(unsure)} 个模组的运行环境没能判定（元数据未标注、"
                     f"MC 百科也查不到），当前目标会让它们进服务端 mods。\n"
                     f"如果其中有「仅客户端」的模组，请点「取消上传」，"
                     f"在列表里右键改成「仅客户端」后再发：\n\n")
        text = f"{head}即将把勾选的操作发送到服务器：\n\n" + "\n".join(lines) + "\n\n是否继续？"
        items = [
            f"{c['rel']}　{c['summary']}　→ {TARGET_LABELS.get(c['new'], c['new'])}"
            f"（原：{TARGET_LABELS.get(c['old'], c['old'])}；{c['source']}）"
            + ("　[手动标注，未改动]" if c["manual"] else "")
            for c in (corrected + conflicts)
        ]
        items += [
            f"{u['rel']}　{u['summary']}　按「{TARGET_LABELS.get(u['target'], u['target'])}」发送"
            f"（未判定：{u['source']}）"
            for u in unsure
        ]
        if items:
            ok = winutil.confirm_list(self, "上传前检查：模组该去的位置", text, items,
                                      ok_label="按检查结果继续发送", cancel_label="取消上传")
        else:
            ok = winutil.confirm(self, "确认发送", text)
        if not ok:
            self.lbl_status.setText("已取消发送（未做任何改动）。")
            return
        self.btn_send.setEnabled(False)
        self.btn_scan.setEnabled(False)
        worker = Worker(self._send_worker, uploads, deletes, deletes_client, renames)
        worker.progress.connect(self._on_progress)
        worker.done.connect(self._on_send_done)
        self._worker = worker
        worker.start()

    def _remote_disp(self, remote: str) -> str:
        """远程路径显示：服务端文件相对 server_root，客户端文件带 client_files/ 前缀。"""
        for root, prefix in ((self.config.server_root, ""),
                             (self.config.files_dir, "client_files/")):
            base = root.rstrip("/") + "/"
            if remote.startswith(base):
                return prefix + remote[len(base):]
        return remote

    def _send_worker(self, uploads, deletes, deletes_client, renames=None,
                     progress_cb=None) -> str:
        """按目标上传/删除，并保证「一个文件只存一份」。

        存放位置（单份存储）：
        - 双端：只放服务端运行目录（server_root）；客户端从服务端目录直接下载，
          不再复制到 client_files。上传后会清理客户端仓库里的同名旧副本；
        - 服务端：只放 server_root；客户端仓库里的同名旧副本同样清理；
        - 客户端：只放 files_dir；服务端 mods 里的同名旧副本同样清理。

        清理重复副本时更新待办目录的「客户端分发清单」（client_sources.json）：
        双端文件登记为「由服务端目录直接下发」，其余移除；并同步自动同步策略的
        server_files，保证两条同步链路都从文件的唯一位置读取。

        删除分两类：deletes 删除 server_root 下的文件，deletes_client 删除 files_dir 下的文件
        （client_files/ 前缀 / 改名旧文件）。
        进度消息显示远程目标路径（相对服务端根目录），
        客户端的一律带 client_files 前缀，避免与本地相对路径混淆。
        改名项（renames: 新 rel → 旧 rel）的进度显示为「改名 旧 → 新」。

        开启了「历史版本」时：替换/删除前先把旧文件移动（或下载后上传）到
        `{files_dir}/.mc-sync-history`，再执行删除/上传；备份失败的条目会跳过，
        绝不在没有备份的情况下做破坏性操作。
        """
        renames = renames or {}
        total = len(uploads) * 2 + len(deletes) + len(deletes_client)
        root = self.config.local_mc_dir
        server_root = self.config.server_root
        client_dir = self.config.files_dir
        todo_dir = self.config.todo_dir
        history_on = bool(self.config.history_enabled)
        keep_n = self.config.history_keep
        max_mb = self.config.history_max_mb
        archived = 0
        pruned: list[dict] = []
        skipped: list[str] = []
        cleaned = 0
        done = 0
        add_sources: list[str] = []
        rm_sources: list[str] = []
        store = None
        with SFTPManager(self.config.host(), self.config.port(),
                         self.config.username(), self.config.password()) as sftp:
            if history_on:
                store = HistoryStore(sftp, client_dir)
            try:
                def archive_before_write(remote: str, side: str, rel: str,
                                         reason: str) -> bool:
                    """替换/删除前备份旧文件；返回是否可以继续做破坏性操作。"""
                    nonlocal archived
                    if store is None:
                        return True
                    if store.archive(remote, side, rel, reason):
                        archived += 1
                        return True
                    skipped.append(
                        f"{self._remote_disp(remote)}（旧文件备份失败，已跳过）")
                    return False

                for rel, target in uploads:
                    local = os.path.join(root, rel)
                    old = renames.get(rel, "")
                    dest = client_dir if target == "client" else server_root
                    side = "client" if target == "client" else "server"
                    remote = TodoManifest.remote_source_path(sftp, dest, rel)
                    if sftp.exists(remote) and not sftp.is_dir(remote):
                        if not archive_before_write(remote, side, rel, "替换旧版"):
                            continue
                    done += 1
                    sftp.upload(local, remote)
                    if target == "both":
                        add_sources.append(rel)
                    else:
                        rm_sources.append(rel)
                    if progress_cb:
                        label = TARGET_LABELS.get(target, target)
                        if old:
                            msg = (f"改名 {old} → {self._remote_disp(remote)}"
                                   f"（{label}）")
                        else:
                            msg = (f"上传 {self._remote_disp(remote)}"
                                   f"（{label}）")
                        progress_cb(done, total, msg)

                rename_olds = {o[len("client_files/"):] if o.startswith("client_files/") else o
                               for o in renames.values()}
                for rel, is_client in ([(r, False) for r in deletes]
                                       + [(r, True) for r in deletes_client]):
                    # 硬防护：服务端根目录下的顶层文件（start.sh 等）绝不删除
                    if "/" not in rel:
                        log.warning("拒绝删除服务端顶层文件: %s", rel)
                        continue
                    done += 1
                    dest = client_dir if is_client else server_root
                    remote = TodoManifest.remote_source_path(sftp, dest, rel)
                    if sftp.is_dir(remote):
                        sftp.delete_dir(remote)
                    else:
                        reason = "改名旧文件" if rel in rename_olds else "删除旧文件"
                        if not archive_before_write(
                                remote, "client" if is_client else "server",
                                rel, reason):
                            continue
                        if store is None:
                            sftp.delete(remote)
                    if is_client:
                        # 删掉的是客户端仓库那份：若服务端运行目录里还有同一文件，
                        # 说明它现在是「只存服务端一份、直接下发」→ 登记分发清单，
                        # 而不是从清单里移除（否则发布待办会以为它被删了）。
                        other = TodoManifest.remote_source_path(sftp, server_root, rel)
                        keep_server = (sftp.exists(other)
                                       and not sftp.is_dir(other)
                                       and self._effective_target(rel)[0] == "both")
                        if keep_server:
                            add_sources.append(rel)
                        else:
                            rm_sources.append(rel)
                    else:
                        rm_sources.append(rel)
                    if progress_cb:
                        head = "改名：删除旧文件" if rel in rename_olds else "删除"
                        progress_cb(done, total, f"{head} {self._remote_disp(remote)}")

                # 单份存储：清理「另一个位置」上的同名副本。
                # 例子：双端模组以前在 client_files/mods 里还留着一份 → 删掉它，
                # 客户端改从服务端 mods 下载；客户端模组误传进服务端 mods → 删掉服务端那份。
                already_deleted = ({(True, r) for r in deletes_client}
                                   | {(False, r) for r in deletes})
                for rel, target in uploads:
                    if "/" not in rel:
                        continue
                    if target == "client":
                        other_dir, other_is_client, side = server_root, False, "server"
                        reason = "客户端模组不应留在服务端"
                    else:  # both / server：客户端仓库那份是多余的
                        other_dir, other_is_client, side = client_dir, True, "client"
                        reason = "双端文件只存服务端一份"
                    if (other_is_client, rel) in already_deleted:
                        continue
                    remote = TodoManifest.remote_source_path(sftp, other_dir, rel)
                    if not sftp.exists(remote) or sftp.is_dir(remote):
                        continue
                    if not archive_before_write(remote, side, rel, reason):
                        continue
                    if store is None:
                        sftp.delete(remote)
                    cleaned += 1
                    done += 1
                    if progress_cb:
                        progress_cb(done, total,
                                    f"清理重复副本 {self._remote_disp(remote)}")

                # 更新「客户端分发清单」：双端文件 → 服务端目录直接下发；其余移除。
                try:
                    final_sources = update_client_sources(
                        sftp, todo_dir, add=add_sources, remove=rm_sources)
                    sync_policy_server_files(sftp, todo_dir, final_sources)
                except Exception as exc:
                    log.warning("更新客户端分发清单失败（服务端文件已处理）: %s", exc)

                if store is not None:
                    pruned = store.prune(keep_n, max_mb)
            finally:
                if store is not None and store.dirty:
                    try:
                        store.save()
                    except Exception as exc:
                        log.warning("保存历史索引失败: %s", exc)
        parts = [f"已上传 {len(uploads)} 个、删除 {len(deletes) + len(deletes_client)} 个。"]
        if cleaned:
            parts.append(
                f"单份存储：清理了 {cleaned} 个「另一个位置」上的重复副本"
                f"（同一文件不再两边各存一份，客户端改从唯一位置读取）。")
        if add_sources:
            parts.append(f"客户端分发清单：{len(add_sources)} 个文件由服务端目录直接下发。")
        if store is not None:
            parts.append(
                f"历史版本：备份 {archived} 个旧文件"
                f"（每条路径保留最近 {keep_n} 个，"
                f"上限 {max_mb if max_mb > 0 else '不限'} MB）。")
            if pruned:
                parts.append(f"按策略清理旧历史 {len(pruned)} 条。")
        if skipped:
            parts.append(
                f"有 {len(skipped)} 个文件因备份失败已跳过（未做破坏性操作）：\n"
                + "\n".join(skipped[:20]))
        return "\n".join(parts)
    def _on_progress(self, current, total, message):
        self.lbl_status.setText(fmt_progress(current, total, message, "发送进度"))

    def _on_send_done(self, ok: bool, msg: str):
        self.btn_send.setEnabled(True)
        self.btn_scan.setEnabled(True)
        if self.status_cb:
            self.status_cb(ok)
        if not ok:
            self.lbl_status.setText("发送失败 ✘")
            winutil.error(self, "发送失败", f"发送过程中发生错误：\n{msg}")
            return
        self.lbl_status.setText("发送完成 ✔")
        winutil.info(self, "发送完成", msg)
        log.info("更新服务端发送完成: %s", msg)
        # 发送后自动重建快照 + 重新对比
        self._auto_detect()
