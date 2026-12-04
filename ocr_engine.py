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
# RapidOCR (Python 包，仅 Win10+ 可用)
# ============================================================
class RapidOCREngine(BaseOCREngine):
    def __init__(self, cfg):
        import numpy as np
        import cv2
        self.np = np
        self.cv2 = cv2

        from rapidocr import RapidOCR
        params = {
            'det_limit_side_len': cfg.getint('ocr', 'det_limit_side_len', fallback=960),
            'det_db_thresh': cfg.getfloat('ocr', 'det_db_thresh', fallback=0.3),
            'det_db_box_thresh': cfg.getfloat('ocr', 'det_db_box_thresh', fallback=0.5),
            'det_db_unclip_ratio': cfg.getfloat('ocr', 'det_db_unclip_ratio', fallback=1.6),
        }
        try:
            self.engine = RapidOCR(params=params)
        except TypeError:
            self.engine = RapidOCR()
        self.scale = cfg.getfloat('ocr', 'scale', fallback=1.5)
        logger.info('RapidOCR (Python) 初始化完成')

    def recognize(self, pil_image):
        np, cv2 = self.np, self.cv2
        img = np.array(pil_image.convert('RGB'))
        img = cv2.cvtColor(img, cv2.COLOR_RGB2BGR)
        if self.scale and self.scale > 1.0:
            img = cv2.resize(img, None, fx=self.scale, fy=self.scale,
                             interpolation=cv2.INTER_CUBIC)

        result = self.engine(img)
        texts, scores = [], []
        if hasattr(result, 'txts') and result.txts is not None:
            texts = list(result.txts)
            scores = list(result.scores) if result.scores is not None else [1.0] * len(texts)
        elif isinstance(result, (tuple, list)):
            inner = result[0] if isinstance(result, tuple) and result else result
            for item in inner:
                if len(item) >= 3:
                    texts.append(item[1])
                    scores.append(float(item[2]))

        text = '\n'.join(t for t in texts if t)
        avg_conf = sum(scores) / len(scores) if scores else 0.0
        return text, avg_conf, 'rapidocr_py'


# ============================================================
# RapidOCR-json（Win7 主引擎）
# ============================================================
class RapidOCRJsonEngine(BaseOCREngine):
    def __init__(self, cfg):
        self.exe_path = cfg.get('ocr', 'rapid_exe_path',
                                fallback='tools/RapidOCR-json/RapidOCR-json.exe')
        self.timeout = cfg.getint('ocr', 'paddle_timeout', fallback=30)

        if not os.path.exists(self.exe_path):
            raise FileNotFoundError(
                'RapidOCR-json 未找到: {}\n'
                '请从 https://github.com/hiroi-sora/RapidOCR-json/releases 下载 v0.2.0 '
                '并解压到该目录'.format(self.exe_path))

        self.exe_dir = os.path.dirname(os.path.abspath(self.exe_path))

        models_dir = os.path.join(self.exe_dir, 'models')
        if not os.path.isdir(models_dir):
            raise FileNotFoundError(
                'RapidOCR-json 的 models 目录不存在: {}\n'
                '请确认已完整解压（包含 models/ 子目录）'.format(models_dir))

        self.tmp_dir = os.path.abspath(os.path.join(os.getcwd(), '_ocr_tmp'))
        os.makedirs(self.tmp_dir, exist_ok=True)

        logger.info('RapidOCR-json 初始化完成: %s', self.exe_path)
        logger.info('RapidOCR-json 工作目录: %s', self.exe_dir)

    def recognize(self, pil_image):
        fd, tmp_path = tempfile.mkstemp(suffix='.png', dir=self.tmp_dir)
        os.close(fd)
        try:
            pil_image.save(tmp_path, 'PNG')
            if not os.path.exists(tmp_path):
                raise RuntimeError('临时截图文件未生成: {}'.format(tmp_path))

            cmd = [self.exe_path, '--image_path={}'.format(tmp_path)]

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
                raise RuntimeError('RapidOCR-json 无有效输出\n' + '\n'.join(detail))

            code = data.get('code')
            payload = data.get('data')

            if code == 101:
                return '', 0.0, 'rapidocr_json_empty'
            if code == 200:
                raise RuntimeError('RapidOCR-json 无法读取图片: {}'.format(payload))
            if code != 100:
                raise RuntimeError('RapidOCR-json 返回 code={}: {}'.format(code, payload))

            if not isinstance(payload, list):
                raise RuntimeError(
                    'RapidOCR-json data 字段类型异常: {}'.format(type(payload)))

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
            logger.info('RapidOCR-json 识别完成: 块数=%d, 平均置信度=%.2f',
                        len(texts), avg_conf)
            return text, avg_conf, 'rapidocr_json'

        except subprocess.TimeoutExpired:
            raise RuntimeError(
                'RapidOCR-json 超时（{}s）'.format(self.timeout))
        finally:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass


# ============================================================
# PaddleOCR-json（Win7 备选 / Win10+ 并行）
# ============================================================
class PaddleOCRJsonEngine(BaseOCREngine):
    def __init__(self, cfg):
        self.exe_path = cfg.get('ocr', 'paddle_exe_path',
                                fallback='tools/PaddleOCR-json/PaddleOCR-json.exe')
        self.timeout = cfg.getint('ocr', 'paddle_timeout', fallback=30)

        if not os.path.exists(self.exe_path):
            raise FileNotFoundError(
                'PaddleOCR-json 未找到: {}\n'
                '请从项目页下载 win7_x64 版本（v1.3.1+）放到该目录'.format(self.exe_path))

        self.exe_dir = os.path.dirname(os.path.abspath(self.exe_path))

        models_dir = os.path.join(self.exe_dir, 'models')
        if not os.path.isdir(models_dir):
            raise FileNotFoundError(
                'PaddleOCR-json 的 models 目录不存在: {}\n'
                '请确认已完整解压 win7_x64 包（包含 models/ 子目录）'.format(models_dir))

        self.tmp_dir = os.path.abspath(os.path.join(os.getcwd(), '_ocr_tmp'))
        os.makedirs(self.tmp_dir, exist_ok=True)

        logger.info('PaddleOCR-json 初始化完成: %s', self.exe_path)
        logger.info('PaddleOCR 工作目录: %s', self.exe_dir)

    def recognize(self, pil_image):
        fd, tmp_path = tempfile.mkstemp(suffix='.png', dir=self.tmp_dir)
        os.close(fd)
        try:
            pil_image.save(tmp_path, 'PNG')
            if not os.path.exists(tmp_path):
                raise RuntimeError('临时截图文件未生成: {}'.format(tmp_path))

            cmd = [self.exe_path, '-image_path={}'.format(tmp_path)]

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
                raise RuntimeError('PaddleOCR-json 无有效输出\n' + '\n'.join(detail))

            code = data.get('code')
            payload = data.get('data')

            if code == 101:
                return '', 0.0, 'paddleocr_empty'
            if code == 200:
                raise RuntimeError('PaddleOCR-json 无法读取图片: {}'.format(payload))
            if code != 100:
                raise RuntimeError('PaddleOCR-json 返回 code={}: {}'.format(code, payload))

            if not isinstance(payload, list):
                raise RuntimeError(
                    'PaddleOCR-json data 字段类型异常: {}'.format(type(payload)))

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
            logger.info('PaddleOCR 识别完成: 块数=%d, 平均置信度=%.2f',
                        len(texts), avg_conf)
            return text, avg_conf, 'paddleocr'

        except subprocess.TimeoutExpired:
            raise RuntimeError(
                'PaddleOCR-json 超时（{}s）'.format(self.timeout))
        finally:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass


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