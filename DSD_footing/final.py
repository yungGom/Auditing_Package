# -*- coding: utf-8 -*-
"""DSD 풋팅 엔진 — 통합 실행 (A1·A2·A3·A5·A7·B·C7·F1). 완전 오프라인.

Phase 1(판정/렌더 분리, 2026-08-14): 이 파일은 분석만 한다. 마크는 픽셀이 아니라
marks.py가 직렬화하는 데이터(<원본>_marks.json)이고, 실제 그리기는 render.py가
전담한다. `python foot.py`만 쓰면 현행과 동일하게 동작한다(내부적으로 marks.json도
함께 생성된다). 편집 후 재렌더는 `python render.py --marks ...`를 직접 쓴다.
"""
import argparse, collections, datetime, os, re, subprocess, sys, time
import pdfplumber
from core import (check_table, verdict, find_unit, grid_info, mixed_currency, is_total_label,
                  norm, SKIP_REASON_TEXT)
from statements import foot_hier, foot_a5, stmt_type, APPLY
import core
import tieout, notes, prose, refmap, consist, docmeta
import marks as marksio
import render as renderer

# 검증 종류 → 화면 설명 문구(rev.2 formula). 코드값을 그대로 내보내지 않는다.
FORMULA_TEXT = {"A1": "세로 합계", "A2": "가로 합계", "A3": "계층 합계",
                "A5": "가감 관계식", "C": "본표↔주석 금액 대사"}


def fmt_like(val, sample):
    """재계산 금액을 공시 표기와 같은 규약으로 찍는다. rev.2가 shown_value와 자리를
    맞대어 어긋난 자리만 강조하도록 요구하므로, 음수 표기(괄호 vs 마이너스)가 다르면
    자리 비교가 어긋난다 — 원문이 괄호를 쓰면 괄호로 맞춘다."""
    s = f"{abs(val):,.0f}"
    if val >= 0:
        return s
    return f"({s})" if (sample or "").strip().startswith("(") else f"-{s}"

_ap = argparse.ArgumentParser(prog="foot",
    description="DSD 풋팅 — 표시 수치 정합성 검증 → <원본>_틱마크.pdf / <원본>_예외색인.xlsx "
                "(완전 오프라인 · 자동은 추천, 확정은 회계사 — candidate only)")
_ap.add_argument("pdf", nargs="?", help="감사보고서 PDF 경로")
_ap.add_argument("tol_pos", nargs="?", type=float, help=argparse.SUPPRESS)  # 구형: final.py 보고서.pdf 0
_ap.add_argument("--tol", type=float, default=None, help="A7 허용오차 (기본 0)")
_ap.add_argument("--round-steps", dest="round_steps", type=int, default=1,
                 help="표 단위 스텝 허용 — 백만원 표=1백만원, 천원 표=1천원 (기본 1, 2026-08-09 확정)")
_ap.add_argument("--min-won", dest="min_won", type=float, default=refmap.MIN_WON,
                 help="C 대사 소액 제외, 원 환산 절대금액 (기본 1억)")
_ap.add_argument("--out", default=None, help="산출물 폴더 (기본: 입력 PDF와 같은 폴더)")
_ap.add_argument("--terms", default=None,
                 help="F2 기준 표현 CSV (한 줄에 표현 하나, # 주석). 미지정 시 빈도 기준")
_ap.add_argument("--quiet", action="store_true", help="요약 출력 생략")
_cli, _ = _ap.parse_known_args()                 # --update-gates 등은 gates.py가 처리
if not _cli.pdf:
    _ap.print_help(); sys.exit(2)

PDF = _cli.pdf
TOL = _cli.tol if _cli.tol is not None else (_cli.tol_pos if _cli.tol_pos is not None else 0.0)
RSTEPS = _cli.round_steps
MINWON = _cli.min_won
QUIET = _cli.quiet

# ── 입력 검증 ──
if not os.path.isfile(PDF):
    print(f"[오류] 파일이 없습니다: {PDF}"); sys.exit(2)
if not PDF.lower().endswith(".pdf"):
    print(f"[오류] PDF 파일이 아닙니다: {PDF}"); sys.exit(2)
with pdfplumber.open(PDF) as _p:
    _chars = sum(len(pg.extract_text() or "") for pg in _p.pages[:5])
if _chars < 100:
    print("[오류] 텍스트 레이어가 없습니다(스캔본 추정). OCR은 조용히 틀리므로 설계상 "
          "사용하지 않습니다 — 이 파일은 처리를 거부합니다."); sys.exit(2)

_base = os.path.splitext(os.path.basename(PDF))[0]
_outdir = _cli.out or (os.path.dirname(os.path.abspath(PDF)) or ".")
os.makedirs(_outdir, exist_ok=True)
OUT_PDF = os.path.join(_outdir, _base + "_틱마크.pdf")
OUT_XLSX = os.path.join(_outdir, _base + "_예외색인.xlsx")
MARKS_JSON = os.path.join(_outdir, _base + "_marks.json")

# ── 버전 스탬프 (감사조서 추적성) ──
try:
    VER = subprocess.run(["git", "rev-parse", "--short", "HEAD"], capture_output=True,
                         text=True, cwd=os.path.dirname(os.path.abspath(__file__))
                         ).stdout.strip() or "nogit"
except Exception:
    VER = "nogit"
RUN_TS = datetime.datetime.now().strftime("%Y-%m-%d %H:%M")

# ── F2 기준 표현 (고정 템플릿, 선택) ──
# 회계법인/조서 관행상 기준 표현이 정해져 있으면 빈도 대신 그 표현을 주된 표기로 쓴다.
# 파일이 없거나 미지정이면 현행(빈도 기준) 동작 그대로.
TERMS = set()
if _cli.terms:
    try:
        with open(_cli.terms, encoding="utf-8-sig") as _tf:
            for _ln in _tf:
                _t = _ln.split(",")[0].strip()
                if _t and not _t.startswith("#"):
                    TERMS.add(_t.replace(" ", ""))
    except OSError:
        print(f"[경고] --terms 파일을 열 수 없습니다: {_cli.terms} — 빈도 기준으로 진행")

FCON = consist.report(PDF)
CIR, TAGS, RDIFF, RLINKS, RUN, RMAIN, REXCL = refmap.marks(PDF, TOL, MINWON)
TUNIT = refmap.unit_texts(PDF)                 # 표 귀속 단위 원문 — 복합 통화 A2 제외용
cirmap=collections.defaultdict(list); dmap=collections.defaultdict(list)
for x in CIR: cirmap[(x["page"], x["table"])].append(x)
for x in RDIFF: dmap[(x["page"], x["table"])].append(x)
tagmap=collections.defaultdict(list)
for (pg_,tb_,rw_,cl_), lbls in TAGS.items(): tagmap[(pg_,tb_)].append((rw_,cl_,lbls))

exc=[]; stat=collections.Counter(); nounit=[]; pros=[]; npara=0
SUBLOG=[]                              # 하위항목(소계 귀속) 판정 로그 — 경로별 검증용
SPLIT_SUSPECT=[]                       # 분할 의심 페이지 전환 — 참고 정보 (판정 무영향)
MARKS=[]                               # 마크 데이터 (픽셀이 아니라 데이터 — Phase 1)
A2_OCC=collections.defaultdict(int)    # (page,table,row)별 발생 순번 — A2는 col 필드가
                                        # 없어(이중 합계열 시 같은 행에 여러 A2 가능) id
                                        # 계산에만 쓰는 보조 카운터. bbox 산출 로직은 불변.

def ends_open(tb):
    """표의 마지막 데이터 행이 합계행(계·총계류)이 아니면 True — 분할 의심 신호.
    3축 전수 계측(2026-08): 표준 분할 5건은 carry가 전부 병합. 이 신호는 3축에 없는
    조판(헤더 반복형 등)이 실전에서 나타날 때 조용히 넘어가지 않게 하는 탐지기다."""
    try:
        G, K, V, hdr, ncol, nrow, numcols = grid_info(tb)
        # 비율(%) 열은 금액열에서 빠지지만(core.is_note_col) 비율 세로합 검증이 붙으므로
        # 분할 감시에서는 숫자 열로 센다. 빼면 지분율만 있는 헤더 반복형 표(삼성 p93~102
        # 종속기업 현황표 — 감시 대상 실물)의 메모가 조용히 사라진다(2026-10-30 승인).
        cols = sorted(set(numcols) | {j for j in range(ncol) if core.is_ratio_col(G, hdr, j)
                                      and any(K[i][j] == "NUM" for i in range(hdr, nrow))})
        if not cols: return False
        first_num = min(cols)
        for i in range(nrow - 1, hdr - 1, -1):
            if any(K[i][j] == "NUM" for j in cols):
                lab = next((G[i][j] for j in range(first_num)
                            if G[i][j] and K[i][j] == "TEXT"), "")
                return not is_total_label(lab)
        return False
    except Exception:
        return False

def unit_names(text):
    """단위 원문 → 이름 집합. '천 원'과 '천원', '천원, %'와 '천원'은 같은 단위로 본다."""
    return {u for u in re.split(r"[,/·및]", re.sub(r"\s", "", text or "")) if u}

def load_tables(pdf):
    """전 페이지 표를 한 번에 읽고, 페이지를 넘어 이어지는 표를 사슬로 묶는다.

    → (페이지별 표 목록, {(page,table): 조각}, 사슬 목록). 조각의 off는 사슬 전체 격자에서
    그 조각이 시작하는 행이다. 판정은 사슬이 끝까지 모인 뒤 한 번만 한다 — 쪽마다 따로
    판정하면 ① 앞쪽 행이 두 번 집계되고 ② 세 쪽 이상 이어진 표는 첫 쪽 금액이 빠져
    맞는 합계가 차이로 나온다.
    열수만 같은 남의 표를 잇지 않도록, 주석이 바뀌거나 단위가 달라지면 사슬을 끊는다.

    idoff는 마크 id의 행 번호에만 쓰는 시작 행이다(열수가 같은 직전 조각의 행 수).
    저장된 회계사 판단이 id로 되붙으므로 사슬 길이와 무관하게 종전 값을 유지한다."""
    tobjs_by={}; seg={}; chains=[]; prev=None
    starts=refmap.note_starts(pdf)
    for pi,page in enumerate(pdf.pages,1):
        tobjs=page.find_tables(); tobjs_by[pi]=tobjs
        if not tobjs: prev=None; continue
        st=stmt_type(page.extract_text() or "")
        words=page.extract_words()
        units=sorted((ln["top"], m.group(1)) for ln in page.extract_text_lines()
                     for m in core.UNIT.finditer(ln["text"]))
        for ti,t in enumerate(tobjs,1):
            data=t.extract() or []
            why=None; ch=None; idoff=0
            here=refmap.note_at(starts,pi,t.bbox[1])
            # 이 지면의 표 위에 실제로 인쇄된 단위만 본다. 승계된 단위는 앞쪽 표의 머리글이나
            # 표 아래 줄에서 온 것일 수 있어, 그것으로 끊으면 이어진 표의 합계가 거짓 차이가 된다.
            printed=unit_names(next((u for top,u in reversed(units) if top<t.bbox[1]), None))
            if ti==1 and prev is not None and data:
                try:
                    _,_,_,h0,nc0,_,_=grid_info(data)
                    if h0==0 and nc0==prev["ncol"]:
                        idoff=prev["n"]
                        if here!=prev["here"]: pass                # 주석 제목이 사이에 있다 — 분할 의심도 아니다
                        elif printed and prev["units"] and not printed & prev["units"]:
                            why="단위 다름"
                        elif st and prev["chain"]["st"] and st!=prev["chain"]["st"]:
                            why="재무제표 유형 다름"
                        else: ch=prev["chain"]
                    elif h0!=0: why=f"헤더 반복(h0={h0})"
                    else: why=f"열수 불일치 {prev['ncol']}→{nc0}"
                except Exception: why="grid_info 실패"
            if ch is None:
                ch=dict(data=[],x0s=[],segs=[],st=None); chains.append(ch)
            x0s=[]                                   # 첫 열 라벨 x0 — 들여쓰기 하위항목 판정용
            for rr in t.rows:
                bb = rr.cells[0] if rr.cells else None
                xw = None
                if bb:
                    ws_=[w["x0"] for w in words
                         if bb[0]-1 <= w["x0"] and w["x1"] <= bb[2]+1
                         and bb[1]-1 <= w["top"] and w["bottom"] <= bb[3]+1]
                    xw = min(ws_) if ws_ else None
                x0s.append(xw)
            s=dict(page=pi,table=ti,off=len(ch["data"]),n=len(data),idoff=idoff,here=here,chain=ch,
                   why=(why if why and len(data)>=2 and prev["open"] else None),
                   prev=(prev["page"] if why else None),results=[],untested=None,untested_rows=[])
            ch["data"]+=data; ch["x0s"]+=x0s; ch["segs"].append(s); ch["st"]=ch["st"] or st
            seg[(pi,ti)]=s
        try:
            _last=tobjs[-1].extract()
            _ls=seg[(pi,len(tobjs))]
            prev=dict(chain=_ls["chain"],n=_ls["n"],here=_ls["here"],
                      units=unit_names(TUNIT.get((pi,len(tobjs)))) | {n for _,u in units for n in unit_names(u)},
                      ncol=grid_info(_last)[4],
                      open=ends_open(_last),page=pi)
        except Exception: prev=None
    return tobjs_by, seg, chains

def check_chain(ch):
    """사슬을 판정해 결과를 실제 행이 있는 지면 조각에 나눠 담는다.

    A1·A2는 조각마다 '사슬의 처음부터 그 조각까지'로 판정하고 그 조각의 행만 채택한다.
    사슬 전체를 한 번에 판정하면 뒤쪽 지면의 제외 문구·외화 병기·열린 구간이 이미 끝난
    앞쪽 판정을 바꾼다(틀린 OK·거짓 DIFF·DIFF 소실 재현 — test_reliability.ChainIsolation).
    A3·A5는 구성 항목이 다음 쪽에 있으므로 사슬 전체로 판정한다."""
    rs=[]
    for k,s in enumerate(ch["segs"]):
        if not s["n"]: continue
        end=s["off"]+s["n"]
        if end<2: continue
        sub=[]
        got=check_table(ch["data"][:end], x0s=ch["x0s"][:end], sublog=sub,
                        ctx=(s["page"],s["table"]),
                        excl_a2=any(mixed_currency(TUNIT.get((q["page"],q["table"])))
                                    for q in ch["segs"][:k+1]))      # A1·A2 (+구형 A3 제거됨)
        rs+=[r for r in got if r["kind"] in ("A1","A2") and s["off"]<=r["row"]<end]
        for e in sub:
            if s["off"]<=e["row"]<end:
                e["row"]-=s["off"]; SUBLOG.append(e)
    data=ch["data"]
    if len(data)>=2:
        if "A3" in APPLY.get(ch["st"], ()): rs += foot_hier(data)
        if "A5" in APPLY.get(ch["st"], ()): rs += foot_a5(data)
    for r in rs: seg_of(ch,r.get("row"))["results"].append(r)
    for s in ch["segs"]:
        if not s["n"]: continue
        try: s["untested"], s["untested_rows"] = core.untested(data, s["results"], s["off"], s["off"]+s["n"])
        except Exception: s["untested"] = "표 구조를 읽지 못함"

def seg_of(ch, row):
    """사슬 기준 행 번호 → 그 행이 인쇄된 조각. 행을 모르면 마지막 조각."""
    if row is not None:
        for s in ch["segs"]:
            if s["off"] <= row < s["off"]+s["n"]: return s
    return ch["segs"][-1]

_T0 = time.time()
UNCHECKED=[]                           # 산술검사를 하지 않은 표·합계행 — 판정 집계(stat)와 별개
STMT_PAGES={}                          # page → 본표 유형 (목차 depth 0 생성용)
TABLE_LABEL={}                         # (page, table) → 사람이 읽는 표 이름 (없으면 None)
UNRESOLVED_LABEL=[]                    # 표 이름 추출 실패 — 빈 문자열로 흘리지 않는다
PAGE_SEQ={}                            # page → 그 페이지에서 쓴 seq 개수 (L2 이어붙이기용)
PREV_CAP=None                          # 직전 표 제목 — 페이지 넘어 이어지는 표에 물려준다
with pdfplumber.open(PDF) as pdf:
    _HEADS = docmeta.headings(pdf)
    _TITLE, _TITLE_FALLBACK = docmeta.title(pdf)
    TOBJS, SEGS, CHAINS = load_tables(pdf)
    for _ch in CHAINS: check_chain(_ch)
    if _TITLE_FALLBACK:
        _TITLE = _base
        if not QUIET:
            print(f"[문서] 표지에서 제목을 읽지 못해 파일명으로 대체합니다: {_TITLE}")
    for pi,page in enumerate(pdf.pages,1):
        SEQ=0                                        # 페이지별 원 그리기 순서 — R-1의 핵심
        txt=page.extract_text() or ""
        unit=find_unit(txt); st=stmt_type(txt)
        if st: STMT_PAGES[pi]=st
        tobjs=TOBJS[pi]
        _plines = page.extract_text_lines() if tobjs else []
        for _ti,_t in enumerate(tobjs,1):
            _cap = docmeta.table_caption(_plines, _t.bbox)
            if _cap is None and _ti == 1 and _t.bbox[1] < 100 and PREV_CAP:
                # 페이지 첫 표가 지면 맨 위에서 시작하면(위에 글줄이 아예 없다) 앞 페이지
                # 표의 이어짐이다 — 제목은 앞 페이지에 있다. 이 신호가 없을 때 물려받으면
                # 남의 제목을 붙이므로 '지면 최상단 + 첫 표'로만 한정한다.
                _cap = PREV_CAP
            if _cap is None and st is None:
                UNRESOLVED_LABEL.append({"page": pi, "table": _ti})
            if _cap: PREV_CAP = _cap
            TABLE_LABEL[(pi,_ti)] = _cap
        pr_d=prose.check_page(page); pr_f6=prose.check_leading_space(page)
        pr=pr_d+pr_f6; paras=prose.paragraphs(page)
        if not tobjs and not pr and not paras: continue
        if not unit: nounit.append(pi)
        for _gi,gp in enumerate([g for g in FCON["F4_다중공백"] if g["page"]==pi]):
            x0,t0,x1,b0 = gp["bbox"]
            MARKS.append(dict(id=marksio.mid("gapx","F4",pi,extra=_gi), seq=SEQ, page=pi, kind="gapx",
                box=marksio.box4(x0,t0,x1,b0), text=None,
                source=dict(check="F4", table=None, row=None, col=None, label=None), verdict=None,
                evidence=dict(before=gp["before"], after=gp["after"]),
                origin="tool", status="pending", note=None)); SEQ+=1
        for _pidx,pg_ in enumerate(paras):
            x_end,ptop,pbot = pg_["bbox"]
            MARKS.append(dict(id=marksio.mid("slash","D",pi,extra=_pidx), seq=SEQ, page=pi, kind="slash",
                box=marksio.box4(x_end,ptop,x_end,pbot), text=None,
                source=dict(check="D", table=None, row=None, col=None, label=None), verdict=None,
                evidence=dict(nline=pg_["nline"], preview=pg_["text"]),
                origin="tool", status="pending", note=None)); SEQ+=1
            npara += 1
        for _fi,pz in enumerate(pr):
            _chk = "D" if _fi < len(pr_d) else "F6"
            MARKS.append(dict(id=marksio.mid("flagword",_chk,pi,extra=_fi), seq=SEQ, page=pi, kind="flagword",
                box=marksio.box4(*pz["bbox"]), text=None,
                source=dict(check=_chk, table=None, row=None, col=None, label=pz["text"]), verdict=None,
                evidence=dict(msg=pz["msg"], level=pz["level"]),
                origin="tool", status="pending", note=None)); SEQ+=1
            pros.append([pi, pz["text"], pz["msg"], pz["level"]])
        for ti,t in enumerate(tobjs,1):
            _seg=SEGS[(pi,ti)]
            if not _seg["n"]: continue
            # 행 번호(r["row"]·operands)는 사슬 전체 격자 기준, off는 이 지면 조각의 시작 행
            data=_seg["chain"]["data"]; off=_seg["off"]; rs=_seg["results"]
            # 분할 의심: 앞 페이지 마지막 표가 합계행 없이 끝났는데 병합되지 않음.
            # 참고 정보만 — A/B/C 지표·판정에 영향 없음. 오탐 다수(다음 주석의 새 표).
            if _seg["why"]:
                SPLIT_SUSPECT.append(dict(prev=_seg["prev"], page=pi, reason=_seg["why"], seq=SEQ)); SEQ+=1
            def cellbox(gi, cj):
                gi -= off
                if not (0 <= gi < len(t.rows)): return None
                cells = t.rows[gi].cells
                if cj is not None and cj < len(cells) and cells[cj]: return cells[cj]
                for cc in reversed(cells):
                    if cc: return cc
                return None
            for x in cirmap.get((pi,ti), []):
                bb = cellbox(x["row"]+off, x["ncol"])
                if not bb: continue
                want = {str(n) for n in x["notes"]}
                for wd in page.extract_words():
                    if not (bb[0]-1 <= wd["x0"] and wd["x1"] <= bb[2]+1
                            and bb[1]-1 <= wd["top"] and wd["bottom"] <= bb[3]+1): continue
                    txt = wd["text"].strip()
                    note_num = txt.rstrip(",")
                    if note_num in want:
                        x1w = wd["x1"]
                        if txt.endswith(","):            # 뒤 쉼표는 원 밖으로
                            x1w -= (wd["x1"]-wd["x0"]) / max(len(txt),1) * 0.75
                        MARKS.append(dict(
                            id=marksio.mid("circle","C",pi,table=ti,row=x["row"],extra=f"n{note_num}"),
                            seq=SEQ, page=pi, kind="circle",
                            box=marksio.box4(wd["x0"], wd["top"], x1w, wd["bottom"]), text=None,
                            source=dict(check="C", table=ti, row=x["row"], col=x["ncol"], label=note_num),
                            verdict=None, evidence=dict(notes=sorted(x["notes"])),
                            origin="tool", status="pending", note=None)); SEQ+=1
            for rw_, cl_, lbls in tagmap.get((pi,ti), []):
                bb = cellbox(rw_+off, cl_)
                if bb:
                    seen=[]; [seen.append(l) for l in lbls if l not in seen]
                    _txt=" ".join(seen[:2])
                    MARKS.append(dict(id=marksio.mid("reftag","C",pi,table=ti,row=rw_,col=cl_),
                        seq=SEQ, page=pi, kind="reftag",
                        box=marksio.box4(*bb), text=_txt,
                        source=dict(check="C", table=ti, row=rw_, col=cl_, label=None),
                        verdict=None, evidence=dict(labels=seen),
                        origin="tool", status="pending", note=None)); SEQ+=1
            for x in dmap.get((pi,ti), []):
                bb = cellbox(x["row"]+off, x["col"])
                if bb:
                    _txt=f"{x['diff']:+,.0f} {x['where']}"
                    # C 레퍼 미성립은 '금액이 틀렸다'가 아니라 '주석에서 동일 금액을 찾지
                    # 못했다'다 → type=unverified (marks.type_of, 회계사 판단 2026-08-25).
                    MARKS.append(dict(id=marksio.mid("cross","C",pi,table=ti,row=x["row"],col=x["col"]),
                        seq=SEQ, page=pi, kind="cross",
                        box=marksio.box4(*bb), text=_txt,
                        source=dict(check="C", table=ti, row=x["row"], col=x["col"], label=x.get("label")),
                        verdict=None, evidence=dict(val=x.get("val"), other=x.get("other"),
                                                    diff=x["diff"], where=x["where"],
                                                    reason="REF_NOT_FOUND"),
                        account=x.get("label"), level="L1",
                        shown_value=(f"{x['val']:,.0f}" if x.get("val") is not None else None),
                        computed_value=None,
                        delta=SKIP_REASON_TEXT["REF_NOT_FOUND"],
                        formula=f"{FORMULA_TEXT['C']} — 가장 가까운 금액 {x['where']}",
                        operands=[], counterparts=[],
                        l2_class=None, column_key=None, paper_no=None,
                        comment=None, verified_at=RUN_TS, reviewed_at=None, reviewed_by=None,
                        origin="tool", status="pending", note=None)); SEQ+=1
            for r in rs:
                v=verdict(r,TOL,RSTEPS); stat[v]+=1
                # '1원차이' 태그 — 원 단위 표에서 |차이|<=1이면 일괄 확인용 표시.
                # 판정은 바꾸지 않는다 (원 단위는 반올림이 없어 흡수 금지 — 회계사 확인 대상)
                tg = ("부호규약" if v == "SIGN" else
                      "1원차이" if v == "DIFF" and abs(r["calc"]-r["disp"]) <= 1
                      and (TUNIT.get((pi,ti)) or "").strip() == "원" else "")
                gi=r.get("row"); bbox=None
                if gi is not None:
                    gi-=off
                    if 0<=gi<len(t.rows):
                        cells=t.rows[gi].cells; cj=r.get("col")
                        if cj is not None and cj<len(cells) and cells[cj]: bbox=cells[cj]
                        else:
                            for cc in reversed(cells):
                                if cc: bbox=cc; break
                if bbox:
                    x0,t0,x1,b0=bbox
                    _kind = {"OK":"tick","ROUND":"tick","DIFF":"cross"}.get(v, "question")
                    _text = f"{r['calc']-r['disp']:+,.0f}" if v == "DIFF" else None
                    _idrow = r["row"]-off+_seg["idoff"]
                    _col_for_id = r.get("col")
                    if _col_for_id is None:
                        _a2key = (pi, ti, r.get("row"))
                        _col_for_id = f"x{A2_OCC[_a2key]}"; A2_OCC[_a2key] += 1
                    # ── rev.2 화면 필드 ────────────────────────────────────
                    # 원문 표기: A2는 col이 없어(마크 위치는 행 마지막 셀) tcol을 쓴다.
                    _vc = r.get("col") if r.get("col") is not None else r.get("tcol")
                    _shown = None
                    if _vc is not None and 0 <= r.get("row", -1) < len(data):
                        _row_cells = data[r["row"]]
                        if _vc < len(_row_cells): _shown = norm(_row_cells[_vc])
                    # 미검증 사유 — 코드가 없으면 조용히 넘기지 않고 표면화한다
                    if v in ("SKIP","SIGN"):
                        _rc = "SIGN_CONVENTION" if v == "SIGN" else r.get("reason")
                        # 세전이익 원천행 경로는 사유 문장(reason_text)을 직접 싣는다.
                        _why = (r.get("reason_text") or SKIP_REASON_TEXT.get(_rc)
                                or f"UNRESOLVED_REASON({_rc})")
                        # 사유에 구체적인 행·항목 이름을 붙인다. "산식에 포함되지 않은
                        # 행이 있습니다"만으로는 회계사가 무엇을 볼지 알 수 없다.
                        if r.get("reason_detail"): _why = f"{_why.rstrip('.')}: {r['reason_detail']}"
                    else:
                        _rc = _why = None
                    # 계산 불가(calc=None) 미검증은 차이도 비운다 — 0으로 채우지 않는다.
                    _delta = (None if r["calc"] is None or r["disp"] is None
                              else r["calc"]-r["disp"])
                    _fml = FORMULA_TEXT.get(r["kind"], r["kind"])
                    if v in ("SKIP","SIGN"): _fml = f"{_fml} — {_why}"
                    elif r.get("n"):         _fml = f"{_fml} — 구성 항목 {r['n']}개"
                    # 두 단계 조판에서 중간 소계를 빼고 계산했으면 그 사실을 남긴다.
                    # 지면은 깨끗한 체크로 나가므로 이 기록이 유일한 근거다(승인 조건).
                    if r.get("absorbed"):
                        _fml = f"{_fml} · 소계 흡수 적용: {', '.join(r['absorbed'])}"
                    # operands: 합계에 들어간 셀. ★마크가 아니라 좌표다 — 성분 셀에는
                    # 마크가 없고, 만들면 새 드로잉이라 R-1이 깨진다(설계안 4절 승인).
                    _ops=[]
                    for _o in (r.get("operands") or []):
                        # ★ +off를 붙이지 않는다. operands는 본체 마크(r["row"])와 같은
                        # 병합 기준 인덱스인데, cellbox가 안에서 -off를 하므로 +off를
                        # 붙이면 환산이 상쇄되어 지면 범위를 벗어난다. 분할 병합 표
                        # (off>0)에서 성분이 조용히 버려지고(조선내화 p62: 21→7) 살아남은
                        # 것도 엉뚱한 행을 가리켰다. cirmap/tagmap은 지면 기준 인덱스라
                        # +off가 맞지만 여기는 아니다.
                        _ob = cellbox(_o["row"], _o.get("col"))
                        # 좌표가 없어도 버리지 않는다. 분할 병합 표에서 앞 페이지에 있는
                        # 성분은 이 지면에 셀이 없을 뿐, 계산에는 들어간 항목이다 —
                        # 버리면 성분 합이 재계산금액을 재현하지 못해 회계사가 판정할 수
                        # 없다(조선내화 p62: 21개 중 14개가 앞 페이지). bbox=null로 두고
                        # 화면은 그 항목의 하이라이트만 건너뛴다.
                        _otxt = None
                        if 0 <= _o["row"] < len(data):
                            _orow = data[_o["row"]]
                            if _o.get("col") is not None and _o["col"] < len(_orow):
                                _otxt = norm(_orow[_o["col"]])
                        _olab = None
                        if 0 <= _o["row"] < len(data):
                            _olab = next((norm(c) for c in data[_o["row"]] if norm(c)), None)
                        # 성분 부호는 "+"/"-" 문자로 통일한다. 세전이익 원천행 경로
                        # (statements._pbt_source_results)는 +1/-1 정수로 내는데,
                        # diff_list.py의 성분 합 자체 검증은 문자만 읽는다.
                        _sg = _o.get("sign", "+")
                        if not isinstance(_sg, str): _sg = "+" if _sg >= 0 else "-"
                        _ops.append(dict(label=_olab, value=_otxt, sign=_sg,
                                         bbox=(marksio.bbox4(marksio.box4(*_ob)) if _ob else None)))
                    MARKS.append(dict(
                        id=marksio.mid(_kind, r["kind"], pi, table=ti, row=_idrow, col=_col_for_id),
                        seq=SEQ, page=pi, kind=_kind,
                        box=marksio.box4(x0,t0,x1,b0), text=_text,
                        source=dict(check=r["kind"], table=ti, row=_idrow, col=r.get("col"),
                                   label=r.get("label")),
                        verdict=v,
                        evidence=dict(disp=r["disp"], calc=r["calc"], diff=_delta, n=r["n"],
                                     unit=unit or "미표기", tag=(tg or None), reason=_rc,
                                     absorbed=(r.get("absorbed") or [])),
                        account=r.get("label"), level="L1",
                        shown_value=_shown,
                        computed_value=(None if v in ("SKIP","SIGN") else fmt_like(r["calc"], _shown)),
                        delta=(_why if v in ("SKIP","SIGN") else f"{r['calc']-r['disp']:+,.0f}"),
                        formula=_fml, operands=_ops,
                        counterparts=[],           # A계열은 대사 대상 없음 확정([]≠null)
                        l2_class=None, column_key=None, paper_no=None,
                        comment=None, verified_at=RUN_TS, reviewed_at=None, reviewed_by=None,
                        origin="tool", status="pending", note=None)); SEQ+=1
                # 예외색인. 계산할 수 없었던 건(calc=None)은 계산금액·차이를 비우고
                # 사유를 태그에 싣는다(세전이익 원천행 경로, 서버 #36 승인 조건).
                if v in ("DIFF","ROUND","SKIP","SIGN"):
                    delta = None if r["calc"] is None or r["disp"] is None else r["calc"]-r["disp"]
                    # '1원차이' 태그 — 원 단위 표에서 |차이|<=1이면 일괄 확인용 표시.
                    # 판정은 바꾸지 않는다 (원 단위는 반올림이 없어 흡수 금지 — 회계사 확인 대상)
                    tg = ("부호규약" if v == "SIGN" else
                          "1원차이" if v == "DIFF" and abs(r["calc"]-r["disp"]) <= 1
                          and (TUNIT.get((pi,ti)) or "").strip() == "원" else "")
                    if r.get("reason"):
                        tg = r.get("reason_text") or SKIP_REASON_TEXT.get(r["reason"], r["reason"])
                        if r.get("reason_detail"): tg = f"{tg.rstrip('.')}: {r['reason_detail']}"
                    # 소계 흡수 사실은 판정과 무관하게 남긴다(결정 26 승인 조건).
                    if r.get("absorbed"):
                        tg = " / ".join(x for x in (tg, f"소계흡수: {', '.join(r['absorbed'])}") if x)
                    exc.append([pi,ti,r["kind"],r["label"],unit or "미표기",
                                r["disp"],r["calc"],delta,r["n"],
                                {"DIFF":"차이","ROUND":"단수차이","SKIP":"미검증","SIGN":"미검증"}[v],tg])
                elif r.get("absorbed"):
                    # 소계 흡수를 적용한 건은 OK여도 색인에 싣는다 — 지면에는 깨끗한 체크만
                    # 남으므로, 도구가 표 구조를 다시 해석했다는 사실이 여기 없으면 나중에
                    # 이 판정을 의심할 때 근거가 아예 없다(2026-08-28 승인 조건).
                    exc.append([pi,ti,r["kind"],r["label"],unit or "미표기",
                                r["disp"],r["calc"],r["calc"]-r["disp"],r["n"],"흡수적용",
                                f"소계흡수: {', '.join(r['absorbed'])}"])
            # 산술검사를 하지 않은 자리를 지면에 남긴다. 검토 항목(marks)이 아니라 그리기
            # 표시다 — 합계가 없는 정상 표가 대부분이라 판단 대상으로 세면 목록이 묻힌다.
            _un=[]
            if _seg["untested"]: _un.append((None, None, "표", _seg["untested"], t.bbox, "? not footed"))
            for _r,_c,_lab,_w in _seg["untested_rows"]:
                _ub=cellbox(_r, _c)
                if _ub: _un.append((_r, _c, _lab, _w, _ub, None))
            for _r,_c,_lab,_w,_ub,_txt in _un:
                UNCHECKED.append([pi,ti,"표" if _r is None else "합계행",
                                  _lab if _r is not None else (TABLE_LABEL.get((pi,ti)) or "표 이름 미확인"),
                                  TUNIT.get((pi,ti)) or "미표기",_w])
                MARKS.append(dict(id=marksio.mid("untested","A",pi,table=ti,row=_r,col=_c), seq=SEQ, page=pi,
                    kind="untested", box=marksio.box4(*_ub), text=_txt,
                    source=dict(check="A", table=ti, row=_r, col=_c, label=_lab), verdict=None,
                    evidence=dict(reason=_w), origin="tool", status="pending", note=None)); SEQ+=1
        PAGE_SEQ[pi]=SEQ                 # L2 마크를 이 페이지 뒤에 이어 붙일 때 쓴다
    _NPAGES = pi
    # ── 목차 + 마크 귀속 (판정 이후 후처리 — 판정에 영향 없음) ──
    SECTIONS = docmeta.sections(pdf, _HEADS, STMT_PAGES)
    for _m in MARKS:
        _m["section_id"] = docmeta.section_of(SECTIONS, _m["page"], _m["box"]["top"])
        _tb = (_m.get("source") or {}).get("table")
        if _tb is None:
            _m["table_label"] = None
        elif STMT_PAGES.get(_m["page"]):
            # 본표는 표 위에 제목 문장이 없다(있는 건 회사명·단위 머리글이다) — 캡션
            # 추출을 아예 쓰지 않고 목차의 본표 이름을 쓴다.
            _m["table_label"] = next((s["label"] for s in SECTIONS
                                      if s["id"] == STMT_PAGES[_m["page"]]), None)
        else:
            _lab = TABLE_LABEL.get((_m["page"], _tb))
            _sid = _m.get("section_id") or ""
            _m["table_label"] = (docmeta.with_note(_lab, _sid[1:])
                                 if (_lab and _sid.startswith("n")) else _lab)

    # ── L2 표간 대사 편입 ──────────────────────────────────────────────
    # 회사 사전이 이 문서에 적용될 때만 돌린다 — 적용 안 되면 결과가 전량 UNMAPPED이라
    # PDF를 한 번 더 파싱하는 비용만 버린다(등록 4축이 여기 해당해 실행시간·드로잉 불변).
    L2_MARKS=[]; L2_RES=None
    try:
        import l2_probe, l2_labels, l2_extract, l2_marks
        _co = l2_probe._company_from_filename(PDF)
        _lp = os.path.join(os.path.dirname(os.path.abspath(__file__)), "labels", f"{_co}.json") if _co else None
        if _lp and os.path.isfile(_lp) and l2_probe._dict_applies(_lp, PDF):
            L2_RES = l2_labels.build(PDF, _co, l2_extract.extract(PDF))
            def _l2_label(side):
                # 본표는 table_id 자체가 유형이다 — 페이지로 찾으면 분할 2면차(p7 등)에서
                # stmt_type이 None이라 이름을 놓친다.
                _st = l2_marks.stmt_of(side["table_id"])
                if _st:
                    return next((s["label"] for s in SECTIONS if s["id"] == _st), None)
                _l = (TABLE_LABEL.get((side["page"], side["table_seq"]))
                      if side.get("table_seq") is not None else None)
                _mn = re.match(r"n(\d+)", side["table_id"] or "")
                return docmeta.with_note(_l, _mn.group(1)) if (_l and _mn) else _l
            for _cls, _rows in (("confirmed", L2_RES["confirmed"]),
                                ("undeclared", L2_RES["undeclared"])):
                L2_MARKS += l2_marks.build(_rows, _cls, _l2_label, PAGE_SEQ, RUN_TS,
                                           marksio.mid, marksio.box4, marksio.bbox4)
            for _m in L2_MARKS:
                _m["section_id"] = docmeta.section_of(SECTIONS, _m["page"], _m["box"]["top"])
            MARKS += L2_MARKS
    except Exception as _e:
        print(f"[L2] 편입 실패(분석 결과에는 영향 없음): {_e}")

_T_ANALYZE = time.time() - _T0

B,cons = tieout.run(PDF)
decl,refs,miss,unref,gap = notes.run(PDF)

RUN_META = {"commit": VER, "at": RUN_TS,
            "params": {"tol": TOL, "round_steps": RSTEPS, "min_won": MINWON,
                       "terms": (_cli.terms or None)}}
DOCUMENT = {"title": _TITLE, "title_from_filename": _TITLE_FALLBACK,
            "last_verified_at": RUN_TS,
            "sections": [{k: s[k] for k in ("id","label","page","depth")} for s in SECTIONS],
            # 표 이름을 못 뽑은 표 — 빈 문자열로 흘리지 않고 여기로 표면화한다
            "unresolved_labels": UNRESOLVED_LABEL,
            # 산술검사를 하지 않은 표·합계행 수 — counts(검토 항목)와 섞지 않는다
            "untested": {"tables": sum(1 for u in UNCHECKED if u[2]=="표"),
                         "total_rows": sum(1 for u in UNCHECKED if u[2]=="합계행")}}
MARKS_DOC = marksio.build(PDF, MARKS, SPLIT_SUSPECT, RUN_META, _NPAGES, DOCUMENT)

import openpyxl
from openpyxl.styles import Font, PatternFill, Alignment
wb=openpyxl.Workbook()
def sheet(name, hdr, rows, widths):
    ws=wb.create_sheet(name); ws.append(hdr)
    for cc in ws[1]:
        cc.font=Font(bold=True,color="FFFFFF"); cc.fill=PatternFill("solid",fgColor="404040")
        cc.alignment=Alignment(horizontal="center")
    for r in rows: ws.append(r)
    for i,wd in enumerate(widths,1): ws.column_dimensions[chr(64+i)].width=wd
    ws.freeze_panes="A2"; ws.auto_filter.ref=ws.dimensions
    return ws
wb.remove(wb.active)
ws=sheet("A_예외색인",["페이지","표","유형","항목","단위","표시금액","계산금액","차이","항목수","판정","태그"],
         exc,[8,6,8,30,10,18,18,16,8,10,10])
for row in ws.iter_rows(min_row=2):
    for cc in row[5:8]: cc.number_format="#,##0"
    if row[9].value=="차이": row[9].fill=PatternFill("solid",fgColor="FFC7CE")
    elif row[9].value=="미검증": row[9].fill=PatternFill("solid",fgColor="FFEB9C")
sheet("A_미검사",["페이지","표","구분","표 이름·항목","단위","사유"],UNCHECKED,[8,6,10,44,12,40])
wsb=sheet("B_본표간연계",["번호","검증항목","값1(원)","값2(원)","판정","근거"],
          [[a,b,c_,d_,e,f] for a,b,c_,d_,e,f in B],[8,52,18,18,10,40])
for row in wsb.iter_rows(min_row=2):
    for cc in row[2:4]: cc.number_format="#,##0"
    if row[4].value=="차이": row[4].fill=PatternFill("solid",fgColor="FFC7CE")
    elif row[4].value=="미검증": row[4].fill=PatternFill("solid",fgColor="FFEB9C")
sheet("C_본표주석레퍼",["구분","페이지","항목","금액","대상","비고"],
      [["성립",m["page"],m["label"],m["val"],
        " ".join(sorted({f"FN{n}" for c_ in cs for n in (c_["notes"] & m["refs"])})),
        f"주석 p{sorted({c_['page'] for c_ in cs})}"] for m,cs in RLINKS]
    + [["미성립",m["page"],m["label"],m["val"],
        " ".join(f"FN{n}" for n in sorted(m["refs"])),m.get('review_reason','검토 필요: 연결 미확인') +
        ('; 후보 ' + ', '.join(f"p{n['page']} 표{n['table']} 행{n['row']+1} 열{n['col']+1}" for n in m.get('review_candidates',[])) if m.get('review_candidates') else '')] for m,_ in RUN]
    + [["단위제외",m["page"],m["label"],m["val"],
        " ".join(f"FN{n}" for n in sorted(m["refs"])),"복합·판독 불가 단위 — 대사 미수행(?)"] for m in REXCL],
      [10,8,28,18,16,30])
_frows=[]
for p_ in FCON["F1_단위누락"]:
    _frows.append(["F1 단위누락", p_, "-", "금액 표가 있으나 (단위: ) 표기 없음", ""])
for g_, forms in FCON["F2_표현불일치"]:
    _pref = [f_ for f_ in forms if f_ in TERMS]       # 기준 표현 지정 시 빈도보다 우선
    if _pref:
        dom = (_pref[0], forms[_pref[0]]); _why = f"기준 표현 '{dom[0]}'(지정)과 불일치"
    else:
        dom = max(forms.items(), key=lambda x: x[1][0])
        _why = f"주된 표현 '{dom[0]}'({dom[1][0]}회)과 불일치"
    for f_, (n_, ps_) in sorted(forms.items(), key=lambda x: -x[1][0]):
        if f_ == dom[0]: continue
        _frows.append(["F2 표현불일치", ps_[0] if ps_ else "-", f_,
                       f"{_why} — {n_}회",
                       " ".join(f"p{x}" for x in ps_)])
for k_, forms, tot in FCON["F3_라벨불일치"]:
    dom = max(forms.items(), key=lambda x: x[1][0])
    for f_, (n_, ps_) in sorted(forms.items(), key=lambda x: -x[1][0]):
        if f_ == dom[0]: continue
        _frows.append(["F3 라벨불일치", ps_[0] if ps_ else "-", f_,
                       f"주된 표기 '{dom[0]}'({dom[1][0]}회)과 불일치 — {n_}회",
                       " ".join(f"p{x}" for x in ps_)])
for g_ in FCON["F4_다중공백"]:
    _frows.append(["F4 다중공백", g_["page"], f"{g_['before']} | {g_['after']}",
                   "어절 간격이 통상보다 넓음", ""])
sheet("F_일관성",["유형","페이지","대상","내용","출현위치"],_frows,[14,8,26,44,30])
sheet("D_줄글표기",["페이지","지적어절","내용","신뢰도"],pros,[8,20,40,10])
# 표 파싱 실패 계수 — 어느 검증에서 어떤 예외로 표가 빠졌는지. 지금은 세기만 한다
# (동작 불변, 2026-08-29). 여기가 비어 있지 않다는 것은 그만큼 조용히 새고 있다는 뜻이다.
_pskip = sorted(core.PARSE_SKIPS, key=lambda x: (x["where"], x["page"], x["table"] or 0))
sheet("표파싱실패",["검증","페이지","표","예외 종류","메시지"],
      [[x["where"], x["page"], x["table"], x["exc"], x["msg"]] for x in _pskip],
      [16, 8, 6, 22, 60])
sheet("C7_주석참조",["구분","내용"],
      [["선언된 주석 수",len(decl)],["본표 참조 수",len(refs)],
       ["참조됐으나 주석 없음",str(miss or "없음")],
       ["주석 있으나 본표 미참조",str(unref or "없음")],
       ["주석번호 결번",str(gap or "없음")]],[26,60])
tot=sum(stat.values())
sheet("요약",["항목","값"],
      [["A 산술검증 총건수",tot],["  OK",stat['OK']],["  단수차이(ROUND)",stat['ROUND']],
       ["분석 상태","제한된 분석: 산술검사 0건" if tot == 0 else "산술검사 수행"],
       ["  차이(DIFF)",stat['DIFF']],["  미검증(SKIP)",stat['SKIP']],
       ["  미검증 — 부호규약(SIGN)",stat['SIGN']],
       ["  OK 비율",f"{stat['OK']/tot*100:.1f}%" if tot else "-"],
       ["산술검사를 하지 않은 표(금액 있음)",DOCUMENT["untested"]["tables"]],
       ["검사하지 못한 합계행",DOCUMENT["untested"]["total_rows"]],
       ["B 연계검증 총건수",len(B)],["  OK",sum(1 for r in B if r[4]=='OK')],
       ["  차이",sum(1 for r in B if r[4]=='차이')],["  미검증",sum(1 for r in B if r[4]=='미검증')],
       ["C 본표↔주석 레퍼 총건수",len(RLINKS)+len(RUN)],["  성립",len(RLINKS)],
       ["  미성립",len(RUN)],["  단위 판독 불가로 제외",len(REXCL)],
       ["D 검토완료(/) 문단 수",npara],["D 표기 지적 건수",len(pros)],
       ["허용오차(A7)",TOL],["round_steps(표 단위 스텝)",RSTEPS],
       ["min_won(C 소액 제외, 원)",MINWON],["연결 구조 감지",str(cons)],
       ["단위 미표기 페이지",str(nounit or "없음")],
       ["도구 버전(커밋)",VER],["실행 일시",RUN_TS],
       ["분할 의심 페이지 전환(참고)",
        (f"{len(SPLIT_SUSPECT)}건 — " +
         ", ".join(f"p{s['prev']}→p{s['page']}({s['reason']})" for s in SPLIT_SUSPECT))
        if SPLIT_SUSPECT else "없음"],
       ["범위","표시 수치 상호 정합성 한정. 원장·조서 대사는 별도 절차."]],[30,60])
wb.move_sheet("요약", -(len(wb.sheetnames)-1)); wb.active = 0
for _ws in wb: _ws.sheet_view.tabSelected = (_ws.title == "요약")
# 세 산출물은 한 묶음이다 — 하나라도 저장하지 못하면 이전 묶음을 그대로 둔다.
try:
    renderer.render_all(PDF, MARKS_DOC, OUT_PDF, quiet=QUIET, companions=[
        (OUT_XLSX, wb.save), (MARKS_JSON, lambda p: marksio.write(p, MARKS_DOC))])
except (OSError, RuntimeError, ValueError) as _e:
    _hint = (" 결과 파일(엑셀·PDF)이 열려 있으면 닫고 다시 실행하세요."
             if isinstance(_e, PermissionError) else "")
    _left = "".join(f"\n  {n}" for n in getattr(_e, "__notes__", []))
    print(f"[오류] 결과를 저장하지 못했습니다.{_hint} 이번 분석 결과는 저장되지 않았습니다."
          f"\n  {_e}{_left}", file=sys.stderr)
    sys.exit(1)
if tot == 0:
    print("[안내] 제한된 분석: 산술검사 0건 — 산술 검증 완료를 의미하지 않습니다.")
if not QUIET:
    ratio = f"{stat['OK']/tot*100:.1f}%" if tot else "-"
    print(f"A 산술 {tot}건 → OK {stat['OK']} ({ratio}) / ROUND {stat['ROUND']} / DIFF {stat['DIFF']} / SKIP {stat['SKIP']} / SIGN {stat['SIGN']}")
    print(f"산술검사 안 한 표 {DOCUMENT['untested']['tables']}개 · 검사 못 한 합계행 {DOCUMENT['untested']['total_rows']}개 (예외색인 'A_미검사')")
    print(f"B 연계 {len(B)}건 → OK {sum(1 for r in B if r[4]=='OK')} / 차이 {sum(1 for r in B if r[4]=='차이')} / 미검증 {sum(1 for r in B if r[4]=='미검증')}")
    print(f"C 레퍼 → 성립 {len(RLINKS)} / 미성립 {len(RUN)} / 차이 {len(RDIFF)}" +
          (f" · 단위제외 {len(REXCL)}건" if REXCL else ""))
    print(f"F 일관성 → 단위누락 {len(FCON['F1_단위누락'])}p / 표현불일치 {len(FCON['F2_표현불일치'])}그룹 / 라벨불일치 {len(FCON['F3_라벨불일치'])}건 / 다중공백 {len(FCON['F4_다중공백'])}건")
    print(f"D 줄글 → 검토완료(/) {npara}문단 / 표기 지적 {len(pros)}건")
    print(f"C7 주석 → 결번 {gap or '없음'} / 참조무주석 {miss or '없음'}")
    _sub_pre = sum(1 for e in SUBLOG if e["path"]=="접두")
    _sub_ind = [e for e in SUBLOG if e["path"].startswith("들여쓰기")]
    print(f"하위항목 인식 → 총 {len(SUBLOG)}건 (접두 {_sub_pre} / 들여쓰기 {len(_sub_ind)})")
    for e in _sub_ind:
        print(f"  [들여쓰기] p{e['ctx'][0]} 표{e['ctx'][1]} 행{e['row']} '{e['label']}' ← 상위 '{e['parent']}' ({e['path']})")
    print(f"연결 감지 {cons} · 단위 미표기 {nounit or '없음'} · 허용오차 ±{TOL:g}")
    print(f"분할 의심 페이지 전환(참고) → {len(SPLIT_SUSPECT)}건")
    # 표 파싱 실패 계수 — 그 표가 해당 검증에서 통째로 빠졌다는 뜻이다. 지금은 세기만
    # 한다(동작 불변). 예외 종류를 함께 내는 이유: 같은 예외가 반복되면 원인이 하나다.
    if core.PARSE_SKIPS:
        _by_where = collections.Counter(x["where"] for x in core.PARSE_SKIPS)
        _by_exc = collections.Counter(x["exc"] for x in core.PARSE_SKIPS)
        print(f"표 파싱 실패(계수만, 동작 불변) → {len(core.PARSE_SKIPS)}건 "
              f"— 검증별 {dict(_by_where)} · 예외별 {dict(_by_exc)}")
    else:
        print("표 파싱 실패(계수만) → 0건")
    print(f"분석 소요: {_T_ANALYZE:.2f}s (마크 {len(MARKS)}개, marks.json: {MARKS_JSON})")
print(f"산출물: {OUT_PDF} · {OUT_XLSX}")
