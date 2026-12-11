from dataclasses import dataclass
from enum import IntEnum, auto
import functools
from time import localtime, strftime
from typing import Any, TypeAlias

import qtawesome as qta
from qtpy.QtCore import (
    QAbstractItemModel,
    QModelIndex,
    QPersistentModelIndex,
    QRectF,
    QRegularExpression,
    QSize,
    QSortFilterProxyModel,
    Qt,
    Signal,
    Slot,
)
from qtpy.QtGui import QFont, QMouseEvent, QPainter, QTextOption
from qtpy.QtWidgets import (
    QFileDialog,
    QHBoxLayout,
    QLabel,
    QListView,
    QMenu,
    QProgressBar,
    QPushButton,
    QStyle,
    QStyledItemDelegate,
    QStyleOptionViewItem,
    QToolButton,
    QVBoxLayout,
)

from ..utils.json_data_source import JSONDataSource
from .interfaces import IRunSelector

STREAM_NAME_ICON_STR = "📖"


class ParameterFilterMenu(QMenu):
    on_selected_items_changed = Signal()

    def __init__(self, title: str):
        super().__init__(title)

        self._selected_items: set[str] = set()

    @property
    def selected_items(self) -> set[str]:
        return self._selected_items

    def add_item(self, item: str) -> None:
        action = self.addAction(item)
        action.setCheckable(True)
        action.toggled.connect(functools.partial(self._on_action_called, item))

        # NOTE: Only check 'primary' by default to preserve behavior from older versions
        if item == "primary":
            action.setChecked(True)

    def has_item(self, item: str) -> bool:
        for action in self.actions():
            if action.text() == item:
                return True
        return False

    @Slot(str, bool)
    def _on_action_called(self, item: str, is_selected: bool):
        if is_selected:
            self._selected_items.add(item)
        else:
            self._selected_items.discard(item)

        self.on_selected_items_changed.emit()

    def mouseReleaseEvent(self, event: QMouseEvent):  # noqa: N802  # ty: ignore
        """Custom event handler for disabling menu closing on action toggle."""
        action = self.actionAt(event.position().toPoint())
        if action is not None:
            action.toggle()

        event.accept()


class RunSelector(IRunSelector):
    select_item = Signal(QModelIndex)

    def __init__(self, data_source_manager):
        super().__init__()

        self._data_source_manager = data_source_manager

        self._go_to_last_automatically = True
        self._finished_loading = False

        layout = QVBoxLayout()
        self.setLayout(layout)

        self._filter_bar = QHBoxLayout()
        self._stream_type_selector = ParameterFilterMenu("Filter streams")
        self._stream_type_selector.on_selected_items_changed.connect(
            self.on_stream_filter_changed
        )
        _ = QToolButton()
        _.setPopupMode(QToolButton.ToolButtonPopupMode.InstantPopup)
        _.setText(STREAM_NAME_ICON_STR + " Filter streams...")
        _.setMenu(self._stream_type_selector)
        self._filter_bar.addWidget(_)
        layout.addLayout(self._filter_bar)

        self._run_list_model = RunListModel()
        self._run_list_stream_filter_proxy_model = QSortFilterProxyModel()
        self._run_list_stream_filter_proxy_model.setSourceModel(self._run_list_model)
        self._run_list_stream_filter_proxy_model.setFilterRole(
            RunListModelRoles.STREAM_NAME_ROLE
        )
        self._run_list_view = QListView()
        self._run_list_view.setSelectionMode(QListView.SelectionMode.ExtendedSelection)
        self._run_list_view.setModel(self._run_list_stream_filter_proxy_model)
        self._run_list_view.setItemDelegateForColumn(0, RunItem.create_item_delegate())
        layout.addWidget(self._run_list_view)

        self._progress_label = QLabel()
        self._progress_label.setVisible(False)
        self._progress_label.setAlignment(Qt.AlignmentFlag.AlignHCenter)
        layout.addWidget(self._progress_label)

        self._progress_progress_bar = QProgressBar()
        self._progress_progress_bar.setVisible(False)
        self._progress_progress_bar.setRange(0, 100)
        layout.addWidget(self._progress_progress_bar)

        self._file_import_button = QPushButton("Import from file...")
        self._file_import_button.clicked.connect(self._import_file)
        layout.addWidget(self._file_import_button)

        data_source_manager.new_data_stream.connect(self._add_stream)
        data_source_manager.data_stream_closed.connect(self._close_stream)
        data_source_manager.go_to_last_automatically.connect(self._set_go_to_last)
        data_source_manager.loading_status.connect(self._new_loading_status)
        self._run_list_view.selectionModel().selectionChanged.connect(
            self.change_current_streams
        )
        self._run_list_view.doubleClicked.connect(self.toggle_bookmark)

        self.select_item.connect(
            self.on_select_item, Qt.ConnectionType.QueuedConnection
        )

    def change_current_streams(self):
        current_streams = []
        for index in self._run_list_view.selectedIndexes():
            model = self._run_list_view.model()
            text = model.data(index, Qt.ItemDataRole.DisplayRole)
            subuid = model.data(index, RunListModelRoles.SUBUID_ROLE)

            current_streams.append((subuid, text))

        self.selected_streams_changed.emit(current_streams)

    def _add_stream(
        self,
        uid: str,
        subuid: str,
        stream_name: str,
        display_name: str,
        signals: set[str],
        signals_name_map: dict[str, str],
        detectors: set[str],
        motors: list[str],
        metadata: dict,
    ):
        self._run_list_model.add_stream(
            uid, subuid, stream_name, display_name, metadata
        )

        if not self._stream_type_selector.has_item(stream_name):
            self._stream_type_selector.add_item(stream_name)

        if self._finished_loading and self._go_to_last_automatically:
            model = self._run_list_view.model()
            self.select_item.emit(model.index(model.rowCount() - 1, 0))

    def _close_stream(self, uid: str, subuid: str, timestamp: int):
        self._run_list_model.close_stream(uid, subuid, timestamp)

    @Slot(QModelIndex)
    def on_select_item(self, index: QModelIndex):
        self._run_list_view.selectionModel().clearSelection()
        self._run_list_view.setCurrentIndex(index)

    @Slot()
    def on_stream_filter_changed(self):
        selected_streams = self._stream_type_selector.selected_items
        if len(selected_streams) == 0:
            selected_streams = ["__DONT__", "__EXIST__"]

        regex = QRegularExpression("|".join(selected_streams))
        self._run_list_stream_filter_proxy_model.setFilterRegularExpression(regex)

        self._run_list_model.number_of_displaying_streams = len(selected_streams)

    @Slot(QModelIndex)
    def toggle_bookmark(self, index: QModelIndex):
        model = self._run_list_view.model()
        currently_checked = model.data(index, RunListModelRoles.BOOKMARK_ROLE)
        model.setData(index, not currently_checked, RunListModelRoles.BOOKMARK_ROLE)

    @Slot(str, bool)
    def _set_go_to_last(self, uid: str, state: bool):
        self._go_to_last_automatically = state

    @Slot(str, str, float)
    def _new_loading_status(self, uid: str, message: str, percentage: float):
        if percentage >= 100.0:
            self._progress_label.setVisible(False)
            self._progress_progress_bar.setVisible(False)

            model = self._run_list_view.model()
            item_count = model.rowCount()
            if (
                not self._finished_loading
                and self._go_to_last_automatically
                and item_count > 0
            ):
                self.select_item.emit(model.index(item_count - 1, 0))

            self._finished_loading = True
        else:
            self._progress_label.setVisible(True)
            self._progress_label.setText(message)
            self._progress_progress_bar.setVisible(True)
            self._progress_progress_bar.setValue(round(percentage))

            self._finished_loading = False

    def _import_file(self):
        file_names, selected_filter = QFileDialog.getOpenFileNames(
            caption="Select a file to load into sophys-live-view.",
            filter="JSON (*.json)",
        )
        if len(file_names) == 0:
            return

        for file_name in file_names:
            data_source = JSONDataSource(file_name)
            self._data_source_manager.add_data_source(data_source)


ModelIndex: TypeAlias = QModelIndex | QPersistentModelIndex
MaybeModelIndex: TypeAlias = ModelIndex | None


@dataclass
class RunItem:
    uid: str
    subuid: str

    stream_name: str
    display_name: str

    bookmarked: bool = False
    loading: bool = False

    start_time: float | None = None
    end_time: float | None = None

    class RunItemDelegate(QStyledItemDelegate):
        def sizeHint(self, option: QStyleOptionViewItem, index: ModelIndex) -> QSize:  # noqa: N802
            display_single_stream = index.data(
                RunListModelRoles.DISPLAY_SINGLE_STREAM_ROLE
            )

            number_of_rows = 3
            if display_single_stream:
                number_of_rows -= 1

            return QSize(
                option.rect.width(), round(number_of_rows * option.fontMetrics.height())
            )

        def paint(
            self, painter: QPainter, option: QStyleOptionViewItem, index: ModelIndex
        ):
            self.initStyleOption(option, index)
            option.state = QStyle.State(  # ty: ignore
                option.state & ~QStyle.State_HasFocus  # ty: ignore
            )

            # First line: decoration and run title
            first_line_rect = QRectF(option.rect)
            first_line_rect.setHeight(option.fontMetrics.height())

            option.font.setBold(True)
            option.decorationAlignment = (
                Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignTop
            )
            option.decorationSize = QSize(
                option.decorationSize.width(), round(first_line_rect.height())
            )
            option.displayAlignment = (
                Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignTop
            )
            super().paint(painter, option, index)

            # Second line: Start / end times
            second_line_rect = QRectF(first_line_rect)
            second_line_rect.setHeight(option.fontMetrics.height())
            second_line_rect.translate(0, first_line_rect.height())

            second_line_text_opts = QTextOption(Qt.AlignmentFlag.AlignVCenter)
            second_line_text_opts.setWrapMode(QTextOption.WrapMode.NoWrap)

            second_line_font = QFont(option.font)
            second_line_font.setPixelSize(10)
            second_line_font.setBold(False)

            start_time = strftime(
                "%d/%m/%Y %H:%M:%S ",
                localtime(int(index.data(role=RunListModelRoles.START_TIME_ROLE))),
            )

            try:
                end_time = strftime(
                    "%d/%m/%Y %H:%M:%S ",
                    localtime(int(index.data(role=RunListModelRoles.END_TIME_ROLE))),
                )
            except TypeError:
                end_time = "-"

            painter.save()
            painter.setFont(second_line_font)
            painter.setClipRect(second_line_rect)
            painter.drawText(
                second_line_rect,
                16 * " " + f"🗓️ {start_time} - {end_time}",
                second_line_text_opts,
            )
            painter.restore()

            if index.data(RunListModelRoles.DISPLAY_SINGLE_STREAM_ROLE):
                return

            # Third line: Stream name
            third_line_rect = QRectF(second_line_rect)
            third_line_rect.setHeight(option.fontMetrics.height())
            third_line_rect.translate(0, second_line_rect.height())

            third_line_text_opts = QTextOption(Qt.AlignmentFlag.AlignVCenter)
            third_line_text_opts.setWrapMode(QTextOption.WrapMode.NoWrap)

            third_line_font = QFont(option.font)
            third_line_font.setPixelSize(10)
            third_line_font.setBold(False)

            painter.save()
            painter.setFont(third_line_font)
            painter.setClipRect(third_line_rect)
            painter.drawText(
                third_line_rect,
                16 * " "
                + f"{STREAM_NAME_ICON_STR} {index.data(role=RunListModelRoles.STREAM_NAME_ROLE)}",
                third_line_text_opts,
            )
            painter.restore()

    @classmethod
    def create_item_delegate(cls) -> QStyledItemDelegate:
        return cls.RunItemDelegate()


class RunListModelRoles(IntEnum):
    UID_ROLE = Qt.ItemDataRole.UserRole
    SUBUID_ROLE = auto()

    STREAM_NAME_ROLE = auto()

    BOOKMARK_ROLE = auto()
    LOADING_ROLE = auto()

    START_TIME_ROLE = auto()
    END_TIME_ROLE = auto()

    DISPLAY_SINGLE_STREAM_ROLE = auto()


class RunListModel(QAbstractItemModel):
    def __init__(self):
        super().__init__()

        self._runs = list()

        self.number_of_displaying_streams: int = 0

        self.star_unfilled_icon = qta.icon("fa6.star", scale_factor=0.8)
        self.star_filled_icon = qta.icon("fa6s.star", color="orange", scale_factor=0.8)
        self.loading_icon = qta.icon("fa6s.spinner", scale_factor=0.8)

    def add_stream(
        self,
        uid: str,
        subuid: str,
        stream_name: str,
        display_name: str,
        metadata: dict[str, Any],
    ):
        old_number_of_items = len(self._runs)
        self.rowsAboutToBeInserted.emit(
            QModelIndex(), old_number_of_items, old_number_of_items
        )
        self._runs.append(
            RunItem(
                uid,
                subuid,
                stream_name,
                display_name,
                loading=True,
                start_time=metadata.get("time"),
            )
        )
        self.rowsInserted.emit(QModelIndex(), old_number_of_items, old_number_of_items)

    def close_stream(self, uid: str, subuid: str, timestamp: int):
        for rev_index, run in enumerate(reversed(self._runs)):
            if run.uid == uid and run.subuid == subuid:
                run.loading = False

                row = self.rowCount() - rev_index - 1
                index = self.index(row, 0)

                self.setData(index, timestamp, role=RunListModelRoles.END_TIME_ROLE)
                self.dataChanged.emit(index, index)

    def rowCount(self, parent: MaybeModelIndex = None):  # noqa: N802
        return len(self._runs)

    def columnCount(self, parent: MaybeModelIndex = None):  # noqa: N802
        return 1

    def index(self, row: int, column: int, parent: MaybeModelIndex = None):
        return self.createIndex(row, column)

    def parent(self, index: ModelIndex):  # ty: ignore
        if index.column() == 0:
            return QModelIndex()

        return self.createIndex(index.row(), 0)

    def data(self, index: ModelIndex, role=Qt.ItemDataRole.DisplayRole):
        item = self._runs[index.row()]
        match role:
            case Qt.ItemDataRole.DisplayRole:
                return item.display_name
            case Qt.ItemDataRole.DecorationRole:
                icon = (
                    self.star_filled_icon
                    if item.bookmarked
                    else self.star_unfilled_icon
                )

                if item.loading:
                    icon = self.loading_icon

                return icon
            case Qt.ItemDataRole.SizeHintRole:
                return QSize(22, 22)
            case Qt.ItemDataRole.ToolTipRole:
                return "Double-click to mark this item in the list."
            case RunListModelRoles.UID_ROLE:
                return item.uid
            case RunListModelRoles.SUBUID_ROLE:
                return item.subuid
            case RunListModelRoles.STREAM_NAME_ROLE:
                return item.stream_name
            case RunListModelRoles.BOOKMARK_ROLE:
                return item.bookmarked
            case RunListModelRoles.LOADING_ROLE:
                return item.loading
            case RunListModelRoles.START_TIME_ROLE:
                return item.start_time
            case RunListModelRoles.END_TIME_ROLE:
                return item.end_time
            case RunListModelRoles.DISPLAY_SINGLE_STREAM_ROLE:
                return self.number_of_displaying_streams == 1
            case _:
                return None

    def setData(self, index: ModelIndex, value, role=Qt.ItemDataRole.DisplayRole):  # noqa: N802
        item = self._runs[index.row()]
        match role:
            case RunListModelRoles.BOOKMARK_ROLE:
                item.bookmarked = bool(value)
            case RunListModelRoles.LOADING_ROLE:
                item.loading = bool(value)
            case RunListModelRoles.END_TIME_ROLE:
                item.end_time = int(value)
            case _:
                return True

        self.dataChanged.emit(index, index, [role])
        return True
