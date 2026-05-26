#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
임베딩 없이 PPT 슬라이드 텍스트 인덱싱/검색 + 썸네일 생성 (단일 파일)
- PPT 폴더: ./data/ppt
- 인덱스(JSONL): ./data/vector_db/slides_index.jsonl
- 썸네일: ./data/thumbs/<ppt_stem>/slide_<n>.jpg
- 검색 결과 HTML: ./data/vector_db/last_search.html

필요 패키지:
  pip install python-pptx pdf2image pandas
시스템 패키지:
  libreoffice (soffice), poppler-tools

사용법:
  1) 인덱싱 (변경분만 갱신)
     python ppt_search_thumb.py index

  2) 전체 재인덱싱
     python ppt_search_thumb.py index --full

  3) 검색 (AND + "문장" 구문검색 지원, 상위 20)
     python ppt_search_thumb.py search --q '베트남 하노이'
     python ppt_search_thumb.py search --q '하드웨어 구성도 "베트남 시장"' --topk 50

  4) 옵션(청킹 등)
     python ppt_search_thumb.py index --chunk-size 600 --overlap 80
"""

import os
import re
import sys
import json
import argparse
import subprocess
from pathlib import Path
from typing import List, Dict, Any, Optional, Tuple

import pandas as pd
from pptx import Presentation
from pdf2image import convert_from_path

# -------------------------
# 경로/상수
# -------------------------
PPT_DIR   = Path("./data/ppt")
DB_DIR    = Path("./data/vector_db")
THUMB_DIR = Path("./data/thumbs")
DB_DIR.mkdir(parents=True, exist_ok=True)
THUMB_DIR.mkdir(parents=True, exist_ok=True)
INDEX_PATH = DB_DIR / "slides_index.jsonl"
HTML_REPORT = DB_DIR / "last_search.html"


# -------------------------
# 유틸
# -------------------------
def log(msg: str):
    print(msg, file=sys.stderr)

def safe_read_jsonl(path: Path):
    if not path.exists():
        return []
    rows = []
    with open(path, "r", encoding="utf-8") as f:
        for line in f:
            try:
                rows.append(json.loads(line))
            except Exception:
                pass
    return rows


# -------------------------
# 텍스트 추출/청킹
# -------------------------
def extract_slide_text(slide) -> str:
    """도형/표 텍스트 최대한 수집"""
    texts = []

    for shape in slide.shapes:
        # 표
        if getattr(shape, "has_table", False):
            try:
                tbl = shape.table
                for r in range(len(tbl.rows)):
                    row_text = []
                    for c in range(len(tbl.columns)):
                        cell = tbl.cell(r, c)
                        if cell and cell.text:
                            row_text.append(cell.text.strip())
                    if row_text:
                        texts.append(" | ".join(row_text))
            except Exception:
                pass

        # 텍스트프레임
        if hasattr(shape, "text_frame") and shape.text_frame:
            t = shape.text_frame.text
            if t:
                texts.append(t.strip())
        elif hasattr(shape, "text"):
            t = shape.text
            if t:
                texts.append(t.strip())

    joined = "\n".join([t for t in texts if t]).strip()
    return "\n".join([ln for ln in joined.splitlines() if ln.strip()])


def chunk_text(text: str, chunk_size=500, overlap=50) -> List[str]:
    text = text.strip()
    if not text:
        return []
    chunks, n, start = [], len(text), 0
    while start < n:
        end = min(n, start + chunk_size)
        chunks.append(text[start:end])
        if end == n:
            break
        start = max(end - overlap, start + 1)
    return chunks


def index_ppt(ppt_path: Path, out_f, chunk_size=500, overlap=50) -> int:
    prs = Presentation(ppt_path)
    filename = ppt_path.name
    mtime = int(ppt_path.stat().st_mtime)
    added = 0

    for slide_no, slide in enumerate(prs.slides, start=1):
        txt = extract_slide_text(slide)
        if not txt:
            continue
        chunks = chunk_text(txt, chunk_size=chunk_size, overlap=overlap)
        if not chunks:
            continue
        for ci, ck in enumerate(chunks):
            rec = {
                "filename": filename,
                "slide": slide_no,
                "chunk_index": ci,
                "text": ck,
                "slide_text_len": len(txt),
                "ppt_mtime": mtime,
            }
            out_f.write(json.dumps(rec, ensure_ascii=False) + "\n")
            added += 1
    return added


def build_index(ppt_dir=PPT_DIR, index_path=INDEX_PATH, chunk_size=500, overlap=50, incremental=True):
    ppt_paths = sorted([*ppt_dir.glob("**/*.pptx"), *ppt_dir.glob("**/*.ppt")])
    if not ppt_paths:
        log(f"⚠️ PPT 파일이 없습니다: {ppt_dir.resolve()}")
        return

    old_mtime = {}
    if incremental and index_path.exists():
        with open(index_path, "r", encoding="utf-8") as f:
            for line in f:
                try:
                    j = json.loads(line)
                    k = j["filename"]
                    old_mtime[k] = max(old_mtime.get(k, 0), j.get("ppt_mtime", 0))
                except Exception:
                    pass

    tmp_path = index_path.with_suffix(".tmp.jsonl")
    copied = 0
    if index_path.exists() and incremental:
        keep = set()
        for p in ppt_paths:
            fn = p.name
            mtime = int(p.stat().st_mtime)
            if old_mtime.get(fn, 0) == mtime:
                keep.add(fn)
        with open(index_path, "r", encoding="utf-8") as src, open(tmp_path, "w", encoding="utf-8") as dst:
            for line in src:
                try:
                    j = json.loads(line)
                    if j["filename"] in keep:
                        dst.write(line)
                        copied += 1
                except Exception:
                    pass
    else:
        open(tmp_path, "w", encoding="utf-8").close()

    added = 0
    with open(tmp_path, "a", encoding="utf-8") as out:
        for p in ppt_paths:
            fn = p.name
            mtime = int(p.stat().st_mtime)
            if not incremental or old_mtime.get(fn, 0) != mtime:
                cnt = index_ppt(p, out, chunk_size=chunk_size, overlap=overlap)
                log(f"📄 {fn}: +{cnt} chunks")
                added += cnt

    os.replace(tmp_path, index_path)
    total = sum(1 for _ in open(index_path, "r", encoding="utf-8"))
    log(f"✅ 인덱싱 완료: 유지 {copied} / 추가 {added} → 총 라인수 {total}")


# -------------------------
# 썸네일 (LibreOffice -> PDF -> JPG)
# -------------------------
def ppt_pdf_path(ppt_path: Path) -> Path:
    return ppt_path.parent / (ppt_path.stem + ".pdf")

def ensure_pdf(ppt_path: Path) -> Path:
    pdf_path = ppt_pdf_path(ppt_path)
    need = (not pdf_path.exists()) or (pdf_path.stat().st_mtime < ppt_path.stat().st_mtime)
    if need:
        cmd = [
            "soffice", "--headless", "--convert-to", "pdf",
            "--outdir", str(ppt_path.parent), str(ppt_path)
        ]
        try:
            subprocess.run(cmd, check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        except FileNotFoundError:
            raise RuntimeError("LibreOffice(soffice)가 설치되어 있지 않거나 PATH에 없습니다.")
        except subprocess.CalledProcessError as e:
            raise RuntimeError(f"PDF 변환 실패: {e}")
    return pdf_path

def thumb_path_of(ppt_filename: str, slide_no: int) -> Path:
    base = THUMB_DIR / Path(ppt_filename).stem
    base.mkdir(parents=True, exist_ok=True)
    return base / f"slide_{slide_no}.jpg"

def ensure_thumb(ppt_path: Path, slide_no: int, dpi: int = 130) -> Path:
    out_path = thumb_path_of(ppt_path.name, slide_no)
    if out_path.exists() and out_path.stat().st_mtime >= ppt_path.stat().st_mtime:
        return out_path
    pdf_path = ensure_pdf(ppt_path)
    imgs = convert_from_path(
        str(pdf_path),
        dpi=dpi,
        first_page=slide_no,
        last_page=slide_no
    )
    if not imgs:
        raise RuntimeError("PDF 렌더링 결과가 비었습니다.")
    imgs[0].save(out_path, "JPEG", quality=80, optimize=True)
    return out_path


# -------------------------
# 검색 (AND + "구문" 지원)
# -------------------------
PHRASE_PAT = r'"([^"]+)"'

def tokenize(q: str) -> List[str]:
    phrases = re.findall(PHRASE_PAT, q)
    q_ = re.sub(PHRASE_PAT, " ", q)
    words = [w for w in re.split(r"\s+", q_.strip()) if w]
    return [*phrases, *words]

def match_and_score(text: str, terms: List[str]) -> Optional[float]:
    t = text.lower()
    score = 0.0
    for term in terms:
        tl = term.lower()
        if tl not in t:
            return None
        score += t.count(tl)
    length_penalty = len(text) / 1000.0
    return max(score - length_penalty, 0.0)

def highlight_preview(text: str, terms: List[str], maxlen=120) -> str:
    lower = text.lower()
    idx = None
    for term in terms:
        pos = lower.find(term.lower())
        if pos != -1:
            idx = pos if idx is None else min(idx, pos)
    if idx is None:
        idx = 0
    start = max(0, idx - 30)
    end = min(len(text), start + maxlen)
    snippet = text[start:end]
    for term in sorted(terms, key=len, reverse=True):
        if not term.strip():
            continue
        snippet = re.sub(re.escape(term), f"[{term}]", snippet, flags=re.IGNORECASE)
    if start > 0: snippet = "..." + snippet
    if end < len(text): snippet = snippet + "..."
    return snippet.replace("\n", " ")

def load_index(index_path=INDEX_PATH) -> List[Dict[str, Any]]:
    return safe_read_jsonl(index_path)

def search_rows(query: str, topk=20, index_path=INDEX_PATH) -> pd.DataFrame:
    terms = tokenize(query)
    rows = load_index(index_path=index_path)
    hits = []
    for r in rows:
        sc = match_and_score(r["text"], terms)
        if sc is None:
            continue
        hits.append({
            "score": round(sc, 3),
            "filename": r["filename"],
            "slide": r["slide"],
            "chunk_index": r["chunk_index"],
            "preview": highlight_preview(r["text"], terms),
        })
    hits.sort(key=lambda x: (-x["score"], x["filename"], x["slide"], x["chunk_index"]))
    return pd.DataFrame(hits[:topk])

def group_by_slide(df: pd.DataFrame) -> pd.DataFrame:
    if df is None or df.empty:
        return df
    grouped = (
        df.sort_values(["filename", "slide", "score"], ascending=[True, True, False])
          .groupby(["filename", "slide"], as_index=False)
          .first()[["score","filename","slide","preview"]]
          .sort_values(["score","filename","slide"], ascending=[False, True, True])
          .reset_index(drop=True)
    )
    return grouped


# -------------------------
# HTML 리포트 생성 (썸네일 그리드)
# -------------------------
def build_html_report(df_grouped: pd.DataFrame, dpi=130, thumb_width=260, title="검색 결과") -> Path:
    if df_grouped is None or df_grouped.empty:
        html = f"""
        <html><head><meta charset="utf-8"><title>{title}</title></head>
        <body style="font-family:Arial,Helvetica,sans-serif">
        <h2>{title}</h2>
        <div style='padding:8px;color:#666'>결과가 없습니다.</div>
        </body></html>"""
        HTML_REPORT.write_text(html, encoding="utf-8")
        return HTML_REPORT

    cards_html = []
    for _, r in df_grouped.iterrows():
        ppt_path = PPT_DIR / r["filename"]
        try:
            tp = ensure_thumb(ppt_path, int(r["slide"]), dpi=dpi)
            img_src = Path(os.path.relpath(tp, HTML_REPORT.parent)).as_posix()
        except Exception as e:
            log(f"[썸네일 실패] {ppt_path.name} slide {r['slide']}: {e}")
            img_src = None

        caption = f"{r['filename']} · slide {int(r['slide'])} · score {float(r['score']):.2f}"
        preview = str(r["preview"])

        if img_src:
            img_tag = f"<img src='{img_src}' style='width:{thumb_width}px;display:block;border-radius:12px;border:1px solid #ddd'/>"
        else:
            img_tag = f"<div style='width:{thumb_width}px;height:180px;background:#f5f5f5;border:1px solid #ddd;border-radius:12px;display:flex;align-items:center;justify-content:center;color:#999'>No thumbnail</div>"

        card = f"""
        <div class='card' style='width:{thumb_width}px;margin:10px'>
          {img_tag}
          <div style='font-size:12px;color:#333;margin-top:6px;font-weight:600'>{caption}</div>
          <div style='font-size:12px;color:#555;margin-top:4px;line-height:1.4'>{preview}</div>
        </div>
        """
        cards_html.append(card)

    html = f"""
    <html><head><meta charset="utf-8"><title>{title}</title></head>
    <body style="font-family:Arial,Helvetica,sans-serif">
    <h2>{title}</h2>
    <div style='display:flex;flex-wrap:wrap'>{''.join(cards_html)}</div>
    </body></html>
    """
    HTML_REPORT.write_text(html, encoding="utf-8")
    return HTML_REPORT


# -------------------------
# CLI
# -------------------------
def cmd_index(args):
    build_index(
        ppt_dir=PPT_DIR,
        index_path=INDEX_PATH,
        chunk_size=args.chunk_size,
        overlap=args.overlap,
        incremental=not args.full
    )

def cmd_search(args):
    if not INDEX_PATH.exists():
        log("⚠️ 인덱스가 없습니다. 먼저 index를 실행하세요.")
        sys.exit(1)
    df = search_rows(args.q, topk=args.topk, index_path=INDEX_PATH)
    slide_df = group_by_slide(df)
    # 콘솔 요약
    if slide_df is None or slide_df.empty:
        print("결과가 없습니다.")
    else:
        print(slide_df.to_string(index=False))

    # HTML 리포트 (썸네일 포함)
    title = f'검색 결과: "{args.q}" (Top {args.topk})'
    out = build_html_report(slide_df, dpi=args.dpi, thumb_width=args.thumb_width, title=title)
    print(f"\nHTML 보고서: {out.resolve()}")
    print("브라우저로 열면 썸네일 그리드가 표시됩니다.")

def build_parser():
    p = argparse.ArgumentParser(description="PPT 텍스트 검색(임베딩 없음) + 슬라이드 썸네일")
    sub = p.add_subparsers(dest="cmd", required=True)

    p_idx = sub.add_parser("index", help="PPT 인덱싱 (변경분만 기본)")
    p_idx.add_argument("--full", action="store_true", help="전체 재인덱싱")
    p_idx.add_argument("--chunk-size", type=int, default=500, help="청킹 크기")
    p_idx.add_argument("--overlap", type=int, default=50, help="청킹 중첩")
    p_idx.set_defaults(func=cmd_index)

    p_s = sub.add_parser("search", help="검색 + 썸네일 HTML 리포트 생성")
    p_s.add_argument("--q", required=True, help="쿼리 (공백 AND, \"문장\" 구문)")
    p_s.add_argument("--topk", type=int, default=20, help="상위 결과(청크) 수")
    p_s.add_argument("--dpi", type=int, default=130, help="썸네일 렌더링 DPI")
    p_s.add_argument("--thumb-width", type=int, default=260, help="HTML 카드 이미지 너비(px)")
    p_s.set_defaults(func=cmd_search)

    return p

def main():
    parser = build_parser()
    args = parser.parse_args()
    args.func(args)

if __name__ == "__main__":
    main()

