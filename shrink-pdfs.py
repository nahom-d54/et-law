#!/usr/bin/env python3
"""
shrink-pdfs.py
Make every PDF in the corpus smaller than a size limit so it can be committed
to GitHub (which rejects files over 100 MiB).

For each `source.pdf` larger than `--limit-mb` (default 95 MiB):

  1. Re-save it with pypdf (compressed content streams, deduplicated objects).
  2. If still too big and Ghostscript is installed, re-distill it with
     `/printer`, `/ebook` or `/screen` presets (downsampling images).
  3. If it still exceeds the limit, split it into page-range parts:
       source.pdf          (part 1)
       source.part2.pdf    (part 2)
       source.part3.pdf    ...
     Each part is guaranteed to be under the limit.

`metadata.json` and `manifest.jsonl` are updated so `extract-text.py`,
`ocr-text.py` and the RAG loader know about the new size or the split parts.
A summary is written to `corpus/shrink-report.json`.

Usage:
    python shrink-pdfs.py --out corpus
    python shrink-pdfs.py --out corpus --limit-mb 90
    python shrink-pdfs.py --out corpus --list
    python shrink-pdfs.py --out corpus --force
"""

from __future__ import annotations

import argparse
import hashlib
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

try:
    from pypdf import PdfReader, PdfWriter
except ImportError:  # pragma: no cover
    sys.exit("pypdf is required: pip install pypdf")


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def is_pdf(path: Path) -> bool:
    try:
        with path.open("rb") as fh:
            return b"%PDF-" in fh.read(1024)
    except OSError:
        return False


def readable(path: Path) -> PdfReader:
    reader = PdfReader(str(path))
    if reader.is_encrypted:
        try:
            reader.decrypt("")
        except Exception:
            pass
    return reader


def compress_with_pypdf(src: Path, dst: Path) -> None:
    reader = readable(src)
    writer = PdfWriter()
    for page in reader.pages:
        writer.add_page(page)
    try:
        if reader.metadata:
            writer.add_metadata({str(k): str(v) for k, v in reader.metadata.items() if v is not None})
    except Exception:
        pass
    for page in writer.pages:
        try:
            page.compress_content_streams()
        except Exception:
            pass
    if hasattr(writer, "compress_identical_objects"):
        try:
            writer.compress_identical_objects(remove_identicals=True, remove_orphans=True)
        except Exception:
            pass
    with dst.open("wb") as fh:
        writer.write(fh)
    try:
        writer.close()
    except Exception:
        pass
    if not dst.exists() or dst.stat().st_size < 1024 or not is_pdf(dst):
        raise RuntimeError("pypdf produced an invalid PDF")


def find_ghostscript() -> str | None:
    for name in ("gs", "gswin64c", "gswin32c"):
        found = shutil.which(name)
        if found:
            return found
    return None


def compress_with_gs(gs: str, src: Path, dst: Path, preset: str) -> None:
    cmd = [
        gs,
        "-q",
        "-dNOPAUSE",
        "-dBATCH",
        "-dSAFER",
        "-sDEVICE=pdfwrite",
        "-dCompatibilityLevel=1.5",
        f"-dPDFSETTINGS={preset}",
        "-dDetectDuplicateImages=true",
        "-dCompressFonts=true",
        f"-sOutputFile={dst}",
        str(src),
    ]
    proc = subprocess.run(
        cmd, capture_output=True, text=True, timeout=1800, check=False,
    )
    if proc.returncode != 0 or not dst.exists() or dst.stat().st_size < 1024 or not is_pdf(dst):
        tail = (proc.stderr or "")[-300:]
        raise RuntimeError(f"ghostscript failed ({preset}): {tail}")


def split_pdf_pages(base: Path, limit: int) -> list[tuple[list[int], bytes]] | None:
    """Return [(page_indices, pdf_bytes), ...] where each page index appears once."""
    reader = readable(base)
    total = len(reader.pages)
    if total == 0:
        return None

    cache: dict[tuple[int, int], bytes] = {}

    def build(start: int, end: int) -> bytes:
        key = (start, end)
        if key in cache:
            return cache[key]
        writer = PdfWriter()
        for index in range(start, end):
            writer.add_page(reader.pages[index])
        buf = io.BytesIO()
        writer.write(buf)
        try:
            writer.close()
        except Exception:
            pass
        data = buf.getvalue()
        cache[key] = data
        return data

    def rec(start: int, end: int) -> list[tuple[list[int], bytes]] | None:
        data = build(start, end)
        if len(data) <= limit:
            return [(list(range(start, end)), data)]
        if end - start <= 1:
            # A single page is bigger than the limit; cannot split further.
            return None
        mid = start + (end - start) // 2
        left = rec(start, mid)
        if left is None:
            return None
        right = rec(mid, end)
        if right is None:
            return None
        return left + right

    return rec(0, total)


def read_jsonl(path: Path) -> list[dict]:
    if not path.exists():
        return []
    out = []
    with path.open("r", encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if line:
                out.append(json.loads(line))
    return out


def write_jsonl(path: Path, rows: list[dict]) -> None:
    tmp = path.with_suffix(path.suffix + ".tmp")
    with tmp.open("w", encoding="utf-8") as fh:
        for row in rows:
            fh.write(json.dumps(row, ensure_ascii=False) + "\n")
    os.replace(tmp, path)


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--out", default="corpus", help="corpus directory")
    parser.add_argument("--limit-mb", type=float, default=95.0,
                        help="target maximum PDF size in MiB (default 95)")
    parser.add_argument("--types", default="", help="comma separated subset")
    parser.add_argument("--limit", type=int, default=0,
                        help="process at most N oversized documents")
    parser.add_argument("--force", action="store_true",
                        help="process files that were already handled")
    parser.add_argument("--list", action="store_true",
                        help="list oversized PDFs and exit")
    parser.add_argument("--no-ghostscript", action="store_true",
                        help="skip Ghostscript compression")
    args = parser.parse_args()

    out_dir = Path(args.out).resolve()
    manifest_path = out_dir / "manifest.jsonl"
    if not manifest_path.exists():
        sys.exit(f"manifest not found: {manifest_path} (run download-laws.mjs first)")

    limit = max(1024, int(args.limit_mb * 1024 * 1024))
    types = {t.strip() for t in args.types.split(",") if t.strip()}
    rows = read_jsonl(manifest_path)
    row_by_id = {(r.get("type"), r.get("id")): r for r in rows}

    gs = None if args.no_ghostscript else find_ghostscript()
    print(f"Size limit: {args.limit_mb} MiB ({limit} bytes); "
          f"Ghostscript: {gs or 'not found (pypdf + split only)'}")

    targets = []
    for row in rows:
        if types and row.get("type") not in types:
            continue
        pdf_rel = row.get("pdf")
        if not pdf_rel:
            continue
        pdf_path = out_dir / pdf_rel
        if not pdf_path.exists() or not pdf_path.is_file():
            continue
        if pdf_path.stat().st_size > limit:
            targets.append((row, pdf_path))

    if args.list:
        print(f"{len(targets)} PDFs over the limit:")
        for row, path in targets:
            print(f"  {row['type']}/{row['id']}  {path.stat().st_size / 1048576:.1f} MiB  {path.relative_to(out_dir)}")
        return

    if not targets:
        print("No oversized PDFs found.")
        return

    if args.limit:
        targets = targets[: args.limit]

    print(f"Processing {len(targets)} oversized PDF(s)...")
    report = []
    ok_count = 0
    failed_count = 0
    total_saved = 0

    for index, (row, pdf_path) in enumerate(targets, 1):
        key = (row.get("type"), row.get("id"))
        meta_path = out_dir / row["dir"] / "metadata.json"
        try:
            meta = json.loads(meta_path.read_text(encoding="utf-8"))
        except Exception:
            meta = {}
        label = f"[{index}/{len(targets)}] {row.get('type')}/{row.get('id')}"
        original_bytes = pdf_path.stat().st_size
        print(f"{label} {original_bytes / 1048576:.1f} MiB")

        if not args.force and meta.get("attachment", {}).get("shrink"):
            print(f"  already processed ({meta['attachment']['shrink'].get('method')}), skipping")
            continue

        work = Path(tempfile.mkdtemp(prefix="shrink-", dir=str(pdf_path.parent)))
        try:
            candidates: list[tuple[str, Path]] = []

            # 1) pypdf re-save.
            pypdf_out = work / "pypdf.pdf"
            try:
                compress_with_pypdf(pdf_path, pypdf_out)
                candidates.append(("pypdf", pypdf_out))
                print(f"  pypdf     -> {pypdf_out.stat().st_size / 1048576:.1f} MiB")
            except Exception as exc:  # noqa: BLE001
                print(f"  pypdf failed: {exc}")

            # 2) Ghostscript presets, highest quality first.
            if gs:
                for preset in ("/printer", "/ebook", "/screen"):
                    gs_out = work / f"gs-{preset.strip('/')}.pdf"
                    try:
                        compress_with_gs(gs, pdf_path, gs_out, preset)
                        candidates.append((f"ghostscript:{preset}", gs_out))
                        size = gs_out.stat().st_size
                        print(f"  gs {preset:<8} -> {size / 1048576:.1f} MiB")
                        if size <= limit:
                            break
                    except Exception as exc:  # noqa: BLE001
                        print(f"  gs {preset} failed: {exc}")

            under = [(name, path) for name, path in candidates if path.stat().st_size <= limit]

            if under:
                # Pick the smallest candidate that fits (usually the strongest preset).
                name, chosen = min(under, key=lambda item: item[1].stat().st_size)
                data = chosen.read_bytes()
                tmp_final = pdf_path.with_name(pdf_path.name + ".new")
                tmp_final.write_bytes(data)
                os.replace(tmp_final, pdf_path)

                new_bytes = len(data)
                new_sha = sha256_bytes(data)
                shrink_info = {
                    "method": name,
                    "original_bytes": original_bytes,
                    "bytes": new_bytes,
                    "saved_bytes": original_bytes - new_bytes,
                    "limit_bytes": limit,
                    "parts": 1,
                    "processed_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                }
                att = meta.setdefault("attachment", {})
                att["file"] = row["pdf"]
                att["bytes"] = new_bytes
                att["sha256"] = new_sha
                att["shrink"] = shrink_info
                att.pop("parts", None)
                meta_path.write_text(json.dumps(meta, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

                r = row_by_id[key]
                r["bytes"] = new_bytes
                r["sha256"] = new_sha
                r.pop("pdf_parts", None)

                report.append({
                    "id": key[1], "type": key[0], "title_en": row.get("title_en"),
                    "result": "shrunk", "method": name,
                    "original_bytes": original_bytes, "bytes": new_bytes,
                    "parts": 1, "files": [row["pdf"]],
                })
                ok_count += 1
                total_saved += max(0, original_bytes - new_bytes)
                print(f"  OK shrunk with {name} to {new_bytes / 1048576:.1f} MiB")
                continue

            # 3) Split the smallest candidate into page-range parts under the limit.
            if candidates:
                base_name, base_path = min(candidates, key=lambda item: item[1].stat().st_size)
            else:
                base_name, base_path = "original", pdf_path

            parts = split_pdf_pages(base_path, limit)
            if parts is None:
                print("  cannot shrink or split under the limit (a single page is too large); leaving unchanged")
                report.append({
                    "id": key[1], "type": key[0], "title_en": row.get("title_en"),
                    "result": "failed", "method": base_name,
                    "original_bytes": original_bytes, "bytes": original_bytes,
                    "parts": 0, "files": [],
                })
                failed_count += 1
                continue

            if len(parts) == 1:
                # Rebuilding the PDF happened to bring it under the limit.
                data = parts[0][1]
                tmp_final = pdf_path.with_name(pdf_path.name + ".new")
                tmp_final.write_bytes(data)
                os.replace(tmp_final, pdf_path)
                for old in pdf_path.parent.glob("source.part*.pdf"):
                    old.unlink()
                method = f"{base_name}:rewrite"
                shrink_info = {
                    "method": method,
                    "original_bytes": original_bytes,
                    "bytes": len(data),
                    "saved_bytes": original_bytes - len(data),
                    "limit_bytes": limit,
                    "parts": 1,
                    "processed_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                }
                att = meta.setdefault("attachment", {})
                att["file"] = row["pdf"]
                att["bytes"] = len(data)
                att["sha256"] = sha256_bytes(data)
                att["shrink"] = shrink_info
                att.pop("parts", None)
                meta_path.write_text(json.dumps(meta, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

                r = row_by_id[key]
                r["bytes"] = len(data)
                r["sha256"] = att["sha256"]
                r.pop("pdf_parts", None)
                report.append({
                    "id": key[1], "type": key[0], "title_en": row.get("title_en"),
                    "result": "shrunk", "method": method,
                    "original_bytes": original_bytes, "bytes": len(data),
                    "parts": 1, "files": [row["pdf"]],
                })
                ok_count += 1
                total_saved += max(0, original_bytes - len(data))
                print(f"  OK rewrote PDF to {len(data) / 1048576:.1f} MiB")
                continue

            # Write all parts to temp files first, then move them into place.
            written = []
            for part_no, (page_indices, data) in enumerate(parts, 1):
                filename = "source.pdf" if part_no == 1 else f"source.part{part_no}.pdf"
                dst = work / filename
                dst.write_bytes(data)
                written.append((filename, dst, data, page_indices))

            # Remove old extra parts from any previous split.
            for old in pdf_path.parent.glob("source.part*.pdf"):
                old.unlink()

            part_records = []
            for filename, dst, data, page_indices in written:
                final_path = pdf_path.parent / filename
                os.replace(dst, final_path)
                rel = f"{row['dir']}/{filename}"
                part_records.append({
                    "file": rel,
                    "bytes": len(data),
                    "sha256": sha256_bytes(data),
                    "pages": len(page_indices),
                })

            total_new = sum(p["bytes"] for p in part_records)
            first = part_records[0]
            shrink_info = {
                "method": "split",
                "base_method": base_name,
                "original_bytes": original_bytes,
                "bytes": total_new,
                "saved_bytes": original_bytes - total_new,
                "limit_bytes": limit,
                "parts": len(part_records),
                "processed_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            }
            att = meta.setdefault("attachment", {})
            att["file"] = first["file"]
            att["bytes"] = first["bytes"]
            att["sha256"] = first["sha256"]
            att["parts"] = part_records
            att["shrink"] = shrink_info
            meta_path.write_text(json.dumps(meta, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

            r = row_by_id[key]
            r["pdf"] = first["file"]
            r["pdf_parts"] = [p["file"] for p in part_records]
            r["bytes"] = first["bytes"]
            r["sha256"] = first["sha256"]

            report.append({
                "id": key[1], "type": key[0], "title_en": row.get("title_en"),
                "result": "split", "method": base_name,
                "original_bytes": original_bytes, "bytes": total_new,
                "parts": len(part_records), "files": [p["file"] for p in part_records],
            })
            ok_count += 1
            total_saved += max(0, original_bytes - total_new)
            sizes = ", ".join(
                f"{p['bytes'] / 1048576:.1f} MiB" for p in part_records
            )
            print(f"  OK split into {len(part_records)} parts ({sizes})")
        except Exception as exc:  # noqa: BLE001
            failed_count += 1
            print(f"  ERROR: {exc}")
            report.append({
                "id": key[1], "type": key[0], "title_en": row.get("title_en"),
                "result": "error", "error": str(exc),
                "original_bytes": original_bytes, "bytes": original_bytes,
            })
        finally:
            shutil.rmtree(work, ignore_errors=True)

    write_jsonl(manifest_path, rows)
    with (out_dir / "shrink-report.json").open("w", encoding="utf-8") as fh:
        json.dump({
            "limit_mb": args.limit_mb,
            "generated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            "ghostscript": gs,
            "processed": len(report),
            "succeeded": ok_count,
            "failed": failed_count,
            "saved_bytes": total_saved,
            "items": report,
        }, fh, ensure_ascii=False, indent=2)
        fh.write("\n")

    print(
        f"\nDone: {ok_count} fixed, {failed_count} failed, "
        f"{total_saved / 1048576:.1f} MiB saved. "
        f"Report: {out_dir / 'shrink-report.json'}"
    )


if __name__ == "__main__":
    main()
