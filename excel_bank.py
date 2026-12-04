import os
import re
import hashlib
import difflib
import logging

logger = logging.getLogger('ai_answer')


def clean_text(text):
    if text is None:
        return ''
    t = str(text)
    t = re.sub(r'<br\s*/?>', ' ', t, flags=re.IGNORECASE)
    t = re.sub(r'<[^>]+>', '', t)
    t = t.replace('\u3000', ' ').replace('\xa0', ' ')
    t = re.sub(r'\s+', ' ', t).strip()
    return t


def normalize_stem(text):
    if not text:
        return ''
    t = re.sub(r'^\s*\d+[\s\.、\)．:：\-]+', '', str(text).strip())
    t = re.sub(r'\s+', '', t)
    t = re.sub(r'[，,。.；;：:（）()【】\[\]“”"\']', '', t)
    return t.lower()


def fingerprint(stem):
    return hashlib.sha256(normalize_stem(stem).encode('utf-8')).hexdigest()


def map_qtype(raw):
    t = clean_text(raw)
    if not t:
        return 'SINGLE'
    if '判断' in t:
        return 'JUDGMENT'
    if '多选' in t or '多项' in t:
        return 'MULTIPLE'
    if '单选' in t or '单项' in t:
        return 'SINGLE'
    if '填空' in t:
        return 'FILL'
    tu = t.upper()
    if tu in ('SINGLE', 'MULTIPLE', 'JUDGMENT', 'FILL'):
        return tu
    return 'SINGLE'


def convert_judgment_answer(raw):
    a = clean_text(raw).upper()
    if a in ('A', '正确', '对', '√', 'T', 'TRUE', '是', 'Y', 'YES'):
        return '对'
    if a in ('B', '错误', '错', '×', 'F', 'FALSE', '否', 'N', 'NO'):
        return '错'
    return a


def detect_columns(header):
    header = [clean_text(h) for h in header]
    aliases = {
        'bank_name': ['bank_name', 'bank', '题库', '分类', '题库名称'],
        'type': ['type', '题型', '类型', '题目类型'],
        'stem': ['stem', '题目', '题干', 'question', '题目内容', '问题'],
        'answer': ['answer', '正确答案', '答案', 'correct_answer', '正确选项', '参考答案'],
        'analysis': ['analysis', '解析', '答案解析', 'explanation', '解释', '题目解析'],
    }
    mapping = {}
    for target, names in aliases.items():
        for i, h in enumerate(header):
            if not h:
                continue
            if h.lower() in [n.lower() for n in names]:
                mapping[target] = i
                break

    option_cols = {}
    for i, h in enumerate(header):
        if not h:
            continue
        m = re.match(r'^(?:选项)?([A-Fa-f])(?:选项)?$', h)
        if m:
            option_cols[m.group(1).upper()] = i
            continue
        m2 = re.match(r'^option[_\s\-]?([A-Fa-f])$', h, re.IGNORECASE)
        if m2:
            option_cols[m2.group(1).upper()] = i
    return mapping, option_cols


class QuestionBank:
    def __init__(self):
        self.by_fp = {}
        self.records = []
        self.by_bank = {}
        self.ai_cache = {}
        self.load_stats = {}

    def load(self, path):
        self.by_fp.clear()
        self.records.clear()
        self.by_bank.clear()
        self.load_stats = {'total': 0, 'valid': 0, 'dup': 0, 'after_dedup': 0}

        if not os.path.exists(path):
            logger.warning('题库文件不存在: %s', path)
            return 0

        ext = os.path.splitext(path)[1].lower()
        if ext == '.xlsx':
            parsed = self._read_xlsx(path)
        elif ext == '.xls':
            parsed = self._read_xls(path)
        else:
            raise ValueError('仅支持 .xlsx / .xls')

        for rec in parsed:
            if not rec:
                continue
            fp = fingerprint(rec['stem'])
            if fp in self.by_fp:
                self.load_stats['dup'] += 1
                continue
            rec['fp'] = fp
            rec['norm'] = normalize_stem(rec['stem'])
            self.by_fp[fp] = rec
            self.records.append(rec)
            self.by_bank.setdefault(rec['bank'], []).append(rec)

        self.load_stats['after_dedup'] = len(self.records)
        logger.info('题库加载完成: 原始=%d, 有效=%d, 去重=%d, 最终=%d',
                    self.load_stats['total'], self.load_stats['valid'],
                    self.load_stats['dup'], self.load_stats['after_dedup'])
        return len(self.records)

    def _read_xlsx(self, path):
        from openpyxl import load_workbook
        wb = load_workbook(path, read_only=True, data_only=True)
        ws = wb.active
        rows = list(ws.iter_rows(values_only=True))
        wb.close()
        return self._parse_rows(rows)

    def _read_xls(self, path):
        import xlrd
        book = xlrd.open_workbook(path)
        sheet = book.sheet_by_index(0)
        rows = [tuple(sheet.row_values(r)) for r in range(sheet.nrows)]
        return self._parse_rows(rows)

    def _parse_rows(self, rows):
        if not rows:
            return []
        header = rows[0]
        mapping, option_cols = detect_columns(header)
        is_new_format = ('stem' in mapping and 'answer' in mapping and bool(option_cols))
        logger.info('表头识别: 新格式=%s, mapping=%s, options=%s',
                    is_new_format, mapping, sorted(option_cols.keys()))

        self.load_stats['total'] = max(0, len(rows) - 1)
        results = []
        for row in rows[1:]:
            try:
                rec = self._parse_new_row(row, mapping, option_cols) if is_new_format \
                    else self._parse_old_row(row)
            except Exception as e:
                logger.debug('解析行失败: %s', e)
                continue
            if rec:
                self.load_stats['valid'] += 1
                results.append(rec)
        return results

    def _parse_new_row(self, row, mapping, option_cols):
        def get(key):
            idx = mapping.get(key)
            return row[idx] if (idx is not None and idx < len(row)) else None

        stem = clean_text(get('stem'))
        answer_raw = get('answer')
        if not stem or answer_raw is None or not clean_text(answer_raw):
            return None

        qtype = map_qtype(get('type'))
        bank = clean_text(get('bank_name')) or '默认题库'
        analysis = clean_text(get('analysis')) or ''

        options = []
        for letter in sorted(option_cols.keys()):
            idx = option_cols[letter]
            if idx >= len(row):
                continue
            val = clean_text(row[idx])
            if val:
                options.append('{}.{}'.format(letter, val))

        answer = convert_judgment_answer(answer_raw) if qtype == 'JUDGMENT' \
            else re.sub(r'\s+', '', clean_text(answer_raw).upper())
        if not answer:
            return None

        return {'bank': bank, 'type': qtype, 'stem': stem,
                'options': options, 'answer': answer, 'analysis': analysis}

    def _parse_old_row(self, row):
        row = list(row) + [None] * (6 - len(row))
        bank, qtype_raw, stem, options_raw, answer_raw, analysis = row[:6]
        stem = clean_text(stem)
        if not stem or answer_raw is None or not clean_text(answer_raw):
            return None

        qtype = map_qtype(qtype_raw)
        bank = clean_text(bank) or '默认题库'
        analysis = clean_text(analysis) or ''
        options = [o.strip() for o in str(options_raw or '').split('|') if o.strip()]
        answer = convert_judgment_answer(answer_raw) if qtype == 'JUDGMENT' \
            else re.sub(r'\s+', '', clean_text(answer_raw).upper())

        return {'bank': bank, 'type': qtype, 'stem': stem,
                'options': options, 'answer': answer, 'analysis': analysis}

    def query_exact(self, stem):
        return self.by_fp.get(fingerprint(stem))

    def query_fuzzy(self, stem, threshold=0.82, coarse_margin=0.35):
        norm = normalize_stem(stem)
        if not norm:
            return None, 0.0
        L = len(norm)
        head = norm[:3]
        candidates = []
        for rec in self.records:
            n = rec['norm']
            if not n:
                continue
            if len(n) < L * (1 - coarse_margin) or len(n) > L * (1 + coarse_margin):
                continue
            if n[0] != norm[0] and head not in n:
                continue
            candidates.append(rec)

        best, best_ratio = None, 0.0
        for rec in candidates:
            ratio = difflib.SequenceMatcher(None, norm, rec['norm']).ratio()
            if ratio > best_ratio:
                best_ratio, best = ratio, rec
        if best and best_ratio >= threshold:
            return best, best_ratio
        return None, 0.0

    def cache_ai(self, stem, answer, qtype='SINGLE'):
        self.ai_cache[fingerprint(stem)] = {
            'answer': answer, 'qtype': qtype, 'stem': stem
        }

    def get_cached_ai(self, stem):
        return self.ai_cache.get(fingerprint(stem))

    def export_ai_cache(self, path):
        if not self.ai_cache:
            return 0
        from openpyxl import Workbook
        wb = Workbook()
        ws = wb.active
        ws.append(['bank_name', 'type', 'stem', 'options', 'answer', 'analysis'])
        for rec in self.ai_cache.values():
            ws.append(['AI缓存', rec['qtype'], rec['stem'], '', rec['answer'], ''])
        wb.save(path)
        return len(self.ai_cache)