#!/usr/bin/env python3
"""
extract-text.py
Extract full text from every PDF in the corpus produced by download-laws.mjs.

For each document directory this writes `text.txt` and updates `metadata.json`
with extraction stats. Optionally emits one combined JSONL file for RAG.

Usage:
    pip install pypdf
    python extract-text.py
    python extract-text.py --force
    python extract-text.py --combined corpus/text.jsonl
    python extract-text.py --types law,treaty --limit 50
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
from pathlib import Path

try:
    from pypdf import PdfReader
except ImportError:  # pragma: no cover
    sys.exit("pypdf is required: pip install pypdf")


def read_jsonl(path: Path):
    with path.open("r", encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if line:
                yield json.loads(line)


def normalize(text: str) -> str:
    # Keep paragraph structure, drop control chars and excessive blank lines.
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


def extract_pdf(pdf_path: Path) -> tuple[str, int]:
    reader = PdfReader(str(pdf_path))
    if reader.is_encrypted:
        try:
            reader.decrypt("")
        except Exception:
            pass
    pages = []
    for page in reader.pages:
        try:
            pages.append(page.extract_text() or "")
        except Exception:
            pages.append("")
    return normalize("\n".join(pages)), len(reader.pages)


def extract_pdfs(pdf_paths: list[Path]) -> tuple[str, int]:
    texts = []
    total_pages = 0
    for path in pdf_paths:
        text, pages = extract_pdf(path)
        texts.append(text)
        total_pages += pages
    return normalize("\n\n".join(texts)), total_pages


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--out", default="corpus", help="corpus directory")
    parser.add_argument("--force", action="store_true", help="re-extract existing text")
    parser.add_argument("--types", default="", help="comma separated subset")
    parser.add_argument("--limit", type=int, default=0, help="stop after N documents")
    parser.add_argument(
        "--combined",
        default="",
        help="write one JSONL file with id/metadata/text for RAG",
    )
    args = parser.parse_args()

    out_dir = Path(args.out).resolve()
    manifest = out_dir / "manifest.jsonl"
    if not manifest.exists():
        sys.exit(f"manifest not found: {manifest} (run download-laws.mjs first)")

    types = {t.strip() for t in args.types.split(",") if t.strip()}
    docs = [
        d for d in read_jsonl(manifest)
        if d.get("pdf") and (not types or d.get("type") in types)
    ]
    if args.limit:
        docs = docs[: args.limit]

    print(f"Extracting text from {len(docs)} PDFs in {out_dir}")
    combined = (
        open(args.combined, "w", encoding="utf-8") if args.combined else None
    )

    ok = skipped = empty = failed = 0
    started = time.time()

    try:
        for idx, doc in enumerate(docs, 1):
            pdf_rels = doc.get("pdf_parts") or [doc["pdf"]]
            pdf_paths = [out_dir / rel for rel in pdf_rels]
            text_path = out_dir / doc["text"]
            meta_path = out_dir / doc["dir"] / "metadata.json"
            label = f"[{idx}/{len(docs)}] {doc['type']}/{doc['id']}"

            missing = [rel for rel, path in zip(pdf_rels, pdf_paths) if not path.exists()]
            if missing:
                print(f"{label} MISSING {', '.join(missing)}")
                failed += 1
                continue

            if text_path.exists() and not args.force:
                text = text_path.read_text(encoding="utf-8")
                if not args.combined:
                    skipped += 1
                    print(f"{label} skip")
                    continue
            else:
                try:
                    text, pages = extract_pdfs(pdf_paths)
                except Exception as exc:  # noqa: BLE001
                    print(f"{label} ERROR {exc}")
                    failed += 1
                    continue

                text_path.parent.mkdir(parents=True, exist_ok=True)
                text_path.write_text(text + ("\n" if text else ""), encoding="utf-8")

                stats = {
                    "text_file": doc["text"],
                    "text_chars": len(text),
                    "text_pages": pages,
                    "text_extraction": "ok" if text else "empty",
                }
                try:
                    meta = json.loads(meta_path.read_text(encoding="utf-8"))
                    meta.update(stats)
                    meta_path.write_text(
                        json.dumps(meta, ensure_ascii=False, indent=2) + "\n",
                        encoding="utf-8",
                    )
                except Exception as exc:  # noqa: BLE001
                    print(f"{label} metadata update failed: {exc}")

                if not text:
                    empty += 1
                else:
                    ok += 1
                print(f"{label} {stats['text_extraction']} {len(text)} chars")

            if combined is not None and text:
                combined.write(json.dumps({
                    "id": doc["id"],
                    "type": doc["type"],
                    "law_type": doc.get("law_type"),
                    "title_en": doc.get("title_en"),
                    "title_am": doc.get("title_am"),
                    "document_number": doc.get("document_number"),
                    "date": doc.get("date"),
                    "status": doc.get("status"),
                    "source": doc.get("url"),
                    "pdf": doc.get("pdf"),
                    "chars": len(text),
                    "text": text,
                }, ensure_ascii=False) + "\n")
    finally:
        if combined is not None:
            combined.close()

    print(
        f"\nDone in {time.time() - started:.1f}s: "
        f"{ok} extracted, {skipped} skipped, {empty} empty/scanned, {failed} failed"
    )


if __name__ == "__main__":
    main()
