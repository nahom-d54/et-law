#!/usr/bin/env python3
"""
ocr-text.py
OCR the PDFs in the law corpus with Tesseract (Amharic + English).

Some Ethiopian gazettes are scanned images or use legacy non-Unicode fonts, so
`pypdf` returns little or garbled text. This walks `corpus/manifest.jsonl`,
renders the PDF pages, runs Tesseract, and writes `ocr.txt` next to each PDF.

It never overwrites `text.txt`; the OCR text is a separate artifact so you can
compare both. Metadata gets an `ocr` block and `corpus/ocr-manifest.jsonl`
records one line per OCR job.

Prerequisites:
    # Debian/Ubuntu (Colab)
    apt-get install -y tesseract-ocr tesseract-ocr-amh tesseract-ocr-eng
    pip install pypdfium2 pytesseract

Usage:
    python ocr-text.py --out corpus
    python ocr-text.py --out corpus --all --jobs 2
    python ocr-text.py --out corpus --list-pending
    python ocr-text.py --out corpus --max-minutes 300
    python ocr-text.py --out corpus --force --types law,treaty

Resumable: a document with a non-empty `ocr.txt` is skipped unless --force.
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import threading
import time
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from pathlib import Path

try:
    import pytesseract
except ImportError:  # pragma: no cover - checked in main()
    pytesseract = None

try:
    import pypdfium2 as pdfium
except ImportError:  # pragma: no cover - checked in main()
    pdfium = None


TEXT_LOCK = threading.Lock()


def normalize(text: str) -> str:
    text = text.replace("\x00", "").replace("\r\n", "\n").replace("\r", "\n")
    lines = [ln.rstrip() for ln in text.split("\n")]
    out = []
    blank = 0
    for line in lines:
        if line.strip():
            blank = 0
            out.append(line)
        else:
            blank += 1
            if blank <= 1:
                out.append("")
    return "\n".join(out).strip()


def read_jsonl(path: Path):
    with path.open("r", encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if line:
                yield json.loads(line)


def tesseract_langs() -> set[str]:
    exe = shutil.which("tesseract")
    if not exe:
        sys.exit(
            "tesseract is not installed. On Debian/Ubuntu:\n"
            "  apt-get install -y tesseract-ocr tesseract-ocr-amh tesseract-ocr-eng"
        )
    proc = subprocess.run(
        [exe, "--list-langs"], capture_output=True, text=True, check=False,
    )
    langs = set()
    for line in proc.stdout.splitlines():
        line = line.strip()
        if line and " " not in line and not line.startswith("List"):
            langs.add(line)
    return langs


def ocr_pdf(pdf_path: Path, lang: str, dpi: float, psm: int, page_limit: int = 0):
    doc = pdfium.PdfDocument(str(pdf_path))
    pages = len(doc)
    if page_limit:
        pages = min(pages, page_limit)
    parts = []
    try:
        for index in range(pages):
            page = doc[index]
            try:
                bitmap = page.render(scale=max(dpi, 72) / 72.0)
                try:
                    image = bitmap.to_pil().convert("L")
                    try:
                        text = pytesseract.image_to_string(
                            image,
                            lang=lang,
                            config=f"--oem 1 --psm {psm}",
                        )
                    finally:
                        image.close()
                finally:
                    bitmap.close()
            finally:
                page.close()
            parts.append(text)
    finally:
        doc.close()
    return normalize("\n\n".join(parts)), pages


def already_done(path: Path) -> bool:
    return path.exists()


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--out", default="corpus", help="corpus directory")
    parser.add_argument("--lang", default="amh+eng", help="Tesseract languages")
    parser.add_argument("--dpi", type=float, default=300, help="render DPI")
    parser.add_argument("--psm", type=int, default=3, help="Tesseract page mode")
    parser.add_argument("--jobs", type=int, default=1, help="parallel documents")
    parser.add_argument("--types", default="", help="comma separated subset")
    parser.add_argument("--limit", type=int, default=0, help="max documents")
    parser.add_argument("--max-minutes", type=float, default=0, help="time budget")
    parser.add_argument("--min-chars", type=int, default=200,
                        help="OCR when text.txt has fewer characters")
    parser.add_argument("--all", action="store_true",
                        help="OCR every PDF without ocr.txt, not only empty/short text")
    parser.add_argument("--force", action="store_true", help="redo existing ocr.txt")
    parser.add_argument("--page-limit", type=int, default=0,
                        help="only OCR the first N pages of each PDF")
    parser.add_argument("--list-pending", action="store_true",
                        help="print how many PDFs still need OCR")
    parser.add_argument("--promote", action="store_true",
                        help="also replace empty/garbled text.txt with OCR text")
    args = parser.parse_args()

    if pytesseract is None or pdfium is None:
        sys.exit("OCR dependencies are missing: pip install pypdfium2 pytesseract")

    if args.jobs > 1:
        # Avoid Tesseract's OpenMP threads competing with the worker pool.
        os.environ.setdefault("OMP_THREAD_LIMIT", "1")

    out_dir = Path(args.out).resolve()
    manifest = out_dir / "manifest.jsonl"
    if not manifest.exists():
        sys.exit(f"manifest not found: {manifest} (run download-laws.mjs first)")

    installed = tesseract_langs()
    wanted = [part for part in args.lang.split("+") if part]
    missing = [part for part in wanted if part not in installed]
    if missing:
        print(f"Missing Tesseract language data: {', '.join(missing)}")
        print("Install (Debian/Ubuntu):")
        print("  apt-get install -y " + " ".join(f"tesseract-ocr-{m}" for m in missing))
        print("Installed: " + (", ".join(sorted(installed)) or "none"))
        sys.exit(1)

    types = {t.strip() for t in args.types.split(",") if t.strip()}
    docs = [
        d for d in read_jsonl(manifest)
        if d.get("pdf") and (not types or d.get("type") in types)
    ]

    pending = []
    for doc in docs:
        ocr_path = out_dir / doc["dir"] / "ocr.txt"
        if args.force:
            pending.append(doc)
            continue
        if already_done(ocr_path):
            continue
        if args.all:
            pending.append(doc)
            continue
        text_path = out_dir / doc["text"]
        chars = 0
        if text_path.exists():
            chars = len(text_path.read_text(encoding="utf-8", errors="ignore"))
        if chars < args.min_chars:
            pending.append(doc)

    if args.limit:
        pending = pending[: args.limit]

    if args.list_pending:
        print(f"{len(pending)} of {len(docs)} documents need OCR")
        for doc in pending[:20]:
            print(f"  {doc['type']}/{doc['id']}  {doc.get('title_en') or doc.get('title_am') or ''}")
        if len(pending) > 20:
            print(f"  ... and {len(pending) - 20} more")
        return

    if not pending:
        print("Nothing to OCR: every selected document already has ocr.txt.")
        return

    print(
        f"OCR {len(pending)} of {len(docs)} documents "
        f"(lang={args.lang}, dpi={args.dpi}, jobs={args.jobs})"
    )

    ocr_manifest = out_dir / "ocr-manifest.jsonl"
    started = time.time()
    deadline = started + args.max_minutes * 60 if args.max_minutes > 0 else None
    counters = {"ok": 0, "empty": 0, "error": 0, "pages": 0, "chars": 0}
    results: list[dict] = []

    def process(doc: dict) -> dict:
        doc_started = time.time()
        pdf_rels = doc.get("pdf_parts") or [doc["pdf"]]
        pdf_paths = [out_dir / rel for rel in pdf_rels]
        ocr_rel = f"{doc['dir']}/ocr.txt"
        ocr_path = out_dir / ocr_rel
        meta_path = out_dir / doc["dir"] / "metadata.json"
        info = {
            "id": doc["id"],
            "type": doc["type"],
            "name_en": doc.get("title_en"),
            "name_am": doc.get("title_am"),
            "document_number": doc.get("document_number"),
            "path": doc.get("path"),
            "url": doc.get("url"),
            "pdf": doc["pdf"],
            "ocr": ocr_rel,
            "lang": args.lang,
            "dpi": args.dpi,
            "at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        }

        missing = [rel for rel, path in zip(pdf_rels, pdf_paths) if not path.exists()]
        if missing:
            info.update(status="missing-pdf", chars=0, pages=0,
                        error=f"missing: {', '.join(missing)}",
                        seconds=round(time.time() - doc_started, 1))
            return info

        try:
            texts = []
            pages = 0
            for path in pdf_paths:
                part_text, part_pages = ocr_pdf(
                    path, args.lang, args.dpi, args.psm, args.page_limit,
                )
                texts.append(part_text)
                pages += part_pages
            text = normalize("\n\n".join(texts))
        except Exception as exc:  # noqa: BLE001
            info.update(status="error", chars=0, pages=0, error=str(exc),
                        seconds=round(time.time() - doc_started, 1))
            return info

        ocr_path.parent.mkdir(parents=True, exist_ok=True)
        ocr_path.write_text(text + ("\n" if text else ""), encoding="utf-8")

        if args.promote and text:
            text_path = out_dir / doc["text"]
            current = ""
            if text_path.exists():
                current = text_path.read_text(encoding="utf-8", errors="ignore")
            if len(current) < args.min_chars:
                text_path.parent.mkdir(parents=True, exist_ok=True)
                text_path.write_text(text + "\n", encoding="utf-8")

        ocr_stats = {
            "file": ocr_rel,
            "chars": len(text),
            "pages": pages,
            "language": args.lang,
            "dpi": args.dpi,
            "engine": "tesseract",
            "status": "ok" if text else "empty",
            "extracted_at": info["at"],
        }
        try:
            meta = json.loads(meta_path.read_text(encoding="utf-8"))
            meta["ocr"] = ocr_stats
            meta_path.write_text(
                json.dumps(meta, ensure_ascii=False, indent=2) + "\n",
                encoding="utf-8",
            )
        except Exception as exc:  # noqa: BLE001
            ocr_stats["metadata_error"] = str(exc)

        info.update(
            status=ocr_stats["status"],
            chars=len(text),
            pages=pages,
            seconds=round(time.time() - doc_started, 1),
        )
        return info

    def record(info: dict) -> None:
        results.append(info)
        status = info.get("status")
        if status in counters:
            counters[status] += 1
        counters["pages"] += int(info.get("pages") or 0)
        counters["chars"] += int(info.get("chars") or 0)
        with TEXT_LOCK:
            with ocr_manifest.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(info, ensure_ascii=False) + "\n")
        label = info.get("name_en") or info.get("name_am") or ""
        print(
            f"[{len(results)}/{len(pending)}] {info['type']}/{info['id']} "
            f"{status} {info.get('chars', 0)} chars "
            f"{info.get('seconds', 0)}s {label}".strip()
        )

    def timed_out() -> bool:
        return deadline is not None and time.time() >= deadline

    with ThreadPoolExecutor(max_workers=max(1, args.jobs)) as pool:
        iterator = iter(pending)
        futures: dict = {}
        exhausted = False

        def fill() -> None:
            nonlocal exhausted
            while not exhausted and not timed_out() and len(futures) < max(1, args.jobs):
                try:
                    doc = next(iterator)
                except StopIteration:
                    exhausted = True
                    break
                futures[pool.submit(process, doc)] = doc

        fill()
        while futures:
            done, _ = wait(futures, return_when=FIRST_COMPLETED)
            for future in done:
                doc = futures.pop(future)
                try:
                    info = future.result()
                except Exception as exc:  # noqa: BLE001
                    info = {
                        "id": doc["id"],
                        "type": doc["type"],
                        "name_en": doc.get("title_en"),
                        "name_am": doc.get("title_am"),
                        "status": "error",
                        "chars": 0,
                        "pages": 0,
                        "error": str(exc),
                    }
                record(info)
            fill()

    # Deduplicate the OCR manifest by document id, keeping the newest entry.
    if results:
        unique: dict[tuple, dict] = {}
        for line in read_jsonl(ocr_manifest):
            unique[(line.get("type"), line.get("id"))] = line
        with ocr_manifest.open("w", encoding="utf-8") as fh:
            for info in unique.values():
                fh.write(json.dumps(info, ensure_ascii=False) + "\n")

    elapsed = time.time() - started
    remaining = len(pending) - len(results)
    print(
        f"\nDone in {elapsed / 60:.1f} min: "
        f"{counters['ok']} ok, {counters['empty']} empty, {counters['error']} errors, "
        f"{counters['pages']} pages, {counters['chars']} chars"
    )
    if remaining > 0:
        print(
            f"{remaining} documents were not started (time budget). "
            "Run the same command again to resume."
        )


if __name__ == "__main__":
    main()
