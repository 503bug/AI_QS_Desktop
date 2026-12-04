"""AI答题助手 —— 启动器

1. 检查核心依赖（PyQt5 等），缺失时自动 pip install
2. OCR 依赖不做 import 探测，交由主程序初始化时处理
   —— 避免 onnxruntime 等库在 IDLE 下 import 时把进程搞崩
3. 依赖齐全后调用 app_core.run() 启动主程序
"""

import os
import sys
import time
import subprocess
import importlib
import configparser


_CORE_DEPS = [
    ('PyQt5',     'PyQt5>=5.15'),
    ('mss',       'mss>=9.0'),
    ('openpyxl',  'openpyxl>=3.1'),
    ('xlrd',      'xlrd>=2.0'),
    ('PIL',       'Pillow>=10.0'),
    ('keyboard',  'keyboard>=0.13'),
    ('requests',  'requests>=2.28'),
    ('openai',    'openai>=1.30'),
]


def _log_step(msg):
    """阶段打印，flush=True 确保在 IDLE 里也能及时看到"""
    print('[bootstrap] ' + msg, flush=True)


def _missing(deps):
    missing = []
    for mod, spec in deps:
        try:
            importlib.import_module(mod)
        except ImportError:
            missing.append(spec)
        except Exception as e:
            # 某些库（如 onnxruntime）在 DLL 缺失时抛的不是 ImportError
            # 这里不把它当成"缺失"，而是在主程序初始化时再处理
            _log_step('探测 {} 时出现异常（忽略，交由主程序处理）: {}'.format(mod, e))
    return missing


def _install(specs):
    for spec in specs:
        _log_step('正在安装 {} ...'.format(spec))
        try:
            r = subprocess.run(
                [sys.executable, '-m', 'pip', 'install', spec],
                check=False,
            )
            if r.returncode != 0:
                _log_step('安装失败: {}'.format(spec))
                return False
        except Exception as e:
            _log_step('调用 pip 失败: {}'.format(e))
            return False
    return True


def _bootstrap():
    _log_step('检查核心依赖')
    missing = _missing(_CORE_DEPS)
    if not missing:
        _log_step('核心依赖齐全')
        return True

    print('=' * 60, flush=True)
    print('检测到缺少核心依赖：', flush=True)
    for m in missing:
        print('  -', m, flush=True)
    print('=' * 60, flush=True)

    try:
        ans = input('是否自动安装？(Y/n): ').strip().lower()
    except (EOFError, KeyboardInterrupt):
        ans = 'n'
    if ans and ans != 'y':
        print('\n已取消。请手动执行：', flush=True)
        print('  {} -m pip install {}'.format(sys.executable, ' '.join(missing)), flush=True)
        return False

    if not _install(missing):
        print('\n自动安装失败。请手动执行：', flush=True)
        print('  {} -m pip install {}'.format(sys.executable, ' '.join(missing)), flush=True)
        return False

    _log_step('依赖安装完成，3 秒后自动重启')
    time.sleep(3)
    try:
        subprocess.Popen([sys.executable] + sys.argv)
    except Exception:
        pass
    return False


def _check_ocr():
    """
    只做提示，不实际 import 任何 OCR 库。
    onnxruntime / rapidocr / cv2 在特定环境下 import 时可能直接让进程崩溃
    （DLL 初始化失败、ABI 不匹配等），在 main.py 里探测没有意义。
    实际初始化在 app_core.create_ocr_engine() 中完成，失败会自动回退。
    """
    _log_step('OCR 引擎交由主程序初始化')

    # 读取 config.ini 判断引擎模式（仅用于打印提示）
    engine = 'auto'
    if os.path.exists('config.ini'):
        try:
            cfg = configparser.ConfigParser()
            for enc in ['utf-8', 'utf-8-sig', 'gbk', 'gb18030']:
                try:
                    with open('config.ini', 'r', encoding=enc) as f:
                        cfg.read_file(f)
                    break
                except UnicodeDecodeError:
                    continue
            engine = cfg.get('ocr', 'engine', fallback='auto').strip().lower() or 'auto'
        except Exception:
            pass

    _log_step('OCR 引擎模式: {}'.format(engine))
    _log_step('实际初始化结果见 log.txt')
    _log_step('如需托底引擎，请将 PaddleOCR-json 的 win7_x64 版本解压到 tools/PaddleOCR-json/')


def main():
    _log_step('程序开始运行')
    _log_step('Python: {}'.format(sys.version))
    _log_step('工作目录: {}'.format(os.getcwd()))
    _log_step('脚本路径: {}'.format(os.path.abspath(__file__)))

    if not _bootstrap():
        try:
            input('按回车退出...')
        except (EOFError, KeyboardInterrupt):
            pass
        sys.exit(0)

    _check_ocr()

    try:
        os.makedirs('data', exist_ok=True)
    except OSError:
        pass

    _log_step('检查 config.ini')
    if not os.path.exists('config.ini'):
        print('ERROR: 缺少 config.ini，请与 main.py 放在同一目录', flush=True)
        try:
            input('按回车退出...')
        except (EOFError, KeyboardInterrupt):
            pass
        sys.exit(1)
    _log_step('config.ini 存在')

    _log_step('导入 app_core')
    try:
        from app_core import run
    except Exception:
        import traceback
        print('ERROR: 导入 app_core 失败', flush=True)
        traceback.print_exc()
        try:
            input('按回车退出...')
        except (EOFError, KeyboardInterrupt):
            pass
        sys.exit(1)

    _log_step('调用 run()，即将显示悬浮窗')
    try:
        run()
    except Exception:
        import traceback
        print('ERROR: run() 异常退出', flush=True)
        traceback.print_exc()
        try:
            input('按回车退出...')
        except (EOFError, KeyboardInterrupt):
            pass
        sys.exit(1)

    _log_step('run() 已正常返回，程序退出')


if __name__ == '__main__':
    main()
