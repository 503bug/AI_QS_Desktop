import re
import logging

logger = logging.getLogger('ai_answer')


def build_prompt(pq):
    if pq.qtype == 'JUDGMENT' or not pq.options:
        body = pq.stem
        hint = '判断题，只返回"对"或"错"。'
    else:
        opts = '\n'.join('{}. {}'.format(o['letter'], o['text']) for o in pq.options)
        body = '{}\n{}'.format(pq.stem, opts)
        hint = '选择题，只返回答案字母。多选题字母连写（如 AC）。'

    return (
        '你是一个答题机器。严格遵守以下规则：\n'
        '1. {hint}\n'
        '2. 只输出答案本身，不要输出任何解析、说明、开场白、结束语或代码块。\n'
        '3. 不要输出"答案是"、"正确答案为"之类的字样。\n'
        '4. 不要输出题号。\n'
        '5. 不要换行，不要加标点。\n'
        '6. 不要输出任何网站自动附加的免责声明（如 "This response is AI-generated..."）。\n\n'
        '题目：\n{body}'
    ).format(hint=hint, body=body)


def normalize_answer(raw, qtype):
    """把 AI 返回中可能残留的前缀、免责声明、多余字符收敛掉"""
    t = (raw or '').strip().upper()

    # 剔除常见的 AI 免责声明/尾巴
    t = re.sub(r'THIS RESPONSE IS AI-GENERATED.*', '', t)
    t = re.sub(r'内容由[^\n]*?AI[^\n]*?生成[^\n]*', '', t)
    t = re.sub(r'本回答由[^\n]*?AI[^\n]*?生成[^\n]*', '', t)
    t = t.strip()

    # 剔除前缀
    t = re.sub(r'^(答案|正确答案|ANSWER)\s*[:：]?\s*', '', t)
    t = re.sub(r'^[\s\*#]+', '', t)
    t = re.sub(r'^\d+[\s\.、\)．:：]+', '', t)

    # 判断题归一
    if qtype == 'JUDGMENT' or t in (
        '对', '错', '正确', '错误', '√', '×', 'T', 'F', 'TRUE', 'FALSE'
    ):
        if re.search(r'对|正确|√|TRUE|^T$', t):
            return '对'
        if re.search(r'错|错误|×|FALSE|^F$', t):
            return '错'

    # 优先提取开头连续的合法字母组合（例如 "ABD"、"A,B,D"、"A C"）
    # 只要以字母开头，就一直往后抓，直到遇到非字母/非空格/非标点
    m = re.match(r'^([A-H\s,，、]+)', t)
    if m:
        ans = ''.join(sorted(set(re.findall(r'[A-H]', m.group(1)))))
        if ans:
            return ans

    # 如果开头不是纯字母，尝试只从第一行提取
    first_line = t.split('\n')[0].strip()
    m = re.search(r'\b([A-H]{1,6})\b', first_line)
    if m:
        return m.group(1)

    # 兜底：提取第一行中的 A-H 字母
    letters = ''.join(sorted(set(re.findall(r'[A-H]', first_line))))
    return letters or t


def validate(answer, pq):
    if not answer:
        return False, '答案为空'
    if pq.qtype == 'JUDGMENT':
        if answer in ('对', '错'):
            return True, ''
        return False, '判断题答案非对/错: {}'.format(answer)

    valid_letters = {o['letter'] for o in pq.options}
    if not valid_letters:
        return False, '无可选字母'

    missing = [ch for ch in answer if ch not in valid_letters]
    if missing:
        return False, 'AI 答案含未识别选项: {}（已识别: {}）'.format(
            missing, sorted(valid_letters))
    return True, ''


class Solver:
    def __init__(self, bank, ai_client, cfg):
        self.bank = bank
        self.ai = ai_client
        self.threshold = cfg.getfloat('bank', 'fuzzy_threshold', fallback=0.82)

    def _try_stem_only_match(self, pq):
        if not pq.stem or len(pq.stem) < 10:
            return None
        if pq.options:
            return None

        hit = self.bank.query_exact(pq.stem)
        if hit:
            logger.info('题干精确匹配题库（选项缺失），题库答案: %s', hit['answer'])
            return {'ok': True, 'answer': hit['answer'],
                    'source': 'bank_exact_stemonly',
                    'reason': '题干匹配但选项缺失'}

        hit, ratio = self.bank.query_fuzzy(pq.stem, threshold=0.72)
        if hit:
            logger.info('题干模糊匹配题库（%.2f，选项缺失），题库答案: %s',
                        ratio, hit['answer'])
            return {'ok': True, 'answer': hit['answer'],
                    'source': 'bank_fuzzy_stemonly({:.2f})'.format(ratio),
                    'reason': '题干匹配但选项缺失'}
        return None

    def _try_ai_judgment_stemonly(self, pq):
        if pq.options:
            return None
        if not pq.stem or len(pq.stem) < 15:
            return None

        try:
            prompt = (
                '你是一个答题机器。根据题干判断该陈述是否正确。\n'
                '规则：\n'
                '1. 只返回"对"或"错"。\n'
                '2. 不要输出任何解释、说明或前后缀。\n\n'
                '题目：\n' + pq.stem
            )
            raw = self.ai.ask(prompt)
            logger.info('AI 题干推断返回: %s', (raw or '')[:100])
            answer = normalize_answer(raw, 'JUDGMENT')
            if answer in ('对', '错'):
                return {'ok': True, 'answer': answer, 'source': 'ai_stemonly',
                        'reason': '选项缺失，AI 根据题干推断'}
        except Exception as e:
            logger.warning('AI 题干推断失败: %s', e)
        return None

    def solve(self, pq):
        if not pq.valid:
            stem_hit = self._try_stem_only_match(pq)
            if stem_hit:
                return stem_hit

            ai_hit = self._try_ai_judgment_stemonly(pq)
            if ai_hit:
                return ai_hit

            return {'ok': False, 'answer': '重截', 'source': 'parse',
                    'reason': pq.reason}

        # 1. 题库精确命中
        hit = self.bank.query_exact(pq.stem)
        if hit:
            ok, _ = validate(hit['answer'], pq)
            if ok:
                return {'ok': True, 'answer': hit['answer'],
                        'source': 'bank_exact', 'reason': ''}

        # 2. 题库模糊命中
        hit, ratio = self.bank.query_fuzzy(pq.stem, threshold=self.threshold)
        if hit and ratio >= 0.9:
            ok, _ = validate(hit['answer'], pq)
            if ok:
                return {'ok': True, 'answer': hit['answer'],
                        'source': 'bank_fuzzy({:.2f})'.format(ratio), 'reason': ''}
        elif hit and ratio >= self.threshold:
            ok, _ = validate(hit['answer'], pq)
            if ok:
                return {'ok': True, 'answer': hit['answer'],
                        'source': 'bank_fuzzy_low({:.2f})'.format(ratio), 'reason': ''}

        # 3. AI 内存缓存
        cached = self.bank.get_cached_ai(pq.stem)
        if cached:
            ok, reason = validate(cached['answer'], pq)
            if ok:
                return {'ok': True, 'answer': cached['answer'],
                        'source': 'ai_cache', 'reason': ''}
            logger.info('AI 缓存答案不可用: %s，重新请求', reason)

        # 4. AI 兜底
        try:
            raw = self.ai.ask(build_prompt(pq))
            logger.info('AI 原始返回: %s', (raw or '')[:200])
            answer = normalize_answer(raw, pq.qtype)
            logger.info('AI 归一化后: %r', answer)

            ok, reason = validate(answer, pq)
            if not ok:
                logger.warning('AI 答案校验失败: %s, raw=%s', reason, (raw or '')[:120])
                return {'ok': False, 'answer': '重截', 'source': 'ai', 'reason': reason}

            self.bank.cache_ai(pq.stem, answer, pq.qtype)
            return {'ok': True, 'answer': answer, 'source': 'ai', 'reason': ''}
        except Exception as e:
            logger.exception('AI 调用失败')
            return {'ok': False, 'answer': '重截', 'source': 'ai', 'reason': str(e)}