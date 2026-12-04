import os
import sys
import configparser
import traceback
import logging

from PIL import Image

from PyQt5.QtCore import QObject, QRunnable, QThreadPool, pyqtSignal, QTimer
from PyQt5.QtGui import QImage, QPixmap
from PyQt5.QtWidgets import QApplication

from logger import setup_logger
from excel_bank import QuestionBank
from ocr_engine import create_ocr_engine
from question_parser import parse_question
from ai_client import create_ai_client, AIClient
from solver import Solver
from overlay import AnswerOverlay
from region_selector import RegionSelector
from settings_dialog import SettingsDialog
import hotkey_capture


logger = logging.getLogger('ai_answer')


def _load_config(path):
    encodings = ['utf-8', 'utf-8-sig', 'gbk', 'gb18030']
    last_error = None
    for enc in encodings:
        try:
            with open(path, 'r', encoding=enc) as f:
                cfg = configparser.ConfigParser()
                cfg.read_file(f)
            logger.info('配置文件读取成功，编码: %s', enc)
            return cfg
        except UnicodeDecodeError as e:
            last_error = e
            continue
        except configparser.Error as e:
            raise RuntimeError('配置文件格式错误: {}'.format(e))
        except OSError as e:
            raise RuntimeError('无法打开配置文件: {}'.format(e))

    raise RuntimeError(
        'config.ini 编码无法识别（尝试过 {}）。\n'
        '请用记事本打开 config.ini → 另存为 → 编码选择 UTF-8 → 保存后重试。\n'
        '原始错误: {}'.format(', '.join(encodings), last_error)
    )


def pil_to_qpixmap(pil_img):
    rgb = pil_img.convert('RGB')
    data = rgb.tobytes('raw', 'RGB')
    qimg = QImage(data, rgb.width, rgb.height, rgb.width * 3, QImage.Format_RGB888)
    return QPixmap.fromImage(qimg)


def merge_ocr_text(text1, text2):
    seen = set()
    merged_lines = []
    for text in (text1 or '', text2 or ''):
        for line in text.splitlines():
            line = line.strip()
            if not line:
                continue
            key = line.lower()
            if key in seen:
                continue
            seen.add(key)
            merged_lines.append(line)
    return '\n'.join(merged_lines)


def _options_incomplete(pq):
    if pq.valid:
        return False
    if not pq.reason:
        return False
    return ('选项不完整' in pq.reason or
            '选项字母不连续' in pq.reason or
            '首选项不是A' in pq.reason or
            '选项数量过少' in pq.reason or
            '未识别到选项' in pq.reason)


class _NullAI(AIClient):
    def __init__(self, reason):
        self.reason = reason

    def ask(self, prompt):
        raise RuntimeError('AI 客户端未初始化: ' + self.reason)

    def test_connection(self):
        raise RuntimeError('AI 客户端未初始化: ' + self.reason)


class WorkerSignals(QObject):
    finished = pyqtSignal(object)
    progress = pyqtSignal(str)


class Worker(QRunnable):
    def __init__(self, fn=None):
        super().__init__()
        self.fn = fn
        self.signals = WorkerSignals()

    def run(self):
        try:
            self.signals.finished.emit(self.fn())
        except Exception as e:
            logger.exception('Worker 异常')
            self.signals.finished.emit(
                {'ok': False, 'answer': '', 'source': 'worker', 'reason': str(e)})


class App:
    def __init__(self, cfg):
        self.cfg = cfg
        self.config_path = 'config.ini'

        self.bank = QuestionBank()
        try:
            path = cfg.get('bank', 'excel_path', fallback='data/bank.xlsx')
            n = self.bank.load(path)
            if n == 0:
                logger.info('题库为空或不存在: %s', path)
        except Exception as e:
            logger.error('题库加载失败: %s', e)

        try:
            self.ocr = create_ocr_engine(cfg)
            logger.info('OCR 引擎就绪: %s', type(self.ocr).__name__)
        except Exception:
            logger.exception('OCR 初始化失败')
            raise

        self.ai = self._build_ai_client()
        self.solver = Solver(self.bank, self.ai, cfg)

        self.overlay = AnswerOverlay(
            show_thumbnail=cfg.getboolean('overlay', 'show_thumbnail', fallback=False),
            width_no_thumb=cfg.getint('overlay', 'width_no_thumb', fallback=260),
            width_with_thumb=cfg.getint('overlay', 'width_with_thumb', fallback=400),
            height=cfg.getint('overlay', 'height', fallback=110),
            opacity=cfg.getfloat('overlay', 'opacity', fallback=0.95),
            exclude_from_capture=cfg.getboolean('overlay', 'exclude_from_capture', fallback=True),
        )
        self.overlay.request_select_region.connect(self.open_region_selector)
        self.overlay.request_settings.connect(self.open_settings)
        self.overlay.request_quit.connect(self.quit_app)
        self.overlay.request_retry.connect(self.retry_last)
        self.overlay.show()

        self._last_pq = None
        self._last_img = None
        self._last_region = None
        self._pool = QThreadPool.globalInstance()
        self._selector = None

        self._update_hint()

    def _build_ai_client(self):
        try:
            client = create_ai_client(self.cfg)
            logger.info('AI 客户端就绪: provider=%s',
                        self.cfg.get('ai', 'provider', fallback=''))
            return client
        except Exception as e:
            logger.info('未启用 AI: %s', e)
            return _NullAI(str(e))

    def _check_config_problem(self):
        """检查是否具备答题条件。
        本地题库、API 通道、网页登录 三项中任意一项可用即可。
        返回 None 表示可用，否则返回提示文本。"""
        has_bank = bool(self.bank.records)
        has_ai = not isinstance(self.ai, _NullAI)

        if has_bank or has_ai:
            return None

        return '需配置本地题库、API通道、网页登录\n双击悬浮窗打开设置'

    def _update_hint(self):
        problem = self._check_config_problem()
        if problem:
            self.overlay.set_hint(problem)
        else:
            self.overlay.set_hint('配置成功，请框选题目及答案')

    def quit_app(self):
        logger.info('用户退出程序')
        QApplication.quit()

    # ==================== 设置 ====================
    def open_settings(self, tab=None):
        dlg = SettingsDialog(self.cfg, self.config_path,
                             bank=self.bank, default_tab=tab, parent=None)
        if dlg.exec_() == SettingsDialog.Accepted:
            self.ai = self._build_ai_client()
            self.solver = Solver(self.bank, self.ai, self.cfg)
            logger.info('设置已更新，AI 客户端重载完成')
            self._update_hint()

    def open_settings_bank_tab(self):
        self.open_settings(tab='bank')

    # ==================== 截图区域 ====================
    def get_saved_region(self):
        raw = self.cfg.get('capture', 'region', fallback='').strip()
        if not raw:
            return None
        try:
            parts = [int(p.strip()) for p in raw.split(',')]
            return tuple(parts) if len(parts) == 4 else None
        except Exception:
            return None

    def save_region(self, rect):
        region = (rect.x(), rect.y(), rect.width(), rect.height())
        self.cfg.set('capture', 'region', ','.join(map(str, region)))
        try:
            with open(self.config_path, 'w', encoding='utf-8') as f:
                self.cfg.write(f)
        except OSError as e:
            logger.error('保存区域失败: %s', e)
        logger.info('区域已保存（Qt逻辑像素）: %s', region)

    def open_region_selector(self):
        if self._selector is not None:
            return
        logger.info('打开框选器')
        self._selector = RegionSelector()
        self._selector.selected.connect(self.on_region_selected)
        self._selector.show()
        self._selector.raise_()
        self._selector.activateWindow()

    def on_region_selected(self, rect):
        self._selector = None
        if rect is None:
            logger.info('框选取消')
            return
        self.save_region(rect)
        self.start_solve(
            (rect.x(), rect.y(), rect.width(), rect.height()), cached_pq=None)

    # ==================== 重试 ====================
    def retry_last(self):
        if self.overlay._state == AnswerOverlay.STATE_LOADING:
            return
        region = self._last_region or self.get_saved_region()
        if region is None:
            self.overlay.set_hint('没有可重试的区域\n请先「框选截取」')
            return
        logger.info('重试上次区域: %s', region)
        self.start_solve(region, cached_pq=None)

    # ==================== 求解 ====================
    def start_solve(self, region, cached_pq=None):
        if self.overlay._state == AnswerOverlay.STATE_LOADING:
            return

        problem = self._check_config_problem()
        if problem:
            logger.info('配置不足，提示用户: %s',
                        problem.replace('\n', ' '))
            self.overlay.set_hint(problem)
            return

        if region is not None:
            self._last_region = region

        self.overlay.set_state(AnswerOverlay.STATE_LOADING, '识别中…')

        if region is not None:
            dpr = QApplication.primaryScreen().devicePixelRatio()
            if dpr and dpr != 1.0:
                x, y, w, h = region
                region = (int(x * dpr), int(y * dpr), int(w * dpr), int(h * dpr))
                logger.info('DPI缩放 %.2f，截取物理像素区域: %s', dpr, region)

        if region is not None and not self.overlay.supports_exclude:
            self.overlay.move_offscreen()
            QApplication.processEvents()
            QTimer.singleShot(80, lambda: self._do_capture(region, cached_pq))
        else:
            self._do_capture(region, cached_pq)

    def _do_capture(self, region, cached_pq):
        img = None
        if region is not None:
            try:
                img = hotkey_capture.grab_region(region)
                try:
                    os.makedirs('_ocr_tmp', exist_ok=True)
                    debug_path = os.path.join('_ocr_tmp', 'last_capture.png')
                    img.save(debug_path, 'PNG')
                    logger.info('最近截图已保存: %s (%d × %d)',
                                debug_path, img.width, img.height)
                except Exception as e:
                    logger.warning('截图保存失败: %s', e)
            finally:
                if not self.overlay.supports_exclude:
                    self.overlay.move_back()
        else:
            if not self.overlay.supports_exclude:
                self.overlay.move_back()

        worker = Worker(None)

        def _job():
            if cached_pq is not None:
                worker.signals.progress.emit('检索中…')
                result = self.solver.solve(cached_pq)
                result['pil'] = self._last_img
                result['pq'] = cached_pq
                result.setdefault('ocr_source', 'cached')
                return result

            if img is None:
                return {'ok': False, 'answer': '',
                        'source': 'capture', 'reason': '未获取截图'}

            worker.signals.progress.emit('识别中…')
            text1, conf1, source1 = self.ocr.recognize(img)
            logger.info('OCR 第1次: source=%s, conf=%.2f, len=%d',
                        source1, conf1, len(text1))

            worker.signals.progress.emit('解析中…')
            pq1 = parse_question(text1)
            logger.info('第1次解析: valid=%s, type=%s, stem=%s, opts=%d, reason=%s',
                        pq1.valid, pq1.qtype, pq1.stem[:40], len(pq1.options), pq1.reason)

            pq = pq1
            source = source1
            conf = conf1

            if _options_incomplete(pq1):
                logger.info('检测到选项不完整（%s），启动放大重试', pq1.reason)
                worker.signals.progress.emit('重新识别…')
                try:
                    scale = 2.0
                    w, h = img.size
                    img_big = img.resize((int(w * scale), int(h * scale)), Image.LANCZOS)

                    text2, conf2, source2 = self.ocr.recognize(img_big)
                    logger.info('OCR 第2次(放大): source=%s, conf=%.2f, len=%d',
                                source2, conf2, len(text2))

                    merged_text = merge_ocr_text(text1, text2)
                    pq2 = parse_question(merged_text)
                    logger.info('第2次解析(合并): valid=%s, opts=%d, reason=%s',
                                pq2.valid, len(pq2.options), pq2.reason)

                    if pq2.valid or (len(pq2.options) > len(pq1.options)):
                        pq = pq2
                        source = source1 + '+' + source2
                        conf = max(conf1, conf2)
                        logger.info('采用合并后的识别结果')
                    else:
                        logger.info('合并后仍不完整，保留第一次结果')
                except Exception as e:
                    logger.warning('放大重试失败: %s', e)

            worker.signals.progress.emit('检索中…')
            result = self.solver.solve(pq)
            result['pil'] = img
            result['pq'] = pq
            result['ocr_source'] = source
            result['ocr_conf'] = conf
            return result

        worker.fn = _job
        worker.signals.progress.connect(self._on_progress)
        worker.signals.finished.connect(self.on_solve_finished)
        self._pool.start(worker)

    def _on_progress(self, text):
        if self.overlay._state == AnswerOverlay.STATE_LOADING:
            self.overlay.set_state(AnswerOverlay.STATE_LOADING, text)

    def on_solve_finished(self, result):
        ok = bool(result.get('ok'))
        answer = result.get('answer') or ''
        source = result.get('source', '')
        ocr_source = result.get('ocr_source', '')
        reason = result.get('reason', '')

        logger.info('求解结果: ok=%s, answer=%s, source=%s, ocr=%s, reason=%s',
                    ok, answer, source, ocr_source, reason)

        if ok:
            display = answer
            if 'dual_conflict' in ocr_source or 'stemonly' in source:
                display = '{} ?'.format(answer)
            self.overlay.set_state(AnswerOverlay.STATE_SUCCESS, display)
        else:
            short = self._format_failure(source, reason)
            self.overlay.set_state(AnswerOverlay.STATE_ERROR, short)

        pil = result.get('pil')
        if pil is not None:
            self._last_img = pil
            self.overlay.update_thumbnail(pil_to_qpixmap(pil))
        self._last_pq = result.get('pq')

    def _format_failure(self, source, reason):
        reason = (reason or '').strip()
        source = source or ''

        if source == 'capture':
            return '截图失败'
        if source == 'worker':
            return '处理异常'
        if source == 'parse':
            if '未识别到文本' in reason:
                return '未识别到文字'
            if '未识别到选项' in reason:
                return '未识别到选项'
            if '未解析出题干' in reason:
                return '未识别到题干'
            if '选项数量' in reason:
                return '选项识别不全'
            if '首选项' in reason or '字母' in reason:
                return '选项顺序异常'
            return '识别失败'
        if source == 'ai' or source.startswith('ai_'):
            if isinstance(self.ai, _NullAI):
                if self.bank.records:
                    return '题库未命中，未配置 AI'
                return '未配置 AI 通道'
            if '未识别' in reason:
                return 'AI 选项不符'
            if '为空' in reason:
                return 'AI 返回为空'
            low = reason.lower()
            if '超时' in reason or 'timed out' in low or 'timeout' in low:
                return 'AI 请求超时'
            return 'AI 请求失败'
        if reason:
            return reason.split('\n')[0][:15]
        return '处理失败'


def run():
    if not os.path.exists('config.ini'):
        print('缺少 config.ini，请与 main.py 放在同一目录')
        sys.exit(1)

    cfg = _load_config('config.ini')

    setup_logger(cfg)
    logger.info('程序启动')

    app = QApplication(sys.argv)
    app.setQuitOnLastWindowClosed(False)

    try:
        ui = App(cfg)
    except Exception:
        logger.exception('启动失败')
        traceback.print_exc()
        return

    def _on_exit():
        if ui.bank.ai_cache:
            logger.info('本次缓存 %d 条 AI 答案', len(ui.bank.ai_cache))
        logger.info('程序退出')

    app.aboutToQuit.connect(_on_exit)
    sys.exit(app.exec_())