# -*- coding: utf-8 -*-
"""服务端 - 发布待办页：检测要下发给客户端的文件改动，选择是否发布到客户端。

**本页只管一件事：要发什么给客户端。** 来源有两处：

- ``client_files``（客户端文件目录）：仅客户端模组、资源包、配置等「只给客户端」的文件；
  服务端不加载它们，所以不能塞进服务端 mods。
- 服务端运行目录（``server_root``，如 ``mods``）：**双端文件只存一份**在这里（服务端
  必须加载）；待办清单里记录它的绝对路径，客户端直接从服务端目录下载，不再复制一份到
  client_files（详见 ``app_common/client_sources.py``）。

- 每次打开本页都**实时读取服务器上的上述两处目录**（服主可能绕过本工具直接往服务器
  加文件，只看本地快照会漏），再与「上次发布基线」对比，列出全部新增/替换/改名/删除。
- 改动树即任务清单：全部默认启用（发布），右键可禁用（变灰）/重新启用/批注。
- 发布时只把「启用」的改动写入清单；禁用项保持原基线，下次仍会检测出来。
- 发布前会核对源文件仍存在于服务器且大小一致，避免发布客户端下载不到的坏任务。
"""
import fnmatch
import json
import os
import re
import time
from datetime import datetime

from PySide6.QtCore import QUrl, Qt
from PySide6.QtGui import QBrush, QColor, QDesktopServices, QFont
from PySide6.QtWidgets import (
    QApplication,
    QCheckBox,
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QGroupBox,
    QHBoxLayout,
    QHeaderView,
    QInputDialog,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QMenu,
    QPushButton,
    QTreeWidgetItem,
    QVBoxLayout,
    QWidget,
)

from app_common import winutil
from app_common.c2c import abs_c2c_dir
from app_common.client_sources import load as load_client_sources
from app_common.client_sources import update as update_client_sources
from app_common.constants import config_dir
from app_common.file_hash import hash_remote_parallel
from app_common.logger import get_logger
from app_common.mcmod_link import add_mcmod_menu_actions, mod_search_name
from app_common.mod_links import add_store_pages_menu
from app_common.sftp import SFTPError, SFTPManager
from app_common.snapshot import load_snapshot, normalize_files, save_snapshot
from app_common.snapshot_dialog import SnapshotHistoryDialog
from app_common.tasks import CATEGORY_LABELS, TaskItem, TodoManifest, safe_target
from app_common.upload_files import list_remote_files
from app_common.worker import Worker, fmt_progress

from .remote_tree import SelectTreeWidget

log = get_logger("server.todo_page")

# 服务端改动状态：new=新增（绿）、update=修改/替换（橙）、rename=改名（蓝）、
# deleted=删除（红）、obsolete=删除/旧版残留（红）。
# 文案与服务端另一页、客户端保持一致，统一用「新增 / 修改 / 删除」表达。
CHANGE_LABELS = {"new": "新增", "update": "修改（替换）", "rename": "改名（替换）",
                 "deleted": "删除", "obsolete": "删除（旧版残留）"}
CHANGE_COLORS = {"new": "#2e9e5b", "update": "#e08c3a",
                 "rename": "#1e88e5",
                 "deleted": "#e53935", "obsolete": "#e53935"}
_STATUS_ORDER = {"new": 0, "update": 1, "rename": 2, "deleted": 3, "obsolete": 4}


# 末尾版本段：-1.0 / -1.20.1 / _2.0 / .1.0 等（不含连字符连接的更多段）
_VERSION_SEG = re.compile(r"[-_.](v?\d[\d.]*)$")


def client_files_from_repo_snapshot(server_id: str) -> dict[str, dict]:
    """从「服务端文件仓库」快照里取出客户端文件目录的内容 → {rel: {"size", "hash"}}。

    「更新服务端」页扫描服务端目录时，会把客户端文件目录以 client_files/ 前缀
    并入快照并回填远程哈希。本页检测时以服务器上的**实时目录**为准，这里的哈希
    只当作「内容相同的提示」复用（省一次远程哈希），不作为文件是否存在的依据。
    快照不存在 / 里面没有 client_files 条目时返回空字典。
    """
    prefix = "client_files/"
    out: dict[str, dict] = {}
    snap_files = normalize_files(load_snapshot(server_id, "repo").get("files", {}))
    for key, meta in snap_files.items():
        if key.startswith(prefix) and len(key) > len(prefix):
            out[key[len(prefix):]] = meta
    return out


def server_files_from_repo_snapshot(server_id: str) -> dict[str, dict]:
    """从「服务端文件仓库」快照里取出**服务端运行目录**的条目 → {rel: {"size", "hash"}}。

    与 ``client_files_from_repo_snapshot()`` 对称：用于「只存服务端一份、直接下发」
    的文件，检测时当作「内容相同的提示」复用哈希（省一次远程哈希），
    不作为文件是否存在的依据（以服务器实时目录为准）。
    """
    out: dict[str, dict] = {}
    snap_files = normalize_files(load_snapshot(server_id, "repo").get("files", {}))
    for key, meta in snap_files.items():
        if key.startswith("client_files/") or "/" not in key:
            continue
        out[key] = meta
    return out


def _mod_group_key(filename: str) -> str:
    """模组分组键：去扩展名并去掉最后一个版本段（a-1.20.1-1.0.jar → a-1.20.1）。"""
    stem = filename.rsplit(".", 1)[0] if "." in filename else filename
    return _VERSION_SEG.sub("", stem).strip().lower()


def _is_distribution_junk(rel: str) -> bool:
    """客户端文件目录里不该下发给客户端的文件：禁用副本与备份残留。

    - ``*.jar.disabled`` / ``*.disabled``：服务端停用的模组，装了客户端也读不到，
      发给客户端只会多下载一份；
    - ``*.bak`` / ``*.bak-时间戳`` / ``*.old`` / ``*.temp`` / ``*.new`` / ``*~``：
      历史备份/临时文件。
    """
    name = rel.rsplit("/", 1)[-1].lower()
    if name.endswith(".disabled"):
        return True
    if name.endswith("~"):
        return True
    for part in (".bak", ".old", ".temp", ".tmp", ".new"):
        if part in name:
            return True
    return False


def _mod_version_key(filename: str) -> tuple:
    """模组版本数字元组（比较新旧，如 2.0 > 1.0）；无版本段返回 (0,)。"""
    stem = filename.rsplit(".", 1)[0] if "." in filename else filename
    m = _VERSION_SEG.search(stem)
    if not m:
        return (0,)
    return tuple(int(x) for x in re.findall(r"\d+", m.group(1)))


# ---------- 本地持久化：禁用项 + 批注（每台服务器独立） ----------
def _todo_state_path(server_id: str) -> str:
    d = config_dir() / "snapshots"
    d.mkdir(parents=True, exist_ok=True)
    return str(d / f"todo_{server_id}.json")


def _load_todo_state(server_id: str) -> dict:
    path = _todo_state_path(server_id)
    if not os.path.exists(path):
        return {"disabled": set(), "notes": {}}
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
        return {
            "disabled": set(data.get("disabled") or []),
            "notes": {k: v for k, v in (data.get("notes") or {}).items() if v},
        }
    except Exception as exc:
        log.warning("读取待办状态失败: %s", exc)
        return {"disabled": set(), "notes": {}}


def _save_todo_state(server_id: str, state: dict) -> None:
    try:
        with open(_todo_state_path(server_id), "w", encoding="utf-8") as f:
            json.dump({"disabled": sorted(state["disabled"]),
                       "notes": state["notes"]}, f, ensure_ascii=False)
    except OSError as exc:
        log.warning("保存待办状态失败: %s", exc)


# ---------- 检测哈希缓存（避免每次检测都全量下载确认「大小相同」的文件） ----------
def _hash_cache_path(server_id: str) -> str:
    d = config_dir() / "snapshots"
    d.mkdir(parents=True, exist_ok=True)
    return str(d / f"hash_cache_{server_id}.json")


def _load_hash_cache(server_id: str) -> dict:
    path = _hash_cache_path(server_id)
    if not os.path.exists(path):
        return {}
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except Exception as exc:
        log.warning("读取检测哈希缓存失败: %s", exc)
        return {}


def _save_hash_cache(server_id: str, cache: dict) -> None:
    try:
        with open(_hash_cache_path(server_id), "w", encoding="utf-8") as f:
            json.dump(cache, f, ensure_ascii=False)
    except OSError as exc:
        log.warning("保存检测哈希缓存失败: %s", exc)


class TodoPage(QWidget):
    def __init__(self, config, status_cb=None, parent=None):
        super().__init__(parent)
        self.config = config
        self.status_cb = status_cb
        self._worker = None
        self._detecting = False
        self._auto_mode = False
        self._last_auto_detect = 0.0
        self._rows: list[dict] = []
        self._state = _load_todo_state(self.config.current_id())
        self._shared_tasks: list[dict] = []  # 共享文件下载任务 [{rel, target, category}]
        self._build()
        self._refresh_pub_snap()

    # ---------- 界面 ----------
    def _build(self):
        layout = QVBoxLayout(self)
        layout.setContentsMargins(16, 16, 16, 16)
        layout.setSpacing(12)

        head = QHBoxLayout()
        head.addWidget(QLabel("版本号："))
        self.ed_version = QLineEdit()
        self.ed_version.setPlaceholderText("自定义版本号，如 hotfix-1.0.2")
        self.ed_version.setText(f"hotfix-{datetime.now().strftime('%m%d-%H%M')}")
        head.addWidget(self.ed_version, 1)
        self.lbl_time = QLabel("创建时间：—")
        self.lbl_time.setObjectName("muted")
        head.addWidget(self.lbl_time)
        layout.addLayout(head)

        # 发布设置：可选 / 静默 / 发布说明 / 共享文件下载任务
        opt_row = QHBoxLayout()
        self.chk_optional = QCheckBox("本批待办为可选（客户端可勾选跳过）")
        self.chk_silent = QCheckBox("静默下载应用（客户端后台执行，不弹窗打扰）")
        opt_row.addWidget(self.chk_optional)
        opt_row.addWidget(self.chk_silent)
        opt_row.addSpacing(10)
        opt_row.addWidget(QLabel("发布说明："))
        self.ed_note = QLineEdit()
        self.ed_note.setPlaceholderText("可选：本次发布的说明（时间自动记录，随待办下发展示给客户端）")
        opt_row.addWidget(self.ed_note, 1)
        layout.addLayout(opt_row)

        shared_row = QHBoxLayout()
        self.btn_add_shared = QPushButton("添加共享下载任务…")
        self.btn_add_shared.setToolTip("从 .upload_files 共享区选择文件，作为「下载安装」待办发布给客户端")
        self.btn_add_shared.clicked.connect(self._add_shared_task)
        self.btn_remove_shared = QPushButton("移除选中")
        self.btn_remove_shared.setToolTip("移除选中的共享下载任务")
        self.btn_remove_shared.clicked.connect(self._remove_shared_task)
        shared_row.addWidget(self.btn_add_shared)
        shared_row.addWidget(self.btn_remove_shared)
        self.list_shared_tasks = QListWidget()
        self.list_shared_tasks.setMaximumHeight(84)
        self.list_shared_tasks.setSelectionMode(QListWidget.ExtendedSelection)
        shared_row.addWidget(self.list_shared_tasks, 1)
        layout.addLayout(shared_row)

        # 客户端分发检测：改动树即任务清单，全部默认发布，右键可禁用/批注
        detect_box = QGroupBox(
            "发布给客户端的内容（客户端仓库 client_files + 服务端运行目录里只存一份的"
            "双端文件，与上次发布基线对比；全部默认发布，右键可禁用 / 批注，"
            "Ctrl/Shift 多选、Ctrl+Shift+A 反选）")
        dv = QVBoxLayout(detect_box)
        dv.setSpacing(6)

        head_row = QHBoxLayout()
        self.lbl_pub_snap = QLabel("上次发布快照：无")
        self.lbl_pub_snap.setObjectName("muted")
        head_row.addWidget(self.lbl_pub_snap, 1)
        self.btn_snapshots = QPushButton("发布历史 / 回滚…")
        self.btn_snapshots.setToolTip(
            "查看每次发布给客户端的客户端内容历史时间点\n"
            "选中一个时间点可预览「回滚后会怎样」，并可一键把客户端内容回滚到该时间点\n"
            "（回滚后回到本页检测 → 发布，客户端即回到那个状态）")
        self.btn_snapshots.clicked.connect(self._open_snapshots)
        head_row.addWidget(self.btn_snapshots)
        self.ed_search = QLineEdit()
        self.ed_search.setPlaceholderText("搜索名称（支持 * 通配）")
        self.ed_search.setClearButtonEnabled(True)  # 一键清空搜索
        self.ed_search.setMaximumWidth(240)
        head_row.addWidget(self.ed_search)
        head_row.addWidget(QLabel("排序："))
        self.cb_sort = QComboBox()
        self.cb_sort.addItem("按名称", "name")
        self.cb_sort.addItem("按状态", "status")
        head_row.addWidget(self.cb_sort)
        self.btn_sort_dir = QPushButton("↓ 正序")
        self.btn_sort_dir.setCheckable(True)
        self.btn_sort_dir.setToolTip("切换正序 / 倒序")
        head_row.addWidget(self.btn_sort_dir)
        self.btn_detect = QPushButton("重新检测")
        head_row.addWidget(self.btn_detect)
        dv.addLayout(head_row)

        self.changes_tree = SelectTreeWidget()
        self.changes_tree.setColumnCount(3)
        self.changes_tree.setHeaderLabels(["文件 / 文件夹", "变更", "说明"])
        self.changes_tree.setRootIsDecorated(True)  # 保留展开三角标注
        self.changes_tree.setMinimumHeight(300)
        ch = self.changes_tree.header()
        ch.setSectionsMovable(True)
        ch.setSectionResizeMode(0, QHeaderView.Stretch)
        ch.setSectionResizeMode(1, QHeaderView.ResizeToContents)
        ch.setSectionResizeMode(2, QHeaderView.Stretch)
        self.changes_tree.setContextMenuPolicy(Qt.CustomContextMenu)
        self.changes_tree.customContextMenuRequested.connect(self._on_changes_menu)
        dv.addWidget(self.changes_tree, 1)
        layout.addWidget(detect_box, 1)

        pub_row = QHBoxLayout()
        self.lbl_status = QLabel("")
        self.lbl_status.setObjectName("muted")
        self.lbl_status.setWordWrap(True)
        pub_row.addWidget(self.lbl_status, 1)
        self.btn_ignore = QPushButton("本次不发布（全部禁用）")
        self.btn_ignore.setToolTip(
            "把当前检测到的改动全部标记为「本次不发布」（不上传也不下发）。\n"
            "这些文件随后**不再参与检测**：下次检测既不比对也不计算远程哈希，\n"
            "检测更快。可随时通过「恢复已禁用项」把它们放回检测范围。")
        self.btn_ignore.clicked.connect(self._ignore_all)
        self.btn_republish = QPushButton("恢复已禁用项")
        self.btn_republish.setToolTip("把已禁用的改动恢复为可发布（下次发布会一起下发给客户端）")
        self.btn_republish.clicked.connect(self._republish_all)
        self.btn_publish = QPushButton("发布到服务器")
        self.btn_publish.setObjectName("primary")
        pub_row.addWidget(self.btn_ignore)
        pub_row.addWidget(self.btn_republish)
        pub_row.addWidget(self.btn_publish)
        layout.addLayout(pub_row)

        self.btn_detect.clicked.connect(lambda: self._detect_changes())
        self.btn_publish.clicked.connect(self._publish)
        self.ed_search.textChanged.connect(lambda _: self._apply_filter())
        self.cb_sort.currentIndexChanged.connect(lambda _: self._re_sort())
        self.btn_sort_dir.toggled.connect(lambda _: self._re_sort())

        self._default_font = QFont(self.changes_tree.font())

    def showEvent(self, event):
        """每次打开本页自动检测一遍服务端改动。

        「文件管理（手动）」页可能刚改过「本次不发布」标记（两处共用同一份状态文件），
        因此检测前先重新读取一次标记，避免沿用旧状态。
        """
        super().showEvent(event)
        self._state = _load_todo_state(self.config.current_id())
        self._auto_detect()

    def reload(self):
        """切换服务器后刷新界面并重新检测。"""
        self._refresh_pub_snap()
        self.changes_tree.clear()
        self._rows = []
        self._state = _load_todo_state(self.config.current_id())
        self._auto_detect(force=True)

    def _auto_detect(self, force: bool = False):
        """自动检测：页面打开 / 切换服务器时调用；5 秒内不重复触发。"""
        if self._detecting:
            return
        if not self.config.host():
            return  # 未配置 SFTP 时静默跳过
        now = time.time()
        if not force and now - self._last_auto_detect < 5:
            return
        self._last_auto_detect = now
        # 自动检测也读取服务器上的真实目录：服主可能通过别的途径（直接 SFTP）
        # 往 client_files 里加了文件，本地快照看不到它们。
        self._detect_changes(auto=True)

    # ---------- 服务端改动检测 ----------
    def _refresh_pub_snap(self):
        """显示上次发布时保存的基线时间（作为改动检测基线）。"""
        snap = load_snapshot(self.config.current_id(), "publish")
        self.lbl_pub_snap.setText(
            f"客户端当前内容基线（上次发布）：{snap.get('saved_at') or '无（首次检测将对比空基线）'}")

    def _open_snapshots(self):
        """打开「发布历史 / 快照」：查看历史时间点，必要时把客户端内容回滚到某个时间点。"""
        dlg = SnapshotHistoryDialog(self, config=self.config)
        dlg.exec()
        if dlg.rolled_back:
            # 内容已回滚 → 立刻重新检测：会列出「删除 / 还原」任务，发布后客户端即回到该状态
            self.lbl_status.setText("已回滚客户端内容，正在重新检测待发布任务…")
            self._detect_changes()
        else:
            self._refresh_pub_snap()

    def _detect_changes(self, auto: bool = False):
        if self._detecting:
            return
        if not self.config.host():
            if not auto:
                winutil.warn(self, "提示", "请先在「SFTP 设置」页填写服务器信息。")
            else:
                self.lbl_status.setText("未配置 SFTP，跳过自动检测")
            return
        self._auto_mode = auto
        self._detecting = True
        self.btn_detect.setEnabled(False)
        self.lbl_status.setText(
            "正在读取服务器客户端文件目录与服务端直接下发的文件，并与上次发布基线对比…")
        worker = Worker(self._detect_worker)
        worker.progress.connect(self._on_detect_progress)
        worker.done.connect(self._on_detect_done)
        self._worker = worker
        worker.start()

    def _on_detect_progress(self, current, total, message):
        self.lbl_status.setText(fmt_progress(current, total, message, "检测客户端改动"))

    def _detect_worker(self, progress_cb=None) -> str:
        """实时扫描服务器客户端文件目录（client_files）与服务端直接下发的文件，
        与上次发布基线对比，返回 JSON。

        两处来源：

        - ``files_dir``（client_files）：客户端文件仓库，照常整目录扫描；
        - 服务端运行目录（``server_root``）里「只存一份、直接下发」的文件：由待办
          目录的 ``client_sources.json`` 指定（C2S 发送双端文件 / 清理重复副本时登记），
          路径为 ``server_root/rel``，**不再复制到 client_files**。

        每行：``{"rel", "status": new|update|rename|deleted|obsolete,
        "root": "client"|"server", "size", "old_rel"?}``。

        判定条件组合（大小 + 哈希）：
        - 基线无 → 新增；
        - 大小不同，或大小相同但哈希不同 → 替换；
        - 当前新增与基线已移除的文件内容相同（大小 + 哈希一致）→ 改名；
        - 基线有、当前无且未配对 → 删除。

        **每次都以服务器上的实际目录为准**（不再复用本地快照）：服主完全可能绕过
        本工具、直接用别的 SFTP/面板往 client_files 里添文件，只看本地快照会漏。
        目录列表本身带修改时间，和哈希缓存里的 (大小, 修改时间) 对得上时直接复用
        哈希；对不上才重新计算远程哈希，因此重复检测不会反复下载已确认的文件。

        已标记「本次不发布」的文件不参与检测：不比对、不算远程哈希，也不会被当成删除。
        """
        server_id = self.config.current_id()
        disabled = set(self._state.get("disabled") or ())
        pub = load_snapshot(server_id, "publish")
        base = normalize_files(pub.get("files", {}))
        snap_client = client_files_from_repo_snapshot(server_id)
        snap_server = server_files_from_repo_snapshot(server_id)
        cache = _load_hash_cache(server_id)

        client_dir = self.config.files_dir
        server_root = self.config.server_root

        with SFTPManager(self.config.host(), self.config.port(),
                         self.config.username(), self.config.password()) as sftp:
            # 1) 实时读取服务器上的 client_files（大小 + 修改时间）
            if not sftp.exists(client_dir):
                if base:
                    # 目录突然不存在：若当成「空目录」会把已发布文件全判成删除，必须中止
                    raise RuntimeError(
                        f"服务器客户端文件目录不存在：{client_dir}\n"
                        "为避免误把已发布文件全部当成「删除」下发，已中止检测。\n"
                        "请检查「服务器设置」里的客户端文件目录是否填写正确。")
                log.info("客户端文件目录尚不存在（首次发布前），按空目录处理: %s",
                         client_dir)
                current: dict[str, dict] = {}
            else:
                current = {rel: {**meta, "root": "client"}
                           for rel, meta in self._scan_client_files(sftp, progress_cb).items()}

            # 2) 服务端运行目录里「只存一份、直接下发」的文件（来源清单登记）
            sources = load_client_sources(sftp, self.config.todo_dir)
            needed = sorted(rel for rel in sources if rel not in current)
            if needed:
                if progress_cb:
                    progress_cb(0, len(needed),
                                f"正在读取服务端直接下发的文件…（{len(needed)} 个）")
                server_meta = self._scan_server_sources(sftp, needed, progress_cb)
                for rel, meta in server_meta.items():
                    root = "server"
                    current[rel] = {**meta, "root": root}
                missing = [rel for rel in needed if rel not in server_meta]
                if missing:
                    log.warning(
                        "客户端分发清单里 %d 个文件在服务端运行目录不存在（按删除处理）：%s",
                        len(missing), "、".join(missing[:10]))
                    # 自动修复清单：确认文件真的不在服务端、也不在客户端仓库里，
                    # 且不在发布基线里（在基线的要按「删除」下发给客户端，暂时保留），
                    # 才把条目从清单移除，避免清单越积越多无效项。
                    stale = []
                    for rel in missing:
                        if rel in base or rel in current:
                            continue
                        if not sftp.exists(SFTPManager.join(server_root, rel)):
                            stale.append(rel)
                    if stale:
                        try:
                            update_client_sources(sftp, self.config.todo_dir,
                                                  remove=stale)
                            log.info("已清理 %d 个失效的客户端分发清单条目", len(stale))
                        except Exception as exc:
                            log.warning("清理失效的分发清单条目失败: %s", exc)
            roots = {rel: meta.get("root", "client") for rel, meta in current.items()}

            def source_path(rel: str) -> str:
                base_dir = server_root if roots.get(rel) == "server" else client_dir
                return TodoManifest.remote_source_path(sftp, base_dir, rel)

            # 「本次不发布」的路径彻底跳过：不比对、不算远程哈希，也不会被当成「已删除」。
            disabled_present = sorted(rel for rel in current if rel in disabled)
            if disabled_present:
                log.info("发布待办检测：跳过 %d 个「本次不发布」的文件", len(disabled_present))
                current = {rel: meta for rel, meta in current.items()
                           if rel not in disabled}

            server_n = sum(1 for rel in current if roots.get(rel) == "server")
            if progress_cb:
                progress_cb(len(current), len(current),
                            f"已读取服务器 {len(current)} 个客户端文件"
                            f"（其中 {server_n} 个由服务端目录直接下发），正在确认内容…")

            # 3) 决定哪些文件需要重新计算哈希
            #    - 缓存里 (大小, 修改时间) 都对得上 → 内容没变，直接用缓存哈希；
            #    - 基线里同名同大小 → 必须重新确认（防止「大小不变、内容被替换」漏检）；
            #    - 基线里没有（新增）→ 只在可能配对成「改名」时才需要哈希。
            cur_hash: dict[str, str] = {}
            need_hash: list[str] = []
            for rel, meta in current.items():
                size = meta["size"]
                bmeta = base.get(rel)
                c = cache.get(rel)
                if (c and int(c.get("size", -1)) == size
                        and int(c.get("mtime", -1)) == meta["mtime"]
                        and c.get("hash")):
                    cur_hash[rel] = c["hash"]
                    continue
                if bmeta is not None and bmeta["size"] == size:
                    need_hash.append(rel)
                    continue
                if bmeta is None:
                    hint = (snap_server if roots[rel] == "server" else snap_client).get(rel)
                    if hint and hint["size"] == size and hint.get("hash"):
                        cur_hash[rel] = hint["hash"]
            deleted_rels = [rel for rel in sorted(base)
                            if rel not in current and rel not in disabled]
            rename_sizes = {base[rel]["size"] for rel in deleted_rels
                            if base[rel].get("hash")}
            for rel, meta in current.items():
                if rel in cur_hash or rel in need_hash:
                    continue
                if base.get(rel) is None and meta["size"] in rename_sizes:
                    need_hash.append(rel)

            if need_hash:
                def on_hash_progress(done: int, count: int, key: str):
                    if progress_cb:
                        progress_cb(done, count, f"计算哈希 {key}")

                cur_hash.update(hash_remote_parallel(
                    sftp, self.config.host(), self.config.port(),
                    self.config.username(), self.config.password(),
                    [(rel, source_path(rel)) for rel in need_hash],
                    on_hash_progress,
                    workers=getattr(self.config, "scan_conns", 4)))

        rows = []
        for rel in sorted(current):
            rsize = current[rel]["size"]
            root = roots[rel]
            bmeta = base.get(rel)
            if bmeta is None:
                rows.append({"rel": rel, "status": "new", "size": rsize,
                             "root": root, "hash": cur_hash.get(rel)})
            elif bmeta["size"] != rsize:
                rows.append({"rel": rel, "status": "update", "size": rsize,
                             "root": root})
            else:
                # 大小相同：基线哈希优先；基线无哈希（旧数据）时用缓存中上次确认的哈希
                bh = bmeta.get("hash")
                if not bh:
                    cc = cache.get(rel)
                    if cc and int(cc.get("size", -1)) == rsize and cc.get("hash"):
                        bh = cc["hash"]
                ch = cur_hash.get(rel)
                if bh and ch and bh != ch:
                    # 大小相同但内容不同 → 替换
                    rows.append({"rel": rel, "status": "update", "size": rsize,
                                 "root": root})
                elif not ch:
                    # 哈希没算出来（网络/服务器限制）：保守按「内容未变」处理，不制造假更新
                    log.warning("发布待办检测：无法确认 %s 的内容哈希，按未变更处理", rel)
                # 否则视为一致，不出行（当前哈希已写入缓存，下次可直接比对）

        # 4) 更新哈希缓存：(rel → 大小/修改时间/哈希)，下次检测直接复用
        new_cache: dict[str, dict] = {}
        for rel, meta in current.items():
            h = cur_hash.get(rel)
            if not h:
                c = cache.get(rel)
                if (c and int(c.get("size", -1)) == meta["size"]
                        and int(c.get("mtime", -1)) == meta["mtime"]):
                    h = c.get("hash")
            if h:
                new_cache[rel] = {"size": meta["size"],
                                  "mtime": meta["mtime"], "hash": h}
        _save_hash_cache(server_id, new_cache)

        # 5) 改名配对：内容与「基线里已移除」的文件相同 → 判定为改名
        matched = self._match_rename_pairs(rows, base, deleted_rels)
        final = []
        for r in rows:
            if r["rel"] in matched:
                final.append({**r, "status": "rename",
                              "old_rel": matched[r["rel"]]})
            else:
                final.append(r)
        for rel in deleted_rels:
            if rel in matched.values():
                continue  # 已作为改名的旧文件，不再单独删除
            final.append({"rel": rel, "status": "deleted",
                          "size": base[rel]["size"],
                          "root": roots.get(rel, "client")})
        rows = final

        # 旧版残留：mods 下同模组（去末尾版本段）存在多个版本时，
        # 保留版本号最大的一个，其余标记为「旧版残留」（删除任务）。
        # 旧版残留优先于基线差异（即使同时是新增/更新，也视为待删除的旧版）。
        groups: dict[str, list[str]] = {}
        for rel in sorted(current):
            if rel.split("/", 1)[0] == "mods" and rel.rsplit("/", 1)[-1].lower().endswith(".jar"):
                key = _mod_group_key(rel.rsplit("/", 1)[-1])
                if key:
                    groups.setdefault(key, []).append(rel)
        obsolete_rels: set[str] = set()
        for rels in groups.values():
            if len(rels) < 2:
                continue
            rels.sort(key=_mod_version_key, reverse=True)  # 版本大在前
            obsolete_rels.update(rels[1:])
        rows = [r for r in rows if r["rel"] not in obsolete_rels]
        for rel in sorted(obsolete_rels):
            rows.append({"rel": rel, "status": "obsolete",
                         "size": current[rel]["size"],
                         "root": roots.get(rel, "client")})
        log.info("发布待办检测完成：服务器 client_files %d 个文件 + 直接下发 %d 个，"
                 "基线 %d 个，改动 %d 项",
                 len(current) - server_n, server_n, len(base), len(rows))
        return json.dumps(
            {"rows": rows, "current_count": len(current),
             "server_source_count": server_n,
             "source_list_count": len(sources),
             "baseline_saved_at": pub.get("saved_at", ""),
             "disabled_present": sorted(disabled_present),
             "files_dir": self.config.files_dir,
             "server_root": self.config.server_root},
            ensure_ascii=False)

    def _scan_server_sources(self, sftp, needed, progress_cb=None) -> dict[str, dict]:
        """读取「服务端直接下发」文件的实际大小 / 修改时间。

        ``needed`` 是相对路径集合（如 ``mods/foo.jar``）；按顶层目录一次性递归列目录，
        避免逐个 stat 在文件多时来回往返。返回 ``{rel: {"size", "mtime"}}``。
        读不到的目录记录告警并跳过（检测侧会把缺失文件按「已删除」处理，
        由服主核对客户端分发清单是否过期）。
        """
        by_top: dict[str, set[str]] = {}
        for rel in needed:
            top = rel.split("/", 1)[0]
            if not top:
                continue
            by_top.setdefault(top, set()).add(rel)
        out: dict[str, dict] = {}
        for top in sorted(by_top):
            base = SFTPManager.join(self.config.server_root, top)
            if not sftp.exists(base):
                # 目录整个不见了：此时「全部缺少」很可能是配置/连接问题，
                # 继续检测会把已发布文件全判成删除 → 中止，避免给客户端下发大量删除。
                raise RuntimeError(
                    f"服务端直接下发目录不存在：{base}\n"
                    "为避免误把已发布文件全部当成「删除」下发，已中止检测。\n"
                    "请检查「服务器设置」里的服务端根目录，或确认这些文件确实要删除。")
            try:
                rows = sftp.list_files_recursive_with_meta(
                    base, max_workers=getattr(self.config, "scan_conns", 4),
                    use_cache=False, strict=True)
            except SFTPError as exc:
                raise RuntimeError(
                    f"读取服务端直接下发目录失败（{base}）：{exc}\n"
                    "为避免把读不到的文件误判成「已删除」，已中止检测。") from exc
            for rel, size, mtime in rows:
                full = f"{top}/{rel}".strip("/")
                if full in by_top[top]:
                    out[full] = {"size": int(size), "mtime": int(mtime or 0)}
            if progress_cb:
                progress_cb(0, 0, f"已读取服务端 {top}/（{len(rows)} 个文件）")
        return out

    def _scan_client_files(self, sftp, progress_cb=None) -> dict[str, dict]:
        """实时递归读取服务器 files_dir（client_files），返回 {相对路径: {size, mtime}}。

        多连接并行列目录（软件设置 → 扫描并发连接数）：单连接逐目录往返在文件多时
        很慢，这是「发布待办」检测的主要耗时之一。隐藏项（以 . 开头）跳过，与
        更新服务端页的扫描口径一致；strict=True 保证列目录失败时直接报错，
        不会把读不到的目录当成空目录而把现有文件误判成「已删除」。
        """
        root = self.config.files_dir
        workers = getattr(self.config, "scan_conns", 4)

        def on_scan(dirs: int, files: int):
            if progress_cb and (dirs <= 1 or dirs % 25 == 0):
                progress_cb(dirs, 0,
                            f"正在读取服务器客户端文件目录…"
                            f"（已读 {dirs} 个目录 / {files} 个文件）")

        try:
            rows = sftp.list_files_recursive_with_meta(
                root, max_workers=workers, progress_cb=on_scan,
                use_cache=False, strict=True)
        except SFTPError as exc:
            # 不能当作「空目录」继续：那会把该目录下已发布文件全判成删除
            raise SFTPError(
                f"读取服务器客户端文件目录失败（{root}）：{exc}") from exc
        files: dict[str, dict] = {}
        junk = 0
        for rel, size, mtime in rows:
            if _is_distribution_junk(rel):
                junk += 1
                continue
            files[rel] = {"size": int(size), "mtime": int(mtime or 0)}
        if junk:
            log.info("发布待办检测：跳过 %d 个禁用/备份文件"
                     "（.disabled、.bak 等，不下发给客户端）", junk)
        return files

    @staticmethod
    def _match_rename_pairs(new_rows: list[dict], base: dict,
                            deleted_rels: list[str]) -> dict:
        """匹配改名对：{当前新增 Y: 基线移除 X}（大小 + 哈希都相同 → 判定为改名）。

        只匹配基线中哈希已知的文件（发布时记录）；旧基线无哈希则按删除处理。
        """
        new_by_hash: dict[tuple[int, str], list[dict]] = {}
        for r in new_rows:
            h = r.get("hash")
            if h:
                new_by_hash.setdefault((r["size"], h), []).append(r)
        matched: dict[str, str] = {}
        used: set[str] = set()
        for rel in deleted_rels:
            bmeta = base.get(rel) or {}
            if not bmeta.get("hash"):
                continue
            for r in new_by_hash.get((bmeta["size"], bmeta["hash"]), []):
                if r["rel"] not in used:
                    matched[r["rel"]] = rel
                    used.add(r["rel"])
                    break
        return matched

    def _on_detect_done(self, ok: bool, msg: str):
        self._detecting = False
        self.btn_detect.setEnabled(True)
        if not ok:
            self.lbl_status.setText("检测失败 ✘")
            if not self._auto_mode:  # 自动检测失败只提示状态，不弹窗
                winutil.error(self, "检测失败", f"无法读取客户端文件目录：\n{msg}")
            if self.status_cb:
                self.status_cb(False)
            return
        try:
            data = json.loads(msg or "{}")
        except Exception:
            data = {}
        if isinstance(data, list):  # 兼容旧格式
            data = {"rows": data}
        rows = data.get("rows") or []
        self._rows = rows
        self._build_changes_tree(rows)
        # 清理已不在客户端文件目录里的禁用项（保留批注）。
        # 注意：禁用项不参与检测，所以不能用 rows 判断它们是否还存在，
        # 要用检测时回传的「实际存在」清单。
        still_present = set(data.get("disabled_present") or [])
        stale = self._state["disabled"] - still_present
        if stale:
            self._state["disabled"] -= stale
            _save_todo_state(self.config.current_id(), self._state)
        new_n = sum(1 for r in rows if r["status"] == "new")
        upd_n = sum(1 for r in rows if r["status"] == "update")
        rnm_n = sum(1 for r in rows if r["status"] == "rename")
        del_n = sum(1 for r in rows if r["status"] in ("deleted", "obsolete"))
        skipped_n = len(self._state["disabled"])
        skip_note = (f"　已跳过 {skipped_n} 个「本次不发布」的文件（不参与检测）"
                     if skipped_n else "")
        cur_n = int(data.get("current_count") or 0)
        srv_n = int(data.get("server_source_count") or 0)
        base_at = data.get("baseline_saved_at") or "无基线（首次发布将下发全部文件）"
        scan_note = (f"　（已实时读取：客户端仓库 {cur_n - srv_n} 个文件、"
                     f"服务端目录直接下发 {srv_n} 个文件）")
        if not rows:
            self.lbl_status.setText(
                "未检测到需要下发给客户端的改动（服务器文件与上次发布基线一致）。"
                f"　基线时间：{base_at}" + skip_note + scan_note)
        else:
            self.lbl_status.setText(
                f"将下发给客户端：新增 {new_n}、修改（替换）{upd_n}"
                f"{f'、改名（替换）{rnm_n}' if rnm_n else ''}、删除 {del_n}，共 {len(rows)} 项 ✔"
                f"　基线时间：{base_at}"
                "（全部默认发布，右键可禁用）" + skip_note + scan_note)
        log.info("服务端改动检测完成: new=%d update=%d rename=%d delete=%d",
                 new_n, upd_n, rnm_n, del_n)

    # ---------- 改动树 ----------
    def _build_changes_tree(self, rows):
        """按检测结果重建改动树（只列要下发给客户端的内容）。

        来源有两处：

        - 客户端文件目录 client_files：客户端文件仓库，模组/资源包/配置的客户端那份；
        - 服务端运行目录（server_root）里只存一份、直接下发的文件（双端模组等）：
          不再复制到 client_files，待办里记录服务端绝对路径，客户端直接从服务端下载。
        """
        self.changes_tree.blockSignals(True)
        self.changes_tree.clear()

        groups: dict[str, QTreeWidgetItem] = {}
        specs = [
            ("client", f"客户端文件目录 {self.config.files_dir}",
             "这些文件来自客户端文件目录 client_files，是发布的来源。\n"
             "发布后，客户端会从这里下载并安装到自己的游戏目录\n"
             "（例如 client_files/mods/foo.jar → 客户端游戏目录 mods/foo.jar）。"),
            ("server", f"服务端运行目录 {self.config.server_root}（只存一份，直接下发）",
             "这些文件只存服务端一份（服务端运行目录，例如 server_root/mods）。\n"
             "服务端需要它们运行，客户端也需要安装同一份；为避免重复存储，\n"
             "不再复制到 client_files —— 待办里记录服务端上的路径，\n"
             "客户端直接从服务端目录下载。"),
        ]
        for key, title, tip in specs:
            group = QTreeWidgetItem([title, "", ""])
            group.setData(0, Qt.UserRole, {"kind": "group", "root": key})
            group.setToolTip(0, tip)
            self.changes_tree.addTopLevelItem(group)
            group.setExpanded(True)  # 必须在加入树之后设置，否则不生效
            groups[key] = group

        nodes: dict[tuple[str, str], QTreeWidgetItem] = {}
        counts = {"client": 0, "server": 0}
        for r in rows:
            root = r.get("root", "client")
            if root not in groups:
                root = "client"
            counts[root] = counts.get(root, 0) + 1
            group = groups[root]
            parts = r["rel"].split("/")
            parent_rel = ""
            parent_item: QTreeWidgetItem | None = None
            for part in parts[:-1]:
                child_rel = f"{parent_rel}/{part}" if parent_rel else part
                node_key = (root, child_rel)
                node = nodes.get(node_key)
                if node is None:
                    node = QTreeWidgetItem([part, "", ""])
                    node.setData(0, Qt.UserRole, {"rel": child_rel, "kind": "dir"})
                    if parent_item is None:
                        group.addChild(node)
                    else:
                        parent_item.addChild(node)
                    nodes[node_key] = node
                parent_rel = child_rel
                parent_item = node
            desc = f"原名：{r['old_rel']}" if r.get("old_rel") else ""
            node = QTreeWidgetItem(
                [parts[-1], CHANGE_LABELS.get(r["status"], r["status"]), desc])
            node.setData(0, Qt.UserRole,
                         {"rel": r["rel"], "kind": "file", "root": root,
                          "status": r["status"], "size": r.get("size", 0),
                          "old_rel": r.get("old_rel", "")})
            if parent_item is None:
                group.addChild(node)
            else:
                parent_item.addChild(node)

        # 某一来源本次没有改动时给一行灰色占位，避免只剩一个光秃秃的目录节点
        for key, group in groups.items():
            if counts.get(key):
                continue
            empty = QTreeWidgetItem(["（本来源无改动）", "", ""])
            empty.setData(0, Qt.UserRole, {"kind": "group", "root": key})
            empty.setFlags(empty.flags() & ~Qt.ItemIsSelectable)
            gray = QBrush(QColor("#8a8a8a"))
            for col in range(3):
                empty.setForeground(col, gray)
            group.addChild(empty)

        self._apply_state_recursive_top()  # 恢复禁用状态与批注
        self._re_sort()                    # 排序 + 搜索过滤
        self.changes_tree.blockSignals(False)

    # ---- 状态（禁用/批注）样式 ----
    def _apply_state_recursive_top(self):
        for i in range(self.changes_tree.topLevelItemCount()):
            self._apply_state_item(self.changes_tree.topLevelItem(i))

    def _apply_state_item(self, item):
        d = item.data(0, Qt.UserRole) or {}
        note = self._state["notes"].get(d.get("rel", ""))
        if note:
            item.setText(2, note)
        if d.get("kind") == "file":
            self._style_file_item(item)
        for i in range(item.childCount()):
            self._apply_state_item(item.child(i))

    def _style_file_item(self, item):
        """按启用状态着色：禁用 → 灰色斜体 + 状态「已禁用」；否则按新增/替换/删除着色。"""
        d = item.data(0, Qt.UserRole) or {}
        if d.get("rel") in self._state["disabled"]:
            gray = QBrush(QColor("#8a8a8a"))
            font = QFont(self._default_font)
            font.setItalic(True)
            for col in range(3):
                item.setForeground(col, gray)
                item.setFont(col, font)
            item.setText(1, "已禁用")
        else:
            color = CHANGE_COLORS.get(d.get("status"))
            for col in range(3):
                item.setFont(col, QFont(self._default_font))
            brush = QBrush(QColor(color)) if color else QBrush()
            item.setForeground(0, brush)
            item.setForeground(1, brush)
            item.setForeground(2, QBrush(self.changes_tree.palette().text().color()))
            item.setText(1, CHANGE_LABELS.get(d.get("status"), d.get("status", "")))

    def _dir_file_rels(self, item) -> list[str]:
        rels: list[str] = []

        def walk(it):
            d = it.data(0, Qt.UserRole) or {}
            if d.get("kind") == "file":
                rels.append(d["rel"])
            else:
                for i in range(it.childCount()):
                    walk(it.child(i))

        walk(item)
        return rels

    def _selected_items(self) -> list[QTreeWidgetItem]:
        """当前选中的全部条目（含子层级的选中项）。"""
        out: list[QTreeWidgetItem] = []

        def walk(item):
            if item.isSelected():
                out.append(item)
            for i in range(item.childCount()):
                walk(item.child(i))

        for i in range(self.changes_tree.topLevelItemCount()):
            walk(self.changes_tree.topLevelItem(i))
        return out

    def _file_rels_of_items(self, items) -> list[str]:
        """选区涉及的所有文件相对路径（目录展开到其下所有文件），去重保序。"""
        rels: list[str] = []
        for it in items:
            d = it.data(0, Qt.UserRole) or {}
            if d.get("kind") == "dir":
                rels.extend(self._dir_file_rels(it))
            elif d.get("rel"):
                rels.append(d["rel"])
        return list(dict.fromkeys(rels))

    def _toggle_items(self, items, disable: bool):
        """禁用 / 启用选区（目录作用于其下所有文件），并持久化。"""
        rels = set(self._file_rels_of_items(items))
        if not rels:
            return
        if disable:
            self._state["disabled"].update(rels)
        else:
            self._state["disabled"] -= rels
        _save_todo_state(self.config.current_id(), self._state)
        for it in items:
            self._apply_state_item(it)  # 先给出即时视觉反馈
        self.lbl_status.setText(f"已{'禁用' if disable else '启用'} {len(rels)} 项")
        # 「本次不发布」的文件不再参与检测，重新检测一次让列表与实际扫描范围一致
        self._redetect()

    def _redetect(self):
        """状态（禁用/启用）变化后重新检测：重新读服务器目录（不动发布基线）。"""
        self._last_auto_detect = 0.0
        self._detect_changes(auto=True)

    def _ignore_all(self):
        """忽略本次快照更新：把当前检测到的全部改动标记为不发布（可随时恢复）。"""
        rels = [r["rel"] for r in self._rows]
        if not rels:
            winutil.warn(self, "提示", "当前没有检测到的改动，无需忽略。")
            return
        if not winutil.confirm(
                self, "忽略本次快照更新",
                f"将忽略当前检测到的 {len(rels)} 项改动（本次不发布）。\n\n"
                "已忽略的改动可随时通过「重新发布已忽略」恢复。是否继续？",
                default_yes=False):
            return
        self._state["disabled"].update(rels)
        _save_todo_state(self.config.current_id(), self._state)
        self.lbl_status.setText(f"已忽略本次快照更新：{len(rels)} 项本次不发布")
        self._redetect()

    def _republish_all(self):
        """重新发布已忽略：把全部已忽略的改动恢复为可发布状态。"""
        if not self._state["disabled"]:
            winutil.warn(self, "提示", "当前没有已忽略的改动。")
            return
        count = len(self._state["disabled"])
        if not winutil.confirm(
                self, "重新发布已忽略",
                f"将恢复 {count} 项已忽略的改动为可发布状态。\n\n"
                "恢复后它们会随下一次发布一起发送给客户端。是否继续？",
                default_yes=False):
            return
        self._state["disabled"] = set()
        _save_todo_state(self.config.current_id(), self._state)
        self.lbl_status.setText(f"已恢复 {count} 项改动为可发布状态")
        self._redetect()

    def _annotate_items(self, items):
        """批注选区：一次输入，应用到全部选中项（目录直接作用于目录行）。"""
        rels = [(it, (it.data(0, Qt.UserRole) or {}).get("rel", ""))
                for it in items]
        rels = [(it, r) for it, r in rels if r]
        if not rels:
            return
        existing = [self._state["notes"].get(r, "") for _, r in rels]
        default = (existing[0] if len(rels) == 1
                   else existing[0] if len(set(existing)) == 1 else "")
        text, ok = QInputDialog.getMultiLineText(
            self, "批注",
            f"为选中的 {len(rels)} 项添加说明（随本次发布下发给客户端）：", default)
        if not ok:
            return
        text = text.strip()
        for it, r in rels:
            if text:
                self._state["notes"][r] = text
            else:
                self._state["notes"].pop(r, None)
            it.setText(2, text)
        _save_todo_state(self.config.current_id(), self._state)

    # ---- 排序 / 搜索 ----
    def _sort_key(self, item):
        d = item.data(0, Qt.UserRole) or {}
        name = item.text(0).lower()
        if d.get("kind") in ("dir", "group"):
            return (0, name)
        if self.cb_sort.currentData() == "status":
            return (1, _STATUS_ORDER.get(d.get("status"), 99), name)
        return (1, name)

    def _sort_children(self, item):
        children = [item.child(i) for i in range(item.childCount())]
        children.sort(key=self._sort_key)
        for c in children:
            item.removeChild(c)
            item.addChild(c)
            if (c.data(0, Qt.UserRole) or {}).get("kind") == "dir":
                self._sort_children(c)

    @staticmethod
    def _expanded_state(items) -> dict:
        """递归记录各项的展开状态（用 id 作键，重排后对象仍是同一个）。"""
        snap = {}
        stack = list(items)
        while stack:
            it = stack.pop()
            snap[id(it)] = it.isExpanded()
            stack.extend(it.child(i) for i in range(it.childCount()))
        return snap

    @staticmethod
    def _restore_expanded(items, snap: dict):
        """把重排前记录的展开状态回填。QTreeWidget 取走再加回会重置展开状态。"""
        stack = list(items)
        while stack:
            it = stack.pop()
            if id(it) in snap:
                it.setExpanded(snap[id(it)])
            stack.extend(it.child(i) for i in range(it.childCount()))

    def _re_sort(self):
        items = [self.changes_tree.topLevelItem(i)
                 for i in range(self.changes_tree.topLevelItemCount())]
        snap = self._expanded_state(items)
        items.sort(key=self._sort_key)
        for c in items:
            idx = self.changes_tree.indexOfTopLevelItem(c)
            if idx >= 0:
                self.changes_tree.takeTopLevelItem(idx)
            self.changes_tree.addTopLevelItem(c)
            if (c.data(0, Qt.UserRole) or {}).get("kind") in ("dir", "group"):
                self._sort_children(c)
        self._restore_expanded(items, snap)  # 排序不得改变展开/折叠状态
        self._apply_filter()  # 排序后保持搜索过滤结果一致

    def _apply_filter(self):
        text = self.ed_search.text().strip()
        for i in range(self.changes_tree.topLevelItemCount()):
            item = self.changes_tree.topLevelItem(i)
            if not text:
                self._set_visible_all(item, True)
            else:
                self._filter_node(item, text)

    def _filter_node(self, item, text) -> bool:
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
            TodoPage._set_visible_all(item.child(i), visible)

    # ---- 右键菜单（支持多选 / 反选后统一操作） ----
    def _on_changes_menu(self, pos):
        item = self.changes_tree.itemAt(pos)
        if item is None:
            return
        selected = self._selected_items()
        if item not in selected:  # 右键落在未选中项上 → 只作用于该项
            self.changes_tree.clearSelection()
            item.setSelected(True)
            selected = [item]
        if not selected:
            return

        file_rels = self._file_rels_of_items(selected)
        all_disabled = bool(file_rels) and all(
            r in self._state["disabled"] for r in file_rels)
        n = len(selected)
        single = n == 1
        single_dir = single and (selected[0].data(0, Qt.UserRole) or {}).get("kind") == "dir"

        menu = QMenu(self)
        if all_disabled:
            if single_dir:
                act_enable = menu.addAction("启用整目录（含子项）")
            elif single:
                act_enable = menu.addAction("启用（重新发布）")
            else:
                act_enable = menu.addAction(f"启用（{n} 项）")
        else:
            if single_dir:
                act_disable = menu.addAction("禁用整目录（含子项）")
            elif single:
                act_disable = menu.addAction("禁用（本次不发布）")
            else:
                act_disable = menu.addAction(f"禁用（{n} 项）")
        act_note = menu.addAction("批注…" if single else f"批注…（{n} 项）")
        menu.addSeparator()
        act_name = menu.addAction("复制名称" if single else f"复制名称（{n} 项）")
        act_path = menu.addAction("复制相对路径" if single else f"复制相对路径（{n} 项）")
        # 模组文件（.jar）：仅单选时提供 MC 百科链接（详情页/搜索，功能移植自 PCL CE，署名 PCL CE）
        mcmod_key = ""
        act_mc_view = act_mc_search = act_mc_copy = None
        view_url = search_url = ""
        if single and not single_dir and selected[0].text(0).lower().endswith(".jar"):
            mcmod_key = mod_search_name(selected[0].text(0))
            menu.addSeparator()
            act_mc_view, act_mc_search, act_mc_copy, view_url, search_url = \
                add_mcmod_menu_actions(menu, mcmod_key)
            # 追加 Modrinth / CurseForge 网页（命中项目 → 详情页，否则搜索页兜底）
            store = add_store_pages_menu(menu, selected[0].text(0),
                                         display_name=mcmod_key)
            for store_act, store_url, site in store["open"]:
                store_act.setData(("store_link", store_url, site))
        act = menu.exec(self.changes_tree.viewport().mapToGlobal(pos))
        if act is None:
            return
        payload = act.data()
        if isinstance(payload, tuple) and payload and payload[0] == "store_link":
            QDesktopServices.openUrl(QUrl(payload[1]))
            self.lbl_status.setText(f"已打开 {payload[2]}：{payload[1]}")
            return
        if all_disabled and act is act_enable:
            self._toggle_items(selected, False)
        elif not all_disabled and act is act_disable:
            self._toggle_items(selected, True)
        elif act is act_note:
            self._annotate_items(selected)
        elif act is act_name:
            QApplication.clipboard().setText(
                selected[0].text(0) if single
                else "\n".join(it.text(0) for it in selected))
        elif act is act_path:
            QApplication.clipboard().setText(
                (selected[0].data(0, Qt.UserRole) or {}).get("rel", "") if single
                else "\n".join((it.data(0, Qt.UserRole) or {}).get("rel", "")
                               for it in selected))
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

    # ---------- 发布 ----------
    def _collect_settings(self) -> dict:
        """收集要下发的客户端软件设置（来自「服务器设置」页，每台服务器独立）。"""
        ps = self.config.push_settings
        if not ps.get("enabled"):
            return {}
        return {
            "check_interval_min": int(ps.get("check_interval_min", 60)),
            "autostart": bool(ps.get("autostart", False)),
            "notify": bool(ps.get("notify", True)),
        }

    def _collect_publish_items(self) -> list[dict]:
        """收集改动树中「启用」的文件行 [{rel, status, size, old_rel?}]（禁用的跳过）。"""
        items: list[dict] = []

        def walk(item):
            d = item.data(0, Qt.UserRole) or {}
            if d.get("kind") == "file":
                if d["rel"] not in self._state["disabled"]:
                    items.append({"rel": d["rel"], "status": d["status"],
                                  "size": d.get("size", 0),
                                  "old_rel": d.get("old_rel", ""),
                                  "root": d.get("root", "client")})
            else:
                for i in range(item.childCount()):
                    walk(item.child(i))

        for i in range(self.changes_tree.topLevelItemCount()):
            walk(self.changes_tree.topLevelItem(i))
        return items

    def _publish(self):
        version = self.ed_version.text().strip()
        if not version:
            winutil.warn(self, "提示", "请填写版本号。")
            return
        host = self.config.host()
        if not host:
            winutil.warn(self, "提示", "请先在「SFTP 设置」页填写服务器信息。")
            return
        items = self._collect_publish_items()
        if not items:
            if self._rows:
                winutil.warn(self, "提示",
                             "所有改动均已禁用。\n右键点击条目可重新启用后再发布。")
            else:
                winutil.warn(self, "提示", "未检测到改动，无需发布。")
            return

        detail = []
        for it in items:
            rel = it["rel"]
            if it["status"] == "rename":
                line = f"改名 {it.get('old_rel', '')} → {rel}"
            else:
                line = f"安装 {rel}" if it["status"] in ("new", "update") else f"删除 {rel}"
            if it.get("root") == "server" and it["status"] in ("new", "update", "rename"):
                line += "（源：服务端目录，只存一份）"
            note = self._state["notes"].get(rel, "")
            if note:
                line += f"（{note}）"
            detail.append(line)
        settings = self._collect_settings()
        if settings:
            labels = {"check_interval_min": f"自动检查间隔={settings['check_interval_min']}分钟",
                      "autostart": f"开机自启={'开' if settings['autostart'] else '关'}",
                      "notify": f"系统通知={'开' if settings['notify'] else '关'}"}
            detail.append("客户端软件设置：" + "、".join(labels.values()))
        note = self.ed_note.text().strip()
        if note:
            detail.append(f"发布说明：{note}")
        flags = []
        if self.chk_optional.isChecked():
            flags.append("本批可选（客户端可勾选跳过）")
        if self.chk_silent.isChecked():
            flags.append("静默下载应用（后台执行）")
        if flags:
            detail.append("任务标记：" + "、".join(flags))
        for t in self._shared_tasks:
            detail.append(f"下载任务：{self._task_line(t)}")
        detail.append(f"发布时间：{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}")
        if not winutil.confirm_list(
                self, "确认发布",
                f"即将发布 {len(items)} 项改动 + {len(self._shared_tasks)} 个共享下载任务"
                f"到服务器 {host}，版本号：{version}。是否继续？",
                detail, ok_label="发布", cancel_label="取消"):
            return

        self.btn_publish.setEnabled(False)
        self.lbl_status.setText("正在发布…")
        worker = Worker(self._publish_worker, version, items,
                        dict(self._state["notes"]), settings, note,
                        self.chk_optional.isChecked(),
                        self.chk_silent.isChecked(),
                        list(self._shared_tasks))
        worker.progress.connect(self._on_progress)
        worker.done.connect(self._on_publish_done)
        self._worker = worker
        worker.start()

    def _publish_worker(self, version, items, notes, settings,
                        note="", optional=False, silent=False,
                        shared_tasks=None, progress_cb=None):
        manifest = TodoManifest.new(version)
        manifest.note = note
        server_root = self.config.server_root
        client_dir = self.config.files_dir

        def source_abs_of(item: dict) -> str:
            """「只存服务端一份」的文件：install 任务记录服务端运行目录的绝对路径。

            客户端据此直接从服务端目录下载，不再需要 client_files 里的副本。
            """
            if item.get("root") == "server":
                return SFTPManager.join(server_root, item["rel"])
            return ""

        tasks = []
        for it in items:
            rel = it["rel"]
            note_desc = notes.get(rel, "")
            if it["status"] == "rename":
                # 改名 = 删除旧文件 + 安装新文件（客户端旧文件移除、新文件落地）
                old = it.get("old_rel", "")
                old_parts = old.split("/")
                old_cat = (old_parts[0] if len(old_parts) > 1
                           and old_parts[0] in CATEGORY_LABELS else "other")
                tasks.append(TaskItem(
                    action="delete", category=old_cat, target=old,
                    description=note_desc or "改名（删除旧文件）",
                    optional=optional, silent=silent))
                parts = rel.split("/")
                category = (parts[0] if len(parts) > 1
                            and parts[0] in CATEGORY_LABELS else "other")
                tasks.append(TaskItem(
                    action="install", category=category, target=rel, source=rel,
                    source_abs=source_abs_of(it),
                    description=note_desc or "改名（安装新文件）",
                    optional=optional, silent=silent))
                continue
            parts = rel.split("/")
            category = parts[0] if len(parts) > 1 and parts[0] in CATEGORY_LABELS \
                else "other"
            if it["status"] in ("new", "update"):
                tasks.append(TaskItem(
                    action="install", category=category, target=rel, source=rel,
                    source_abs=source_abs_of(it),
                    description=note_desc or "来自服务端改动检测",
                    optional=optional, silent=silent))
            else:
                desc = note_desc or ("旧版残留自动检测" if it["status"] == "obsolete"
                                     else "服务端已移除")
                tasks.append(TaskItem(
                    action="delete", category=category, target=rel,
                    description=desc, optional=optional, silent=silent))
        # 共享文件下载任务（action=download：客户端从 .upload_files 下载到游戏目录）
        for st in shared_tasks or []:
            tasks.append(TaskItem(
                action="download", category=st.get("category", "other"),
                target=safe_target(st.get("target", "")),
                source=safe_target(st.get("rel", "")),
                description="共享文件下载任务",
                optional=optional, silent=silent))
        manifest.tasks = tasks
        manifest.settings = dict(settings)
        total = len(tasks) + 1
        with SFTPManager(self.config.host(), self.config.port(),
                         self.config.username(), self.config.password()) as sftp:
            # 发布前核对：检测结果里的源文件必须真的存在于服务器上且大小一致。
            # 源位置取决于文件存放处：客户端仓库（client_files）或服务端运行目录
            # （只存一份的双端文件）。防止「检测完 → 文件又被别的途径删掉/改掉」
            # 时发布出客户端下载不到的坏任务。
            missing, resized = [], []
            for it in items:
                if it["status"] not in ("new", "update", "rename"):
                    continue
                if it.get("root") == "server":
                    remote = SFTPManager.join(server_root, it["rel"])
                else:
                    remote = TodoManifest.remote_source_path(sftp, client_dir, it["rel"])
                rsize = sftp.file_size(remote)
                if rsize < 0:
                    missing.append(it["rel"])
                elif it.get("size") and rsize != it["size"]:
                    resized.append(it["rel"])
            if missing or resized:
                detail = []
                if missing:
                    detail.append("服务器上已不存在：" + "、".join(missing[:20])
                                  + ("…" if len(missing) > 20 else ""))
                if resized:
                    detail.append("大小已变化（检测后又被改过）：" + "、".join(resized[:20])
                                  + ("…" if len(resized) > 20 else ""))
                raise RuntimeError(
                    "发布已中止：检测结果与服务器当前内容不一致。\n"
                    + "\n".join(detail)
                    + "\n\n请回到列表点「重新检测」确认后再发布。")
            # 版本号去重：服务器上已发布的清单版本号与本次相同时自动补时间后缀。
            # 否则客户端（尤其旧版）只比版本号，会以为已经应用过、漏掉本次更新。
            try:
                previous = TodoManifest.load_from_sftp(sftp, self.config.todo_dir)
            except SFTPError:
                previous = None
            if previous is not None and previous.version == manifest.version:
                new_version = (f"{manifest.version}-"
                               f"{datetime.now().strftime('%H%M%S')}")
                log.warning("发布版本号与上次相同（%s），自动改为 %s",
                            manifest.version, new_version)
                manifest.version = new_version
            # 先多连接并行算好本次发布文件的内容哈希（写进任务 + 发布基线）：
            # 客户端拿清单后能据此判断「本地文件是否已经一致」，一致就不重复下载，
            # 界面也不会把「同名但内容相同」的旧提交误报成「有新更新」。
            active = [it for it in items if it["status"] in ("new", "update", "rename")]
            hashes: dict[str, str] = {}
            if active:
                def active_source(it: dict) -> str:
                    if it.get("root") == "server":
                        return SFTPManager.join(server_root, it["rel"])
                    return TodoManifest.remote_source_path(sftp, client_dir, it["rel"])

                hashes = hash_remote_parallel(
                    sftp, self.config.host(), self.config.port(),
                    self.config.username(), self.config.password(),
                    [(it["rel"], active_source(it)) for it in active],
                    workers=getattr(self.config, "scan_conns", 4))
            items_size = {it["rel"]: int(it.get("size", 0) or 0) for it in items}
            for task in tasks:
                if task.action in ("install", "download"):
                    rel = task.target.replace("\\", "/").lstrip("/")
                    if rel in hashes and hashes.get(rel):
                        task.hash = hashes[rel]
                        task.size = int(items_size.get(rel, 0) or 0)
            for i, task in enumerate(tasks):
                if task.action == "install" and task.local_file:
                    remote = TodoManifest.remote_source_path(sftp, client_dir, task.source)
                    sftp.upload(task.local_file, remote)
                if progress_cb:
                    progress_cb(i + 1, total, f"处理 {task.target}")
            manifest.save_to_sftp(sftp, self.config.todo_dir)
            if progress_cb:
                progress_cb(total, total, "写入清单")
            # 更新发布基线：上一轮基线 + 本次「已发布」的改动（记录大小 + 哈希，
            # 供下次检测判断「大小相同但内容不同」与改名配对）。
            # 禁用项保持旧状态 → 下次仍会检测出来（可重新启用后再发布）。
            base = normalize_files(
                load_snapshot(self.config.current_id(), "publish").get("files", {}))
            for it in items:
                rel = it["rel"]
                if it["status"] in ("new", "update", "rename"):
                    if it["status"] == "rename" and it.get("old_rel"):
                        base.pop(it["old_rel"], None)
                    base[rel] = {"size": it["size"],
                                 "hash": hashes.get(rel)}
                else:
                    base.pop(rel, None)
            saved_at = save_snapshot(self.config.current_id(), base, "publish")
        if saved_at:
            self._pub_snap_time = saved_at
        return (f"待办已发布：{manifest.version}（{len(tasks)} 项）\n"
                f"时间：{manifest.formatted_time()}\n"
                f"发布快照：{saved_at or '保存失败'}")

    def _on_progress(self, current, total, message):
        self.lbl_status.setText(fmt_progress(current, total, message, "发布进度"))

    def _on_publish_done(self, ok: bool, msg: str):
        self.btn_publish.setEnabled(True)
        if self.status_cb:
            self.status_cb(ok)
        if ok:
            self.lbl_time.setText(f"创建时间：{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}")
            self._refresh_pub_snap()
            winutil.info(self, "发布成功", msg)
            log.info("待办发布成功: %s", msg)
            self._shared_tasks = []
            self._update_shared_tasks_ui()
            self._auto_detect(force=True)  # 发布后立即重新检测，刷新剩余改动
        else:
            self.lbl_status.setText("发布失败 ✘")
            winutil.error(self, "发布失败", f"发布过程中发生错误：\n{msg}")

    # ---------- 共享文件下载任务（download 待办） ----------
    def _add_shared_task(self):
        if not self.config.host():
            winutil.warn(self, "提示", "请先在「SFTP 设置」页填写服务器信息。")
            return
        self.btn_add_shared.setEnabled(False)
        worker = Worker(self._load_shared_entries)
        worker.done.connect(self._on_shared_entries_loaded)
        self._worker = worker
        worker.start()

    def _load_shared_entries(self, progress_cb=None):
        c2c_dir = abs_c2c_dir(self.config.c2c_dir)
        with SFTPManager(self.config.host(), self.config.port(),
                         self.config.username(), self.config.password()) as sftp:
            return list_remote_files(sftp, c2c_dir)

    def _on_shared_entries_loaded(self, ok: bool, result):
        self.btn_add_shared.setEnabled(True)
        if not ok:
            winutil.error(self, "读取失败", f"无法读取共享文件列表：\n{result}")
            return
        dlg = _SharedDownloadDialog(result or [], self)
        if dlg.exec() == QDialog.Accepted:
            for t in dlg.selected_tasks():
                if any(x.get("rel") == t["rel"] and x.get("target") == t["target"]
                       for x in self._shared_tasks):
                    continue
                self._shared_tasks.append(t)
            self._update_shared_tasks_ui()

    def _remove_shared_task(self):
        selected = {it.text() for it in self.list_shared_tasks.selectedItems()}
        if not selected:
            winutil.warn(self, "提示", "请先在共享下载任务列表中选择要移除的任务。")
            return
        self._shared_tasks = [t for t in self._shared_tasks
                              if self._task_line(t) not in selected]
        self._update_shared_tasks_ui()

    def _task_line(self, t: dict) -> str:
        cat = CATEGORY_LABELS.get(t.get("category", ""), t.get("category", ""))
        return f"{t.get('rel', '')} → 安装到{cat}"

    def _update_shared_tasks_ui(self):
        self.list_shared_tasks.clear()
        for t in self._shared_tasks:
            self.list_shared_tasks.addItem(self._task_line(t))


class _SharedDownloadDialog(QDialog):
    """选择 .upload_files 共享文件，生成「下载安装」待办任务。加密文件不可选。"""

    def __init__(self, entries: list[dict], parent=None):
        super().__init__(parent)
        self.setWindowTitle("添加共享下载任务")
        self.setMinimumSize(560, 420)
        lay = QVBoxLayout(self)
        tip = QLabel("选择共享区文件作为「下载安装」待办：客户端应用待办时会自动下载到游戏目录。\n"
                     "已加密的文件无法作为待办自动下载（需客户端输入密钥手动下载），已置灰。")
        tip.setWordWrap(True)
        tip.setObjectName("muted")
        lay.addWidget(tip)
        self.list_files = QListWidget()
        self.list_files.setSelectionMode(QListWidget.ExtendedSelection)
        for e in entries:
            line = f"{e.get('rel', '')}（{_fmt_size(e.get('size', 0))}）"
            if e.get("expired"):
                line += "  [已过期]"
            item = QListWidgetItem(line)
            item.setData(Qt.UserRole, e)
            if e.get("encrypted") or e.get("expired"):
                item.setFlags(item.flags() & ~Qt.ItemIsEnabled)
                item.setToolTip("已加密 / 已过期：需客户端手动处理，不能作为待办")
            else:
                item.setToolTip("未加密，可作为待办自动下载")
            self.list_files.addItem(item)
        lay.addWidget(self.list_files, 1)
        cat_row = QHBoxLayout()
        cat_row.addWidget(QLabel("安装到游戏目录："))
        self.cb_cat = QComboBox()
        for key, label in CATEGORY_LABELS.items():
            self.cb_cat.addItem(label, key)
        cat_row.addWidget(self.cb_cat)
        cat_row.addStretch(1)
        lay.addLayout(cat_row)
        btns = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        btns.button(QDialogButtonBox.Ok).setText("添加任务")
        btns.accepted.connect(self.accept)
        btns.rejected.connect(self.reject)
        lay.addWidget(btns)

    def selected_tasks(self) -> list[dict]:
        """返回 [{rel, target, category}]；target 保留共享文件相对结构。"""
        tasks = []
        cat = self.cb_cat.currentData() or "other"
        for item in self.list_files.selectedItems():
            e = item.data(Qt.UserRole)
            if e and not e.get("encrypted") and not e.get("expired"):
                rel = e.get("rel", "")
                tasks.append({"rel": rel, "target": f"{cat}/{rel}", "category": cat})
        return tasks


def _fmt_size(n) -> str:
    n = int(n or 0)
    if n < 1024:
        return f"{n} B"
    kb = n / 1024
    if kb < 1024:
        return f"{kb:.1f} KB"
    return f"{kb / 1024:.2f} MB"
