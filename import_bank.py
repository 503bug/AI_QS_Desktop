import sys
import logging

logging.basicConfig(level=logging.INFO,
                    format='%(asctime)s [%(levelname)s] %(message)s')

from excel_bank import QuestionBank


def export_standard(records, path):
    from openpyxl import Workbook
    wb = Workbook()
    ws = wb.active
    ws.append(['bank_name', 'type', 'stem', 'options', 'answer', 'analysis'])
    for rec in records:
        ws.append([
            rec.get('bank', ''), rec.get('type', ''),
            rec.get('stem', ''), '|'.join(rec.get('options', [])),
            rec.get('answer', ''), rec.get('analysis', ''),
        ])
    wb.save(path)
    return len(records)


def main():
    src = sys.argv[1] if len(sys.argv) > 1 else '题库.xlsx'
    dst = sys.argv[2] if len(sys.argv) > 2 else 'bank.xlsx'
    bank = QuestionBank()
    n = bank.load(src)
    if n == 0:
        print('没有导入任何题目，请检查文件格式')
        return
    export_standard(bank.records, dst)
    s = bank.load_stats
    print('========== 导入结果 ==========')
    print('原始行数: {}'.format(s.get('total', 0)))
    print('有效行数: {}'.format(s.get('valid', 0)))
    print('去重跳过: {}'.format(s.get('dup', 0)))
    print('最终导入: {}'.format(s.get('after_dedup', 0)))
    print('输出文件: {}'.format(dst))


if __name__ == '__main__':
    main()