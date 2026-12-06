import os
import sys
import re
import json
import logging
import subprocess
import tempfile
from concurrent.futures import ThreadPoolExecutor, as_completed

logger = logging.getLogger('ai_answer')


_ANSI_RE = re.compile(r'\x1b\[[0-9;]*m')


def _strip_ansi(s):
    return _ANSI_RE.sub('', s or '')


def _find_json_object(text):
    for line in text.splitlines():
        line = line.strip()
        if not line.startswith('{'):
            continue
        try:
            obj = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(obj, dict) and 'code' in obj:
            return obj
    return None


def _no_window_kwargs():
    if sys.platform != 'win32':
        return {}
    startupinfo = subprocess.STARTUPINFO()
    startupinfo.dwFlags |= subprocess.STARTF_USESHOWWINDOW
    startupinfo.wShowWindow = subprocess.SW_HIDE
    creationflags = 0
    if hasattr(subprocess, 'CREATE_NO_WINDOW'):
        creationflags |= subprocess.CREATE_NO_WINDOW
    return {'startupinfo': startupinfo, 'creationflags': creationflags}


class BaseOCREngine:
    def recognize(self, pil_image):
        raise NotImplementedError


# ============================================================
# JSON-OCR 子进程引擎共用基类（RapidOCR-json / PaddleOCR-json）
# =
# 两个引擎的 recognize() 逻辑完全一致：
# 临时 PNG 文件 → subprocess 调用 → JSON 解析 → code 100/101/200 处理
# → text/score 解析。差异仅在于 exe 路径、命令行参数形式、提示文案与
# 日志/返回来源名，全部收敛为下面的类属性。
# ============================================================
class BaseJsonOCREngine(BaseOCREngine):
    # config.ini 中 exe 路径的键名与默认值（子类各自覆盖）
    exe_config_key = None
    default_exe_path = None
    # FileNotFoundError 提示文案（{} 为路径占位符）
    not_found_hint = ''
    models_missing_hint = ''
    # 命令行图片参数形式：RapidOCR 用 --image_path=，PaddleOCR 用 -image_path=
    image_arg_tpl = ''
    # 错误消息中的引擎名
    error_name = ''
    # 日志中使用的名字（初始化/工作目录/识别完成三处可分别不同）
    init_log_name = ''
    workdir_log_name = ''
    done_log_name = ''
    # recognize() 的返回来源名
    empty_source = ''
    result_source = ''

    def __init__(self, cfg):
        self.exe_path = cfg.get('ocr', self.exe_config_key,
                                fallback=self.default_exe_path)
        self.timeout = cfg.getint('ocr', 'paddle_timeout', fallback=30)

        if not os.path.exists(self.exe_path):
            raise FileNotFoundError(
                self.not_found_hint.format(self.exe_path))

        self.exe_dir = os.path.dirname(os.path.abspath(self.exe_path))

        models_dir = os.path.join(self.exe_dir, 'models')
        if not os.path.isdir(models_dir):
            raise FileNotFoundError(
                self.models_missing_hint.format(models_dir))

        self.tmp_dir = os.path.abspath(os.path.join(os.getcwd(), '_ocr_tmp'))
        os.makedirs(self.tmp_dir, exist_ok=True)

        logger.info('%s 初始化完成: %s', self.init_log_name, self.exe_path)
        logger.info('%s 工作目录: %s', self.workdir_log_name, self.exe_dir)

    def recognize(self, pil_image):
        fd, tmp_path = tempfile.mkstemp(suffix='.png', dir=self.tmp_dir)
        os.close(fd)
        try:
            pil_image.save(tmp_path, 'PNG')
            if not os.path.exists(tmp_path):
                raise RuntimeError('临时截图文件未生成: {}'.format(tmp_path))

            cmd = [self.exe_path, self.image_arg_tpl.format(tmp_path)]

            run_kwargs = {
                'cwd': self.exe_dir,
                'capture_output': True,
                'timeout': self.timeout,
                'encoding': 'utf-8',
                'errors': 'replace',
            }
            run_kwargs.update(_no_window_kwargs())

            proc = subprocess.run(cmd, **run_kwargs)

            stdout = _strip_ansi(proc.stdout or '')
            stderr = _strip_ansi(proc.stderr or '')
            rc = proc.returncode

            data = _find_json_object(stdout) or _find_json_object(stderr)

            if data is None:
                detail = ['returncode={}'.format(rc)]
                if stderr.strip():
                    detail.append('stderr:\n{}'.format(
                        '\n'.join(stderr.strip().splitlines()[:8])[:800]))
                if stdout.strip():
                    detail.append('stdout:\n{}'.format(
                        '\n'.join(stdout.strip().splitlines()[:8])[:800]))
                raise RuntimeError('{} 无有效输出\n{}'.format(
                    self.error_name, '\n'.join(detail)))

            code = data.get('code')
            payload = data.get('data')

            if code == 101:
                return '', 0.0, self.empty_source
            if code == 200:
                raise RuntimeError('{} 无法读取图片: {}'.format(
                    self.error_name, payload))
            if code != 100:
                raise RuntimeError('{} 返回 code={}: {}'.format(
                    self.error_name, code, payload))

            if not isinstance(payload, list):
                raise RuntimeError(
                    '{} data 字段类型异常: {}'.format(
                        self.error_name, type(payload)))

            texts, scores = [], []
            for item in payload:
                if not isinstance(item, dict):
                    continue
                t = (item.get('text') or '').strip()
                s = item.get('score', 0.0) or 0.0
                if t:
                    texts.append(t)
                    try:
                        scores.append(float(s))
                    except (TypeError, ValueError):
                        scores.append(0.0)

            text = '\n'.join(texts)
            avg_conf = sum(scores) / len(scores) if scores else 0.0
            logger.info('%s 识别完成: 块数=%d, 平均置信度=%.2f',
                        self.done_log_name, len(texts), avg_conf)
            return text, avg_conf, self.result_source

        except subprocess.TimeoutExpired:
            raise RuntimeError('{} 超时（{}s）'.format(
                self.error_name, self.timeout))
        finally:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass


# ============================================================
# RapidOCR-json（Win7 主引擎）
# ============================================================
class RapidOCRJsonEngine(BaseJsonOCREngine):
    exe_config_key = 'rapid_exe_path'
    default_exe_path = 'tools/RapidOCR-json/RapidOCR-json.exe'
    not_found_hint = (
        'RapidOCR-json 未找到: {}\n'
        '请从 https://github.com/hiroi-sora/RapidOCR-json/releases 下载 v0.2.0 '
        '并解压到该目录')
    models_missing_hint = (
        'RapidOCR-json 的 models 目录不存在: {}\n'
        '请确认已完整解压（包含 models/ 子目录）')
    image_arg_tpl = '--image_path={}'
    error_name = 'RapidOCR-json'
    init_log_name = 'RapidOCR-json'
    workdir_log_name = 'RapidOCR-json'
    done_log_name = 'RapidOCR-json'
    empty_source = 'rapidocr_json_empty'
    result_source = 'rapidocr_json'


# ============================================================
# PaddleOCR-json（Win7 备选 / Win10+ 并行）
# ============================================================
class PaddleOCRJsonEngine(BaseJsonOCREngine):
    exe_config_key = 'paddle_exe_path'
    default_exe_path = 'tools/PaddleOCR-json/PaddleOCR-json.exe'
    not_found_hint = (
        'PaddleOCR-json 未找到: {}\n'
        '请从项目页下载 win7_x64 版本（v1.3.1+）放到该目录')
    models_missing_hint = (
        'PaddleOCR-json 的 models 目录不存在: {}\n'
        '请确认已完整解压 win7_x64 包（包含 models/ 子目录）')
    image_arg_tpl = '-image_path={}'
    error_name = 'PaddleOCR-json'
    init_log_name = 'PaddleOCR-json'
    workdir_log_name = 'PaddleOCR'
    done_log_name = 'PaddleOCR'
    empty_source = 'paddleocr_empty'
    result_source = 'paddleocr'


# ============================================================
# 并行引擎（置信度优选 + 失败降级）
# ============================================================
class ParallelOCREngine(BaseOCREngine):
    """
    两个引擎并行跑。
    选置信度高的结果。如果该结果解析失败，自动尝试另一个引擎的结果。
    """
    def __init__(self, cfg, primary, fallback):
        self.primary = primary
        self.fallback = fallback
        self._executor = ThreadPoolExecutor(max_workers=2)
        logger.info('ParallelOCREngine 就绪: %s + %s',
                    type(primary).__name__, type(fallback).__name__)

    def recognize(self, pil_image):
        futures = {
            self._executor.submit(self.primary.recognize, pil_image): 'primary',
            self._executor.submit(self.fallback.recognize, pil_image): 'fallback',
        }

        results = {}
        for fut in as_completed(futures):
            role = futures[fut]
            try:
                text, conf, source = fut.result(timeout=60)
                results[role] = (text, conf, source)
                logger.info('[并行OCR] %s 完成: source=%s, conf=%.2f, len=%d',
                            role, source, conf, len(text or ''))
            except Exception as e:
                logger.warning('[并行OCR] %s 失败: %s', role, e)
                results[role] = None

        primary = results.get('primary')
        fallback = results.get('fallback')

        if not primary and not fallback:
            raise RuntimeError('双引擎并行识别均失败')
        if not fallback:
            return primary
        if not primary:
            return fallback

        p_text, p_conf, p_src = primary
        f_text, f_conf, f_src = fallback

        # 1. 先根据置信度选出一个首选结果
        if p_conf >= f_conf:
            best_text, best_conf, best_src = p_text, p_conf, p_src
            alt_text, alt_conf, alt_src = f_text, f_conf, f_src
        else:
            best_text, best_conf, best_src = f_text, f_conf, f_src
            alt_text, alt_conf, alt_src = p_text, p_conf, p_src

        # 2. 借用 question_parser 验证首选结果是否合理
        try:
            from question_parser import parse_question
            pq_best = parse_question(best_text)
            if pq_best.valid:
                # 首选结果解析成功，直接返回
                return best_text, best_conf, best_src
        except Exception as e:
            logger.debug('首选结果校验异常: %s', e)

        # 3. 首选结果解析失败，尝试备选结果
        try:
            from question_parser import parse_question
            pq_alt = parse_question(alt_text)
            if pq_alt.valid:
                logger.info('[并行OCR] 首选结果不完整，降级采用备选结果 (conf=%.2f)', alt_conf)
                return alt_text, alt_conf, alt_src
        except Exception as e:
            logger.debug('备选结果校验异常: %s', e)

        # 4. 两者都不完整，返回置信度高的那个（让后续流程走解析失败兜底）
        logger.info('[并行OCR] 首选和备选都不完整，返回置信度高的结果')
        return best_text, best_conf, best_src

    def __del__(self):
        try:
            self._executor.shutdown(wait=False)
        except Exception:
            pass


# ============================================================
# 工厂
# ============================================================
def is_windows_7_or_older():
    if sys.platform != 'win32':
        return False
    try:
        return sys.getwindowsversion().major < 10
    except Exception:
        return False


def create_ocr_engine(cfg):
    mode = cfg.get('ocr', 'engine', fallback='auto').strip().lower()
    if mode == 'auto':
        mode = 'rapidocr_json' if is_windows_7_or_older() else 'dual'
        logger.info('OCR 自动模式: %s（系统: %s）',
                    mode, 'Win7' if is_windows_7_or_older() else 'Win10+')

    rapid_json = None
    paddle_json = None

    if mode in ('rapidocr_json', 'dual'):
        try:
            rapid_json = RapidOCRJsonEngine(cfg)
        except Exception as e:
            logger.warning('RapidOCR-json 初始化失败: %s', e)
            if mode == 'rapidocr_json':
                raise

    if mode in ('paddleocr_json', 'dual'):
        try:
            paddle_json = PaddleOCRJsonEngine(cfg)
        except Exception as e:
            logger.warning('PaddleOCR-json 初始化失败: %s', e)
            if mode == 'paddleocr_json':
                raise

    if mode == 'rapidocr_json':
        return rapid_json
    if mode == 'paddleocr_json':
        return paddle_json
    if rapid_json and paddle_json:
        return ParallelOCREngine(cfg, rapid_json, paddle_json)
    if rapid_json:
        logger.warning('PaddleOCR-json 不可用，仅用 RapidOCR-json')
        return rapid_json
    if paddle_json:
        logger.warning('RapidOCR-json 不可用，仅用 PaddleOCR-json')
        return paddle_json
    raise RuntimeError('没有可用的 OCR 引擎')