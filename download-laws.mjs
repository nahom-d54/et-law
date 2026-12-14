#!/usr/bin/env node
/**
 * download-laws.mjs
 *
 * Download every law / directive / treaty listed in source.json from
 * https://justice.gov.et into a structured corpus that is ready for RAG.
 *
 * Layout (per document):
 *   corpus/<type>/<year>/<id>-<slug>/
 *       source.pdf      original PDF (when available)
 *       metadata.json   full metadata + resolved taxonomies + provenance
 *       content.txt     plain-text page intro/summary from the site (when available)
 *
 * Corpus-level indexes:
 *   corpus/manifest.jsonl   one JSON object per document (good for RAG loaders)
 *   corpus/manifest.csv     same, spreadsheet friendly
 *   corpus/failures.jsonl   documents that could not be downloaded
 *   corpus/taxonomies.json  taxonomy id -> name maps used for resolution
 *
 * Zero npm dependencies (Node 18+ for global fetch).
 *
 * Usage:
 *   node download-laws.mjs                     # everything, resumable
 *   node download-laws.mjs --limit 20          # smoke test
 *   node download-laws.mjs --types law,treaty  # subset
 *   node download-laws.mjs --force             # re-download everything
 */

import fs from 'node:fs';
import fsp from 'node:fs/promises';
import path from 'node:path';
import crypto from 'node:crypto';

// ---------------------------------------------------------------------------
// Config / CLI
// ---------------------------------------------------------------------------

const DEFAULTS = {
  base: 'https://justice.gov.et',
  source: 'source.json',
  out: 'corpus',
  types: 'law,directives,treaty',
  ids: '',
  concurrency: 4,
  retries: 4,
  timeout: 180_000,
  limit: 0,
  delay: 50,
  force: false,
  content: true,
  dryRun: false,
};

const TYPE_LABELS = {
  law: 'Law',
  directives: 'Directive',
  treaty: 'Treaty',
  publications: 'Publication',
  'legal-monitoring': 'Legal Monitoring Report',
  'press-releases': 'Press Release',
};

const KNOWN_TYPES = new Set([
  'law',
  'directives',
  'treaty',
  'publications',
  'legal-monitoring',
  'press-releases',
]);

function usage() {
  console.log(`
Download the Ethiopian laws / directives / treaties from source.json.

Options:
  --out <dir>           Output directory (default: ./corpus)
  --source <file>       Catalog file (default: ./source.json)
  --base <url>          Site origin (default: https://justice.gov.et)
  --types <list>        Comma separated: law,directives,treaty,publications,legal-monitoring
                        (default: law,directives,treaty)
  --ids <list>          Only download these catalog ids (comma separated)
  --concurrency <n>     Parallel downloads (default: 4)
  --limit <n>           Stop after n documents (useful for a smoke test)
  --delay <ms>          Delay after each document per worker (default: 50)
  --timeout <ms>        Per-request timeout (default: 180000)
  --no-content          Skip fetching the page intro/summary text
  --force               Ignore existing files and re-download
  --dry-run             Only print what would be downloaded
  --help                Show this help

The run is resumable: existing documents with a valid metadata.json are skipped.
`);
}

function parseArgs(argv) {
  const opts = { ...DEFAULTS };
  for (let i = 0; i < argv.length; i++) {
    const arg = argv[i];
    const next = () => {
      const v = argv[++i];
      if (v === undefined) throw new Error(`Missing value for ${arg}`);
      return v;
    };
    switch (arg) {
      case '--out': opts.out = next(); break;
      case '--source': opts.source = next(); break;
      case '--base': opts.base = next(); break;
      case '--types': opts.types = next(); break;
      case '--ids': opts.ids = next(); break;
      case '--concurrency': opts.concurrency = Number(next()); break;
      case '--limit': opts.limit = Number(next()); break;
      case '--delay': opts.delay = Number(next()); break;
      case '--timeout': opts.timeout = Number(next()); break;
      case '--no-content': opts.content = false; break;
      case '--force': opts.force = true; break;
      case '--dry-run': opts.dryRun = true; break;
      case '--help': case '-h': usage(); process.exit(0); break;
      default: throw new Error(`Unknown option: ${arg}`);
    }
  }
  if (!Number.isFinite(opts.concurrency) || opts.concurrency < 1) opts.concurrency = 1;
  if (!Number.isFinite(opts.limit) || opts.limit < 0) opts.limit = 0;
  if (!Number.isFinite(opts.delay) || opts.delay < 0) opts.delay = 0;
  return opts;
}

// ---------------------------------------------------------------------------
// Small utilities
// ---------------------------------------------------------------------------

const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
const UA =
  'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 ' +
  '(KHTML, like Gecko) Chrome/126.0 Safari/537.36 et-law-archiver/1.0';

function decodeEntities(str) {
  const named = {
    amp: '&', lt: '<', gt: '>', quot: '"', apos: "'", nbsp: ' ',
    hellip: '…', mdash: '—', ndash: '–', lsquo: '‘', rsquo: '’',
    ldquo: '“', rdquo: '”', copy: '©', reg: '®', trade: '™',
    deg: '°', middot: '·', bull: '•', thinsp: ' ', ensp: ' ', emsp: ' ',
  };
  return str.replace(/&(#x[0-9a-f]+|#\d+|[a-z][a-z0-9]+);/gi, (match, body) => {
    if (body[0] === '#') {
      const code = body[1].toLowerCase() === 'x'
        ? parseInt(body.slice(2), 16)
        : parseInt(body.slice(1), 10);
      if (Number.isFinite(code) && code > 0 && code <= 0x10ffff) {
        try { return String.fromCodePoint(code); } catch { return match; }
      }
      return match;
    }
    return named[body.toLowerCase()] ?? match;
  });
}

function htmlToText(html) {
  if (!html) return '';
  let text = html
    .replace(/<!--[\s\S]*?-->/g, '')
    .replace(/<(script|style|noscript)[\s\S]*?<\/\1>/gi, '')
    .replace(/<br\s*\/?>/gi, '\n')
    .replace(/<\/(p|div|h[1-6]|li|tr|blockquote|section|article|ul|ol|table)>/gi, '\n')
    .replace(/<li[^>]*>/gi, '- ')
    .replace(/<[^>]+>/g, '');
  text = decodeEntities(text);
  return text
    .replace(/\r\n?/g, '\n')
    .replace(/[ \t\u00a0]+/g, ' ')
    .replace(/ *\n */g, '\n')
    .replace(/\n{3,}/g, '\n\n')
    .trim();
}

function slugifyPath(sitePath) {
  let last = String(sitePath || '').replace(/\/+$/, '').split('/').pop() || '';
  try { last = decodeURIComponent(last); } catch { /* keep raw */ }
  const slug = last
    .normalize('NFKD')
    .toLowerCase()
    .replace(/[^a-z0-9]+/g, '-')
    .replace(/^-+|-+$/g, '')
    .slice(0, 60)
    .replace(/-+$/g, '');
  return slug;
}

function sanitizeSegment(value, fallback = 'item') {
  const v = String(value || '')
    .replace(/[<>:"/\\|?*\u0000-\u001f]/g, '-')
    .replace(/\s+/g, '-')
    .replace(/-+/g, '-')
    .replace(/^[.\-]+|[.\-]+$/g, '');
  return v || fallback;
}

function yearOf(item) {
  const m = /^(\d{4})-\d{2}-\d{2}$/.exec(String(item.d || ''));
  return m ? m[1] : 'undated';
}

function absUrl(base, p) {
  if (!p) return null;
  try { return new URL(p, base + '/').href; } catch { return null; }
}

function csvCell(value) {
  const s = value === null || value === undefined ? '' : String(value);
  return `"${s.replace(/"/g, '""')}"`;
}

function skippedEntry(record, reason, extra = {}) {
  return {
    id: record.id,
    type: record.type,
    name_en: record.titles?.en || null,
    name_am: record.titles?.am || null,
    document_number: record.document_number || null,
    date: record.date || null,
    status: record.status || null,
    path: record.source?.path || null,
    url: record.urls?.page || null,
    dir: record.paths?.dir || null,
    has_pdf: Boolean(record.attachment),
    reason,
    ...extra,
  };
}

// ---------------------------------------------------------------------------
// HTTP with retries / timeout
// ---------------------------------------------------------------------------

async function request(url, opts = {}) {
  const retries = opts.retries ?? DEFAULTS.retries;
  const timeout = opts.timeout ?? DEFAULTS.timeout;
  let lastError;

  for (let attempt = 0; attempt <= retries; attempt++) {
    const controller = new AbortController();
    const timer = setTimeout(() => controller.abort(), timeout);
    try {
      const res = await fetch(url, {
        headers: { 'user-agent': UA, accept: '*/*', ...(opts.headers || {}) },
        redirect: 'follow',
        signal: controller.signal,
      });
      clearTimeout(timer);

      if (res.status === 429 || res.status >= 500) {
        const retryAfter = Number(res.headers.get('retry-after'));
        await res.body?.cancel().catch(() => {});
        lastError = new Error(`HTTP ${res.status}`);
        const wait = Number.isFinite(retryAfter) && retryAfter > 0
          ? retryAfter * 1000
          : Math.min(30_000, 1000 * 2 ** attempt);
        if (attempt < retries) await sleep(wait);
        continue;
      }
      return res;
    } catch (error) {
      clearTimeout(timer);
      lastError = error;
      if (attempt < retries) {
        await sleep(Math.min(15_000, 500 * 2 ** attempt));
      }
    }
  }
  throw lastError || new Error(`Request failed: ${url}`);
}

async function getJson(url, opts = {}) {
  const res = await request(url, opts);
  if (!res.ok) throw new Error(`HTTP ${res.status} for ${url}`);
  const json = await res.json();
  return { json, headers: res.headers, status: res.status };
}

// ---------------------------------------------------------------------------
// Site metadata: taxonomies + post content
// ---------------------------------------------------------------------------

async function fetchTaxonomy(base, taxonomy) {
  const map = new Map();
  let totalPages = 1;
  for (let page = 1; page <= totalPages; page++) {
    const url = `${base}/wp-json/wp/v2/${taxonomy}?per_page=100&page=${page}&_fields=id,name,slug,parent`;
    let payload;
    try {
      payload = await getJson(url);
    } catch (err) {
      // Some taxonomies 400 once the page is out of range.
      if (page > 1) break;
      throw err;
    }
    const total = Number(payload.headers.get('x-wp-totalpages') || 1);
    if (Number.isFinite(total) && total > 0) totalPages = total;
    if (!Array.isArray(payload.json) || payload.json.length === 0) break;
    for (const term of payload.json) {
      map.set(Number(term.id), {
        id: Number(term.id),
        name: decodeEntities(String(term.name || '')).trim(),
        slug: term.slug || null,
        parent: Number(term.parent || 0),
      });
    }
  }
  return map;
}

async function fetchPostIndex(base, type, enabled) {
  const map = new Map();
  if (!enabled) return map;

  let totalPages = 1;
  for (let page = 1; page <= totalPages; page++) {
    const url =
      `${base}/wp-json/wp/v2/${type}?per_page=100&page=${page}` +
      `&_fields=id,slug,link,date,modified,featured_media,content`;
    let payload;
    try {
      payload = await getJson(url);
    } catch (err) {
      if (page > 1) break;
      console.warn(`  ! could not fetch ${type} content index: ${err.message}`);
      break;
    }
    const total = Number(payload.headers.get('x-wp-totalpages') || 1);
    if (Number.isFinite(total) && total > 0) totalPages = total;
    if (!Array.isArray(payload.json) || payload.json.length === 0) break;

    for (const post of payload.json) {
      map.set(Number(post.id), {
        link: post.link || null,
        modified: post.modified || null,
        featuredMedia: Number(post.featured_media || 0),
        html: post.content?.rendered || '',
      });
    }
    process.stdout.write(`  · ${type} content index: page ${page}/${totalPages}\r`);
  }
  if (map.size) process.stdout.write('\n');
  return map;
}

async function fetchFeaturedMediaUrl(base, mediaId) {
  if (!mediaId) return null;
  const { json } = await getJson(
    `${base}/wp-json/wp/v2/media/${mediaId}?_fields=id,source_url,mime_type`,
    { timeout: 60_000, retries: 2 },
  );
  if (!json?.source_url) return null;
  if (json.mime_type && json.mime_type !== 'application/pdf') return null;
  return json.source_url;
}

// ---------------------------------------------------------------------------
// Downloading
// ---------------------------------------------------------------------------

async function downloadPdf(url, dest, headers = {}) {
  // WordPress/Cloudflare occasionally answers a PDF URL with an HTML page or a
  // self-redirect. Retry and alternate with a cache-busted URL before giving up.
  const base = new URL(url);
  const variants = [base.href];
  const busted = new URL(base.href);
  busted.searchParams.set('_dl', String(Date.now()));
  variants.push(busted.href);

  const maxAttempts = 4;
  let lastError = null;

  for (let attempt = 0; attempt < maxAttempts; attempt++) {
    const target = variants[attempt % variants.length];
    try {
      const res = await request(target, {
        timeout: DEFAULTS.timeout,
        retries: 1,
        headers: {
          accept: 'application/pdf,application/octet-stream;q=0.9,*/*;q=0.8',
          ...headers,
        },
      });
      if (!res.ok) {
        await res.body?.cancel().catch(() => {});
        throw new Error(`HTTP ${res.status}`);
      }
      const contentType = res.headers.get('content-type') || '';
      const buffer = Buffer.from(await res.arrayBuffer());

      if (buffer.length < 1024) throw new Error(`too small (${buffer.length} bytes)`);
      if (!buffer.subarray(0, 1024).includes('%PDF-')) {
        throw new Error(
          `not a PDF (content-type: ${contentType || 'unknown'}, ${buffer.length} bytes)`,
        );
      }

      await fsp.mkdir(path.dirname(dest), { recursive: true });
      const tmp = `${dest}.part`;
      await fsp.writeFile(tmp, buffer);
      await fsp.rename(tmp, dest);

      return {
        bytes: buffer.length,
        sha256: crypto.createHash('sha256').update(buffer).digest('hex'),
      };
    } catch (err) {
      lastError = err;
      if (attempt < maxAttempts - 1) {
        await sleep(Math.min(15_000, 1000 * 2 ** attempt));
      }
    }
  }
  throw lastError || new Error('download failed');
}

async function pool(items, concurrency, worker) {
  let cursor = 0;
  const runners = Array.from(
    { length: Math.min(concurrency, Math.max(1, items.length)) },
    async () => {
      while (true) {
        const index = cursor++;
        if (index >= items.length) return;
        await worker(items[index], index);
      }
    },
  );
  await Promise.all(runners);
}

async function findMetadataFiles(root, depth = 0) {  if (depth > 6) return [];
  let entries;
  try {
    entries = await fsp.readdir(root, { withFileTypes: true });
  } catch {
    return [];
  }
  const found = [];
  for (const entry of entries) {
    if (entry.name.startsWith('.')) continue;
    const full = path.join(root, entry.name);
    if (entry.isDirectory()) {
      found.push(...await findMetadataFiles(full, depth + 1));
    } else if (entry.isFile() && entry.name === 'metadata.json') {
      found.push(full);
    }
  }
  return found;
}

// ---------------------------------------------------------------------------
// Main
// ---------------------------------------------------------------------------

async function main() {
  const opts = parseArgs(process.argv.slice(2));
  const base = opts.base.replace(/\/+$/, '');
  const outDir = path.resolve(opts.out);
  const sourcePath = path.resolve(opts.source);

  const selectedTypes = opts.types
    .split(',')
    .map((t) => t.trim())
    .filter(Boolean);

  for (const type of selectedTypes) {
    if (!KNOWN_TYPES.has(type)) {
      throw new Error(`Unknown type "${type}". Known: ${[...KNOWN_TYPES].join(', ')}`);
    }
  }

  console.log('Reading catalog:', sourcePath);
  const catalog = JSON.parse(await fsp.readFile(sourcePath, 'utf8'));
  const allItems = Array.isArray(catalog.items) ? catalog.items : [];

  let items = allItems.filter((item) => {
    const type = String(item.u || '').split('/')[1];
    return selectedTypes.includes(type) && item.i && item.u;
  });

  // Stable, deterministic order: type, date, id.
  const typeOrder = new Map(selectedTypes.map((t, i) => [t, i]));
  items.sort((a, b) => {
    const ta = typeOrder.get(String(a.u).split('/')[1]) ?? 99;
    const tb = typeOrder.get(String(b.u).split('/')[1]) ?? 99;
    if (ta !== tb) return ta - tb;
    if (String(a.d) !== String(b.d)) return String(a.d).localeCompare(String(b.d));
    return Number(a.i) - Number(b.i);
  });

  const idSet = new Set(
    String(opts.ids || '').split(',').map((v) => Number(v.trim())).filter(Boolean),
  );
  if (idSet.size) items = items.filter((item) => idSet.has(Number(item.i)));
  if (opts.limit > 0) items = items.slice(0, opts.limit);

  console.log(`Documents selected: ${items.length} (${selectedTypes.join(', ')})`);
  if (opts.dryRun) {
    for (const item of items.slice(0, 20)) {
      const type = String(item.u).split('/')[1];
      const dir = path.join(
        outDir, type, yearOf(item),
        `${item.i}-${slugifyPath(item.u) || `doc-${item.i}`}`,
      );
      console.log(`  ${dir}`);
    }
    if (items.length > 20) console.log(`  ... and ${items.length - 20} more`);
    console.log('Dry run complete. Nothing was downloaded.');
    return;
  }

  await fsp.mkdir(outDir, { recursive: true });

  // --- Taxonomies ---------------------------------------------------------
  console.log('Resolving taxonomies...');
  const taxonomies = {};
  for (const tax of ['law-type', 'sector', 'region', 'law-consolidation']) {
    try {
      taxonomies[tax] = await fetchTaxonomy(base, tax);
      console.log(`  · ${tax}: ${taxonomies[tax].size} terms`);
    } catch (err) {
      console.warn(`  ! ${tax}: ${err.message}`);
      taxonomies[tax] = new Map();
    }
  }
  // Fallback names from source.json (covers ids the API hides).
  const fallbackTerms = new Map();
  for (const [id, value] of Object.entries(catalog.terms || {})) {
    if (Array.isArray(value) && value[0]) {
      fallbackTerms.set(Number(id), decodeEntities(String(value[0])).trim());
    }
  }

  const unresolved = new Set();
  function resolveTaxonomyIds(ids) {
    const buckets = { law_types: [], sectors: [], regions: [], other: [] };
    for (const raw of ids || []) {
      const id = Number(raw);
      const lawType = taxonomies['law-type'].get(id);
      const region = taxonomies.region.get(id);
      const sector = taxonomies.sector.get(id);
      if (lawType) buckets.law_types.push(lawType.name);
      else if (region) buckets.regions.push(region.name);
      else if (sector) buckets.sectors.push(sector.name);
      else if (fallbackTerms.has(id)) buckets.other.push(fallbackTerms.get(id));
      else {
        unresolved.add(id);
        buckets.other.push(`term:${id}`);
      }
    }
    for (const key of Object.keys(buckets)) {
      buckets[key] = [...new Set(buckets[key])].sort();
    }
    return buckets;
  }

  // --- Page content index -------------------------------------------------
  const contentIndex = new Map();
  if (opts.content) {
    console.log('Indexing page summaries...');
    for (const type of selectedTypes) {
      const posts = await fetchPostIndex(base, type, true);
      for (const [id, post] of posts) contentIndex.set(`${type}:${id}`, post);
      console.log(`  · ${type}: ${posts.size} posts indexed`);
    }
  }

  // --- Download -----------------------------------------------------------
  const records = [];
  const failures = [];
  const skippedItems = [];
  let completed = 0;
  let downloaded = 0;
  let skipped = 0;
  let startedAt = Date.now();

  const manifestPath = path.join(outDir, 'manifest.jsonl');
  const failuresPath = path.join(outDir, 'failures.jsonl');

  async function processItem(item) {
    const type = String(item.u).split('/')[1];
    const id = Number(item.i);
    const slug = slugifyPath(item.u) || `doc-${id}`;
    const dirRel = path.join(type, yearOf(item), `${id}-${slug}`);
    const dirAbs = path.join(outDir, dirRel);
    const pdfRel = path.join(dirRel, 'source.pdf');
    const pdfAbs = path.join(dirAbs, 'source.pdf');
    const metaAbs = path.join(dirAbs, 'metadata.json');
    const contentRel = path.join(dirRel, 'content.txt');
    const contentAbs = path.join(dirAbs, 'content.txt');
    const siteUrl = absUrl(base, item.u);

    const label = `[${++completed}/${items.length}] ${type}/${id}`;

    // --- Resume -----------------------------------------------------------
    // Skip only when the PDF (if one exists / is expected) is actually present.
    // Documents that failed to fetch a PDF are retried on the next run.
    if (!opts.force && fs.existsSync(metaAbs)) {
      try {
        const existing = JSON.parse(await fsp.readFile(metaAbs, 'utf8'));
        const hasAttachmentFile = Boolean(existing?.attachment?.file);
        const pdfPresent = hasAttachmentFile && fs.existsSync(pdfAbs);
        const pdfExpected = Boolean(item.f) || Boolean(existing?.source?.featured_media);
        const ready = existing?.text !== undefined && (pdfPresent || !pdfExpected);
        if (ready) {
          records.push(existing);
          skippedItems.push(skippedEntry(existing, 'already-downloaded'));
          skipped++;
          console.log(`${label} skip ${existing.title?.en || ''}`.trim());
          return;
        }
      } catch {
        // broken metadata: fall through and redo
      }
    }

    const pageInfo = contentIndex.get(`${type}:${id}`) || null;
    const taxonomy = resolveTaxonomyIds(item.x);

    const record = {
      id,
      type,
      type_label: TYPE_LABELS[type] || type,
      titles: {
        en: String(item.e || '').trim() || null,
        am: String(item.a || '').trim() || null,
      },
      document_number: String(item.n || '').trim() || null,
      date: /^\d{4}-\d{2}-\d{2}$/.test(String(item.d || '')) ? item.d : null,
      date_ethiopian: String(item.ed || '').trim() || null,
      ethiopian_year: Number.isFinite(Number(item.y)) ? Number(item.y) : null,
      status: String(item.s || '').trim() || null,
      urls: {
        page: siteUrl,
        canonical: pageInfo?.link || null,
        pdf: null,
      },
      taxonomies: {
        law_types: taxonomy.law_types,
        sectors: taxonomy.sectors,
        regions: taxonomy.regions,
        other: taxonomy.other,
        ids: Array.isArray(item.x) ? item.x : [],
      },
      attachment: null,
      text: null,
      source: {
        catalog: path.basename(sourcePath),
        catalog_id: id,
        path: item.u,
        featured_media: pageInfo?.featuredMedia || null,
        modified: pageInfo?.modified || null,
      },
      paths: {
        dir: dirRel.split(path.sep).join('/'),
        pdf: pdfRel.split(path.sep).join('/'),
        metadata: path.join(dirRel, 'metadata.json').split(path.sep).join('/'),
        text: path.join(dirRel, 'text.txt').split(path.sep).join('/'),
        content: pageInfo?.html ? contentRel.split(path.sep).join('/') : null,
      },
      fetched_at: new Date().toISOString(),
    };

    await fsp.mkdir(dirAbs, { recursive: true });

    // --- Content text -----------------------------------------------------
    if (pageInfo?.html) {
      const text = htmlToText(pageInfo.html);
      if (text) {
        await fsp.writeFile(contentAbs, `${text}\n`, 'utf8');
        record.content = { file: record.paths.content, chars: text.length };
      }
    }

    // --- PDF --------------------------------------------------------------
    const candidates = [];
    const primary = absUrl(base, item.f);
    if (primary) candidates.push({ url: primary, source: 'catalog' });
    if (pageInfo?.featuredMedia) {
      try {
        const mediaUrl = await fetchFeaturedMediaUrl(base, pageInfo.featuredMedia);
        if (mediaUrl && !candidates.some((c) => c.url === mediaUrl)) {
          candidates.push({ url: mediaUrl, source: 'featured_media' });
        }
      } catch {
        // optional fallback only
      }
    }

    let attachmentError = null;
    const attachmentErrors = [];
    const pdfHeaders = siteUrl ? { referer: siteUrl } : {};
    for (const candidate of candidates) {
      try {
        const fileInfo = await downloadPdf(candidate.url, pdfAbs, pdfHeaders);
        record.attachment = {
          url: candidate.url,
          source: candidate.source,
          file: record.paths.pdf,
          mime: 'application/pdf',
          ...fileInfo,
        };
        record.urls.pdf = candidate.url;
        downloaded++;
        break;
      } catch (err) {
        attachmentError = `${candidate.source}: ${err.message}`;
        attachmentErrors.push(attachmentError);
      }
    }

    if (!record.attachment) {
      record.attachment_error = attachmentErrors.join('; ') || 'no PDF available';
    }

    await fsp.writeFile(metaAbs, `${JSON.stringify(record, null, 2)}\n`, 'utf8');
    records.push(record);

    const ok = record.attachment ? 'ok' : 'no-pdf';
    const title = record.titles.en || record.titles.am || '';
    console.log(`${label} ${ok} ${title}`.trim());

    if (!record.attachment) {
      failures.push({
        id,
        type,
        url: siteUrl,
        error: record.attachment_error,
        at: new Date().toISOString(),
      });
      skippedItems.push(skippedEntry(record, 'no-pdf', {
        error: record.attachment_error,
      }));
    }

    if (opts.delay) await sleep(opts.delay);
  }

  await pool(items, opts.concurrency, async (item) => {
    try {
      await processItem(item);
    } catch (err) {
      const type = String(item.u).split('/')[1];
      const failure = {
        id: Number(item.i),
        type,
        url: absUrl(base, item.u),
        error: err?.stack || String(err),
        at: new Date().toISOString(),
      };
      failures.push(failure);
      skippedItems.push({
        id: Number(item.i),
        type,
        name_en: String(item.e || '').trim() || null,
        name_am: String(item.a || '').trim() || null,
        document_number: String(item.n || '').trim() || null,
        date: /^\d{4}-\d{2}-\d{2}$/.test(String(item.d || '')) ? item.d : null,
        status: String(item.s || '').trim() || null,
        path: item.u || null,
        url: absUrl(base, item.u),
        dir: null,
        has_pdf: false,
        reason: 'error',
        error: err.message,
      });
      await fsp.appendFile(failuresPath, `${JSON.stringify(failure)}\n`, 'utf8');
      console.error(`[error] ${type}/${item.i}: ${err.message}`);
    }
  });

  // --- Corpus indexes -----------------------------------------------------
  // Merge with every document already on disk so incremental runs (--ids,
  // --types, --limit) keep the manifest complete.
  const merged = new Map();
  for (const record of records) merged.set(`${record.type}:${record.id}`, record);
  for (const metaFile of await findMetadataFiles(outDir)) {
    try {
      const existing = JSON.parse(await fsp.readFile(metaFile, 'utf8'));
      if (!existing?.id || !existing?.type || !existing?.paths) continue;
      const key = `${existing.type}:${existing.id}`;
      if (!merged.has(key)) merged.set(key, existing);
    } catch {
      // ignore unreadable/incomplete metadata
    }
  }
  const allRecords = [...merged.values()];

  allRecords.sort((a, b) => {
    const ta = typeOrder.get(a.type) ?? 99;
    const tb = typeOrder.get(b.type) ?? 99;
    if (ta !== tb) return ta - tb;
    if (String(a.date) !== String(b.date)) return String(a.date).localeCompare(String(b.date));
    return a.id - b.id;
  });

  const manifestLines = allRecords.map((r) => JSON.stringify({
    id: r.id,
    type: r.type,
    type_label: r.type_label,
    law_type: r.taxonomies.law_types.join('; ') || null,
    document_number: r.document_number,
    title_en: r.titles.en,
    title_am: r.titles.am,
    date: r.date,
    status: r.status,
    url: r.urls.page,
    path: r.source?.path || null,
    pdf_url: r.urls.pdf,
    sha256: r.attachment?.sha256 || null,
    bytes: r.attachment?.bytes || null,
    dir: r.paths.dir,
    pdf: r.attachment ? r.paths.pdf : null,
    content: r.content?.file || null,
    text: r.paths.text,
  }));
  await fsp.writeFile(manifestPath, manifestLines.join('\n') + (manifestLines.length ? '\n' : ''), 'utf8');

  const csvHeader = [
    'id', 'type', 'type_label', 'law_type', 'document_number',
    'title_en', 'title_am', 'date', 'status', 'url', 'pdf_url',
    'sha256', 'bytes', 'dir', 'pdf', 'content', 'text',
  ];
  const csvRows = [csvHeader.join(',')];
  for (const r of allRecords) {
    csvRows.push([
      r.id, r.type, r.type_label, r.taxonomies.law_types.join('; '),
      r.document_number, r.titles.en, r.titles.am, r.date, r.status,
      r.urls.page, r.urls.pdf, r.attachment?.sha256, r.attachment?.bytes,
      r.paths.dir, r.attachment ? r.paths.pdf : null,
      r.content?.file || null, r.paths.text,
    ].map(csvCell).join(','));
  }
  await fsp.writeFile(path.join(outDir, 'manifest.csv'), csvRows.join('\n') + '\n', 'utf8');

  if (failures.length) {
    await fsp.writeFile(
      failuresPath,
      failures.map((f) => JSON.stringify(f)).join('\n') + '\n',
      'utf8',
    );
  }

  // --- Skipped documents --------------------------------------------------
  // Every selected document that was not written to disk in this run:
  // already present from an earlier run, saved without a PDF, or errored.
  const uniqueSkipped = [...new Map(
    skippedItems.map((entry) => [`${entry.type}:${entry.id}`, entry]),
  ).values()];
  uniqueSkipped.sort((a, b) => {
    const ta = typeOrder.get(a.type) ?? 99;
    const tb = typeOrder.get(b.type) ?? 99;
    if (ta !== tb) return ta - tb;
    return a.id - b.id;
  });
  const skipCounts = uniqueSkipped.reduce((acc, entry) => {
    acc[entry.reason] = (acc[entry.reason] || 0) + 1;
    return acc;
  }, {});
  await fsp.writeFile(
    path.join(outDir, 'skipped.json'),
    `${JSON.stringify({
      generated_at: new Date().toISOString(),
      run: {
        types: selectedTypes,
        limit: opts.limit || null,
        ids: idSet.size ? [...idSet] : null,
        force: opts.force,
      },
      count: uniqueSkipped.length,
      counts: skipCounts,
      items: uniqueSkipped,
    }, null, 2)}\n`,
    'utf8',
  );

  const serializableTaxonomies = {};
  for (const [name, map] of Object.entries(taxonomies)) {
    serializableTaxonomies[name] = Object.fromEntries(
      [...map.values()].map((t) => [t.id, t]),
    );
  }
  serializableTaxonomies.unresolved_ids = [...unresolved].sort((a, b) => a - b);
  await fsp.writeFile(
    path.join(outDir, 'taxonomies.json'),
    `${JSON.stringify(serializableTaxonomies, null, 2)}\n`,
    'utf8',
  );

  // --- README -------------------------------------------------------------
  const README = `# Ethiopian Law Corpus

Generated from \`${path.basename(sourcePath)}\` on ${new Date().toISOString()}.

## Layout

\`\`\`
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
\`\`\`

Types requested: ${selectedTypes.join(', ')}.

## RAG ingestion

Use \`manifest.jsonl\` (or \`manifest.csv\`) as the document index. Each line has
\`id\`, \`type\`, \`title_en\`, \`title_am\`, \`document_number\`, \`date\`, \`status\`,
\`dir\`, \`pdf\`, \`content\` and \`text\`.

Read the best available text per document:

1. \`ocr.txt\` for scanned/legacy gazettes (after \`python ocr-text.py\`)
2. \`text\` (full PDF text, after running \`python extract-text.py\`)
3. \`content\` (HTML summary)
4. send the \`pdf\` to your PDF loader as a fallback

Each \`metadata.json\` has an \`ocr\` block (chars, pages, language, DPI) when OCR
has run, and \`corpus/ocr-manifest.jsonl\` tracks the OCR jobs.

Example:

\`\`\`js
import fs from 'node:fs';
const docs = fs.readFileSync('corpus/manifest.jsonl', 'utf8')
  .trim().split('\\n').map(JSON.parse);

for (const doc of docs) {
  const file = doc.text || doc.content;
  if (!file) continue;
  const text = fs.readFileSync('corpus/' + file, 'utf8');
  // chunk + embed { id: doc.id, type: doc.type, title: doc.title_en, text }
}
\`\`\`

## Notes

- The run is resumable; existing valid documents are skipped.
- Downloaded PDFs are verified by their \`%PDF-\` magic bytes and SHA-256.
- \`skipped.json\` lists every selected document not written in the last run,
  with \`name_en\`, \`name_am\`, catalog \`path\`, absolute \`url\` and a \`reason\`
  (\`already-downloaded\`, \`no-pdf\` or \`error\`).
- For scanned/legacy PDFs run \`python ocr-text.py --out corpus\` (Tesseract)
  or use \`ocr-colab.ipynb\` on Google Colab.
- Counts: ${allRecords.length} documents, ${allRecords.filter((r) => r.attachment).length} PDFs, ${failures.length} failures.
`;
  await fsp.writeFile(path.join(outDir, 'README.md'), README, 'utf8');

  // --- Summary ------------------------------------------------------------
  const seconds = ((Date.now() - startedAt) / 1000).toFixed(1);
  const withPdf = allRecords.filter((r) => r.attachment).length;
  console.log('\nDone.');
  console.log(`  documents: ${allRecords.length}`);
  console.log(`  with PDF : ${withPdf}`);
  console.log(`  skipped  : ${skipped}`);
  console.log(`  failures : ${failures.length}`);
  console.log(`  elapsed  : ${seconds}s`);
  console.log(`  output   : ${outDir}`);
  if (failures.length) {
    console.log(`  see ${path.relative(process.cwd(), failuresPath)}`);
  }
}

main().catch((err) => {
  console.error('\nFatal:', err?.stack || err);
  process.exit(1);
});
