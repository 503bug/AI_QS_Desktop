import ctypes
from ctypes import wintypes
import logging

from PyQt5.QtCore import Qt, pyqtSignal, QTimer
from PyQt5.QtGui import QFont
from PyQt5.QtWidgets import (
    QWidget, QHBoxLayout, QVBoxLayout, QLabel, QPushButton,
    QDialog, QMenu, QAction, QApplication
)

logger = logging.getLogger('ai_answer')
WDA_EXCLUDEFROMCAPTURE = 0x00000011


class ThumbLabel(QLabel):
    def __init__(self, size=(96, 64), parent=None):
        super().__init__(parent)
        self.setFixedSize(*size)
        self.setScaledContents(True)
        self.setCursor(Qt.PointingHandCursor)
        self.setStyleSheet('border:1px solid #d1d5db; border-radius:6px; background:#f3f4f6;')
        self._full = None

    def set_pixmap_full(self, pix):
        self._full = pix
        self.setPixmap(pix.scaled(self.size(), Qt.KeepAspectRatio, Qt.SmoothTransformation))

    def mousePressEvent(self, e):
        if self._full and not self._full.isNull():
            dlg = QDialog(self)
            dlg.setWindowTitle('截图预览')
            lay = QVBoxLayout(dlg)
            lbl = QLabel()
            lbl.setPixmap(self._full)
            lay.addWidget(lbl)
            dlg.exec_()


class AnswerOverlay(QWidget):
    request_select_region = pyqtSignal()
    request_settings = pyqtSignal()
    request_quit = pyqtSignal()
    request_retry = pyqtSignal()

    STATE_IDLE = 'IDLE'
    STATE_LOADING = 'LOADING'
    STATE_SUCCESS = 'SUCCESS'
    STATE_ERROR = 'ERROR'
    STATE_HINT = 'HINT'

    def __init__(self, show_thumbnail=False, width_no_thumb=260,
                 width_with_thumb=400, height=110, opacity=0.95,
                 exclude_from_capture=True):
        super().__init__()
        self.show_thumbnail = bool(show_thumbnail)
        self._w = width_with_thumb if self.show_thumbnail else width_no_thumb
        self._h = height
        self._fs_large = 26 if not self.show_thumbnail else 22

        self.setWindowFlags(Qt.FramelessWindowHint | Qt.WindowStaysOnTopHint | Qt.Tool)
        self.setAttribute(Qt.WA_ShowWithoutActivating)
        self.setAttribute(Qt.WA_TranslucentBackground)
        self.setWindowOpacity(opacity)
        self.setFixedSize(self._w, self._h)
        self.move(80, 80)

        self._state = self.STATE_IDLE
        self.supports_exclude = False
        self._drag = None

        root = QWidget(self)
        root.setGeometry(0, 0, self._w, self._h)
        root.setObjectName('root')
        root.setStyleSheet("""
            QWidget#root {
                background: rgba(255,255,255,240);
                border: 1px solid #e5e7eb;
                border-radius: 12px;
            }
            QPushButton {
                background: #f3f4f6; border: none; border-radius: 6px;
                padding: 4px 10px; font-size: 12px; color: #374151;
            }
            QPushButton:hover { background: #e5e7eb; }
            QPushButton:disabled { color: #9ca3af; background: #f9fafb; }
        """)

        v = QVBoxLayout(root)
        v.setContentsMargins(10, 10, 10, 10)
        v.setSpacing(6)

        h = QHBoxLayout()
        h.setSpacing(10)
        self.thumb = None
        if self.show_thumbnail:
            self.thumb = ThumbLabel()
            h.addWidget(self.thumb, 0, Qt.AlignVCenter)

        self.answer = QLabel('—')
        self.answer.setAlignment(Qt.AlignCenter)
        self.answer.setWordWrap(True)
        self.answer.setFont(QFont('Microsoft YaHei', self._fs_large, QFont.Bold))
        self.answer.setStyleSheet('color:#111827; background:transparent; border:none;')
        h.addWidget(self.answer, 1, Qt.AlignVCenter)
        v.addLayout(h, 1)

        btn_row = QHBoxLayout()
        btn_row.setSpacing(6)
        btn_row.addStretch(1)

        self.btn_select = QPushButton('框选截取')
        self.btn_retry = QPushButton('重试')
        self.btn_select.clicked.connect(self.request_select_region.emit)
        self.btn_retry.clicked.connect(self.request_retry.emit)

        btn_row.addWidget(self.btn_select)
        btn_row.addWidget(self.btn_retry)
        btn_row.addStretch(1)
        v.addLayout(btn_row, 0)

        if exclude_from_capture:
            QTimer.singleShot(200, self._try_exclude)

    def _try_exclude(self):
        try:
            hwnd = int(self.winId())
            result = ctypes.windll.user32.SetWindowDisplayAffinity(
                wintypes.HWND(hwnd), WDA_EXCLUDEFROMCAPTURE)
            self.supports_exclude = bool(result)
            logger.info('WDA_EXCLUDEFROMCAPTURE: %s',
                        '已启用' if self.supports_exclude else '不可用，回退到移动窗口')
        except Exception as e:
            logger.info('WDA_EXCLUDEFROMCAPTURE 调用失败: %s', e)
            self.supports_exclude = False

    def move_offscreen(self):
        if self.supports_exclude:
            return
        if not hasattr(self, '_saved_pos'):
            self._saved_pos = self.pos()
            self.move(-3000, -3000)

    def move_back(self):
        if self.supports_exclude:
            return
        if hasattr(self, '_saved_pos'):
            self.move(self._saved_pos)
            del self._saved_pos

    def _restore_answer_style(self):
        self.answer.setFont(QFont('Microsoft YaHei', self._fs_large, QFont.Bold))

    def _set_buttons_idle(self):
        self.btn_select.setEnabled(True)
        self.btn_retry.setEnabled(True)

    def _set_buttons_busy(self):
        self.btn_select.setEnabled(False)
        self.btn_retry.setEnabled(False)

    def set_hint(self, text):
        self._state = self.STATE_HINT
        self.answer.setText(text)
        self.answer.setFont(QFont('Microsoft YaHei', 11))
        self.answer.setStyleSheet('color:#6b7280; background:transparent; border:none;')
        self._set_buttons_idle()

    def set_state(self, state, answer=None):
        if state == self.STATE_HINT:
            if answer:
                self.set_hint(answer)
            return
        self._state = state

        if state == self.STATE_IDLE:
            self._restore_answer_style()
            self.answer.setText('—')
            self.answer.setStyleSheet('color:#111827; background:transparent; border:none;')
            self._set_buttons_idle()
        elif state == self.STATE_LOADING:
            self._restore_answer_style()
            text = answer if answer else '…'
            if len(text) > 6:
                self.answer.setFont(QFont('Microsoft YaHei', 12))
            self.answer.setText(text)
            self.answer.setStyleSheet('color:#6b7280; background:transparent; border:none;')
            self._set_buttons_busy()
        elif state == self.STATE_SUCCESS:
            self._restore_answer_style()
            self.answer.setText(answer or '—')
            self.answer.setStyleSheet('color:#111827; background:transparent; border:none;')
            self._set_buttons_idle()
        elif state == self.STATE_ERROR:
            text = answer or '处理失败'
            if len(text) > 10:
                self.answer.setFont(QFont('Microsoft YaHei', 11))
            elif len(text) > 2:
                self.answer.setFont(QFont('Microsoft YaHei', 16, QFont.Bold))
            else:
                self._restore_answer_style()
            self.answer.setText(text)
            self.answer.setStyleSheet('color:#dc2626; background:transparent; border:none;')
            self._set_buttons_idle()

    def update_thumbnail(self, pix):
        if self.show_thumbnail and self.thumb and pix and not pix.isNull():
            self.thumb.set_pixmap_full(pix)

    def mousePressEvent(self, e):
        if e.button() == Qt.LeftButton:
            self._drag = e.globalPos() - self.frameGeometry().topLeft()

    def mouseMoveEvent(self, e):
        if self._drag and e.buttons() == Qt.LeftButton:
            self.move(e.globalPos() - self._drag)

    def mouseReleaseEvent(self, e):
        self._drag = None

    def mouseDoubleClickEvent(self, e):
        if e.button() == Qt.LeftButton:
            self.request_settings.emit()

    def contextMenuEvent(self, e):
        menu = QMenu(self)
        act_settings = QAction('打开设置', menu)
        act_settings.triggered.connect(self.request_settings.emit)
        menu.addAction(act_settings)
        act_quit = QAction('退出程序', menu)
        act_quit.triggered.connect(self.request_quit.emit)
        menu.addAction(act_quit)
        menu.exec_(e.globalPos())