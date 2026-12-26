#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
SQLite FTS5 기반 통합 검색 서버
- 파이프라인: 원본(PDF/PPT/XLS) → (soffice) PDF → 페이지 텍스트 → 청킹 → SQLite FTS5 인덱싱
- 검색: 1차 q (AND + "구문"), 1차 결과 집합 내부에서 2차 rq (정교 재검색)
- 썸네일: pdf2image + pdftoppm로 해당 페이지만 Lazy 생성
"""

from pathlib import Path
import os, re, json, sqlite3, subprocess, shutil, math, time
from typing import List, Dict, Any, Optional, Tuple
from urllib.parse import quote

from fastapi import FastAPI, Query, Request, UploadFile, File, Form, HTTPException
from fastapi.responses import HTMLResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates

import pandas as pd

# ---------------- Dependencies ----------------
try:
    import fitz  # PyMuPDF (페이지 텍스트 품질↑)
    _PYMUPDF_OK = True
except Exception:
    fitz = None
    _PYMUPDF_OK = False

try:
    from pdf2image import convert_from_path
    _PDF2IMAGE_OK = True
except Exception:
    convert_from_path = None
    _PDF2IMAGE_OK = False

# ---------------- Paths ----------------
BASE_DIR   = Path(__file__).resolve().parent
DATA_DIR   = BASE_DIR / "data"
PDF_DIR    = DATA_DIR / "pdf"
PPT_DIR    = DATA_DIR / "ppt"
XLS_DIR    = DATA_DIR / "xls"
THUMB_DIR  = DATA_DIR / "thumbs"
DB_DIR     = DATA_DIR / "vector_db"
DB_PATH    = DB_DIR / "search.db"

for d in (PDF_DIR, PPT_DIR, XLS_DIR, THUMB_DIR, DB_DIR):
    d.mkdir(parents=True, exist_ok=True)

SUPPORTED_EXTS = {".pdf", ".ppt", ".pptx", ".xls", ".xlsx"}

# ---------------- FastAPI ----------------
app = FastAPI(title="SQLite FTS5 Page Search")
app.mount("/data", StaticFiles(directory=str(DATA_DIR), html=True), name="data")
templates = Jinja2Templates(directory=str(BASE_DIR / "templates"))

# ---------------- Utils ----------------
def _ext(p: Path) -> str:
    return p.suffix.lower()

def _file_mtime(p: Path) -> int:
    try:
        return int(p.stat().st_mtime)
    except Exception:
        return 0

def _has_soffice() -> bool:
    return shutil.which("soffice") is not None

def _has_pdftoppm() -> bool:
    return shutil.which("pdftoppm") is not None

def _has_pdfinfo() -> bool:
    return shutil.which("pdfinfo") is not None

def _has_pdftotext() -> bool:
    return shutil.which("pdftotext") is not None

# ---------------- SQLite (FTS5) ----------------
def db_connect() -> sqlite3.Connection:
    con = sqlite3.connect(DB_PATH, timeout=30)
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA busy_timeout=30000;")
    # 성능 옵션
    con.execute("PRAGMA journal_mode=WAL;")
    con.execute("PRAGMA synchronous=NORMAL;")
    con.execute("PRAGMA temp_store=MEMORY;")
    con.execute("PRAGMA mmap_size=134217728;")  # 128MB
    return con

def db_init(con: sqlite3.Connection):
    cur = con.cursor()
    cur.execute("""
    CREATE TABLE IF NOT EXISTS chunks (
        id INTEGER PRIMARY KEY,
        filename TEXT NOT NULL,
        slide INTEGER NOT NULL,
        chunk_index INTEGER NOT NULL,
        ext TEXT NOT NULL,
        file_mtime INTEGER,
        slide_text_len INTEGER,
        text TEXT NOT NULL
    );
    """)
    # contentless FTS5 (text만 저장, rowid=chunks.id)
    # unicode61 토크나이저(기본). 한국어는 공백 기준 토큰화 — 구문검색/AND는 잘 작동.
    cur.execute("""
    CREATE VIRTUAL TABLE IF NOT EXISTS chunks_fts
    USING fts5(text, content='', tokenize='unicode61');
    """)
    # 자주 쓰는 필터를 위한 보조 인덱스
    cur.execute("CREATE INDEX IF NOT EXISTS idx_chunks_file_slide ON chunks(filename, slide);")
    cur.execute("CREATE INDEX IF NOT EXISTS idx_chunks_ext ON chunks(ext);")
    con.commit()

def db_rebuild_fts(con: sqlite3.Connection):
    cur = con.cursor()
    cur.execute("DROP TABLE IF EXISTS chunks_fts;")
    cur.execute("""
    CREATE VIRTUAL TABLE chunks_fts
    USING fts5(text, content='', tokenize='unicode61');
    """)
    cur.execute("INSERT INTO chunks_fts(rowid, text) SELECT id, text FROM chunks;")
    con.commit()


def db_clear_all(con: sqlite3.Connection):
    cur = con.cursor()
    cur.execute("DELETE FROM chunks;")
    con.commit()
    db_rebuild_fts(con)

def db_count(con: sqlite3.Connection) -> Dict[str, int]:
    cur = con.cursor()
    n_meta = cur.execute("SELECT COUNT(*) FROM chunks;").fetchone()[0]
    n_fts  = cur.execute("SELECT COUNT(*) FROM chunks_fts;").fetchone()[0]
    # 페이지(슬라이드) 기준 개수
    n_pages = cur.execute("SELECT COUNT(*) FROM (SELECT filename, slide FROM chunks GROUP BY filename, slide);").fetchone()[0]
    return {"rows_meta": n_meta, "rows_fts": n_fts, "pages": n_pages}

def to_fts_query(q: str) -> str:
    """
    "문장"은 그대로, 나머지는 공백 AND.
    예)  하노이 "장비 사양" → "장비 사양" AND 하노이
    """
    q = (q or "").strip()
    if not q:
        return ""
    phrases = re.findall(r'"([^"]+)"', q)
    q_ = re.sub(r'"[^"]+"', " ", q)
    words = [w for w in re.split(r"\s+", q_) if w]
    parts = []
    parts.extend([f'"{p}"' for p in phrases])
    parts.extend(words)
    return " AND ".join(parts)

# ---------------- LibreOffice 변환 ----------------
def current_converted_pdf(src: Path) -> Optional[Path]:
    """Return a nonempty converted PDF only when it is at least as new as its source."""
    pdf = src.with_suffix(".pdf")
    try:
        if src.is_file() and pdf.is_file() and pdf.stat().st_size > 0:
            if pdf.stat().st_mtime_ns >= src.stat().st_mtime_ns:
                return pdf
    except OSError:
        pass
    return None

def office_pdf_status(root: Path, exts: set[str]) -> Dict[str, Optional[str]]:
    """Show converted PDFs next to their source, not as independent indexing targets."""
    status = {}
    for src in root.iterdir():
        if src.is_file() and _ext(src) in exts:
            pdf = current_converted_pdf(src)
            status[src.name] = "/data/" + quote(pdf.relative_to(DATA_DIR).as_posix()) if pdf else None
    return status

def ensure_pdf(src: Path) -> Optional[Path]:
    """
    src가 PDF면 그대로. 그 외(.ppt/.pptx/.xls/.xlsx)는 LibreOffice로
    '포맷별 필터'를 명시하여 PDF 변환(같은 폴더에 .pdf 생성).
    """
    ext = _ext(src)
    if ext == ".pdf":
        return src
    if not _has_soffice():
        print("[soffice missing] LibreOffice 미설치")
        return None
    FILTER_MAP = {
        ".ppt":  "impress_pdf_Export",
        ".pptx": "impress_pdf_Export",
        ".xls":  "calc_pdf_Export",
        ".xlsx": "calc_pdf_Export",
    }
    filt = FILTER_MAP.get(ext)
    convert_to = f"pdf:{filt}" if filt else "pdf"

    cached = current_converted_pdf(src)
    if cached:
        return cached
    try:
        cmd = [
            "soffice", "--headless",
            "--convert-to", convert_to,
            "--outdir", str(src.parent),
            str(src)
        ]
        res = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, check=True)
        if res.stdout: print("[soffice stdout]", res.stdout.strip())
        if res.stderr: print("[soffice stderr]", res.stderr.strip())
    except subprocess.CalledProcessError as e:
        print(f"[soffice convert error] {src} ({convert_to}): {e.stderr or e.stdout}")
        return None
    except Exception as e:
        print(f"[soffice convert error] {src} ({convert_to}): {e}")
        return None
    result = current_converted_pdf(src)
    if not result:
        print(f"[soffice convert error] PDF missing, empty or stale: {src}")
    return result

# ---------------- PDF 텍스트(페이지 단위) ----------------
def pdf_pages_text(pdf_path: Path) -> List[Tuple[int, str]]:
    """
    PDF -> [(page_no, text)]
    1순위: PyMuPDF
    2순위: pdfinfo + pdftotext
    실패 시: [(1,"")]
    """
    out: List[Tuple[int, str]] = []
    if _PYMUPDF_OK:
        try:
            with fitz.open(pdf_path) as doc:
                for i in range(doc.page_count):
                    page = doc.load_page(i)
                    txt = page.get_text("text") or ""
                    txt = "\n".join([ln for ln in txt.splitlines() if ln.strip()])
                    out.append((i+1, txt))
            return out
        except Exception as e:
            print(f"[pymupdf warn] {pdf_path}: {e}")
    if _has_pdfinfo() and _has_pdftotext():
        try:
            info = subprocess.run(["pdfinfo", str(pdf_path)], capture_output=True, text=True, check=True)
            total = 0
            for line in info.stdout.splitlines():
                if line.startswith("Pages:"):
                    try:
                        total = int(line.split(":")[1].strip())
                    except:
                        pass
                    break
            if total > 0:
                for i in range(1, total+1):
                    res = subprocess.run(
                        ["pdftotext", "-f", str(i), "-l", str(i), str(pdf_path), "-"],
                        capture_output=True, text=True, check=True
                    )
                    txt = (res.stdout or "")
                    txt = "\n".join([ln for ln in txt.splitlines() if ln.strip()])
                    out.append((i, txt))
                return out
        except Exception as e:
            print(f"[pdftotext warn] {pdf_path}: {e}")
    return [(1, "")]

# ---------------- 썸네일 ----------------
def thumb_path(src: Path, page_no: int) -> Path:
    base = THUMB_DIR / src.stem
    base.mkdir(parents=True, exist_ok=True)
    return base / f"page_{page_no}.jpg"

def ensure_thumb(src: Path, page_no: int, dpi: int = 130) -> Optional[str]:
    out_path = thumb_path(src, page_no)
    if out_path.exists() and _file_mtime(out_path) >= _file_mtime(src):
        return f"/data/thumbs/{src.stem}/page_{page_no}.jpg"
    if not _PDF2IMAGE_OK or not _has_pdftoppm():
        return None
    pdf = ensure_pdf(src)
    if not pdf:
        return None
    try:
        imgs = convert_from_path(str(pdf), dpi=dpi, first_page=page_no, last_page=page_no)
        if not imgs:
            return None
        imgs[0].save(out_path, "JPEG", quality=80, optimize=True)
        return f"/data/thumbs/{src.stem}/page_{page_no}.jpg"
    except Exception as e:
        print(f"[thumb warn] {src} p{page_no}: {e}")
        return None

# ---------------- 청킹 ----------------
def chunk_text(text: str, chunk_size=700, overlap=100) -> List[str]:
    text = (text or "").strip()
    if not text:
        return []
    sents = [s.strip() for s in re.split(r'(?<=[\.\?\!])\s+|\n+', text) if s.strip()]
    chunks, buf = [], ""
    for s in sents:
        if not buf:
            buf = s
        elif len(buf) + 1 + len(s) <= chunk_size:
            buf += " " + s
        else:
            chunks.append(buf); buf = s
    if buf: chunks.append(buf)

    if overlap > 0 and len(chunks) > 1:
        out = []
        for i, ck in enumerate(chunks):
            if i == 0:
                out.append(ck)
            else:
                prev = out[-1]
                tail = prev[-overlap:] if len(prev) > overlap else prev
                out.append((tail + " " + ck).strip())
        return out
    return chunks

# ---------------- 소스 파일/인덱싱 ----------------
def all_source_files() -> List[Path]:
    items: List[Path] = []
    for root, exts in ((PDF_DIR, {".pdf"}), (PPT_DIR, {".ppt",".pptx"}), (XLS_DIR, {".xlsx",".xls"})):
        for p in root.rglob("*"):
            if p.is_file() and _ext(p) in exts:
                items.append(p)
    return items

def index_selected(paths: List[Path], chunk_size=700, overlap=100, mode="rebuild_selected") -> Dict[str, Any]:
    """
    FTS5 인덱싱
      - append            : 기존 유지 + 선택 파일 추가(중복 가능성 있음)
      - rebuild_selected  : 선택 파일 레코드 삭제 후 재삽입
      - rebuild_all       : 전체 재생성
    """
    con = db_connect()
    db_init(con)
    cur = con.cursor()

    added = 0
    conversion_failures: List[str] = []
    t0 = time.time()

    if mode == "rebuild_all":
        db_clear_all(con)
        targets = sorted(all_source_files())
    else:
        targets = paths
        if mode == "rebuild_selected" and targets:
            qmarks = ",".join("?" for _ in targets)
            cur.execute(f"DELETE FROM chunks WHERE filename IN ({qmarks})", [p.name for p in targets])
            con.commit()
            db_rebuild_fts(con)

    for src in targets:
        pdf = ensure_pdf(src)
        if not pdf:
            conversion_failures.append(src.name)
            continue
        pages = pdf_pages_text(pdf)
        f_mtime = _file_mtime(src)
        e = _ext(src)
        for page_no, txt in pages:
            if not txt:
                continue
            for ci, ck in enumerate(chunk_text(txt, chunk_size, overlap)):
                cur.execute("""
                    INSERT INTO chunks(filename, slide, chunk_index, ext, file_mtime, slide_text_len, text)
                    VALUES(?,?,?,?,?,?,?)
                """, (src.name, page_no, ci, e, f_mtime, len(txt), ck))
                rowid = cur.lastrowid
                cur.execute("INSERT INTO chunks_fts(rowid, text) VALUES(?,?)", (rowid, ck))
                added += 1
        # 주기적 커밋으로 속도 안정
        if added % 2000 == 0:
            con.commit()

    con.commit()
    # 통계
    cnt = db_count(con)
    con.close()
    dt = round(time.time() - t0, 3)
    return {"added": added, "pages": cnt["pages"], "rows_meta": cnt["rows_meta"], "rows_fts": cnt["rows_fts"], "elapsed_s": dt, "mode": mode, "conversion_failures": conversion_failures}

# ---------------- 검색 & 2차 재검색 ----------------
def highlight_preview(text: str, terms: List[str], maxlen=140) -> str:
    lower = (text or "").lower()
    idx = None
    for term in terms:
        pos = lower.find(term.lower())
        if pos != -1:
            idx = pos if idx is None else min(idx, pos)
    if idx is None:
        idx = 0
    start = max(0, idx - 30)
    end   = min(len(text), start + maxlen)
    snippet = text[start:end]
    for term in sorted(terms, key=len, reverse=True):
        if term.strip():
            snippet = re.sub(re.escape(term), f"[{term}]", snippet, flags=re.IGNORECASE)
    if start > 0: snippet = "..." + snippet
    if end < len(text): snippet = snippet + "..."
    return snippet.replace("\n", " ")

def fts_search(con: sqlite3.Connection, query: str, limit: int = 500) -> List[sqlite3.Row]:
    """
    FTS로 청크 단위 결과 반환. bm25()가 없으면 rowid 역순으로 폴백.
    """
    fts = to_fts_query(query)
    if not fts:
        return []
    cur = con.cursor()
    try:
        sql = """
        SELECT c.id, c.filename, c.slide, c.chunk_index, c.ext, c.text,
               bm25(chunks_fts) AS rank
        FROM chunks_fts
        JOIN chunks c ON c.id = chunks_fts.rowid
        WHERE chunks_fts MATCH ?
        ORDER BY rank ASC
        LIMIT ?;
        """
        rows = cur.execute(sql, (fts, limit)).fetchall()
        return rows
    except sqlite3.OperationalError:
        # bm25 없음 → 폴백
        sql = """
        SELECT c.id, c.filename, c.slide, c.chunk_index, c.ext, c.text
        FROM chunks_fts
        JOIN chunks c ON c.id = chunks_fts.rowid
        WHERE chunks_fts MATCH ?
        ORDER BY c.id DESC
        LIMIT ?;
        """
        rows = cur.execute(sql, (fts, limit)).fetchall()
        return rows

def group_best_by_page(rows: List[sqlite3.Row], terms: List[str], topk: int = 50) -> List[Dict[str, Any]]:
    """
    (filename, slide) 단위로 대표 청크 1개만 선택(최상위 랭크)
    """
    best: Dict[Tuple[str, int], Dict[str, Any]] = {}
    for r in rows:
        key = (r["filename"], int(r["slide"]))
        if key in best:
            continue
        # 점수: bm25가 낮을수록 좋음 → 표시는 1/(rank+1) 형태(없으면 None)
        rank = r["rank"] if "rank" in r.keys() else None
        score = (1.0 / (1.0 + float(rank))) if (rank is not None) else 0.5
        best[key] = {
            "filename": r["filename"],
            "slide": int(r["slide"]),
            "ext": r["ext"],
            "score": round(score, 3),
            "preview": highlight_preview(r["text"], terms),
        }
        if len(best) >= topk:
            break
    # 점수 내림차순, 파일/페이지 정렬
    arr = list(best.values())
    arr.sort(key=lambda x: (-x["score"], x["filename"], x["slide"]))
    return arr[:topk]

def refine_within(con: sqlite3.Connection, base_pages: List[Dict[str, Any]], rq: str, topk: int = 50) -> List[Dict[str, Any]]:
    """
    1차 결과(페이지 집합) 내부에서만 rq로 재검색.
    - rq 비면 base_pages 그대로 반환
    """
    rq = (rq or "").strip()
    if not rq or not base_pages:
        return base_pages

    # rq FTS 결과 → 페이지 집합
    rq_rows = fts_search(con, rq, limit=2000)
    rq_pages = {}
    for r in rq_rows:
        key = (r["filename"], int(r["slide"]))
        rank = r["rank"] if "rank" in r.keys() else None
        score = (1.0 / (1.0 + float(rank))) if (rank is not None) else 0.5
        if (key not in rq_pages) or (score > rq_pages[key]):
            rq_pages[key] = score

    # 교집합 + 재스코어 (rq 가중↑)
    base_map = {(p["filename"], p["slide"]): p for p in base_pages}
    refined: List[Dict[str, Any]] = []
    for key, rq_sc in rq_pages.items():
        if key in base_map:
            p = dict(base_map[key])
            p["score"] = round(rq_sc * 1.5 + p["score"] * 0.5, 3)
            # 미리보기는 rq 기준으로 재강조
            p["preview"] = highlight_preview(p["preview"], [rq])
            refined.append(p)
    refined.sort(key=lambda x: (-x["score"], x["filename"], x["slide"]))
    return refined[:topk]

# ---------------- Routes ----------------
@app.get("/", response_class=HTMLResponse)
async def index(request: Request):
    con = db_connect()
    db_init(con)
    cnt = db_count(con)
    con.close()
    cnt_pdf = len([p for p in PDF_DIR.rglob("*") if _ext(p)==".pdf"])
    cnt_ppt = len([p for p in PPT_DIR.rglob("*") if _ext(p) in {".ppt",".pptx"}])
    cnt_xls = len([p for p in XLS_DIR.rglob("*") if _ext(p) in {".xlsx",".xls"}])
    return templates.TemplateResponse(request, "index.html", {
        "request": request,
        "pdf_count": cnt_pdf, "ppt_count": cnt_ppt, "xls_count": cnt_xls,
        "converted_ppt_count": len({url for url in office_pdf_status(PPT_DIR, {".ppt", ".pptx"}).values() if url}),
        "converted_xls_count": len({url for url in office_pdf_status(XLS_DIR, {".xls", ".xlsx"}).values() if url}),
        "db_pages": cnt["pages"], "db_rows": cnt["rows_meta"],
        "thumb_ok": _PDF2IMAGE_OK and _has_pdftoppm(), "soffice_ok": _has_soffice(),
    })

@app.get("/upload", response_class=HTMLResponse)
async def upload_page(request: Request, ok: str = "", msg: str = ""):
    pdfs = sorted([p.name for p in PDF_DIR.rglob("*") if _ext(p)==".pdf"])
    ppts = sorted([p.name for p in PPT_DIR.rglob("*") if _ext(p) in {".ppt",".pptx"}])
    xls  = sorted([p.name for p in XLS_DIR.rglob("*") if _ext(p) in {".xlsx",".xls"}])
    return templates.TemplateResponse(request, "upload.html", {
        "request": request,
        "pdfs": pdfs, "ppts": ppts, "xls": xls,
        "ppt_pdf_status": office_pdf_status(PPT_DIR, {".ppt", ".pptx"}),
        "xls_pdf_status": office_pdf_status(XLS_DIR, {".xls", ".xlsx"}),
        "ok": ok, "msg": msg
    })

@app.post("/upload")
async def handle_upload(file: UploadFile = File(...)):
    name = file.filename
    ext = Path(name).suffix.lower()
    if ext not in SUPPORTED_EXTS:
        return RedirectResponse(url="/upload?ok=0&msg=지원: .pdf .ppt .pptx .xlsx .xls", status_code=303)
    target_dir = PDF_DIR if ext==".pdf" else (PPT_DIR if ext in {".ppt",".pptx"} else XLS_DIR)
    save_path = target_dir / Path(name).name
    raw = await file.read()
    with open(save_path, "wb") as f:
        f.write(raw)
    return RedirectResponse(url=f"/upload?ok=1&msg=업로드 완료: {save_path.name}", status_code=303)

@app.post("/chunk", response_class=HTMLResponse)
async def chunk_selected_route(
    request: Request,
    files: List[str] = Form([]),
    chunk_size: int = Form(700),
    overlap: int = Form(100),
    mode: str = Form("rebuild_selected")
):
    selected: List[Path] = []
    for name in files:
        e = Path(name).suffix.lower()
        p = PDF_DIR / name if e==".pdf" else (PPT_DIR / name if e in {".ppt",".pptx"} else XLS_DIR / name)
        if p.exists():
            selected.append(p)

    if mode not in {"append","rebuild_selected","rebuild_all"}:
        mode = "rebuild_selected"

    stats = index_selected([] if mode=="rebuild_all" else selected, chunk_size=chunk_size, overlap=overlap, mode=mode)
    msg = f"mode={mode}, 추가 {stats['added']}개, 페이지 {stats['pages']}, 총 {stats['rows_meta']} 청크 ({stats['elapsed_s']}s)"
    failures = stats["conversion_failures"]
    if failures:
        msg += f" · PDF 변환 실패 {len(failures)}개: " + ", ".join(failures)
    return templates.TemplateResponse(request, "upload.html", {
        "request": request,
        "pdfs": sorted([p.name for p in PDF_DIR.rglob("*") if _ext(p)==".pdf"]),
        "ppts": sorted([p.name for p in PPT_DIR.rglob("*") if _ext(p) in {".ppt",".pptx"}]),
        "xls":  sorted([p.name for p in XLS_DIR.rglob("*") if _ext(p) in {".xlsx",".xls"}]),
        "ppt_pdf_status": office_pdf_status(PPT_DIR, {".ppt", ".pptx"}),
        "xls_pdf_status": office_pdf_status(XLS_DIR, {".xls", ".xlsx"}),
        "ok": "0" if failures else "1", "msg": msg
    })

@app.get("/search", response_class=HTMLResponse)
async def search(
    request: Request,
    q: str = Query(..., min_length=1),
    topk: int = 50,
    dpi: int = 130,
    width: int = 260,
    rq: str = Query("", description="2차 정교 재검색 쿼리 (선택)")
):
    con = db_connect()
    db_init(con)

    # 1차: FTS
    rows = fts_search(con, q, limit=2000)
    terms = re.findall(r'"([^"]+)"', q) + [w for w in re.split(r"\s+", re.sub(r'"[^"]+"', " ", q)) if w]
    pages = group_best_by_page(rows, terms, topk=topk)

    # 2차: 1차 집합 내부 rq
    pages2 = refine_within(con, pages, rq, topk=topk)

    # 썸네일/표시 준비
    results = []
    for r in pages2:
        filename = r["filename"]
        page_no  = int(r["slide"])
        ext      = r.get("ext",".pdf")

        # 원본 경로/라벨
        if ext == ".pdf":
            src = PDF_DIR / filename
            unit = "page"
            orig_url = f"/data/pdf/{filename}"
            pdf_path = src
            pdf_url  = f"/data/pdf/{filename}"
        elif ext in {".ppt", ".pptx"}:
            src = PPT_DIR / filename
            unit = "slide"
            orig_url = f"/data/ppt/{filename}"
            # PDF 보장(없으면 변환)
            pdf_made = ensure_pdf(src)
            pdf_url  = f"/data/ppt/{Path(filename).stem}.pdf" if (pdf_made and Path(pdf_made).exists()) else None
        else:  # .xls / .xlsx
            src = XLS_DIR / filename
            unit = "page"  # PDF 페이지 기준
            orig_url = f"/data/xls/{filename}"
            pdf_made = ensure_pdf(src)
            pdf_url  = f"/data/xls/{Path(filename).stem}.pdf" if (pdf_made and Path(pdf_made).exists()) else None

        # 썸네일 (Lazy)
        thumb_url = ensure_thumb(src, page_no, dpi=dpi)

        results.append({
            **r,
            "thumb_url": thumb_url,
            "unit_label": unit,
            "data_text": f"{filename} {unit} {page_no} {r['preview']}".lower(),
            "orig_url": orig_url,
            "pdf_url": pdf_url,    # 없으면 템플릿에서 버튼 숨김
        })

    con.close()
    return templates.TemplateResponse(request, "results.html", {
        "request": request,
        "query": q,
        "rq": rq,
        "topk": topk,
        "results": results,
        "thumb_width": width,
        "thumb_notice": (not _PDF2IMAGE_OK) or (not _has_pdftoppm()),
        "dpi": dpi,
    })

@app.get("/reindex")
async def reindex(chunk_size: int = 700, overlap: int = 100, force: bool = False):
    targets = sorted(all_source_files())
    con = db_connect()
    db_init(con)
    cur = con.cursor()
    db_files = cur.execute("SELECT COUNT(DISTINCT filename) FROM chunks;").fetchone()[0]
    cnt = db_count(con)
    con.close()

    if not targets:
        return {"ok": False, "error": "재인덱싱할 원본 파일이 없습니다.", **cnt}
    if db_files > len(targets) and not force:
        return {
            "ok": False,
            "error": "현재 원본 파일 수가 기존 인덱스 파일 수보다 적어 전체 재인덱싱을 중단했습니다.",
            "source_files": len(targets),
            "indexed_files": db_files,
            "hint": "현재 원본 파일만으로 인덱스를 다시 만들려면 /reindex?force=1 을 실행하세요.",
            **cnt,
        }

    stats = index_selected([], chunk_size=chunk_size, overlap=overlap, mode="rebuild_all")
    return {"ok": not stats["conversion_failures"], **stats}

@app.get("/db/compact")
async def db_compact():
    last_error = None
    for attempt in range(3):
        con = sqlite3.connect(DB_PATH, timeout=30, isolation_level=None)
        con.row_factory = sqlite3.Row
        con.execute("PRAGMA busy_timeout=30000;")
        try:
            con.execute("PRAGMA wal_checkpoint(TRUNCATE);")
            con.execute("VACUUM;")
            con.execute("ANALYZE;")
            cnt = db_count(con)
            return {"ok": True, **cnt}
        except sqlite3.OperationalError as e:
            last_error = str(e)
            if "locked" not in last_error.lower() or attempt == 2:
                return {"ok": False, "error": last_error, "hint": "검색/재인덱싱 작업이 끝난 뒤 다시 실행하세요."}
            time.sleep(1.0)
        finally:
            con.close()
    return {"ok": False, "error": last_error or "unknown"}

@app.get("/debug/convert")
async def debug_convert(file: str):
    p = (DATA_DIR / file).resolve()
    if not p.exists() or not p.is_file():
        raise HTTPException(404, f"파일을 찾을 수 없습니다: {file}")
    pdf = ensure_pdf(p)
    return {"ok": bool(pdf), "src": p.as_posix(), "pdf": pdf.as_posix() if pdf else None}

@app.get("/healthz")
async def healthz():
    con = db_connect(); db_init(con); cnt = db_count(con); con.close()
    return {
        "ok": True,
        "pdf_dir": PDF_DIR.as_posix(),
        "ppt_dir": PPT_DIR.as_posix(),
        "xls_dir": XLS_DIR.as_posix(),
        "db_path": DB_PATH.as_posix(),
        "db_pages": cnt["pages"], "db_rows": cnt["rows_meta"],
        "thumbs_dir": THUMB_DIR.as_posix(),
        "soffice": _has_soffice(),
        "pdftoppm": _has_pdftoppm(),
        "pdfinfo": _has_pdfinfo(),
        "pdftotext": _has_pdftotext(),
        "pdf2image": _PDF2IMAGE_OK,
        "pymupdf": _PYMUPDF_OK,
    }

if __name__ == "__main__":
    import uvicorn
    uvicorn.run("app:app", host="0.0.0.0", port=8001, reload=True)

