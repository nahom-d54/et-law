# Ethiopian Law Corpus

Generated from `source.json` on 2026-12-14T16:41:21.088Z.

## Layout

```
corpus/
  manifest.jsonl     one JSON object per document (RAG loader input)
  manifest.csv       spreadsheet-friendly index
  failures.jsonl     documents whose PDF could not be downloaded
  skipped.json       names + URLs of documents skipped in the last run
  taxonomies.json    taxonomy id -> name maps
  <type>/<year>/<id>-<slug>/
    source.pdf       original document
    metadata.json    titles, number, dates, status, taxonomies, URLs, checksum
    content.txt      page summary text from justice.gov.et (when available)
    text.txt         full text extracted from the PDF (run extract-text.py)
    ocr.txt          Tesseract OCR text (run ocr-text.py, see ocr-colab.ipynb)
```

Types requested: law, directives, treaty.

## RAG ingestion

Use `manifest.jsonl` (or `manifest.csv`) as the document index. Each line has
`id`, `type`, `title_en`, `title_am`, `document_number`, `date`, `status`,
`dir`, `pdf`, `content` and `text`.

Read the best available text per document:

1. `ocr.txt` for scanned/legacy gazettes (after `python ocr-text.py`)
2. `text` (full PDF text, after running `python extract-text.py`)
3. `content` (HTML summary)
4. send the `pdf` to your PDF loader as a fallback

Each `metadata.json` has an `ocr` block (chars, pages, language, DPI) when OCR
has run, and `corpus/ocr-manifest.jsonl` tracks the OCR jobs.

Example:

```js
import fs from 'node:fs';
const docs = fs.readFileSync('corpus/manifest.jsonl', 'utf8')
  .trim().split('\n').map(JSON.parse);

for (const doc of docs) {
  const file = doc.text || doc.content;
  if (!file) continue;
  const text = fs.readFileSync('corpus/' + file, 'utf8');
  // chunk + embed { id: doc.id, type: doc.type, title: doc.title_en, text }
}
```

## Notes

- The run is resumable; existing valid documents are skipped.
- Downloaded PDFs are verified by their `%PDF-` magic bytes and SHA-256.
- `skipped.json` lists every selected document not written in the last run,
  with `name_en`, `name_am`, catalog `path`, absolute `url` and a `reason`
  (`already-downloaded`, `no-pdf` or `error`).
- For scanned/legacy PDFs run `python ocr-text.py --out corpus` (Tesseract)
  or use `ocr-colab.ipynb` on Google Colab.
- Counts: 3729 documents, 3624 PDFs, 105 failures.
