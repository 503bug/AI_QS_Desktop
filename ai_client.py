import logging
import re
from abc import ABC, abstractmethod

logger = logging.getLogger('ai_answer')


def normalize_base_url(url):
    if not url:
        return ''
    url = url.strip()
    while url.endswith('/'):
        url = url[:-1]
    return url


def _shorten(text, n=120):
    text = (text or '').strip().replace('\n', ' ')
    return text if len(text) <= n else text[:n] + '…'


def _format_api_error(exc):
    msg = str(exc)
    low = msg.lower()
    if 'api key' in low or '401' in msg or 'unauthorized' in low or 'invalid token' in low:
        return 'Token 无效或已过期'
    if '403' in msg or 'forbidden' in low:
        return 'Token 无权限访问该模型'
    if '404' in msg:
        return 'Base URL 或 Model 不存在'
    if 'timeout' in low or 'timed out' in low:
        return '请求超时，请检查网络或代理'
    if 'connection' in low or 'dns' in low:
        return '无法连接，请检查网络或代理'
    if 'model' in low and 'not found' in low:
        return '模型名称无效'
    return _shorten(msg, 200)


class AIClient(ABC):
    @abstractmethod
    def ask(self, prompt):
        pass

    def test_connection(self):
        try:
            result = self.ask('回复一个字：ok')
            return '连通成功，返回: {!r}'.format(_shorten(result, 40))
        except Exception as e:
            raise RuntimeError(_format_api_error(e))


# ============================================================
# 通道 1：任意 OpenAI 兼容 API
# ============================================================
class APIKeyClient(AIClient):
    def __init__(self, api_key, base_url, model, timeout=60):
        from openai import OpenAI
        if not api_key:
            raise ValueError('[ai] api_key 为空')
        if not base_url:
            raise ValueError('[ai] base_url 为空')
        if not model:
            raise ValueError('[ai] model 为空')
        
        safe_base_url = normalize_base_url(base_url)
        self.client = OpenAI(api_key=api_key, base_url=safe_base_url, timeout=timeout)
        self.model = model

    def ask(self, prompt):
        resp = self.client.chat.completions.create(
            model=self.model,
            messages=[{'role': 'user', 'content': prompt}],
            temperature=0,
        )
        return resp.choices[0].message.content or ''

    def test_connection(self):
        try:
            resp = self.client.chat.completions.create(
                model=self.model,
                messages=[{'role': 'user', 'content': '请回复一个字：ok'}],
                temperature=0, max_tokens=8,
            )
            text = (resp.choices[0].message.content or '').strip()
            return '连通成功，模型返回: {!r}'.format(_shorten(text, 40))
        except Exception as e:
            raise RuntimeError(_format_api_error(e))


# ============================================================
# 通道 2：DeepSeek 网页登录态（p2d-deepseek）
# ============================================================
class WebSessionClient(AIClient):
    def __init__(self, user_token, model='deepseek-v4-flash', 
                 thinking=True, search=True, timeout=120):
        if not user_token:
            raise ValueError('[web_session] user_token 为空')
        try:
            from deepseek import DeepSeekClient
        except ImportError:
            raise RuntimeError(
                '未安装 p2d-deepseek。请执行：pip install p2d-deepseek'
            )
        self.client = DeepSeekClient(api_key=user_token)
        self.model = model or 'deepseek-v4-flash'
        self.thinking = thinking
        self.search = search
        self.timeout = timeout

    def ask(self, prompt):
        resp = self.client.chat(
            prompt,
            model=self.model,
            thinking=self.thinking,   # 动态读取
            search=self.search,       # 动态读取
        )
        answer = (resp.response or '').strip()
        
        # 清理网页版自带的免责声明
        answer = re.sub(r'This response is AI-generated.*', '', answer, flags=re.IGNORECASE).strip()
        answer = re.sub(r'内容由.*?AI.*?生成.*', '', answer, flags=re.IGNORECASE).strip()
        answer = re.sub(r'本回答由.*?AI.*?生成.*', '', answer, flags=re.IGNORECASE).strip()

        if not answer:
            raise RuntimeError('DeepSeek 返回内容为空（token 可能已失效）')
        return answer

    def test_connection(self):
        try:
            resp = self.client.chat(
                '请回复一个字：ok',
                model=self.model,
                thinking=False,
                search=False,
            )
            text = (resp.response or '').strip()
            if not text:
                raise RuntimeError('返回内容为空')
            return '连通成功，返回: {!r}'.format(_shorten(text, 40))
        except RuntimeError:
            raise
        except Exception as e:
            raise RuntimeError(_format_api_error(e))


# ============================================================
# 工厂
# ============================================================
def create_ai_client(cfg):
    provider = cfg.get('ai', 'provider', fallback='').strip().lower()
    timeout = cfg.getint('ai', 'timeout', fallback=60)

    if not provider:
        raise ValueError(
            '[ai] provider 未配置，将仅使用本地题库。'
            '双击悬浮窗可打开设置面板配置 AI'
        )

    if provider == 'api_key':
        return APIKeyClient(
            api_key=cfg.get('ai', 'api_key', fallback='').strip(),
            base_url=cfg.get('ai', 'base_url', fallback='').strip(),
            model=cfg.get('ai', 'model', fallback='').strip(),
            timeout=timeout,
        )

    if provider == 'web_session':
        # 读取开关配置，默认为 True
        thinking = cfg.getboolean('web_session', 'thinking', fallback=True)
        search = cfg.getboolean('web_session', 'search', fallback=True)
        
        return WebSessionClient(
            user_token=cfg.get('web_session', 'user_token', fallback='').strip(),
            model=cfg.get('web_session', 'model', fallback='deepseek-v4-flash').strip(),
            thinking=thinking,
            search=search,
            timeout=cfg.getint('ai', 'timeout', fallback=120),
        )

    raise ValueError('未知的 [ai] provider: {!r}'.format(provider))