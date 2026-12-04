import logging
import mss
from PIL import Image
import keyboard

logger = logging.getLogger('ai_answer')


def grab_region(region):
    with mss.mss() as sct:
        if region:
            left, top, width, height = region
            full = sct.monitors[0]

            x1 = max(int(left), full['left'])
            y1 = max(int(top), full['top'])
            x2 = min(int(left + width), full['left'] + full['width'])
            y2 = min(int(top + height), full['top'] + full['height'])

            if x2 <= x1 or y2 <= y1:
                raise RuntimeError(
                    '框选区域超出屏幕范围: left={}, top={}, width={}, height={}'
                    .format(left, top, width, height)
                )

            actual = (x1, y1, x2 - x1, y2 - y1)
            if actual != (left, top, width, height):
                logger.info('mss 裁剪区域: 请求=%s, 实际=%s',
                            (left, top, width, height), actual)

            monitor = {
                'left': x1, 'top': y1,
                'width': x2 - x1, 'height': y2 - y1,
            }
        else:
            monitor = sct.monitors[1]

        logger.info('mss 抓取: monitor=%s', monitor)
        raw = sct.grab(monitor)
        logger.info('mss 图片尺寸: %d × %d', raw.width, raw.height)
        return Image.frombytes('RGB', raw.size, raw.rgb)


def register_hotkeys(cfg, on_capture, on_select):
    cap = cfg.get('hotkey', 'capture', fallback='ctrl+shift+q')
    sel = cfg.get('hotkey', 'select_region', fallback='ctrl+shift+r')
    try:
        keyboard.add_hotkey(cap, on_capture)
        keyboard.add_hotkey(sel, on_select)
        logger.info('热键已注册: capture=%s, select=%s', cap, sel)
    except Exception as e:
        logger.error('热键注册失败: %s（可能需要管理员权限）', e)