# Ethiopian Law Corpus Downloader

Downloads every law, directive and treaty referenced in `source.json` from
<https://justice.gov.et> and stores it as a structured corpus for RAG.

No npm dependencies — Node 18+ only.

## Quick start

```bash
# 1. download everything (resumable)
node download-laws.mjs

# 2. extract full text from the PDFs (optional but recommended for RAG)
pip install pypdf
python extract-text.py --combined corpus/text.jsonl

# 3. OCR scanned / legacy-font PDFs (needs Tesseract; or use ocr-colab.ipynb)
apt-get install -y tesseract-ocr tesseract-ocr-amh tesseract-ocr-eng
pip install pypdfium2 pytesseract
python ocr-text.py --out corpus
```

Output lands in `./corpus`.

## Run from GitHub (one click)

The workflow `.github/workflows/download-laws.yml` adds a **Run workflow**
button under **Actions → Download law corpus**.

Before the first click, commit and push `source.json`, the two scripts and the
workflow (the corpus is committed by the workflow itself):

```bash
git add source.json download-laws.mjs extract-text.py shrink-pdfs.py ocr-text.py \
        ocr-colab.ipynb requirements.txt README.md .gitignore \
        .github/workflows/download-laws.yml
git commit -m "Add law corpus downloader"
git push
```

Then open **Actions → Download law corpus → Run workflow** and choose:

| Input | Default | Meaning |
| --- | --- | --- |
| `types` | `law,directives,treaty` | Catalog types to download |
| `limit` | `0` | Max documents (`0` = all) |
| `concurrency` | `5` | Parallel downloads |
| `force` | `false` | Re-download existing files |
| `extract_text` | `true` | Run `extract-text.py` after downloading |
| `shrink_pdfs` | `true` | Shrink/split PDFs over 95 MB before committing |
| `publish` | `commit` | `commit` pushes the corpus to the branch (in batches); `artifact` keeps it as a downloadable workflow artifact |
| `batch_mb` | `250` | Max size in MB of each corpus commit/push batch (commit mode) |

In `commit` mode the job commits `corpus/` as `github-actions[bot]` and pushes
to the branch the workflow was started from. Corpus files are committed and
pushed in size-bounded batches (default 250 MB, set by `batch_mb`) so no single
push hits GitHub's ~2 GB limit; each push is retried up to 4 times with
backoff. The job is resumable: documents already committed are skipped on later
runs, and those skips are recorded in `corpus/skipped.json`.

### Repository size warning

GitHub rejects files over 100 MB. When `shrink_pdfs` is enabled the workflow
runs `shrink-pdfs.py` first: PDFs over 95 MB are re-compressed with pypdf,
then Ghostscript if installed, and split into `source.pdf`, `source.part2.pdf`,
... if they still don't fit. Only files that still exceed 95 MB (e.g. a single
page larger than the limit) are skipped and recorded in
`corpus/large-files.json`; the Colab notebook downloads those from the source
site. The full corpus is several GB of PDFs (check `du -sh corpus`). Batching
keeps each push small, but the repository itself will still grow to the full
corpus size. If that is too much:

- set `publish: artifact` (download `law-corpus` from the run page), or
- run one type at a time, e.g. `types: law` then `types: directives,treaty`, or
- lower `batch_mb` (e.g. `100`) if pushes still fail.

## What gets created

```
corpus/
  manifest.jsonl       one JSON object per document — the RAG index
  manifest.csv         same index, spreadsheet friendly
  failures.jsonl       documents whose PDF could not be fetched
  skipped.json         names + URLs of documents skipped in the last run
  large-files.json     PDFs >95 MB skipped from git by the workflow (with pdf_url)
  taxonomies.json      taxonomy id → name maps (law type, sector, region)
  ocr-manifest.jsonl   one line per OCR job (chars, pages, language, status)
  README.md            auto-generated summary
  <type>/<year>/<id>-<slug>/
    source.pdf         original PDF from justice.gov.et (or part 1 if split)
    source.partN.pdf   extra page-range parts only when a PDF had to be split
    metadata.json      titles (en/am), proclamation number, dates, status,
                       taxonomies, canonical URLs, sha256, shrink info, provenance
    content.txt        page summary text from the site (when present)
    text.txt           full PDF text (created by extract-text.py)
    ocr.txt            Tesseract OCR text (created by ocr-text.py)
```

`skipped.json` contains `id`, `type`, `name_en`, `name_am`, `document_number`,
`date`, `status`, the catalog `path`, absolute `url`, `dir` and a `reason` of
`already-downloaded`, `no-pdf` or `error`.

## Shrinking large PDFs (`shrink-pdfs.py`)

GitHub rejects files over 100 MiB. `shrink-pdfs.py` makes oversized PDFs fit:

```bash
python shrink-pdfs.py --out corpus                 # default limit 95 MiB
python shrink-pdfs.py --out corpus --limit-mb 90
python shrink-pdfs.py --out corpus --list          # show oversized PDFs only
python shrink-pdfs.py --out corpus --force         # reprocess handled files
```

For each PDF over the limit it tries, in order:

1. **pypdf** — re-save with compressed content streams and deduplicated objects.
2. **Ghostscript** (if `gs` is on PATH) — re-distill with `/printer`, `/ebook`,
   then `/screen` presets (downsamples scanned images).
3. **Split** — divide the pages into parts that each fit under the limit:
   `source.pdf`, `source.part2.pdf`, `source.part3.pdf`, ...

It updates `metadata.json` (an `attachment.shrink` block and `attachment.parts`)
and `manifest.jsonl` (`pdf_parts`), and writes `corpus/shrink-report.json`.
`extract-text.py` and `ocr-text.py` automatically read all parts in order.
The GitHub workflow runs this automatically before committing unless
`shrink_pdfs` is set to false.

Install Ghostscript for better image compression (optional but recommended):

```bash
sudo apt-get install -y ghostscript     # Debian/Ubuntu — installed by the workflow
```

Documents are grouped by `law`, `directives` and `treaty`, then by Gregorian
publication year, then by `<catalog id>-<slug>`.

## `download-laws.mjs`

```bash
node download-laws.mjs [options]
```

| Option | Default | Meaning |
| --- | --- | --- |
| `--out <dir>` | `corpus` | Output directory |
| `--source <file>` | `source.json` | Catalog file |
| `--base <url>` | `https://justice.gov.et` | Site origin |
| `--types <list>` | `law,directives,treaty` | Types to download |
| `--ids <list>` | all | Only these catalog ids |
| `--concurrency <n>` | `4` | Parallel downloads |
| `--limit <n>` | all | Stop after N documents |
| `--delay <ms>` | `50` | Pause per document per worker |
| `--timeout <ms>` | `180000` | Per-request timeout |
| `--no-content` | off | Skip page summary text |
| `--force` | off | Re-download even if present |
| `--dry-run` | off | Print targets, download nothing |

Examples:

```bash
node download-laws.mjs --limit 10            # smoke test
node download-laws.mjs --ids 2959,20028      # specific documents
node download-laws.mjs --types law,treaty    # skip directives
node download-laws.mjs --force               # refresh everything
```

The downloader:

- resolves `law-type`, `sector` and `region` taxonomy ids to names;
- downloads the PDF recorded in the catalog, falling back to the post's
  featured media when that file is missing or invalid;
- verifies the `%PDF-` signature and records a SHA-256 checksum;
- retries PDF downloads that return an HTML page or self-redirect (alternating
  with a cache-busted URL and the page as `Referer`), and retries documents
  whose PDF was previously missing on later runs;
- writes files atomically, so an interrupted run can simply be restarted;
- skips documents that already have a valid `metadata.json` and PDF;
- records every selected document it skips in `corpus/skipped.json`, with
  names, catalog path, absolute URL and reason;
- rebuilds the manifest from everything on disk, so incremental `--ids` /
  `--types` runs do not lose earlier entries.

## `extract-text.py`

```bash
python extract-text.py [--out corpus] [--force] [--types law,treaty]
                       [--limit N] [--combined corpus/text.jsonl]
```

Walks `manifest.jsonl`, extracts text from each `source.pdf` with `pypdf`,
writes `text.txt` next to the PDF, and updates `metadata.json` with
`text_chars`, `text_pages` and `text_extraction` (`ok` / `empty`).

`--combined` writes one JSONL line per document with the full text, which is
the easiest input for a RAG loader:

```json
{"id":2959,"type":"law","title_en":"...","document_number":"...","date":"2020-10-20","text":"..."}
```

Some older gazettes are scanned images or use legacy non-Unicode fonts, so
`pypdf` can return garbage or an empty string. Those are marked
`text_extraction: "empty"` (or produce noisy text). Use OCR for those — see the
next section.

## OCR for scanned PDFs (Tesseract + Google Colab)

`ocr-text.py` renders PDF pages and runs Tesseract with Amharic + English
language data, writing `ocr.txt` next to each PDF. It is resumable and never
overwrites `text.txt`.

Local usage (Debian/Ubuntu):

```bash
apt-get install -y tesseract-ocr tesseract-ocr-amh tesseract-ocr-eng
pip install pypdfium2 pytesseract

python ocr-text.py --out corpus                 # only missing/short text
python ocr-text.py --out corpus --all           # all PDFs (best for old gazettes)
python ocr-text.py --out corpus --list-pending  # show the backlog
python ocr-text.py --out corpus --max-minutes 300
```

| Option | Default | Meaning |
| --- | --- | --- |
| `--lang` | `amh+eng` | Tesseract languages |
| `--dpi` | `300` | PDF render resolution |
| `--all` | off | OCR every PDF that has no `ocr.txt` yet, not just missing/short text |
| `--min-chars` | `200` | Treat `text.txt` below this as unusable |
| `--jobs` | `1` | Parallel documents |
| `--max-minutes` | `0` | Time budget before stopping cleanly |
| `--page-limit` | `0` | OCR only the first N pages |
| `--force` | off | Redo existing `ocr.txt` |
| `--promote` | off | Copy OCR text into short/empty `text.txt` |

Each job updates `metadata.json` with an `ocr` block and appends a line to
`corpus/ocr-manifest.jsonl`.

### Google Colab (for machines that can't run OCR locally)

Open `ocr-colab.ipynb` in [Google Colab](https://colab.research.google.com/).
It installs Tesseract, clones this repo (or downloads the corpus with the
included downloader), runs OCR in resumable batches, saves a `.tar.gz` of
`ocr.txt` + `metadata.json` to Google Drive, and can commit the text back to
the repo when `COMMIT_RESULTS = True`.

A CPU runtime is enough. Set `REPO_URL`, `BRANCH` and, for private repos,
`GITHUB_TOKEN` in the first cell; then Runtime → Run all. If Colab disconnects,
reconnect and run all again.

## Using the corpus for RAG

```js
import fs from 'node:fs';

const docs = fs.readFileSync('corpus/manifest.jsonl', 'utf8')
  .trim().split('\n').map(JSON.parse);

for (const doc of docs) {
  const file = doc.text || doc.content;
  if (!file) continue;

  const text = fs.readFileSync(`corpus/${file}`, 'utf8');
  const payload = {
    id: doc.id,
    type: doc.type,
    title: doc.title_en || doc.title_am,
    number: doc.document_number,
    date: doc.date,
    status: doc.status,
    text,
  };
  // chunk + embed payload
}
```

Recommended metadata to keep on every chunk: `id`, `type`, `title_en`,
`title_am`, `document_number`, `date`, `status`, `law_type`, `sectors`,
`regions`, `url`, and `sha256`.

`ocr.txt` is not listed in the manifest (it is optional). It lives at
`<dir>/ocr.txt`; prefer it when `text.txt` is empty, very short, or garbled.

## Notes

- The catalog's `f` path is usually the PDF, but a handful of records point to
  a missing/duplicate upload. Those fall back to the WordPress featured media
  attachment.
- 12 of the selected records have no PDF at all; they still get
  `metadata.json` plus `content.txt` when the site provides text.
- Filenames on disk are ASCII (`<id>-<slug>`), so they are safe on Windows even
  though the original uploads use Amharic filenames.
