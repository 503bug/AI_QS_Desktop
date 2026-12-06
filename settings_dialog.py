import os
import re
import io
import json
import time
import base64
import logging
import webbrowser
from concurrent.futures import ThreadPoolExecutor, as_completed

from PyQt5.QtCore import QThread, pyqtSignal
from PyQt5.QtWidgets import (
    QDialog, QVBoxLayout, QHBoxLayout, QFormLayout, QGroupBox,
    QLineEdit, QComboBox, QPushButton, QLabel,
    QMessageBox, QWidget, QTabWidget, QFileDialog,
    QApplication, QCheckBox,
)

logger = logging.getLogger('ai_answer')


# ==================== Base URL 探测辅助 ====================
def _candidate_base_urls(base_url):
    base = (base_url or '').strip()
    while base.endswith('/'):
        base = base[:-1]
    if not base:
        return []
    if base.endswith('/chat/completions'):
        base = base[:-len('/chat/completions')]
        while base.endswith('/'):
            base = base[:-1]
    if not base:
        return []
    candidates = [base]
    if not re.search(r'/v\d+(?:beta|alpha)?$', base, re.IGNORECASE):
        candidates.append(base + '/v1')
    seen = set()
    uniq = []
    for c in candidates:
        if c not in seen:
            seen.add(c)
            uniq.append(c)
    return uniq


def _probe_url(api_key, url, preferred_model, timeout=20):
    from openai import OpenAI
    client = OpenAI(api_key=api_key, base_url=url, timeout=timeout)
    models = []
    try:
        resp = client.models.list()
        models = [m.id for m in resp.data]
    except Exception as e:
        logger.debug('models.list 失败 (%s): %s', url, str(e)[:120])
    test_models = []
    if preferred_model:
        test_models.append(preferred_model)
    if models and models[0] not in test_models:
        test_models.append(models[0])
    if not test_models:
        raise RuntimeError('/models 不可用，且未填写 Model，无法确定测试模型')
    last_error = None
    for test_model in test_models:
        try:
            resp = client.chat.completions.create(
                model=test_model,
                messages=[{'role': 'user', 'content': '回复一个字：ok'}],
                temperature=0, max_tokens=8,
            )
            reply = (resp.choices[0].message.content or '').strip()
            return models, test_model, reply
        except Exception as e:
            last_error = e
            logger.info('chat 探测失败 %s [%s]: %s', url, test_model, str(e)[:100])
    raise last_error if last_error else RuntimeError('探测失败')


def _resolve_working_url(api_key, base_url, preferred_model, timeout=20):
    candidates = _candidate_base_urls(base_url)
    if not candidates:
        raise RuntimeError('Base URL 为空')
    last_error = None
    for url in candidates:
        try:
            models, used_model, reply = _probe_url(
                api_key, url, preferred_model, timeout=timeout)
            logger.info('Base URL 命中: %s（原填: %s）', url, base_url)
            return url, models, used_model, reply
        except Exception as e:
            last_error = e
            logger.info('探测 Base URL 失败: %s (%s)', url, str(e)[:100])
    raise RuntimeError('无法连接 Base URL（已尝试: {}）。最后错误: {}'.format(
        '、'.join(candidates), str(last_error)[:200]))


# ==================== 测试线程 ====================
class _TestWorker(QThread):
    result = pyqtSignal(bool, str, object)

    def __init__(self, test_fn):
        super().__init__()
        self.test_fn = test_fn

    def run(self):
        try:
            res = self.test_fn()
            if isinstance(res, tuple) and len(res) == 2:
                msg, extra = res
                self.result.emit(True, msg or '连接成功', extra)
            else:
                self.result.emit(True, res or '连接成功', None)
        except Exception as e:
            self.result.emit(False, str(e), None)


class _ModelProbeWorker(QThread):
    """检测模型：自己拉取模型列表 → 逐模型做文本/图片探活 → 返回带标注列表。"""
    progress = pyqtSignal(int, int)
    done = pyqtSignal(bool, object, str)

    def __init__(self, api_key, base_url, current_model):
        super().__init__()
        self.api_key = api_key
        self.base_url = base_url
        self.current_model = current_model

    def run(self):
        try:
            from openai import OpenAI
            from PIL import Image

            candidate_urls = _candidate_base_urls(self.base_url)
            if not candidate_urls:
                self.done.emit(False, None, 'Base URL 为空')
                return

            # 1. 自己遍历候选 URL 拉取模型列表（不依赖单模型 chat）
            working_url = None
            all_models = []
            url_errors = []
            for url in candidate_urls:
                try:
                    c = OpenAI(api_key=self.api_key, base_url=url, timeout=20)
                    resp = c.models.list()
                    models = [m.id for m in resp.data]
                    if models:
                        working_url = url
                        all_models = models
                        logger.info('[检测模型] 使用 URL: %s，拉取到 %d 个模型',
                                    url, len(models))
                        break
                    url_errors.append('{} -> 空列表'.format(url))
                except Exception as e:
                    url_errors.append('{} -> {}'.format(url, str(e)[:80]))

            if working_url is None:
                if self.current_model:
                    working_url = candidate_urls[-1]
                    logger.warning('[检测模型] 模型列表拉取失败（%s），'
                                   '将用 %s + 手填 Model 继续探测',
                                   ' | '.join(url_errors), working_url)
                else:
                    self.done.emit(False, None,
                                   '模型列表拉取失败且未填写 Model：'
                                   + ' | '.join(url_errors))
                    return

            # 2. 生成 32×32 红色 PNG（避免 8×8 被某些模型拒）
            buf = io.BytesIO()
            Image.new('RGB', (32, 32), (255, 0, 0)).save(buf, 'PNG')
            data_url = 'data:image/png;base64,' + \
                       base64.b64encode(buf.getvalue()).decode()

            # 3. 组装候选模型：用户手填的优先
            candidates = list(all_models)
            if self.current_model and self.current_model not in candidates:
                candidates.insert(0, self.current_model)
            if not candidates:
                self.done.emit(False, None, '无模型候选，请填写 Model 或检查 API 配置')
                return

            total = len(candidates)
            done_count = 0
            available = []
            failures = []

            def probe(model):
                c = OpenAI(api_key=self.api_key, base_url=working_url, timeout=30)

                # 文本探活（429 重试一次）
                txt = None
                text_err = ''
                for attempt in range(2):
                    try:
                        r = c.chat.completions.create(
                            model=model,
                            messages=[{'role': 'user',
                                       'content': '回复一个字：ok'}],
                            temperature=0, max_tokens=8,
                        )
                        txt = (r.choices[0].message.content or '').strip()
                        break
                    except Exception as e:
                        text_err = str(e)[:120]
                        low = text_err.lower()
                        if ('429' in text_err or 'rate' in low or 'quota' in low) \
                                and attempt == 0:
                            time.sleep(1.0)
                            continue
                        break
                if not txt:
                    return model, None, 'text: ' + (text_err or '空回复')

                # 图片探活
                try:
                    r = c.chat.completions.create(
                        model=model,
                        messages=[{
                            'role': 'user',
                            'content': [
                                {'type': 'text',
                                 'text': '这张图是什么颜色？只回答一个颜色词'},
                                {'type': 'image_url',
                                 'image_url': {'url': data_url}},
                            ],
                        }],
                        temperature=0, max_tokens=16,
                    )
                    (r.choices[0].message.content or '').strip()
                    return model, '视觉', ''
                except Exception as e:
                    return model, '文本', 'image-unsupported: ' + str(e)[:60]

            # 4. 并发探测，降并发到 4 避免 429
            with ThreadPoolExecutor(max_workers=4) as pool:
                futures = {pool.submit(probe, m): m for m in candidates}
                for fut in as_completed(futures):
                    model, label, info = fut.result()
                    done_count += 1
                    if label:
                        available.append((model, label))
                        logger.info('[检测模型] %s -> %s', model, label)
                    else:
                        failures.append((model, info))
                        logger.info('[检测模型] %s -> 不可用 (%s)', model, info)
                    self.progress.emit(done_count, total)

            order = {m: i for i, m in enumerate(candidates)}
            available.sort(key=lambda x: order.get(x[0], 999))

            logger.info('[检测模型] 完成: 可用 %d / 共 %d', len(available), total)
            self.done.emit(True, {
                'available': available,
                'total': total,
                'failures': failures,
                'working_url': working_url,
                'original_url': self.base_url,
                'url_errors': url_errors,
            }, '')
        except Exception as e:
            logger.exception('检测模型失败')
            self.done.emit(False, None, str(e))


class SettingsDialog(QDialog):
    def __init__(self, cfg, config_path='config.ini', bank=None,
                 default_tab=None, parent=None):
        super().__init__(parent)
        self.cfg = cfg
        self.config_path = config_path
        self.bank = bank
        self._test_worker = None
        self._model_probe = None
        self._bank_changed = False

        initial = (cfg.get('ai', 'provider', fallback='').strip().lower())
        self._active_provider = initial if initial in ('api_key', 'web_session') else ''

        self._model_capability = {}
        self._baseline_api_key = ''
        self._baseline_base_url = ''
        self._suppress_api_field_changed = False

        self.setWindowTitle('AI答题助手 — 设置')
        self.setMinimumWidth(680)
        self.setModal(True)

        self._build_ui()
        self._load_from_config()

        if default_tab == 'bank':
            self.tabs.setCurrentIndex(2)
        elif default_tab == 'account':
            self.tabs.setCurrentIndex(1)

    # ==================== UI ====================
    def _build_ui(self):
        layout = QVBoxLayout(self)
        layout.setSpacing(10)

        self.tabs = QTabWidget()
        self.tabs.addTab(self._build_api_tab(), 'API 通道')
        self.tabs.addTab(self._build_account_tab(), '账号登录')
        self.tabs.addTab(self._build_bank_tab(), '题库')
        layout.addWidget(self.tabs, 1)

        bottom_row = QHBoxLayout()
        self.btn_quit = QPushButton('退出程序')
        self.btn_quit.setStyleSheet(
            'QPushButton { color: #dc2626; background: transparent; border: none; '
            'font-size: 13px; padding: 4px 8px; }'
            'QPushButton:hover { color: #b91c1c; text-decoration: underline; }'
        )
        self.btn_quit.clicked.connect(self._quit_application)
        bottom_row.addWidget(self.btn_quit)

        bottom_row.addStretch()

        self.btn_cancel = QPushButton('取消')
        self.btn_cancel.clicked.connect(self.reject)
        self.btn_save = QPushButton('保存')
        self.btn_save.setDefault(True)
        self.btn_save.clicked.connect(self._save)
        bottom_row.addWidget(self.btn_cancel)
        bottom_row.addWidget(self.btn_save)

        layout.addLayout(bottom_row)

    def _build_api_tab(self):
        w = QWidget()
        layout = QVBoxLayout(w)
        layout.setSpacing(12)

        self.api_group = QGroupBox('API 配置')
        api_form = QFormLayout(self.api_group)
        api_form.setFieldGrowthPolicy(QFormLayout.AllNonFixedFieldsGrow)

        self.edit_api_key = QLineEdit()
        self.edit_api_key.setEchoMode(QLineEdit.Password)
        self.edit_api_key.setPlaceholderText('sk-xxxxxxxx')
        self.edit_api_key.textChanged.connect(self._on_api_field_changed)
        key_row = QHBoxLayout()
        key_row.setContentsMargins(0, 0, 0, 0)
        key_row.setSpacing(6)
        key_row.addWidget(self.edit_api_key, 1)
        self.btn_show_key = QPushButton('显示')
        self.btn_show_key.setFixedWidth(60)
        self.btn_show_key.setCheckable(True)
        self.btn_show_key.toggled.connect(self._toggle_key_visibility)
        key_row.addWidget(self.btn_show_key)
        api_form.addRow('API Key:', self._wrap(key_row))

        self.edit_base_url = QLineEdit()
        self.edit_base_url.setPlaceholderText('https://api.deepseek.com')
        self.edit_base_url.textChanged.connect(self._on_api_field_changed)
        self.edit_base_url.editingFinished.connect(self._normalize_base_url_field)
        api_form.addRow('Base URL:', self.edit_base_url)

        self.combo_model = QComboBox()
        self.combo_model.setEditable(True)
        self.combo_model.setInsertPolicy(QComboBox.NoInsert)
        self.combo_model.lineEdit().setPlaceholderText(
            '点击「检查连通性」自动拉取模型列表')
        self.combo_model.editTextChanged.connect(self._on_api_field_changed)
        api_form.addRow('Model:', self.combo_model)

        hint = QLabel(
            '<span style="color:#6b7280;">'
            '支持任意 OpenAI 兼容端点<br>'
            '检查连通性只显示本次拉取的模型：'
            '「检测模型」会依次做文本与图片探活，标注 '
            '<b>[视觉]</b>（可截图回答）或 <b>[文本]</b>（仅文本回答）。</span>')
        hint.setWordWrap(True)
        api_form.addRow('', hint)
        layout.addWidget(self.api_group)

        test_row = QHBoxLayout()
        test_row.setSpacing(8)
        self.btn_test = QPushButton('检查连通性')
        self.btn_test.clicked.connect(self._test_api_connection)
        test_row.addWidget(self.btn_test)

        self.btn_test_models = QPushButton('检测模型')
        self.btn_test_models.clicked.connect(self._test_models)
        test_row.addWidget(self.btn_test_models)

        test_row.addSpacing(10)

        self.btn_api_enable = QPushButton('启用')
        self.btn_api_enable.clicked.connect(self._enable_api)
        test_row.addWidget(self.btn_api_enable)

        self.btn_api_stop = QPushButton('停止')
        self.btn_api_stop.clicked.connect(self._stop_api)
        test_row.addWidget(self.btn_api_stop)

        self.label_api_state = QLabel('')
        test_row.addWidget(self.label_api_state)
        test_row.addStretch()
        layout.addLayout(test_row)

        self.label_test_result = QLabel('')
        self.label_test_result.setWordWrap(True)
        layout.addWidget(self.label_test_result)

        layout.addStretch()
        return w

    def _build_account_tab(self):
        w = QWidget()
        layout = QVBoxLayout(w)
        layout.setSpacing(12)

        self.web_group = QGroupBox('DeepSeek 网页登录')
        web_layout = QVBoxLayout(self.web_group)

        token_row = QHBoxLayout()
        token_row.addWidget(QLabel('userToken:'))
        self.edit_user_token = QLineEdit()
        self.edit_user_token.setEchoMode(QLineEdit.Password)
        self.edit_user_token.setPlaceholderText('从浏览器 F12 复制的 userToken')
        self.edit_user_token.textChanged.connect(self._on_web_field_changed)
        token_row.addWidget(self.edit_user_token, 1)
        self.btn_show_token = QPushButton('显示')
        self.btn_show_token.setFixedWidth(60)
        self.btn_show_token.setCheckable(True)
        self.btn_show_token.toggled.connect(self._toggle_token_visibility)
        token_row.addWidget(self.btn_show_token)
        web_layout.addLayout(token_row)

        model_row = QHBoxLayout()
        model_row.addWidget(QLabel('模型:'))
        self.combo_web_model = QComboBox()
        self.combo_web_model.addItems([
            'deepseek-v4-flash',
            'deepseek-v4-pro',
        ])
        model_row.addWidget(self.combo_web_model, 1)
        web_layout.addLayout(model_row)

        action_row = QHBoxLayout()
        self.btn_open_login = QPushButton('① 打开 DeepSeek 登录页')
        self.btn_open_login.clicked.connect(self._open_deepseek_login)
        self.btn_token_guide = QPushButton('② 查看 token 获取步骤')
        self.btn_token_guide.clicked.connect(self._show_token_guide)
        self.btn_logout = QPushButton('退出账号')
        self.btn_logout.clicked.connect(self._logout_account)

        action_row.addWidget(self.btn_open_login)
        action_row.addWidget(self.btn_token_guide)
        action_row.addWidget(self.btn_logout)

        action_row.addSpacing(10)
        self.chk_thinking = QCheckBox('深度思考')
        self.chk_thinking.setChecked(True)
        self.chk_search = QCheckBox('智能搜索')
        self.chk_search.setChecked(True)
        action_row.addWidget(self.chk_thinking)
        action_row.addWidget(self.chk_search)

        action_row.addStretch()
        web_layout.addLayout(action_row)

        tip = QLabel('<span style="color:#6b7280;">p2d-deepseek 已内置 PoW 处理，'
                     '粘贴 userToken 即可使用，无需额外配置。</span>')
        tip.setWordWrap(True)
        web_layout.addWidget(tip)

        risk = QLabel('<span style="color:#dc2626;">⚠ 网页登录态使用非公开接口，'
                      '可能违反 DeepSeek 服务条款并导致账号被限制。请优先使用 API Key。</span>')
        risk.setWordWrap(True)
        web_layout.addWidget(risk)

        layout.addWidget(self.web_group)

        account_hint = QLabel(
            '<span style="color:#6b7280;">'
            '「API 通道」与「账号登录」<b>同一时间只允许启用一个</b>；'
            '当前已启用的通道占用时，另一侧「启用」按钮会被禁用（点「停止」即可解禁）。<br>'
            '本地题库与任一 AI 通道可同时生效，且<b>本地题库优先级高于 AI</b>——'
            '题库命中时不会调用 AI。</span>')
        account_hint.setWordWrap(True)
        layout.addWidget(account_hint)

        test_row = QHBoxLayout()
        test_row.setSpacing(8)
        self.btn_test_login = QPushButton('检查连通性')
        self.btn_test_login.clicked.connect(self._test_web_connection)
        test_row.addWidget(self.btn_test_login)

        test_row.addSpacing(10)

        self.btn_web_enable = QPushButton('启用')
        self.btn_web_enable.clicked.connect(self._enable_web)
        test_row.addWidget(self.btn_web_enable)

        self.btn_web_stop = QPushButton('停止')
        self.btn_web_stop.clicked.connect(self._stop_web)
        test_row.addWidget(self.btn_web_stop)

        self.label_web_state = QLabel('')
        test_row.addWidget(self.label_web_state)
        test_row.addStretch()
        layout.addLayout(test_row)

        self.label_test_login_result = QLabel('')
        self.label_test_login_result.setWordWrap(True)
        layout.addWidget(self.label_test_login_result)

        layout.addStretch()
        return w

    def _build_bank_tab(self):
        w = QWidget()
        layout = QVBoxLayout(w)
        layout.setSpacing(12)

        path_group = QGroupBox('当前题库')
        path_layout = QFormLayout(path_group)
        self.bank_path_label = QLabel('-')
        self.bank_path_label.setWordWrap(True)
        self.bank_path_label.setStyleSheet('color:#374151;')
        path_layout.addRow('路径:', self.bank_path_label)

        self.bank_stats_label = QLabel('尚未导入')
        self.bank_stats_label.setStyleSheet('color:#6b7280;')
        path_layout.addRow('统计:', self.bank_stats_label)
        layout.addWidget(path_group)

        btn_row = QHBoxLayout()
        self.btn_import_bank = QPushButton('导入 Excel 题库')
        self.btn_import_bank.clicked.connect(self._import_bank_file)
        self.btn_reload_bank = QPushButton('重新加载')
        self.btn_reload_bank.clicked.connect(self._reload_bank)
        self.btn_clear_bank = QPushButton('清除题库')
        self.btn_clear_bank.setStyleSheet(
            'QPushButton { color: #dc2626; }'
            'QPushButton:hover { background: #fee2e2; }')
        self.btn_clear_bank.clicked.connect(self._clear_bank)
        btn_row.addWidget(self.btn_import_bank)
        btn_row.addWidget(self.btn_reload_bank)
        btn_row.addWidget(self.btn_clear_bank)
        btn_row.addStretch()
        layout.addLayout(btn_row)

        hint = QLabel(
            '<span style="color:#6b7280;">'
            '支持 .xlsx / .xls。导入后自动复制到 <b>data/bank.xlsx</b>。<br>'
            '表头建议：bank_name / type / stem / options / answer / analysis；<br>'
            '也兼容「题型 / 题目 / 选项A-D / 正确答案 / 解析」原始格式。<br>'
            '判断题答案 A/B 会自动转换为 对/错；题目按题干指纹自动去重。<br>'
            '<b>本地题库优先级高于 AI</b>——题库命中时不会调用 API 或网页登录态。<br>'
            '<b style="color:#dc2626;">清除题库</b>会删除 data/bank.xlsx 并清空内存索引，操作不可撤销。'
            '</span>')
        hint.setWordWrap(True)
        layout.addWidget(hint)
        layout.addStretch()
        return w

    @staticmethod
    def _wrap(layout):
        w = QWidget()
        w.setLayout(layout)
        return w

    # ==================== Base URL 输入规范化 ====================
    def _normalize_base_url(self, url):
        url = (url or '').strip()
        while url.endswith('/'):
            url = url[:-1]
        return url

    def _normalize_base_url_field(self):
        current = self.edit_base_url.text().strip()
        if not current:
            return
        fixed = self._normalize_base_url(current)
        if fixed != current:
            self.edit_base_url.blockSignals(True)
            self.edit_base_url.setText(fixed)
            self.edit_base_url.blockSignals(False)
            self._on_api_field_changed()

    # ==================== 当前模型名 ====================
    def _current_model_name(self):
        text = self.combo_model.currentText().strip()
        if not text:
            return ''
        idx = self.combo_model.currentIndex()
        if idx >= 0 and self.combo_model.itemText(idx) == text:
            data = self.combo_model.itemData(idx)
            if data:
                return data
        m = re.match(r'^(.+?)\s*\[(?:视觉|文本)\]$', text)
        if m:
            return m.group(1).strip()
        return text

    # ==================== 模型下拉框重建 ====================
    def _rebuild_model_combo(self, models, preferred_model=None):
        self._suppress_api_field_changed = True
        try:
            self.combo_model.blockSignals(True)
            self.combo_model.clear()
            for m in models:
                label = self._model_capability.get(m)
                if label:
                    self.combo_model.addItem('{}  [{}]'.format(m, label), m)
                else:
                    self.combo_model.addItem(m, m)

            target_idx = -1
            if preferred_model:
                for i in range(self.combo_model.count()):
                    if self.combo_model.itemData(i) == preferred_model:
                        target_idx = i
                        break
            if target_idx < 0 and self.combo_model.count() > 0:
                target_idx = 0
            if target_idx >= 0:
                self.combo_model.setCurrentIndex(target_idx)
                self.combo_model.lineEdit().setText(
                    self.combo_model.itemText(target_idx))
            self.combo_model.blockSignals(False)
        finally:
            self._suppress_api_field_changed = False

    def _restore_model_combo(self, current_model):
        if not self._model_capability:
            self.combo_model.setEditText(current_model)
            return

        self._suppress_api_field_changed = True
        try:
            self.combo_model.blockSignals(True)
            self.combo_model.clear()
            for m, label in self._model_capability.items():
                self.combo_model.addItem('{}  [{}]'.format(m, label), m)

            if current_model and current_model not in self._model_capability:
                self.combo_model.addItem(current_model, current_model)

            target_idx = 0
            if current_model:
                for i in range(self.combo_model.count()):
                    if self.combo_model.itemData(i) == current_model:
                        target_idx = i
                        break
            if self.combo_model.count() > 0:
                self.combo_model.setCurrentIndex(target_idx)
                self.combo_model.lineEdit().setText(
                    self.combo_model.itemText(target_idx))
            self.combo_model.blockSignals(False)
        finally:
            self._suppress_api_field_changed = False

    # ==================== 凭据变化检测 ====================
    def _check_credentials_changed(self):
        cur_key = self.edit_api_key.text().strip()
        cur_url = self.edit_base_url.text().strip()
        if cur_key == self._baseline_api_key and cur_url == self._baseline_base_url:
            return
        if self._model_capability:
            self._model_capability.clear()
            logger.info('API Key/Base URL 已变化，清空模型能力缓存')
        self._baseline_api_key = cur_key
        self._baseline_base_url = cur_url

    # ==================== 交互 ====================
    def _toggle_key_visibility(self, checked):
        self.edit_api_key.setEchoMode(QLineEdit.Normal if checked else QLineEdit.Password)
        self.btn_show_key.setText('隐藏' if checked else '显示')

    def _toggle_token_visibility(self, checked):
        self.edit_user_token.setEchoMode(QLineEdit.Normal if checked else QLineEdit.Password)
        self.btn_show_token.setText('隐藏' if checked else '显示')

    def _is_testing(self):
        if self._test_worker is not None and self._test_worker.isRunning():
            return True
        if self._model_probe is not None and self._model_probe.isRunning():
            return True
        return False

    def _is_api_ready(self):
        return bool(self.edit_api_key.text().strip()
                    and self.edit_base_url.text().strip()
                    and self._current_model_name())

    def _is_web_ready(self):
        return bool(self.edit_user_token.text().strip())

    # ==================== 启用 / 停止 ====================
    def _on_api_field_changed(self):
        if self._suppress_api_field_changed:
            return
        self._check_credentials_changed()
        self._update_enable_states()

    def _on_web_field_changed(self):
        self._update_enable_states()

    def _update_enable_states(self):
        if self._active_provider == 'api_key' and not self._is_api_ready():
            self._active_provider = ''
        elif self._active_provider == 'web_session' and not self._is_web_ready():
            self._active_provider = ''

        api_ready = self._is_api_ready()
        web_ready = self._is_web_ready()

        if self._active_provider == 'api_key':
            self.btn_api_enable.setEnabled(False)
            self.btn_api_stop.setEnabled(True)
            self.label_api_state.setText('● 已启用')
            self.label_api_state.setStyleSheet('color:#059669; font-weight:bold;')
        else:
            self.btn_api_enable.setEnabled(api_ready)
            self.btn_api_stop.setEnabled(False)
            if self._active_provider == 'web_session':
                self.label_api_state.setText('○ 未启用（网页登录态已启用）')
                self.label_api_state.setStyleSheet('color:#9ca3af;')
            else:
                self.label_api_state.setText('○ 未启用')
                self.label_api_state.setStyleSheet('color:#6b7280;')

        if self._active_provider == 'web_session':
            self.btn_web_enable.setEnabled(False)
            self.btn_web_stop.setEnabled(True)
            self.label_web_state.setText('● 已启用')
            self.label_web_state.setStyleSheet('color:#059669; font-weight:bold;')
        else:
            self.btn_web_enable.setEnabled(web_ready)
            self.btn_web_stop.setEnabled(False)
            if self._active_provider == 'api_key':
                self.label_web_state.setText('○ 未启用（API 通道已启用）')
                self.label_web_state.setStyleSheet('color:#9ca3af;')
            else:
                self.label_web_state.setText('○ 未启用')
                self.label_web_state.setStyleSheet('color:#6b7280;')

    def _enable_api(self):
        if not self._is_api_ready():
            QMessageBox.warning(self, '无法启用',
                                '请先完整填写 API Key、Base URL、Model')
            return
        self._active_provider = 'api_key'
        self._update_enable_states()

    def _stop_api(self):
        if self._active_provider == 'api_key':
            self._active_provider = ''
            self._update_enable_states()

    def _enable_web(self):
        if not self._is_web_ready():
            QMessageBox.warning(self, '无法启用', '请先填写 userToken')
            return
        self._active_provider = 'web_session'
        self._update_enable_states()

    def _stop_web(self):
        if self._active_provider == 'web_session':
            self._active_provider = ''
            self._update_enable_states()

    # ==================== 载入 ====================
    def _load_from_config(self):
        api_key = self.cfg.get('ai', 'api_key', fallback='')
        base_url = self.cfg.get('ai', 'base_url', fallback='')
        self.edit_api_key.blockSignals(True)
        self.edit_base_url.blockSignals(True)
        self.edit_api_key.setText(api_key)
        self.edit_base_url.setText(base_url)
        self.edit_api_key.blockSignals(False)
        self.edit_base_url.blockSignals(False)
        self._baseline_api_key = api_key.strip()
        self._baseline_base_url = base_url.strip()

        raw = self.cfg.get('ai', 'model_capability', fallback='').strip()
        if raw:
            try:
                parsed = json.loads(raw)
                if isinstance(parsed, dict):
                    self._model_capability = {
                        str(k): str(v) for k, v in parsed.items()
                        if v in ('视觉', '文本')
                    }
            except Exception as e:
                logger.warning('model_capability 解析失败: %s', e)
                self._model_capability = {}
        logger.info('已载入模型能力缓存: %s', self._model_capability)

        model = self.cfg.get('ai', 'model', fallback='').strip()
        if model:
            self._restore_model_combo(model)

        self.edit_user_token.setText(
            self.cfg.get('web_session', 'user_token', fallback=''))
        web_model = self.cfg.get('web_session', 'model',
                                 fallback='deepseek-v4-flash').strip()
        idx = self.combo_web_model.findText(web_model)
        if idx >= 0:
            self.combo_web_model.setCurrentIndex(idx)
        else:
            self.combo_web_model.addItem(web_model)
            self.combo_web_model.setCurrentText(web_model)

        self.chk_thinking.setChecked(
            self.cfg.getboolean('web_session', 'thinking', fallback=True))
        self.chk_search.setChecked(
            self.cfg.getboolean('web_session', 'search', fallback=True))

        self._update_enable_states()
        self._update_bank_display()

    def _update_bank_display(self):
        path = self.cfg.get('bank', 'excel_path', fallback='data/bank.xlsx')
        exists = os.path.exists(path)
        self.bank_path_label.setText(path if exists else '（未导入）')
        if self.bank is not None and self.bank.records:
            s = self.bank.load_stats or {}
            self.bank_stats_label.setText(
                '共 {} 道题（原始 {}，去重跳过 {}）'.format(
                    s.get('after_dedup', len(self.bank.records)),
                    s.get('total', 0),
                    s.get('dup', 0)))
        elif exists:
            self.bank_stats_label.setText('文件存在但尚未加载')
        else:
            self.bank_stats_label.setText('尚未导入题库')

        has_bank = exists or (self.bank is not None and bool(self.bank.records))
        self.btn_clear_bank.setEnabled(has_bank)
        self.btn_reload_bank.setEnabled(exists)

    # ==================== 题库操作 ====================
    def _import_bank_file(self):
        path, _ = QFileDialog.getOpenFileName(
            self, '选择题库文件', '', 'Excel 文件 (*.xlsx *.xls)')
        if not path:
            return
        os.makedirs('data', exist_ok=True)
        dst = os.path.abspath(os.path.join('data', 'bank.xlsx'))
        try:
            import shutil
            shutil.copy2(path, dst)
        except Exception as e:
            QMessageBox.critical(self, '导入失败', '复制文件失败: {}'.format(e))
            return
        from excel_bank import QuestionBank
        test_bank = QuestionBank()
        try:
            n = test_bank.load(dst)
        except Exception as e:
            QMessageBox.critical(self, '导入失败', '解析失败: {}'.format(e))
            return
        if n == 0:
            QMessageBox.warning(self, '导入失败', '文件中没有解析到任何有效题目')
            return
        self.cfg.set('bank', 'excel_path', dst)
        try:
            with open(self.config_path, 'w', encoding='utf-8') as f:
                self.cfg.write(f)
        except OSError as e:
            QMessageBox.critical(self, '保存失败', '写入配置失败: {}'.format(e))
            return
        if self.bank is not None:
            self.bank.by_fp = test_bank.by_fp
            self.bank.records = test_bank.records
            self.bank.by_bank = test_bank.by_bank
            self.bank.load_stats = test_bank.load_stats
        self._bank_changed = True
        self._update_bank_display()
        QMessageBox.information(
            self, '导入成功',
            '已导入 {} 道题（原始 {}，去重跳过 {}）'.format(
                n, test_bank.load_stats.get('total', 0),
                test_bank.load_stats.get('dup', 0)))

    def _reload_bank(self):
        if self.bank is None:
            return
        path = self.cfg.get('bank', 'excel_path', fallback='data/bank.xlsx')
        if not os.path.exists(path):
            QMessageBox.warning(self, '无法加载', '题库文件不存在: {}'.format(path))
            return
        try:
            n = self.bank.load(path)
        except Exception as e:
            QMessageBox.critical(self, '加载失败', str(e))
            return
        self._bank_changed = True
        self._update_bank_display()
        QMessageBox.information(self, '重新加载完成', '共 {} 道题'.format(n))

    def _clear_bank(self):
        path = self.cfg.get('bank', 'excel_path', fallback='data/bank.xlsx')
        has_file = os.path.exists(path)
        has_memory = self.bank is not None and bool(self.bank.records)
        if not has_file and not has_memory:
            QMessageBox.information(self, '无需清除', '当前没有已加载的题库。')
            return
        reply = QMessageBox.warning(
            self, '确认清除题库',
            '此操作将：\n\n  1. 删除题库文件：{}\n  2. 清空内存中的题目索引\n\n'
            '清除后只能依赖 AI 答题，操作不可撤销。是否继续？'.format(path),
            QMessageBox.Yes | QMessageBox.No, QMessageBox.No)
        if reply != QMessageBox.Yes:
            return
        if has_file:
            try:
                os.remove(path)
                logger.info('已删除题库文件: %s', path)
            except OSError as e:
                QMessageBox.critical(self, '删除失败', '无法删除文件: {}'.format(e))
                return
        if self.bank is not None:
            self.bank.by_fp.clear()
            self.bank.records.clear()
            self.bank.by_bank.clear()
            self.bank.ai_cache.clear()
            self.bank.load_stats = {'total': 0, 'valid': 0, 'dup': 0, 'after_dedup': 0}
        self._bank_changed = True
        self._update_bank_display()
        logger.info('题库已清除')
        QMessageBox.information(
            self, '清除完成',
            '题库已清除。\n\n如需重新导入，请点击「导入 Excel 题库」。\n'
            '注意：未启用 AI 时，本程序将无法答题。')

    # ==================== 保存 ====================
    def _collect(self):
        return {
            'api_key': self.edit_api_key.text().strip(),
            'base_url': self._normalize_base_url(self.edit_base_url.text()),
            'model': self._current_model_name(),
            'user_token': self.edit_user_token.text().strip(),
            'web_model': self.combo_web_model.currentText().strip() or 'deepseek-v4-flash',
            'thinking': self.chk_thinking.isChecked(),
            'search': self.chk_search.isChecked(),
        }

    def _save(self):
        if self._active_provider == 'api_key' and not self._is_api_ready():
            self._active_provider = ''
        elif self._active_provider == 'web_session' and not self._is_web_ready():
            self._active_provider = ''

        if not self._active_provider:
            reply = QMessageBox.question(
                self, '提示',
                '当前没有启用任何 AI 通道（API 通道 / 网页登录态）。\n'
                '保存后程序将仅使用本地题库答题。\n\n是否继续保存？',
                QMessageBox.Yes | QMessageBox.No, QMessageBox.Yes)
            if reply != QMessageBox.Yes:
                return

        data = self._collect()

        if not self.cfg.has_section('ai'):
            self.cfg.add_section('ai')
        self.cfg.set('ai', 'provider', self._active_provider)
        self.cfg.set('ai', 'api_key', data['api_key'])
        self.cfg.set('ai', 'base_url', data['base_url'])
        self.cfg.set('ai', 'model', data['model'])
        try:
            self.cfg.set('ai', 'model_capability',
                         json.dumps(self._model_capability, ensure_ascii=False))
        except Exception as e:
            logger.warning('序列化模型能力缓存失败: %s', e)

        if not self.cfg.has_section('web_session'):
            self.cfg.add_section('web_session')
        self.cfg.set('web_session', 'user_token', data['user_token'])
        self.cfg.set('web_session', 'model', data['web_model'])
        self.cfg.set('web_session', 'thinking', str(data['thinking']).lower())
        self.cfg.set('web_session', 'search', str(data['search']).lower())

        try:
            with open(self.config_path, 'w', encoding='utf-8') as f:
                self.cfg.write(f)
        except OSError as e:
            return QMessageBox.critical(self, '保存失败', '无法写入配置文件: {}'.format(e))

        logger.info('设置已保存: provider=%s, bank_changed=%s',
                    self._active_provider, self._bank_changed)
        self.accept()

    # ==================== 测试状态控制 ====================
    def _set_testing(self, target):
        if target == 'api':
            self.btn_test.setEnabled(False)
            self.btn_test_models.setEnabled(False)
            self.combo_model.setEnabled(False)
            self.label_test_result.setText('测试中…')
            self.label_test_result.setStyleSheet('color:#6b7280;')
        else:
            self.btn_test_login.setEnabled(False)
            self.label_test_login_result.setText('测试中…')
            self.label_test_login_result.setStyleSheet('color:#6b7280;')

    def _end_testing(self, target):
        if target == 'api':
            self.btn_test.setEnabled(True)
            self.btn_test_models.setEnabled(True)
            self.combo_model.setEnabled(True)
        else:
            self.btn_test_login.setEnabled(True)
        self._update_enable_states()

    def _show_test_result(self, ok, msg, target):
        lbl = self.label_test_result if target == 'api' else self.label_test_login_result
        if ok:
            lbl.setText('✓ ' + msg)
            lbl.setStyleSheet('color:#059669; font-weight:bold;')
        else:
            lbl.setText('✗ ' + msg)
            lbl.setStyleSheet('color:#dc2626; font-weight:bold;')

    # ==================== API：输入校验（连通性/检测模型共用） ====================
    def _validate_api_input(self):
        """「检查连通性」与「检测模型」共用的前置校验。
        通过时返回 (api_key, base_url, model)；正在测试或未填完时返回 None。"""
        if self._is_testing():
            return None
        self._normalize_base_url_field()
        data = self._collect()
        if not data['api_key']:
            self._show_test_result(False, '请先填写 API Key', 'api')
            return None
        if not data['base_url']:
            self._show_test_result(False, '请先填写 Base URL', 'api')
            return None
        return data['api_key'], data['base_url'], data['model']

    # ==================== API：检查连通性 ====================
    def _test_api_connection(self):
        validated = self._validate_api_input()
        if validated is None:
            return
        api_key, base_url, current_model = validated

        self._set_testing('api')

        def run_test():
            working_url, models, used_model, reply = _resolve_working_url(
                api_key, base_url, current_model)
            short_reply = reply if len(reply) <= 40 else reply[:40] + '…'
            msg = '连通成功，模型返回: {!r}'.format(short_reply)
            return (msg, {
                'models': models,
                'test_model': used_model,
                'working_url': working_url,
                'original_url': base_url,
            })

        self._test_worker = _TestWorker(run_test)
        self._test_worker.result.connect(self._on_api_test_result)
        self._test_worker.start()

    def _on_api_test_result(self, ok, msg, extra):
        if ok and isinstance(extra, dict):
            working_url = extra.get('working_url') or ''
            original_url = extra.get('original_url') or ''
            if working_url and original_url and working_url != original_url:
                self.edit_base_url.blockSignals(True)
                self.edit_base_url.setText(working_url)
                self.edit_base_url.blockSignals(False)
                self._baseline_base_url = working_url.strip()
                self._on_api_field_changed()
                msg = '{}（已自动适配 Base URL: {}）'.format(msg, working_url)

            models = extra.get('models') or []
            used_model = extra.get('test_model') or ''
            if models:
                preferred = self._current_model_name() or used_model
                self._rebuild_model_combo(models, preferred)
                msg = '{}（已加载 {} 个模型）'.format(msg, len(models))

        self._end_testing('api')
        self._show_test_result(ok, msg, 'api')

    # ==================== API：检测模型 ====================
    def _test_models(self):
        validated = self._validate_api_input()
        if validated is None:
            return
        api_key, base_url, current_model = validated

        self._set_testing('api')
        self.label_test_result.setText('准备检测模型…')
        self.label_test_result.setStyleSheet('color:#6b7280;')

        self._model_probe = _ModelProbeWorker(
            api_key=api_key,
            base_url=base_url,
            current_model=current_model,
        )
        self._model_probe.progress.connect(self._on_model_probe_progress)
        self._model_probe.done.connect(self._on_model_probe_done)
        self._model_probe.start()

    def _on_model_probe_progress(self, done, total):
        self.label_test_result.setText('检测模型 {}/{}…'.format(done, total))
        self.label_test_result.setStyleSheet('color:#6b7280;')

    def _on_model_probe_done(self, ok, payload, error):
        self._end_testing('api')
        if not ok:
            self._show_test_result(
                False, '检测模型失败: ' + (error or '未知错误'), 'api')
            return
        if not isinstance(payload, dict):
            self._show_test_result(False, '检测模型失败: 返回格式异常', 'api')
            return

        working_url = payload.get('working_url') or ''
        original_url = payload.get('original_url') or ''
        url_errors = payload.get('url_errors') or []
        url_note = ''
        if working_url and original_url and working_url != original_url:
            self.edit_base_url.blockSignals(True)
            self.edit_base_url.setText(working_url)
            self.edit_base_url.blockSignals(False)
            self._baseline_base_url = working_url.strip()
            self._on_api_field_changed()
            url_note = '；已自动适配 Base URL: {}'.format(working_url)

        available = payload.get('available') or []
        total = payload.get('total', 0)
        failures = payload.get('failures') or []

        if not available:
            msg = '未检测到可用模型（共测试 {} 个）'.format(total)
            if failures:
                msg += '\n失败示例：'
                for m, info in failures[:5]:
                    msg += '\n  - {}: {}'.format(m, info[:80])
            if url_errors:
                msg += '\n拉取模型列表时：' + ' | '.join(url_errors[:3])
            if url_note:
                msg += url_note
            self._show_test_result(False, msg, 'api')
            return

        # 更新能力缓存
        for m, label in available:
            self._model_capability[m] = label
        logger.info('模型能力缓存已更新: %s', self._model_capability)

        current_model = self._current_model_name()
        model_names = [m for m, _ in available]
        self._rebuild_model_combo(model_names, current_model)

        vision_count = sum(1 for _, lbl in available if lbl == '视觉')
        text_count = len(available) - vision_count
        msg = '可用模型 {} 个（视觉 {}，仅文本 {}）{}'.format(
            len(available), vision_count, text_count, url_note)
        if failures:
            msg += '；另有 {} 个模型不可用'.format(len(failures))
        self._show_test_result(True, msg, 'api')
        self._update_enable_states()

    # ==================== 网页登录：检查连通性 ====================
    def _test_web_connection(self):
        if self._is_testing():
            return
        data = self._collect()
        if not data['user_token']:
            return self._show_test_result(False, '请先填写 userToken', 'web')
        self._set_testing('web')

        user_token = data['user_token']
        web_model = data['web_model']

        def run_test():
            from ai_client import WebSessionClient
            client = WebSessionClient(
                user_token=user_token,
                model=web_model,
                thinking=False,
                search=False,
                timeout=60,
            )
            return client.test_connection()

        self._test_worker = _TestWorker(run_test)
        self._test_worker.result.connect(self._on_web_test_result)
        self._test_worker.start()

    def _on_web_test_result(self, ok, msg, extra):
        self._end_testing('web')
        self._show_test_result(ok, msg, 'web')

    # ==================== 账号登录相关 ====================
    def _logout_account(self):
        current_token = self.edit_user_token.text().strip()
        cfg_token = self.cfg.get('web_session', 'user_token', fallback='').strip()
        if not current_token and not cfg_token:
            QMessageBox.information(self, '无需退出', '当前没有已登录的 DeepSeek 账号。')
            return
        reply = QMessageBox.question(
            self, '退出账号',
            '退出将清除已保存的 DeepSeek userToken，需要重新登录并获取新 token 才能再次使用。\n\n'
            '是否继续？', QMessageBox.Yes | QMessageBox.No, QMessageBox.No)
        if reply != QMessageBox.Yes:
            return
        self.edit_user_token.clear()
        self.label_test_login_result.setText('')
        if not self.cfg.has_section('web_session'):
            self.cfg.add_section('web_session')
        self.cfg.set('web_session', 'user_token', '')
        if self._active_provider == 'web_session':
            self._active_provider = ''
        self._update_enable_states()
        try:
            with open(self.config_path, 'w', encoding='utf-8') as f:
                self.cfg.write(f)
        except OSError as e:
            QMessageBox.critical(self, '退出失败', '写入配置失败: {}'.format(e))
            return
        logger.info('用户已退出 DeepSeek 账号')
        QMessageBox.information(
            self, '已退出',
            '已清除 DeepSeek userToken。\n\n'
            '如需重新使用，请点击「① 打开 DeepSeek 登录页」重新登录并获取 token。')

    # ==================== 辅助 ====================
    def _quit_application(self):
        logger.info('用户从设置面板触发退出程序')
        self.reject()
        QApplication.quit()

    def _open_deepseek_login(self):
        webbrowser.open('https://chat.deepseek.com')

    def _show_token_guide(self):
        QMessageBox.information(
            self, '如何获取 userToken',
            '1. 在 Chrome / Edge 打开 https://chat.deepseek.com 并登录\n'
            '2. 按 F12 → Console\n'
            '3. 粘贴以下代码并回车：\n\n'
            "      JSON.parse(localStorage.getItem('userToken')).value\n\n"
            '4. 复制输出的字符串\n'
            '5. 粘贴到本页 userToken 输入框，点「检查连通性」验证\n'
            '6. 验证通过后点「启用」，再点「保存」\n\n'
            '提示：userToken 会随登录态过期，检测失败请重新获取。\n'
            '注意：网页登录态使用非公开接口，存在账号被限制风险。')