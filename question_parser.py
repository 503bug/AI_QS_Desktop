import re

OPTION_RE = re.compile(r'^\s*([A-Ha-h])[\s\.、．\)）:：,，]+\s*(.*)$')
NUM_RE = re.compile(r'^\s*\d+\s*[\.、．\)）:：_\-\s]')
JUDGMENT_WORDS = {'正确', '错误', '对', '错', '√', '×', '是', '否',
                  'true', 'false', 't', 'f'}

_CIRCLE_CHARS = (
    'Oo○◯〇●0@©'
    '①②③④⑤⑥⑦⑧⑨⑩'
    '⓪⓵⓶⓷⓸⓹⓺⓻⓼'
    '口ロ囗□■▪▫☐☑☒✓✔√×'
)
_CIRCLE_LETTER_RE = re.compile(
    r'(^|[\s\n])[' + _CIRCLE_CHARS + r']\s*([A-Ha-h])\s*([\.、．\)）:：,，])',
    re.MULTILINE,
)
_SCORE_ANNOT_RE = re.compile(r'[（(]\s*\d+(?:\.\d+)?\s*分\s*[）)]')

# 如果 OCR 识别到了参考答案，在此处截断，不参与解析
_REF_ANSWER_RE = re.compile(r'(?:参考答案|正确答案)', re.IGNORECASE)


class ParsedQuestion:
    def __init__(self):
        self.raw = ''
        self.stem = ''
        self.options = []
        self.qtype = 'SINGLE'
        self.valid = False
        self.reason = ''

    def __repr__(self):
        return '<ParsedQuestion type={} stem={} opts={}>'.format(
            self.qtype, self.stem[:20], len(self.options))


def preprocess_ocr_text(text):
    if not text:
        return ''

    # ★ 截断参考答案及其之后的内容
    m = _REF_ANSWER_RE.search(text)
    if m:
        text = text[:m.start()]

    def _fix_circle(m):
        letter = m.group(2).upper()
        return '\n' + letter + m.group(3) + ' '

    text = _CIRCLE_LETTER_RE.sub(_fix_circle, text)
    text = _SCORE_ANNOT_RE.sub('', text)
    return text


def _is_judgment_text(t):
    return (t or '').strip().lower() in JUDGMENT_WORDS


def _looks_like_judgment(stem):
    if not stem or len(stem) < 8:
        return False
    s = stem.rstrip()
    if s.endswith('？') or s.endswith('?'):
        return False
    for kw in ['下列', '哪些', '哪个', '哪一', '哪几', '什么', '多少', '几个', '几种']:
        if kw in stem:
            return False
    if re.search(r'[。，,、；;）)】\]”"]\s*$', s):
        for kw in ['可以', '应当', '必须', '不得', '属于', '包括', '正确', '错误', '同意', '反对', '能', '不能', '需要', '不需要', '允许', '禁止']:
            if kw in stem:
                return True
    return False


def _find_judgment_pair(text):
    for kw in ['下列', '哪些', '哪个', '哪一', '哪几', '什么', '多少', '几个', '几种']:
        if kw in text:
            return None

    for correct_word, wrong_word in [('正确', '错误'), ('对', '错')]:
        c_pos = _find_independent(text, correct_word)
        w_pos = _find_independent(text, wrong_word)
        if not c_pos or not w_pos:
            continue

        for cp in c_pos:
            for wp in w_pos:
                if abs(cp - wp) > 20:
                    continue

                first_pos = min(cp, wp)
                stem = text[:first_pos].strip().rstrip('，,、；;')
                if len(stem) < 10:
                    continue
                if stem.endswith('？') or stem.endswith('?'):
                    continue
                if stem.endswith('正确') or stem.endswith('错误'):
                    continue
                for kw in ['下列', '哪些', '哪个', '什么']:
                    if kw in stem:
                        return None
                return stem, correct_word, wrong_word
    return None


def _find_independent(text, word):
    positions = []
    start = 0
    while True:
        idx = text.find(word, start)
        if idx < 0:
            break
        before = text[max(0, idx - 2):idx]
        if '不' in before or '非' in before:
            start = idx + 1
            continue
        if word == '对':
            after = text[idx + 1:idx + 2]
            if after in ('话', '方', '比', '象', '于', '应', '策', '账'):
                start = idx + 1
                continue
        positions.append(idx)
        start = idx + len(word)
    return positions


def _split_inline_options(letter, text):
    text = text.strip()
    if not text:
        return [(letter, '')]
    result = []
    current_letter = letter
    current_text = text
    while True:
        m = re.search(r'(?:^|\s)([B-Hb-h])[\s\.、．\)）:：]+\s*(.+)', current_text)
        if not m:
            result.append((current_letter, current_text.strip()))
            break
        result.append((current_letter, current_text[:m.start()].strip()))
        current_letter = m.group(1).upper()
        current_text = m.group(2)
    return result


def parse_question(ocr_text):
    pq = ParsedQuestion()
    pq.raw = ocr_text or ''
    if not pq.raw.strip():
        pq.reason = 'OCR 未识别到文本'
        return pq

    text = preprocess_ocr_text(pq.raw)
    lines = [l.strip() for l in text.splitlines() if l.strip()]

    # 策略 A：末尾两行都是判断词
    if len(lines) >= 3:
        tail = lines[-2:]
        if all(_is_judgment_text(t) for t in tail):
            pq.stem = ' '.join(
                NUM_RE.sub('', l, count=1).strip() for l in lines[:-2]
            ).strip()
            pq.options = [{'letter': 'A', 'text': tail[0]},
                          {'letter': 'B', 'text': tail[1]}]
            pq.qtype = 'JUDGMENT'
            pq.valid = True
            pq.reason = '判断题（末尾两行）'
            return pq

    # 策略 B：文本任意位置找"正确/错误"配对
    pair = _find_judgment_pair(text)
    if pair is not None:
        stem_text, correct_word, wrong_word = pair
        pq.stem = re.sub(r'\s+', ' ', stem_text).strip()
        pq.options = [
            {'letter': 'A', 'text': correct_word},
            {'letter': 'B', 'text': wrong_word},
        ]
        pq.qtype = 'JUDGMENT'
        pq.valid = True
        pq.reason = '判断题（任意位置检测）'
        return pq

    # 策略 C：标准 A/B/C/D 解析
    stem_lines, options = [], []
    for line in lines:
        m = OPTION_RE.match(line)
        if m:
            for letter, text_part in _split_inline_options(m.group(1), m.group(2)):
                options.append({'letter': letter, 'text': text_part})
        elif options:
            options[-1]['text'] = (options[-1]['text'] + ' ' + line).strip()
        else:
            stem = NUM_RE.sub('', line, count=1).strip()
            if stem:
                stem_lines.append(stem)

    pq.stem = ' '.join(stem_lines).strip()
    pq.options = options

    if not pq.stem:
        pq.reason = '未解析出题干'
        return pq

    if len(options) == 2 and all(_is_judgment_text(o['text']) for o in options):
        pq.qtype = 'JUDGMENT'
        pq.valid = True
        pq.reason = '判断题（A/B 判断词）'
        return pq

    if not options and _looks_like_judgment(pq.stem):
        pq.options = [
            {'letter': 'A', 'text': '正确'},
            {'letter': 'B', 'text': '错误'},
        ]
        pq.qtype = 'JUDGMENT'
        pq.valid = True
        pq.reason = '判断题自动补选项'
        return pq

    if not options:
        pq.reason = '未识别到选项'
        return pq

    letters = [o['letter'] for o in options]
    if len(options) < 3:
        pq.reason = '选项数量过少: {}'.format(len(options))
        return pq
    if len(options) > 6:
        pq.reason = '选项数量过多: {}'.format(len(options))
        return pq

    if letters[0] != 'A':
        pq.reason = '首选项不是A: {}'.format(letters)
        return pq
    for i in range(1, len(letters)):
        if letters[i] <= letters[i - 1]:
            pq.reason = '选项字母非递增: {}'.format(letters)
            return pq

    pq.qtype = 'MULTIPLE' if len(options) >= 5 else 'SINGLE'
    pq.valid = True
    return pq