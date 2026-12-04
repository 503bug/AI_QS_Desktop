from PyQt5.QtCore import Qt, QRect, QPoint, pyqtSignal, QTimer
from PyQt5.QtGui import QPainter, QColor, QPen
from PyQt5.QtWidgets import QWidget, QApplication


class RegionSelector(QWidget):
    selected = pyqtSignal(object)

    def __init__(self):
        super().__init__()
        self.setWindowFlags(Qt.FramelessWindowHint | Qt.WindowStaysOnTopHint | Qt.Tool)
        self.setAttribute(Qt.WA_TranslucentBackground)
        self.setAttribute(Qt.WA_DeleteOnClose)
        self.setMouseTracking(True)
        self.setCursor(Qt.CrossCursor)
        self.setFocusPolicy(Qt.StrongFocus)
        self._start = None
        self._end = None

        screen = QApplication.primaryScreen()
        self.setGeometry(screen.virtualGeometry())

    def showEvent(self, e):
        super().showEvent(e)
        QTimer.singleShot(0, self._activate)

    def _activate(self):
        try:
            self.raise_()
            self.activateWindow()
            self.setFocus(Qt.OtherFocusReason)
        except Exception:
            pass

    def mousePressEvent(self, e):
        if e.button() == Qt.LeftButton:
            self._start = e.pos()
            self._end = e.pos()
            self.update()

    def mouseMoveEvent(self, e):
        if self._start is not None:
            self._end = e.pos()
            self.update()

    def mouseReleaseEvent(self, e):
        if e.button() != Qt.LeftButton or self._start is None:
            return
        rect = QRect(self._start, self._end).normalized()
        # ★ 不做任何尺寸限制，只要宽高都 > 0 就接受
        if rect.width() <= 0 or rect.height() <= 0:
            self.selected.emit(None)
        else:
            self.selected.emit(rect)
        self.close()

    def keyPressEvent(self, e):
        if e.key() == Qt.Key_Escape:
            self.selected.emit(None)
            self.close()

    def paintEvent(self, e):
        p = QPainter(self)
        # alpha=1 的极淡填充，让窗口有像素接收鼠标事件，视觉上不可见
        p.fillRect(self.rect(), QColor(0, 0, 0, 1))

        if self._start is not None and self._end is not None:
            rect = QRect(self._start, self._end).normalized()
            p.setPen(QPen(QColor(79, 70, 229), 2))
            p.drawRect(rect)

            text = '{} × {}'.format(rect.width(), rect.height())
            pos = rect.topLeft() + QPoint(6, -8)
            p.setPen(QColor(255, 255, 255))
            p.drawText(pos + QPoint(1, 1), text)
            p.setPen(QColor(17, 24, 39))
            p.drawText(pos, text)