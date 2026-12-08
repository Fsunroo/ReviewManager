"""Build the initial SQLite screening library from the four supplied exports."""
import argparse
import csv
from collections import Counter, defaultdict
from dataclasses import dataclass
from difflib import SequenceMatcher
from hashlib import sha256
import io
from itertools import combinations
import json
from pathlib import Path
import re
import sqlite3
import unicodedata
import zlib

from included_exports import norm_doi

ROOT = Path(__file__).resolve().parent
CRITERIA = (
    "Eligible adolescent population",
    "Interactive AI chatbot",
    "Companionship, emotional support or social connection",
    "Actual use or eligible conceptual contribution",
    "English peer-reviewed eligible report",
)
INPUTS = {
    "PubMed": "abstract-ChildMeSHT-set.txt",
    "Scopus": "export_09394fac-a913-4e22-91cd-62e6cf356486_2026-12-06T092803.836068503.csv",
    "Web of Science": "savedrecs-3.txt",
    "EBSCOhost": "EBSCO-Metadata-12_06_2026-2.csv",
}
# Reviewed citation conflicts in the supplied exports. Original identifiers stay in raw_json.
REVIEWED_MATCHES = (
    ((1, 4), (3, 321), "Same PMID, authors and translated title; DOI differs by one digit"),
    ((1, 249), (3, 525), "Same PMID, title and authors; stray period in DOI"),
    ((1, 266), (3, 725), "Same PMID, title and authors; DOI registrant differs by one digit"),
    ((2, 254), (3, 118), "Same DOI, title and authors; conflicting exported PMIDs"),
    ((2, 723), (3, 152), "Same title and authors; comma in place of period in DOI"),
    ((2, 7), (3, 97), "Same distinctive title, year and author names with compound surnames"),
    ((2, 1335), (3, 343), "Same subtitle, authors and year; title prefix variant"),
)
MISSING = {"", "[no abstract available]", "no abstract available", "[no abstract available.]",
           "n/a", "[no abstract provided]"}


def clean(value):
    return " ".join((value or "").split()).strip()


def normalize(value):
    value = unicodedata.normalize("NFKD", value.casefold())
    return "".join(char for char in value if char.isalnum())


def first_name(authors, source):
    author = authors.split(";", 1)[0].strip()
    if "," in author:
        author = author.split(",", 1)[0]
    elif source == "Scopus":
        author = re.sub(r"\s+[A-Z](?:[.\-][A-Z]?)*\.?$", "", author)
    return normalize(author)


@dataclass
class Record:
    source: str
    file_number: int
    row: int
    source_id: str
    title: str
    authors: str
    year: str
    venue: str
    doi: str
    pmid: str
    abstract: str
    url: str
    kind: str
    raw: dict

    def __post_init__(self):
        self.title = clean(self.title)
        self.authors = clean(self.authors)
        self.venue = clean(self.venue)
        self.doi = norm_doi(self.doi)
        self.pmid = clean(self.pmid) if re.fullmatch(r"[1-9]\d*", clean(self.pmid)) else ""
        year = re.search(r"\b(?:19|20)\d{2}", self.year or "")
        self.year = year.group() if year else ""
        variants = re.split(r";\s*\[|\s+/\s+", self.title)
        self.title_keys = {normalize(part) for part in variants if normalize(part)}
        self.identity_keys = {
            normalize(re.sub(r"^retracted(?: article)?[ :]+", "", part, flags=re.I))
            for part in variants
        }
        self.key = normalize(variants[0])
        self.surname = first_name(self.authors, self.source)
        self.venue_key = normalize(self.venue)
        self.abstract = (self.abstract or "").strip()
        if clean(self.abstract).lower() in MISSING:
            self.abstract = ""


def parse_csv(text, source, file_number):
    reader = csv.DictReader(io.StringIO(text, newline=""), strict=True)
    records = []
    for row, fields in enumerate(reader, 1):
        if None in fields or any(value is None for value in fields.values()):
            raise ValueError(f"{source} record {row} has an unexpected column count")
        if source == "Scopus":
            authors = re.sub(r" \(\d+\)(?=;|$)", "", fields["Author full names"])
            records.append(Record(
                source, file_number, row, fields["EID"], fields["Title"],
                authors or fields["Authors"], fields["Year"], fields["Source title"],
                fields["DOI"], fields["PubMed ID"], fields["Abstract"], fields["Link"],
                fields["Document Type"], fields,
            ))
        else:
            records.append(Record(
                fields["longDbName"] or source, file_number, row, fields["accessionNumber"],
                fields["title"], fields["authors"], fields["publicationDate"], fields["source"],
                fields["doi"], fields["pmid"], fields["abstract"], fields["plink"],
                fields["docType"], fields,
            ))
    return records


def parse_wos(text, file_number):
    records, fields = [], defaultdict(list)
    last_tag = None
    for line in text.splitlines():
        if line.strip() == "ER":
            def get(tag):
                return clean(" ".join(fields[tag])) if tag in fields else ""

            identifier = get("UT")
            doi = get("DI")
            records.append(Record(
                "Web of Science", file_number, len(records) + 1, identifier, get("TI"),
                "; ".join(fields.get("AF") or fields.get("AU") or []), get("PY"),
                get("SO"), doi, get("PM"), get("AB"),
                "https://www.webofscience.com/wos/woscc/full-record/" + identifier
                if identifier else "", get("DT"), dict(fields),
            ))
            fields, last_tag = defaultdict(list), None
            continue
        tag = re.fullmatch(r"([A-Z0-9]{2})(?: (.*))?", line)
        if tag and tag[1] not in {"FN", "VR", "EF"}:
            last_tag = tag[1]
            fields[last_tag].append(tag[2] or "")
        elif last_tag and line.startswith("   "):
            fields[last_tag].append(line[3:])
    if fields or not records:
        raise ValueError("Unexpected Web of Science record boundary")
    return records


def parse_pubmed(text, file_number):
    text = text.replace("\r\n", "\n")
    starts = list(re.finditer(r"(?m)^(\d+)\. (?=\S)", text))
    expected = len(re.findall(r"(?m)^PMID: [1-9]\d*", text))
    bounds = []
    for start in starts:
        if int(start[1]) == len(bounds) + 1:
            bounds.append(start)
    if len(bounds) != expected:
        raise ValueError(f"PubMed record/PMID count disagrees: {len(bounds)} vs {expected}")
    records = []
    for index, start in enumerate(bounds):
        end = bounds[index + 1].start() if index + 1 < len(bounds) else len(text)
        block = text[start.end():end].strip()
        groups = re.split(r"\n[ \t]*\n+", block)
        notices = []
        while groups and re.fullmatch(r"[A-Z -]+", clean(groups[0])):
            notices.append(clean(groups.pop(0)))
        citation, title, *body = groups
        doi = re.findall(r"(?m)^DOI: (\S+)", block)
        pmids = re.findall(r"(?m)^PMID: ([1-9]\d*)", block)
        if len(pmids) != 1:
            raise ValueError(f"PubMed record {index + 1} has {len(pmids)} PMIDs")
        language_note = body.pop(0) if body and re.fullmatch(r"\[Article in .+\]", clean(body[0])) else ""
        authors = body.pop(0) if body and not re.match(r"^(DOI:|PMID:|PMCID:|Author information:)", body[0]) else ""
        display_authors = re.sub(r"\(\d+(?:\s*,\s*\d+)*\)", "", clean(authors)).rstrip(".")
        display_authors = "; ".join(display_authors.split(", "))
        abstract_parts = []
        for paragraph in body:
            if re.match(r"^(DOI:|PMID:|PMCID:|Conflict of interest statement:)", paragraph):
                break
            if not paragraph.startswith(("Author information:", "Erratum in", "Comment in", "Comment on", "Update of", "Retraction in", "Retraction of")):
                abstract_parts.append(clean(paragraph))
        venue = re.split(r"\.\s*(?=(?:19|20)\d{2})", clean(citation), maxsplit=1)[0]
        record = Record(
            "PubMed", file_number, index + 1, pmids[0], title, display_authors,
            citation, venue, doi[0] if doi else "", pmids[0], "\n\n".join(abstract_parts),
            f"https://pubmed.ncbi.nlm.nih.gov/{pmids[0]}/", "; ".join(notices + ([language_note] if language_note else [])),
            {"citation": citation, "numbered_record": text[start.start():end].rstrip("\n")},
        )
        first = display_authors.split(";", 1)[0]
        record.surname = normalize(re.sub(r"\s+[A-Z]{1,6}(?:\s+[A-Z]{1,3})?$", "", first))
        records.append(record)
    return records


def conflicts(a, b):
    return bool((a.doi and b.doi and a.doi != b.doi)
                or (a.pmid and b.pmid and a.pmid != b.pmid))


def author_agrees(a, b):
    return bool(a.surname and a.surname == b.surname)


def year_agrees(a, b):
    return bool(a.year and b.year and abs(int(a.year) - int(b.year)) <= 1)


def title_similarity(a, b):
    return SequenceMatcher(None, a.key, b.key, autojunk=False).ratio()


def reconcile(records):
    owner = list(range(len(records)))
    groups = {i: [i] for i in owner}
    edges = []
    candidates = {}

    def add_candidate(i, j, reason):
        candidates[tuple(sorted((i, j)))] = reason

    def merge(i, j, method, reviewed=False):
        left, right = owner[i], owner[j]
        if left == right:
            return
        if not reviewed and any(conflicts(records[k], records[l]) for k in groups[left] for l in groups[right]):
            add_candidate(i, j, "Conflicting DOI or PMID across matched records")
            return
        left, right = sorted((left, right))
        for index in groups.pop(right):
            groups[left].append(index)
            owner[index] = left
        edges.append((i, j, method))

    for attribute in ("doi", "pmid", "title_keys"):
        buckets = defaultdict(list)
        for i, record in enumerate(records):
            values = record.title_keys if attribute == "title_keys" else {getattr(record, attribute)}
            for value in sorted(values - {""}):
                buckets[value].append(i)
        for indices in buckets.values():
            for i, j in combinations(indices, 2):
                if owner[i] == owner[j]:
                    continue
                a, b = records[i], records[j]
                if conflicts(a, b):
                    add_candidate(i, j, "Conflicting DOI or PMID")
                elif attribute != "title_keys":
                    score = title_similarity(a, b)
                    if not a.key or not b.key or a.identity_keys & b.identity_keys or score >= .84 or (author_agrees(a, b) and score >= .65):
                        merge(i, j, attribute.upper())
                    else:
                        add_candidate(i, j, "Shared identifier with divergent titles")
                elif (author_agrees(a, b) and year_agrees(a, b)) or (
                    a.year and a.year == b.year and a.venue_key
                    and a.venue_key == b.venue_key and (not a.surname or not b.surname)
                    and len(a.key) >= 30
                ):
                    merge(i, j, "Normalized title with corroborating metadata")
                else:
                    add_candidate(i, j, "Same normalized title without corroborating metadata")

    by_export_row = {(record.file_number, record.row): i for i, record in enumerate(records)}
    for left, right, reason in REVIEWED_MATCHES:
        merge(by_export_row[left], by_export_row[right], "Reviewed: " + reason, reviewed=True)

    surname_buckets = defaultdict(list)
    prefix_buckets = defaultdict(list)
    for i, record in enumerate(records):
        if record.surname:
            surname_buckets[record.surname].append(i)
        if len(record.key) >= 32:
            prefix_buckets[record.key[:32]].append(i)
    for buckets, same_author in ((surname_buckets, True), (prefix_buckets, False)):
        for indices in buckets.values():
            for i, j in combinations(indices, 2):
                if owner[i] == owner[j] or (i, j) in candidates:
                    continue
                a, b = records[i], records[j]
                if not year_agrees(a, b):
                    continue
                ratio = title_similarity(a, b)
                subtitle = same_author and min(len(a.key), len(b.key)) >= 30 and (
                    a.key.startswith(b.key) or b.key.startswith(a.key))
                if subtitle or ratio >= (.87 if same_author else .94):
                    add_candidate(i, j, "Similar title" + (" with same first author" if same_author else ""))
    return owner, groups, edges, {pair: reason for pair, reason in candidates.items()
                                 if owner[pair[0]] != owner[pair[1]]}


def article_payload(article_id, items):
    priority = {"Scopus": 1, "Web of Science": 2, "PubMed": 3}
    ranked = sorted(items, key=lambda x: (priority.get(x.source, 4), x.row))

    def best(key):
        return next((getattr(item, key) for item in ranked if getattr(item, key)), "")

    sources = list(dict.fromkeys(item.source for item in items))
    abstracts = {}
    for item in items:
        if item.abstract:
            key = clean(item.abstract)
            if key not in abstracts:
                abstracts[key] = {"source": item.source, "text": item.abstract, "url": item.url}
            elif item.source not in abstracts[key]["source"].split("; "):
                abstracts[key]["source"] += "; " + item.source
    doi = best("doi")
    data = {
        "Joint ID": article_id, "Title": best("title"), "Authors": best("authors"),
        "Year": int(best("year")) if best("year") else None, "Journal / venue": best("venue"),
        "DOI": doi, "PMID": best("pmid"), "Publication type": best("kind"),
        "Preferred record URL": best("url"),
        "Published version URL": "https://doi.org/" + doi if doi else "",
        "Retrieved from": "; ".join(sources), "Source count": len(sources),
        "Source record IDs": "; ".join(f"{r.source}: {r.source_id or r.row}" for r in items),
        "Record occurrences": len(items),
        "Publication pool": "Published / type unverified",
        "Metadata availability": "Abstract available" if abstracts else "No abstract exported",
        "Eligibility decision": "Awaiting evidence", "Primary reason code": "",
        "Decision rationale": "", "Screened date": "",
        **dict.fromkeys(CRITERIA, "Unclear"),
    }
    return {
        "id": article_id, "data": data, "original": {"Eligibility decision": "Awaiting evidence"},
        "abstracts": list(abstracts.values()), "notes": "", "studyId": "",
        "publicationStatus": "Not tracked", "exclusionStage": "Not recorded",
        "screeningStage": "Primary screening", "secondaryReviewStatus": "Reviewed",
        "retrievalStatus": "Not applicable",
    }


REVIEW_SCHEMA = """
CREATE TABLE articles (id TEXT PRIMARY KEY, payload TEXT NOT NULL, revision INTEGER NOT NULL DEFAULT 0);
CREATE TABLE settings (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE history (
    seq INTEGER PRIMARY KEY AUTOINCREMENT, article_id TEXT NOT NULL REFERENCES articles(id),
    timestamp TEXT NOT NULL, previous TEXT NOT NULL, current TEXT NOT NULL
);
CREATE TABLE fulltexts (
    id TEXT PRIMARY KEY, article_id TEXT NOT NULL REFERENCES articles(id), metadata TEXT NOT NULL
);
CREATE TABLE source_exports (
    id INTEGER PRIMARY KEY, filename TEXT NOT NULL, interface TEXT NOT NULL,
    sha256 TEXT NOT NULL, record_count INTEGER NOT NULL, original_zlib BLOB NOT NULL
);
CREATE TABLE source_records (
    id INTEGER PRIMARY KEY, article_id TEXT NOT NULL REFERENCES articles(id),
    export_id INTEGER NOT NULL REFERENCES source_exports(id), source TEXT NOT NULL,
    row_number INTEGER NOT NULL, source_id TEXT, title TEXT NOT NULL, authors TEXT,
    year TEXT, venue TEXT, doi TEXT, pmid TEXT, url TEXT, raw_json TEXT NOT NULL,
    UNIQUE (export_id, row_number)
);
CREATE INDEX source_records_article ON source_records(article_id);
CREATE TABLE dedup_matches (
    left_id INTEGER REFERENCES source_records(id), right_id INTEGER REFERENCES source_records(id),
    method TEXT NOT NULL, PRIMARY KEY (left_id, right_id)
);
CREATE TABLE duplicate_candidates (
    left_id INTEGER REFERENCES source_records(id), right_id INTEGER REFERENCES source_records(id),
    reason TEXT NOT NULL, PRIMARY KEY (left_id, right_id)
);
"""

def build(input_dir, db_path):
    if db_path.exists():
        raise FileExistsError(f"Database already exists: {db_path}. Use a fresh output path.")
    csv.field_size_limit(20_000_000)
    originals, records = [], []
    for file_number, (source, filename) in enumerate(INPUTS.items(), 1):
        blob = (input_dir / filename).read_bytes()
        text = blob.decode("utf-8-sig")
        if source == "PubMed":
            parsed = parse_pubmed(text, file_number)
        elif source == "Web of Science":
            parsed = parse_wos(text, file_number)
        else:
            parsed = parse_csv(text, source, file_number)
        if not parsed or any(not record.title for record in parsed):
            raise ValueError(f"Missing titles or records in {filename}")
        originals.append((file_number, filename, source, sha256(blob).hexdigest(),
                          len(parsed), zlib.compress(blob)))
        records.extend(parsed)

    owner, groups, edges, candidates = reconcile(records)
    ids = {root: f"R{i:04d}" for i, root in enumerate(sorted(groups), 1)}
    article_ids = [ids[root] for root in owner]
    summary = {
        "sources": dict(Counter(record.source for record in records)),
        "identified": len(records), "deduplicated": len(groups),
        "duplicatesRemoved": len(records) - len(groups),
        "matchMethods": dict(Counter(
            "Reviewed metadata match" if method.startswith("Reviewed: ") else method
            for _, _, method in edges
        )),
        "candidatePairs": len(set(tuple(sorted((article_ids[i], article_ids[j]))) for i, j in candidates)),
    }
    temp = db_path.with_suffix(".building")
    if temp.exists():
        raise FileExistsError(f"Temporary database already exists: {temp}")
    with sqlite3.connect(temp) as db:
        db.execute("PRAGMA foreign_keys=ON")
        db.executescript(REVIEW_SCHEMA)
        db.executemany("INSERT INTO articles(id,payload) VALUES (?,?)", [
            (ids[root], json.dumps(article_payload(ids[root], [records[i] for i in sorted(indices)]),
                                   ensure_ascii=False))
            for root, indices in groups.items()
        ])
        db.executemany("INSERT INTO source_exports VALUES (?,?,?,?,?,?)", originals)
        db.executemany("INSERT INTO source_records VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)", [
            (i+1, article_ids[i], r.file_number, r.source, r.row, r.source_id, r.title, r.authors,
             r.year, r.venue, r.doi, r.pmid, r.url, json.dumps(r.raw, ensure_ascii=False))
            for i, r in enumerate(records)
        ])
        db.executemany("INSERT INTO dedup_matches VALUES (?,?,?)",
                       [(i+1, j+1, method) for i, j, method in edges])
        db.executemany("INSERT INTO duplicate_candidates VALUES (?,?,?)",
                       [(i+1, j+1, reason) for (i, j), reason in sorted(candidates.items())])
        db.execute("INSERT INTO settings VALUES ('import_summary',?)", (json.dumps(summary),))
        if db.execute("PRAGMA foreign_key_check").fetchall():
            raise ValueError("Broken record provenance references")
    temp.rename(db_path)
    return summary


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("input_dir", type=Path)
    parser.add_argument("--db", type=Path, default=ROOT / "review.sqlite3")
    args = parser.parse_args()
    print(json.dumps(build(args.input_dir, args.db), indent=2))
