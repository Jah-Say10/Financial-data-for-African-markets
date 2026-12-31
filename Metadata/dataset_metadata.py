#!/usr/bin/env python3
"""Compute dataset-paper metadata and LaTeX tables. Put in the project root and run:

    python dataset_metadata.py
    python dataset_metadata.py --tokenizer path/to/tokenizer.json   # exact token counts

Outputs in metadata_output/: metadata_tables.tex, table*.csv, metadata.json
Values marked with a dagger are estimated or inferred. LaTeX needs \\usepackage{booktabs,graphicx}.
"""
import argparse, csv, gzip, hashlib, json, math, re, statistics, sys, unicodedata
from collections import Counter, defaultdict
from datetime import datetime
from pathlib import Path
from urllib.parse import urlparse

FOLDERS = ["books", "central_banks", "companies_banks", "financial_news", "search_paper",
           "structured_financial_data", "textbooks", "Wikipedia", "world bank", "YouTube"]
LABELS = {"books": "Books", "central_banks": "Central banks", "companies_banks": "Companies and banks",
          "financial_news": "Financial news", "search_paper": "Research papers",
          "structured_financial_data": "Structured financial data", "textbooks": "Textbooks",
          "wikipedia": "Wikipedia", "world_bank": "World Bank", "youtube": "YouTube transcripts"}
DEFAULT_TOKENS_PER_WORD = 1.33   # only used without --tokenizer
TEXT_KEYS = ["text", "content", "transcript", "full_text", "body", "page_content"]
DATE_KEYS = ["collection_date", "collected_at", "scraped_at", "crawl_date", "retrieved_at", "downloaded_at"]
META_KEYS = {"url", "text_hash", "hash", "id", "doc_id", "source", "lang", "language", "lang_confidence",
             "page", "source_type", "n_words", "country", "video_id", *DATE_KEYS}
LANGS = {"en": "English", "fr": "French", "pt": "Portuguese", "ar": "Arabic", "sw": "Swahili",
         "am": "Amharic", "ha": "Hausa", "es": "Spanish", "de": "German", "af": "Afrikaans",
         "so": "Somali", "yo": "Yoruba", "ig": "Igbo", "zu": "Zulu", "wo": "Wolof", "zh": "Chinese"}

# name|ISO2 code|aliases
COUNTRY_DATA = """Algeria|dz|algerie;Angola|ao;Benin|bj;Botswana|bw;Burkina Faso|bf;Burundi|bi;Cabo Verde|cv|cape verde;
Cameroon|cm|cameroun;Central African Republic|cf|centrafrique;Chad|td|tchad;Comoros|km|comores;DR Congo|cd|drc|democratic republic of the congo;
Republic of the Congo|cg|congo brazzaville;Cote d'Ivoire|ci|cote d ivoire|cote divoire|ivory coast;Djibouti|dj;Egypt|eg|egypte;
Equatorial Guinea|gq|guinee equatoriale;Eritrea|er;Eswatini|sz|swaziland;Ethiopia|et|ethiopie;Gabon|ga;Gambia|gm|gambie;Ghana|gh;
Guinea-Bissau|gw|guinea bissau|guinee bissau;Guinea|gn|guinee;Kenya|ke;Lesotho|ls;Liberia|lr;Libya|ly|libye;Madagascar|mg;Malawi|mw;
Mali|ml;Mauritania|mr|mauritanie;Mauritius|mu|maurice;Morocco|ma|maroc;Mozambique|mz;Namibia|na|namibie;Niger|ne;Nigeria|ng;Rwanda|rw;
Sao Tome and Principe|st|sao tome;Senegal|sn;Seychelles|sc;Sierra Leone|sl;Somalia|so|somalie;South Africa|za|afrique du sud;
South Sudan|ss|soudan du sud;Sudan|sd|soudan;Tanzania|tz|tanzanie;Togo|tg;Tunisia|tn|tunisie;Uganda|ug|ouganda;Zambia|zm|zambie;Zimbabwe|zw"""

def norm(s):
    s = unicodedata.normalize("NFKD", str(s)).encode("ascii", "ignore").decode().lower()
    return " " + re.sub(r"[^a-z0-9]+", " ", s).strip() + " "

TLD, ISO, ALIASES = {}, {}, []
for row in COUNTRY_DATA.replace("\n", "").split(";"):
    name, code, *al = row.split("|")
    TLD[code] = name
    ISO[code] = name
    ALIASES += [(norm(a), name) for a in [name, *al]]
for a in ["brvm", "bceao", "uemoa", "waemu", "beac", "cemac", "ecowas", "comesa", "sadc", "east african community"]:
    ALIASES.append((norm(a), "Regional (Africa)"))
ALIASES.sort(key=lambda x: -len(x[0]))       # "south sudan" before "sudan"

def find_country(record, rel):
    """Returns (country, inferred?). Mentions inside the text are deliberately ignored."""
    c = record.get("country")
    if isinstance(c, str) and c.strip():
        key = norm(c)
        return ISO.get(c.strip().lower()) or next((n for a, n in ALIASES if a == key), c.strip()), False
    url = str(record.get("url") or "")
    for blob in (norm(" / ".join(rel.parts[1:])), norm(record.get("source", "")), norm(url)):
        for alias, name in ALIASES:
            if alias in blob:
                return name, True
    host = urlparse(url).hostname or ""
    return TLD.get(host.rsplit(".", 1)[-1], "Unspecified"), True

WORD_RE = re.compile(r"[^\W\d_]+(?:['’\-][^\W\d_]+)*")
MARKS = re.compile("[\u064b-\u065f\u0670\u0640]")   # Arabic diacritics and tatweel

def words_of(text):
    return WORD_RE.findall(MARKS.sub("", unicodedata.normalize("NFKC", text)).lower())

def text_of(rec):
    for k in TEXT_KEYS:
        v = rec.get(k)
        if isinstance(v, str) and v.strip():
            return v
        if isinstance(v, list):   # e.g. transcript segments
            t = " ".join(x.get("text", "") if isinstance(x, dict) else str(x) for x in v)
            if t.strip():
                return t
    return "\n".join(str(rec[k]) for k in ("instruction", "input", "output") if rec.get(k))

def flatten(obj):
    if isinstance(obj, dict):
        return " ".join(f"{k} {flatten(v)}" for k, v in obj.items() if k not in META_KEYS)
    if isinstance(obj, list):
        return " ".join(map(flatten, obj))
    return "" if obj is None else str(obj)

def read_records(path, problems):
    """Yields dicts from .jsonl(.gz), .json, .csv, .txt, .md."""
    name = path.name.lower()
    opener = gzip.open if name.endswith(".gz") else open
    try:
        with opener(path, "rt", encoding="utf-8-sig", errors="replace", newline="") as f:
            if name.endswith((".jsonl", ".jsonl.gz", ".ndjson")):
                for line in f:
                    if line.strip():
                        try:
                            obj = json.loads(line)
                            yield obj if isinstance(obj, dict) else {"data": obj}
                        except json.JSONDecodeError:
                            problems["invalid_lines"] += 1
            elif name.endswith(".json"):
                data = json.load(f)
                if isinstance(data, dict):
                    for k in ("data", "records", "documents", "articles", "items", "videos", "pages"):
                        if isinstance(data.get(k), list) and data[k] and isinstance(data[k][0], dict):
                            data = data[k]
                            break
                for obj in data if isinstance(data, list) else [data]:
                    yield obj if isinstance(obj, dict) else {"data": obj}
            elif name.endswith((".csv", ".tsv")):   # one file = one document
                yield {"data": f.read()}
            else:
                yield {"text": f.read()}
    except (OSError, ValueError, EOFError) as e:
        problems["failed_files"] += 1
        print(f"WARNING: {path}: {e}", file=sys.stderr)

def load_tokenizer(spec):
    if not spec:
        return None
    if Path(spec).is_file():
        from tokenizers import Tokenizer
        tok = Tokenizer.from_file(spec)
        return lambda t: len(tok.encode(t, add_special_tokens=False).ids)
    from transformers import AutoTokenizer
    tok = AutoTokenizer.from_pretrained(spec)
    return lambda t: len(tok.encode(t, add_special_tokens=False))

class Doc:
    __slots__ = ("cat", "country", "inferred", "langs", "words", "tok", "tok_words", "vocab", "text_words", "est", "tok_est", "lang")
    def __init__(self, cat, country, inferred):
        self.cat, self.country, self.inferred = cat, country, inferred
        self.langs, self.vocab = Counter(), None
        self.words = self.tok = self.tok_words = self.text_words = 0
        self.est = False

def scan(root, out, tokenizer, keep_dups):
    key = lambda s: re.sub(r"[\s_\-]+", "_", s.lower())
    wanted = {key(f) for f in FOLDERS}
    dirs = [d for d in sorted(root.iterdir()) if d.is_dir() and key(d.name) in wanted]
    if not dirs:
        sys.exit(f"None of the expected folders found in {root}")
    missing = wanted - {key(d.name) for d in dirs}
    if missing:
        print("WARNING: folders not found:", ", ".join(sorted(missing)), file=sys.stderr)

    docs, seen, problems = {}, set(), Counter()
    vocab = defaultdict(set)          # (dimension, value) -> unique words
    heaps, total_text_words, next_mark = [], 0, 10_000
    info = defaultdict(lambda: {"files": 0, "formats": Counter(), "dates": [], "mdates": []})
    unsupported, confidences, n = Counter(), [], 0
    ok = (".jsonl", ".jsonl.gz", ".ndjson", ".json", ".csv", ".tsv", ".txt", ".md")

    for d in dirs:
        cat = key(d.name)
        for path in sorted(d.rglob("*")):
            rel = path.relative_to(root)
            if not path.is_file() or out in path.parents or any(p.startswith(".") for p in rel.parts):
                continue
            if not path.name.lower().endswith(ok):
                unsupported[path.suffix.lower() or "(none)"] += 1
                continue
            meta = info[cat]
            meta["files"] += 1
            meta["formats"]["JSONL" if ".jsonl" in path.name.lower() else path.suffix[1:].upper()] += 1
            meta["mdates"].append(datetime.fromtimestamp(path.stat().st_mtime).date().isoformat())
            print("reading", rel, file=sys.stderr)

            for i, rec in enumerate(read_records(path, problems)):
                problems["records"] += 1
                text = text_of(rec)
                declared = rec.get("n_words")
                declared = int(declared) if isinstance(declared, (int, float)) and declared > 0 else None
                est = False
                if not text and declared is None:      # structured record: serialise its values
                    text, est = flatten(rec), True
                    text = text.strip()
                    problems["serialised"] += bool(text)
                h = rec.get("text_hash") or (hashlib.sha256(" ".join(text.split()).encode()).hexdigest() if text else None)
                if h:
                    if h in seen:
                        problems["duplicates"] += 1
                        if not keep_dups:
                            continue
                    seen.add(h)

                for k in DATE_KEYS:
                    if re.match(r"\d{4}-\d{2}-\d{2}", str(rec.get(k, ""))):
                        meta["dates"].append(str(rec[k])[:10])
                lang = str(rec.get("lang") or rec.get("language") or "unknown").lower().split("-")[0]
                lang = LANGS.get(lang, lang.capitalize() if lang != "unknown" else "Unspecified")
                if isinstance(rec.get("lang_confidence"), (int, float)):
                    confidences.append(rec["lang_confidence"])

                # page-level records of one document are merged
                if "page" in rec:
                    doc_id = (cat, str(rec.get("doc_id") or rec.get("url") or rec.get("source") or rel))
                else:
                    doc_id = (cat, str(rel), i)
                doc = docs.get(doc_id)
                if doc is None:
                    doc = docs[doc_id] = Doc(cat, *find_country(rec, rel))

                words = words_of(text) if text else []
                count = declared if declared is not None else len(words)
                if not text and declared is None:
                    problems["empty"] += 1
                doc.words += count
                doc.est |= est
                doc.langs[lang] += max(count, 1)
                if words:
                    unique = {sys.intern(w) for w in words}
                    if "page" in rec:
                        doc.vocab = doc.vocab if isinstance(doc.vocab, set) else set()
                        doc.vocab |= unique
                    else:
                        doc.vocab = len(unique)
                    doc.text_words += count
                    for k in (("all", ""), ("cat", cat), ("lang", lang), ("country", doc.country)):
                        vocab[k] |= unique
                    total_text_words += count
                    if total_text_words >= next_mark:
                        heaps.append((total_text_words, len(vocab["all", ""])))
                        next_mark = int(total_text_words * 1.5)
                if tokenizer and text:
                    doc.tok += tokenizer(text)
                    doc.tok_words += count
    return docs, vocab, heaps, info, problems, unsupported, confidences

def heaps_beta(points):
    if len(points) < 3:
        return 0.5
    xs, ys = [math.log(a) for a, _ in points], [math.log(b) for _, b in points]
    mx, my = statistics.mean(xs), statistics.mean(ys)
    return sum((x - mx) * (y - my) for x, y in zip(xs, ys)) / sum((x - mx) ** 2 for x in xs)

# ---------------------------------------------------------------- output
EST = "†"

class Value:
    def __init__(self, v, est=False, dec=0):
        self.v, self.est, self.dec = v, est, dec
    def __str__(self):
        if self.v is None:
            return "n/a"
        if isinstance(self.v, str):
            return self.v + (EST if self.est else "")
        return f"{self.v:,.{self.dec}f}" + (EST if self.est else "")

def tex(s):
    rep = {"\\": r"\textbackslash{}", "&": r"\&", "%": r"\%", "$": r"\$", "#": r"\#", "_": r"\_",
           "{": r"\{", "}": r"\}", "~": r"\textasciitilde{}", "^": r"\textasciicircum{}", EST: r"$^{\dagger}$"}
    return "".join(rep.get(c, c) for c in str(s))

def latex_table(caption, label, header, rows, total):
    body = [" & ".join(map(tex, r)) + r" \\" for r in rows]
    if total:
        body += [r"\midrule", " & ".join(map(tex, total)) + r" \\"]
    return "\n".join([r"\begin{table}[htbp]", r"\centering", r"\small", rf"\caption{{{caption}}}",
        rf"\label{{{label}}}", r"\resizebox{\linewidth}{!}{%",
        r"\begin{tabular}{l" + "r" * (len(header) - 1) + "}", r"\toprule",
        " & ".join(map(tex, header)) + r" \\", r"\midrule", *body, r"\bottomrule",
        r"\end{tabular}}", r"\par\smallskip\footnotesize $^{\dagger}$Estimated or inferred. n/a: not available.",
        r"\end{table}", ""])

def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--root", default=Path(__file__).resolve().parent, type=Path)
    ap.add_argument("--tokenizer", help="tokenizer.json file or Hugging Face model name")
    ap.add_argument("--keep-duplicates", action="store_true")
    ap.add_argument("--top-countries", type=int, default=20)
    a = ap.parse_args()
    root = a.root.resolve()
    out = root / "metadata_output"
    out.mkdir(exist_ok=True)

    cfg_path = root / "dataset_config.json"
    if not cfg_path.exists():
        blank = {"source_type": "", "collection_period": "", "processing_date": "", "licence": ""}
        cfg_path.write_text(json.dumps({re.sub(r"\s", "_", f.lower()): blank for f in FOLDERS}, indent=2))
        print(f"Created {cfg_path.name}: fill it in and re-run.", file=sys.stderr)
    cfg = json.loads(cfg_path.read_text(encoding="utf-8"))

    tokenizer = load_tokenizer(a.tokenizer)
    docs, vocab, heaps, info, problems, unsupported, conf = scan(root, out, tokenizer, a.keep_duplicates)
    if not docs:
        sys.exit("No readable records found.")
    D = list(docs.values())

    # impute records that had neither text nor n_words
    by_cat = defaultdict(list)
    for d in D:
        if d.words:
            by_cat[d.cat].append(d.words)
    fallback = statistics.median([d.words for d in D if d.words] or [0])
    for d in D:
        if not d.words:
            d.words = int(statistics.median(by_cat[d.cat])) if by_cat[d.cat] else int(fallback)
            d.est = True

    # tokens
    tok_words = sum(d.tok_words for d in D)
    ratio = sum(d.tok for d in D) / tok_words if tok_words else DEFAULT_TOKENS_PER_WORD
    for d in D:
        missing = max(d.words - d.tok_words, 0)
        d.tok += round(missing * ratio)
        d.tok_est = d.est or not tokenizer or missing > 0
        d.lang = d.langs.most_common(1)[0][0]

    beta = heaps_beta(heaps)
    all_text = sum(d.text_words for d in D)
    K = len(vocab["all", ""]) / all_text ** beta if all_text else 0

    def unique(keys, group):
        """Measured vocabulary; Heaps' law extrapolation where text is missing."""
        seen_words = set().union(*(vocab.get(k, set()) for k in keys))
        total, measured = sum(d.words for d in group), sum(d.text_words for d in group)
        partial = measured < 0.99 * total
        if seen_words:
            return Value(round(len(seen_words) * (total / measured) ** beta) if partial else len(seen_words),
                         partial or any(d.est for d in group))
        return Value(round(K * total ** beta) if K else None, True)

    def total_of(group, attr, flag):
        return Value(sum(getattr(d, attr) for d in group), any(getattr(d, flag) for d in group))

    all_words, all_tokens = sum(d.words for d in D), sum(d.tok for d in D)
    pct = lambda x, t, est=False: Value(100 * x / t if t else 0, est, 2)

    def grouped(attr):
        g = defaultdict(list)
        for d in D:
            g[getattr(d, attr)].append(d)
        return sorted(g.items(), key=lambda kv: -sum(d.words for d in kv[1]))

    def stat_row(label, group, keys, extra_flag=False):
        w, t = total_of(group, "words", "est"), total_of(group, "tok", "tok_est")
        w.est |= extra_flag
        return [label, Value(len(group), extra_flag), w, t, unique(keys, group),
                pct(len(group), len(D), extra_flag), pct(t.v, all_tokens, t.est or extra_flag)]

    stat_head = ["Documents", "Words", "Tokens", "Unique words", "Docs (%)", "Tokens (%)"]
    total_row = ["Total", Value(len(D)), total_of(D, "words", "est"), total_of(D, "tok", "tok_est"),
                 unique([("all", "")], D), pct(1, 1), pct(1, 1)]
    tables = []   # (file, caption, header, rows, total)

    rows = []
    for cat, group in grouped("cat"):
        m, c = info[cat], cfg.get(cat, {})
        dates = sorted(m["dates"]) or sorted(m["mdates"])
        period = c.get("collection_period") or (
            f"{dates[0]} to {dates[-1]}" + ("" if m["dates"] else EST))
        processed = c.get("processing_date") or max(m["mdates"]) + EST
        rows.append([LABELS[cat], c.get("source_type") or "n/a", period, processed,
                     ", ".join(sorted(m["formats"])), c.get("licence") or "n/a", Value(m["files"]),
                     Value(len(group)), total_of(group, "tok", "tok_est")])
    tables.append(("table1_sources", "Data sources and collection information",
                   ["Source", "Type", "Collection period", "Processing date", "Format", "Licence",
                    "Files", "Documents", "Tokens"], rows, None))

    rows = [stat_row(l, g, [("lang", l)]) for l, g in grouped("lang")]
    tables.append(("table2_languages", "Language distribution (dominant language per document)",
                   ["Language", *stat_head], rows, total_row))

    groups = grouped("country")
    named = [g for g in groups if g[0] != "Unspecified"]
    shown, rest = named[:a.top_countries], named[a.top_countries:]
    rows = [stat_row(c, g, [("country", c)], any(d.inferred for d in g)) for c, g in shown]
    for label, part in (("Other countries", rest), ("Unspecified", [g for g in groups if g[0] == "Unspecified"])):
        if part:
            merged = [d for _, g in part for d in g]
            rows.append(stat_row(label, merged, [("country", c) for c, _ in part], True))
    tables.append(("table3_countries", "Geographic distribution", ["Country", *stat_head], rows, total_row))

    def length_row(label, group):
        w = [d.words for d in group]
        u = [len(d.vocab) if isinstance(d.vocab, set) else d.vocab for d in group if d.vocab]
        est = any(d.est for d in group)
        return [label, Value(statistics.mean(w), est, 1), Value(statistics.median(w), est, 1),
                Value(statistics.pstdev(w), est, 1), Value(min(w), est), Value(max(w), est),
                Value(statistics.mean(u) if u else None, len(u) < len(group), 1)]
    tables.append(("table4b_lengths", "Document length by source (words)",
                   ["Source", "Mean", "Median", "Std. dev.", "Min", "Max", "Mean unique"],
                   [length_row(LABELS[c], g) for c, g in grouped("cat")], length_row("Overall", D)))

    o = length_row("", D)
    u_all = unique([("all", "")], D)
    overall = [["Total documents", Value(len(D))], ["Total words", total_of(D, "words", "est")],
        ["Total tokens", total_of(D, "tok", "tok_est")], ["Unique words", u_all],
        ["Lexical diversity (unique/total words)", Value(u_all.v / all_words if u_all.v else None, u_all.est, 4)],
        ["Mean tokens per document", Value(all_tokens / len(D), any(d.tok_est for d in D), 1)],
        ["Mean words per document", o[1]], ["Median words per document", o[2]],
        ["Mean unique words per document", o[6]], ["Sources", Value(len({d.cat for d in D}))],
        ["Languages", Value(len({d.lang for d in D} - {"Unspecified"}))],
        ["African countries covered", Value(len({d.country for d in D} & set(TLD.values())), True)],
        ["Tokenizer", Value(a.tokenizer if tokenizer else f"{DEFAULT_TOKENS_PER_WORD} tokens/word", not tokenizer)]]
    tables.insert(3, ("table4_overall", "Overall dataset statistics", ["Metric", "Value"], overall, None))

    quality = [["Records read", Value(problems["records"])],
        ["Exact duplicates " + ("kept" if a.keep_duplicates else "removed"), Value(problems["duplicates"])],
        ["Invalid JSONL lines", Value(problems["invalid_lines"])],
        ["Unreadable files", Value(problems["failed_files"])],
        ["Records without content", Value(problems["empty"])],
        ["Records counted from serialised fields", Value(problems["serialised"])],
        ["Unsupported files (not counted)", Value(sum(unsupported.values()))],
        ["Mean language-ID confidence", Value(statistics.mean(conf) if conf else None, False, 3)]]
    tables.append(("table5_quality", "Data processing and quality control", ["Indicator", "Value"], quality, None))

    latex = []
    for name, caption, header, rows, total in tables:
        with open(out / f"{name}.csv", "w", newline="", encoding="utf-8-sig") as f:
            csv.writer(f).writerows([header, *[[str(x) for x in r] for r in rows],
                                     *([[str(x) for x in total]] if total else [])])
        latex.append(latex_table(caption, "tab:" + name.split("_")[1], header, rows, total))
    (out / "metadata_tables.tex").write_text("\n".join(latex), encoding="utf-8")
    (out / "metadata.json").write_text(json.dumps({
        "generated": datetime.now().isoformat(timespec="seconds"), "heaps_beta": beta,
        "tokens_per_word": ratio, "unsupported_files": unsupported,
        "tables": {n: {"header": h, "rows": [[str(x) for x in r] for r in rows],
                       "total": [str(x) for x in t] if t else None} for n, _, h, rows, t in tables}},
        indent=2, ensure_ascii=False), encoding="utf-8")
    print(f"Done. Results in {out}")

if __name__ == "__main__":
    main()
