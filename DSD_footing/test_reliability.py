"""Reliability regressions: skipped notes, split tables, silent tables, output set.

Synthetic material only; no client data.
"""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from openpyxl import load_workbook
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.ttfonts import TTFont
from reportlab.pdfgen import canvas

import core
import pdf_output
import refmap
import statements

ROOT = Path(__file__).resolve().parent
pdfmetrics.registerFont(TTFont('ReliabilitySynthetic', r'C:\Windows\Fonts\malgun.ttf'))
FILLER = '이 문서는 공개 수치와 무관한 합성 테스트 자료입니다. 실제 고객 자료가 아닙니다.'


def draw(path, pages):
    """pages: 페이지마다 [(글줄 | (표 행, 열 폭))] 를 위에서 아래로 놓는다."""
    c = canvas.Canvas(str(path), invariant=1)
    for items in pages:
        y = 800
        c.setFont('ReliabilitySynthetic', 10)
        for item in items:
            if isinstance(item, str):
                c.drawString(45, y, item)
                y -= 24
                continue
            rows, widths = item
            xs = [45]
            for width in widths:
                xs.append(xs[-1] + width)
            for i in range(len(rows) + 1):
                c.line(xs[0], y - i * 25, xs[-1], y - i * 25)
            for x in xs:
                c.line(x, y, x, y - len(rows) * 25)
            for i, row in enumerate(rows):
                for j, value in enumerate(row):
                    c.drawString(xs[j] + 5, y - 17 - i * 25, str(value))
            y -= len(rows) * 25 + 30
        c.showPage()
    c.save()


def run(source):
    env = os.environ.copy()
    env['PYTHONIOENCODING'] = 'utf-8'
    return subprocess.run([sys.executable, '-B', str(ROOT / 'foot.py'), str(source)], cwd=ROOT, env=env,
                          capture_output=True, text=True, encoding='utf-8')


def index(source):
    book = load_workbook(source.with_name(source.stem + '_예외색인.xlsx'))
    sheets = {ws.title: [tuple(r) for r in ws.iter_rows(values_only=True)] for ws in book}
    book.close()
    return sheets


class NoteRanges(unittest.TestCase):
    def build(self, notes, refs=('1', '2')):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as td:
            path = Path(td) / 'notes.pdf'
            draw(path, [
                ['재무상태표', '(단위: 원)', ([['과목', '주석', '당기', '전기'],
                  ['현금및현금성자산', refs[0], '100,000,000', '200,000,000'],
                  ['재고자산', refs[1], '300,000,000', '400,000,000']], [200, 50, 120, 120])],
                notes])
            return refmap.build(str(path))

    CASH = ([['구분', '당기', '전기'], ['현금및현금성자산', '100,000,000', '200,000,000'],
             ['기타예금', '700,000,000', '800,000,000']], [250, 120, 120])
    STOCK = ([['구분', '당기', '전기'], ['재고자산', '300,000,000', '400,000,000'],
              ['기타재고', '500,000,000', '600,000,000']], [250, 120, 120])

    def test_both_notes_starting_on_one_page_are_searched(self):
        result = self.build(['1. 현금및현금성자산', '(단위: 원)', self.CASH,
                             '2. 재고자산', '(단위: 원)', self.STOCK])
        self.assertEqual(4, len(result[3]))
        for main, found in result[3]:
            for note in found:
                self.assertEqual(main['refs'], note['notes'])

    def test_table_belongs_only_to_the_note_above_it(self):
        result = self.build(['1. 현금및현금성자산', '(단위: 원)', self.CASH,
                             '2. 재고자산', '(단위: 원)', self.STOCK], refs=('2', '1'))
        self.assertEqual(0, len(result[3]))

    def test_reason_separates_unsearchable_from_not_found(self):
        result = self.build(['1. 현금및현금성자산', '내역은 본문과 같습니다.',
                             '2. 재고자산', '(단위: 원)', self.CASH], refs=('1', '9'))
        reasons = {m['review_reason'] for m, _ in result[4]}
        self.assertEqual({'주석 1: 대사할 수 있는 표 금액 없음(단위 환산 불가·소액 제외 포함); 미검증',
                          '주석 9: 제목을 찾지 못해 검색하지 못함; 미검증'}, reasons)

    def test_numbered_row_inside_a_table_is_not_a_note_heading(self):
        table = ([['구분', '당기', '전기'], ['2. 재분류될 수 있는 항목', '-', '-'],
                  ['현금및현금성자산', '100,000,000', '200,000,000'],
                  ['기타예금', '700,000,000', '800,000,000']], [250, 120, 120])
        result = self.build(['1. 현금및현금성자산', '(단위: 원)', table,
                             '2. 재고자산', '(단위: 원)', self.STOCK])
        self.assertEqual(4, len(result[3]))


class SplitTables(unittest.TestCase):
    W = [250, 150]

    def analyse(self, pages):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as td:
            path = Path(td) / 'split.pdf'
            draw(path, pages)
            result = run(path)
            self.assertEqual(0, result.returncode, result.stderr)
            return dict(index(path)['요약']), index(path)

    def pages(self, total):
        return [['합성 자료', FILLER, FILLER, '(단위: 원)',
                 ([['항목', '금액'], ['가', '11,000'], ['나', '23,000']], self.W)],
                [([['다', '31,500'], ['라', '47,000']], self.W)],
                [([['마', '52,700'], ['합계', total]], self.W)]]

    def test_three_page_total_uses_every_page(self):
        summary, _ = self.analyse(self.pages('165,200'))
        self.assertEqual((1, 0), (summary['A 산술검증 총건수'], summary['  차이(DIFF)']))

    def test_three_page_difference_is_still_reported(self):
        summary, sheets = self.analyse(self.pages('165,700'))
        self.assertEqual(1, summary['  차이(DIFF)'])
        self.assertEqual([(3, 165700, 165200)],
                         [(r[0], r[5], r[6]) for r in sheets['A_예외색인'][1:]])

    def test_total_printed_before_the_page_break_is_counted_once(self):
        summary, sheets = self.analyse([
            ['합성 자료', FILLER, FILLER, '(단위: 원)',
             ([['항목', '금액'], ['가', '10,000'], ['나', '20,000'], ['합계', '30,500'], ['다', '1,000']], self.W)],
            [([['라', '2,000'], ['합계', '3,000']], self.W)]])
        self.assertEqual(2, summary['A 산술검증 총건수'])
        self.assertEqual([(1, '합계')], [(r[0], r[3]) for r in sheets['A_예외색인'][1:]])

    def test_total_alone_on_the_next_page_is_checked(self):
        summary, sheets = self.analyse([
            ['합성 자료', FILLER, FILLER, '(단위: 원)',
             ([['항목', '금액'], ['가', '10,000'], ['나', '20,000']], self.W)],
            [([['합계', '31,000']], self.W)]])
        self.assertEqual(1, summary['  차이(DIFF)'])
        self.assertEqual(2, sheets['A_예외색인'][1][0])


class SilentTables(unittest.TestCase):
    def test_table_without_total_is_disclosed_but_not_judged(self):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as td:
            path = Path(td) / 'silent.pdf'
            draw(path, [['합성 자료', FILLER, FILLER, '(단위: 원)',
                         ([['구분', '금액'], ['기초', '10,000'], ['증가', '5,000'], ['감소', '(2,000)'],
                           ['기말', '99,000']], [250, 150])]])
            result = run(path)
            self.assertEqual(0, result.returncode, result.stderr)
            sheets = index(path)
            summary = dict(sheets['요약'])
            self.assertEqual(0, summary['A 산술검증 총건수'])
            self.assertEqual(1, summary['산술검사를 하지 않은 표(금액 있음)'])
            self.assertEqual((1, 1, '표'), sheets['A_미검사'][1][:3])
            from pypdf import PdfReader
            self.assertIn('? not footed', PdfReader(path.with_name('silent_틱마크.pdf')).pages[0].extract_text())

    def test_total_with_an_unreadable_component_is_named(self):
        table = [['구분', '금액'], ['사채', '14,349 (US$ 10,000천)'], ['할인차금', '(122)'], ['계', '14,227']]
        why, _ = core.untested(table, [r for r in core.check_table(table) if r['kind'] == 'A1'])
        self.assertEqual('합계가 있으나 구성 금액을 확정하지 못함', why)

    def test_tables_without_amounts_stay_quiet(self):
        for table in ([['구분', '내용연수'], ['건물', '40'], ['차량', '5']],
                      [['연도', '내용'], ['2025', '가'], ['2026', '나']],
                      [['회사', '지분율(%)'], ['갑', '100.0'], ['을', '51.2']]):
            with self.subTest(table=table[0]):
                self.assertEqual((None, []), core.untested(table, []))


class ChainIsolation(unittest.TestCase):
    """뒤쪽 지면의 표는 앞쪽에서 이미 끝난 판정을 바꾸지 못한다 (PR 43 독립 검토 재현)."""
    W = [250, 150]
    W5 = [110, 90, 130, 90, 90]
    HEAD = ['합성 자료', FILLER, FILLER, '(단위: 원)']
    WRONG = ([['항목', '금액'], ['가', '10,000'], ['나', '20,000'], ['합계', '30,500']], W)
    CROSS = ([['구분', '원재료', '상품', '기타', '합계'], ['가사', '1,000', '2,000', '3,000', '4,000'],
              ['나사', '4,000', '5,000', '6,000', '15,000']], W5)

    def marks(self, pages):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as td:
            path = Path(td) / 'chain.pdf'
            draw(path, pages)
            result = run(path)
            self.assertEqual(0, result.returncode, result.stderr)
            doc = json.loads(path.with_name('chain_marks.json').read_text(encoding='utf-8'))
            return doc['marks'] + doc['annotations']

    def verdicts(self, marks, page):
        return [(m['verdict'], m['evidence']['disp'], m['evidence']['calc'])
                for m in marks if m['page'] == page and m['source']['check'] in ('A1', 'A2', 'A3', 'A5')]

    def untested(self, marks):
        return [m['page'] for m in marks if m['kind'] == 'untested']

    def test_later_exclusion_words_do_not_erase_a_difference(self):
        for label in ('매출총이익비율', '환율 상승', '인원'):
            with self.subTest(label=label):
                marks = self.marks([self.HEAD + [self.WRONG],
                                    [([[label, '1,200'], ['기타', '3,400']], self.W)]])
                self.assertEqual([('DIFF', 30500, 30000)], self.verdicts(marks, 1))

    def test_later_text_amount_does_not_turn_a_difference_into_ok(self):
        marks = self.marks([self.HEAD + [self.CROSS],
                            [([['다사', '1,000', '2,000 (US$ 2,000)', '3,000', '6,000']], self.W5)]])
        self.assertEqual([('DIFF', 4000, 6000), ('OK', 15000, 15000)], self.verdicts(marks, 1))

    def test_later_open_section_does_not_change_a_closed_total(self):
        marks = self.marks([self.HEAD + [([['항목', '금액'], ['선급금', '5,000'], ['차입금:', ''], ['나', '10,000'],
                                           ['다', '20,000'], ['계', '30,000']], self.W)],
                            [([['기타', '1,000'], ['기타부채:', ''], ['라', '7,000'], ['마', '8,000']], self.W)]])
        self.assertEqual([('OK', 30000, 30000)], self.verdicts(marks, 1))

    def test_new_note_or_unit_starts_a_new_table(self):
        first = ([['항목', '금액'], ['가', '10,000'], ['나', '21,000']], self.W)
        second = ([['다', '1,000'], ['라', '2,500'], ['합계', '3,500']], self.W)
        for lines in (['2. 나항목'], ['(단위: 천원)']):
            with self.subTest(lines=lines):
                marks = self.marks([self.HEAD + ['1. 가항목', first], lines + [second]])
                self.assertEqual([('OK', 3500, 3500)], self.verdicts(marks, 2))
                self.assertEqual([1], self.untested(marks))

    def test_real_continuation_is_not_cut(self):
        first = ([['항목', '금액'], ['가', '10,000'], ['나', '21,000']], self.W)
        inside = ([['항목(단위: 천원)', '금액'], ['가', '10,000'], ['나', '21,000']], self.W)
        second = ([['다', '35,000'], ['라', '4,000'], ['합계', '70,000']], self.W)
        head = ['합성 자료', FILLER, FILLER]
        earlier = ([['항목', '금액'], ['갑', '1,100'], ['을', '2,300']], self.W)
        for name, pages in {
            'respelled unit': [head + ['(단위: 천원)', first], ['(단위: 천 원)', second]],
            'added percent': [head + ['(단위: 천원)', first], ['(단위: 천원, %)', second]],
            'unit in heading cell': [head + ['(단위: 원)', earlier, inside], [second]],
            'unit in heading cell, reprinted': [head + ['(단위: 원)', earlier, inside], ['(단위: 천원)', second]],
            'unit below the table': [head + ['(단위: 원)', first, '아래 표의 (단위: 천원)'], [second]],
            'numbered footnote': [head + ['(단위: 원)', first, '3. 부가가치세를 제외한 금액입니다.'], [second]],
            'repeated heading': [head + ['1. 가항목', '(단위: 원)', first], ['1. 가항목, 계속', '(단위: 원)', second]],
        }.items():
            with self.subTest(name):
                self.assertEqual([('OK', 70000, 70000)], self.verdicts(self.marks(pages), 2))

    def test_statement_rules_do_not_reach_a_note_table(self):
        statement = ([['과목', '당기'], ['1. 유동자산', '30,000'], ['가. 현금', '10,000'],
                      ['나. 재고', '20,000'], ['자산총계', '30,000']], self.W)
        note = ([['1. 다', '9,000'], ['가. 라', '2,000'], ['나. 마', '3,000']], self.W)
        marks = self.marks([['재무상태표', '(단위: 원)', FILLER, FILLER, statement],
                            ['1. 주석', '(단위: 원)', note]])
        self.assertEqual([], self.verdicts(marks, 2))
        self.assertIn(2, self.untested(marks))

    def test_silent_page_next_to_a_footed_page_is_disclosed(self):
        marks = self.marks([self.HEAD + [([['항목', '금액'], ['가', '10,000'], ['나', '21,000'], ['합계', '31,000']], self.W)],
                            [([['기초', '1,000'], ['증가', '2,000'], ['기말', '9,000']], self.W)]])
        self.assertEqual([2], self.untested(marks))

    def test_review_ids_do_not_depend_on_chain_length(self):
        # 저장된 회계사 판단은 id로 되붙는다: 셋째 쪽의 행 번호는 직전 쪽 행 수만 더한 값이다.
        marks = self.marks([self.HEAD + [([['항목', '금액'], ['가', '10,000'], ['나', '1,000']], self.W)],
                            [([['다', '20,000'], ['라', '5,000']], self.W)],
                            [([['마', '2,000'], ['합계', '41,900']], self.W)]])
        self.assertEqual(['cross:A1:p3:t1:r3:c1'], [m['id'] for m in marks if m['kind'] == 'cross'])


class UntestedReasons(unittest.TestCase):
    def test_last_row_is_not_described_as_cut_by_a_page_break(self):
        table = [['과목', '당기', '전기'], ['I. 유동부채', '300', '400'], ['매입채무', '100', '150'],
                 ['미지급금', '200', '250'], ['II. 자본', '700', '800'], ['자본금', '300', '350'],
                 ['1. 이익잉여금', '400', '450']]
        found = [r for r in statements.foot_hier(table) if r['period'] == 0]
        reasons = {r['label']: (r['n'], r['reason']) for r in found}
        self.assertEqual((2, None), reasons['I. 유동부채'])
        self.assertEqual((0, 'A3_LAST_ROW'), reasons['1. 이익잉여금'])
        self.assertEqual((0, 'A3_SPLIT_INCOMPLETE'), reasons['II. 자본'])
        for code in ('A3_LAST_ROW', 'A3_SPLIT_INCOMPLETE'):
            self.assertNotIn('페이지 분할', core.SKIP_REASON_TEXT[code])

    def test_footnoted_total_is_not_called_missing(self):
        for label in ('계(*)', '합 계(*2)', '합계(주1)', '영업수익(소계)'):
            with self.subTest(label=label):
                why, _ = core.untested([['구분', '금액'], ['가', '1,200'], ['나', '3,000'], [label, '9,900']], [])
                self.assertEqual('합계로 보이는 표기가 있으나 도구가 합계로 인식하지 못함', why)

    def test_unchecked_amount_column_of_a_checked_total_is_named(self):
        table = [['구분', '당기', '전기'], ['가', '1,200 (US$ 1천)', '4,000'],
                 ['나', '3,000 (US$ 2천)', '6,000'], ['합계', '9,900', '10,000']]
        why, missed = core.untested(table, core.check_table(table))
        self.assertIsNone(why)
        self.assertEqual([(3, 1)], [m[:2] for m in missed])

    def test_small_amounts_under_an_amount_heading_count(self):
        table = [['구분', '금액'], ['기초', '120'], ['증가', '30'], ['기말', '900']]
        self.assertIsNotNone(core.untested(table, [])[0])


class Screening(unittest.TestCase):
    def test_one_failed_file_does_not_stop_the_batch(self):
        import screen
        with patch.object(screen, 'run_pipeline', side_effect=SystemExit(1)):
            self.assertEqual(['CRASH(SystemExit)'], screen.screen_one('x.pdf')['flags'])


class Summary(unittest.TestCase):
    def test_verdict_rows_add_up_and_come_first(self):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as td:
            path = Path(td) / 'sum.pdf'
            draw(path, [['합성 자료', FILLER, FILLER, '(단위: 원)',
                         ([['항목', '금액'], ['가', '10,000'], ['나', '20,000'], ['합계', '(30,000)']], [250, 150])]])
            self.assertEqual(0, run(path).returncode)
            sheets = index(path)
            self.assertEqual('요약', next(iter(sheets)))
            rows = sheets['요약']
            start = next(i for i, r in enumerate(rows) if r[0] == 'A 산술검증 총건수')
            parts = {r[0]: r[1] for r in rows[start + 1:start + 8]}
            self.assertEqual(1, parts['  미검증 — 부호규약(SIGN)'])
            self.assertEqual(rows[start][1], sum(parts[k] for k in (
                '  OK', '  단수차이(ROUND)', '  차이(DIFF)', '  미검증(SKIP)', '  미검증 — 부호규약(SIGN)')))


class OutputSet(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(self.temp.cleanup)
        self.dir = Path(self.temp.name)
        self.source = self.dir / 'report.pdf'
        draw(self.source, [['합성 자료', FILLER, FILLER, '(단위: 원)',
                            ([['항목', '금액'], ['가', '10,000'], ['합계', '10,000']], [250, 150])]])
        self.outputs = [self.dir / f'report{s}' for s in ('_틱마크.pdf', '_예외색인.xlsx', '_marks.json')]

    def state(self):
        return [p.read_bytes() if p.exists() else None for p in self.outputs]

    def assert_no_leftovers(self):
        self.assertEqual([], [p.name for p in self.dir.iterdir() if p.name.startswith('.dsd-')])

    @unittest.skipUnless(sys.platform == 'win32', 'Windows file locking')
    def test_open_result_keeps_the_previous_set(self):
        self.assertEqual(0, run(self.source).returncode)
        before = self.state()
        self.assertNotIn(None, before)
        for target in self.outputs:
            with self.subTest(locked=target.suffix):
                with open(target, 'rb'):
                    result = run(self.source)
                self.assertEqual(1, result.returncode)
                self.assertIn('결과를 저장하지 못했습니다', result.stderr)
                self.assertNotIn('Traceback', result.stderr)
                self.assertEqual(before, self.state())
                self.assert_no_leftovers()

    def test_pdf_failure_restores_or_removes_companions(self):
        new, old = self.dir / 'new.xlsx', self.dir / 'old.json'
        old.write_bytes(b'previous')
        companions = [(p, lambda name: Path(name).write_bytes(b'fresh')) for p in (new, old)]
        with patch.object(pdf_output, '_write_claimed', side_effect=ValueError('stop')):
            with self.assertRaisesRegex(ValueError, 'stop'):
                pdf_output.write_tickmark_pdf(self.source, {}, self.outputs[0], companions)
        self.assertFalse(new.exists())
        self.assertEqual(b'previous', old.read_bytes())
        self.assert_no_leftovers()

    def test_success_publishes_every_file(self):
        target = self.dir / 'new.xlsx'
        pdf_output.write_tickmark_pdf(self.source, {}, self.outputs[0],
                                      [(target, lambda name: Path(name).write_bytes(b'fresh'))])
        self.assertEqual(b'fresh', target.read_bytes())
        self.assertTrue(self.outputs[0].exists())
        self.assert_no_leftovers()


if __name__ == '__main__':
    unittest.main()
