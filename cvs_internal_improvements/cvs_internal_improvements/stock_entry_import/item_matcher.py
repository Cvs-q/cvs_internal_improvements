"""
Deterministic Item matching against the live Item master.

Order of evidence:
1. Item Code printed on the document, validated against Item.
2. Saved alias (CVS Item Matching Alias) from a previous manual selection.
3. Batch ID: a Batch belongs to exactly one Item (used if it fits the description).
4. The description, scored by how much of it an Item covers. Printed specs
   (dimensions, sizes, grade, material, known Brand) are hard filters: a
   conflicting Item is excluded, never merely down-scored. Anything missing
   from either side is neutral, but a spec the Item has and the paper doesn't print
   (e.g. dimensions) keeps the match from being auto-accepted. Numbers are compared
   with their units (25mm is not 25cm; 2m is 2000mm). The paper's UOM nudges the score.
   Saved aliases and Batch matches are re-checked against the printed description
   and flagged, never silently trusted, when they conflict.

The company's Excel item list (newest "*Item List*.xlsx" in the app's doc folder; sheets Accessories and
Coil) is the PRIORITY source: descriptions are matched against its item names first, and only when nothing on
it fits against the whole Item master. Its Batch -> Item pairs are used when a Batch is not in ERPNext, and
a Batch ID misread by a character or two (0/O, 1/I, 5/S, 8/B...) is resolved to the closest known Batch.
Items that are only on the Excel list (not yet in ERPNext) are matched too, but never trusted silently: the row
is flagged so the Item can be created in ERPNext first.
Otherwise only Item Codes that exist (and are enabled) in Item are returned.
"""

import glob
import itertools
import os
import re
from collections import defaultdict

import frappe
from frappe.utils import flt
from rapidfuzz import fuzz, process

AUTO_SELECT_THRESHOLD = 90  # score >= this with no close rival -> auto-select
REVIEW_THRESHOLD = 70  # score >= this -> suggest, but flag for review
CLOSE_CANDIDATE_MARGIN = 8  # candidates this close to the top score are a tie
SUGGESTIONS_KEPT = 10  # candidates offered first in the Item Code dropdown
NOTE_CANDIDATES = 5  # candidates named in Match Notes
TYPO_CUTOFF = 80  # similarity needed to fix a misread word (5+ letters) from the Item vocabulary
SHORT_TYPO_CUTOFF = 70  # ...for a short (4-letter) word or a cut-short one such as "conn" for "corner"
UOM_BONUS = 5  # +/- when the paper's UOM is / is not configured on the Item
NUMBER_WEIGHT = 1.5  # scoring weights: a number or Brand matters more than a material/FR attribute,
BRAND_WEIGHT = 1.5
TYPE_WEIGHT = 3.0  # ...and the type word (corner, flange, coil) matters most
HINT_MIN_SCORE = 40  # closest-but-conflicting Items below this are not worth showing

_NUM = r"\d+(?:\.\d+)?"
_UNIT = r"(?:\s*(mm|cm|ml|m|l)(?![a-wyz]))?"
# 0.8x1219, 12mmX3m, 3X25mmX30m -> dimension groups; groups 1/3/5 are the numbers, 2/4/6 their units
_DIM_RE = re.compile(rf"({_NUM}){_UNIT}\s*[x×]\s*({_NUM}){_UNIT}(?:\s*[x×]\s*({_NUM}){_UNIT})?")
_SIZE_RE = re.compile(rf"(?<![\w.])({_NUM})(mm|cm|ml|m|l)?(?![\w.])")  # 20mm, 38ml, or a bare 20
_TOKEN_RE = re.compile(rf"{_NUM}|[a-z]+")
_WORD_RE = re.compile(r"[a-z0-9]+")
# Grades incl. coating grades: G90, Z275, AZ200, SS304, SS316L, MS...
_GRADE_RE = re.compile(r"\b(g\d{2,3}|a?z\d{2,3}|ss\d{3}l?|ms\d{2,3})\b")

# Equivalent material names -> one canonical code (longer phrases first).
_MATERIAL_SYNONYMS = (
	(r"\bstainless steel\b|\bstainless\b", "ss"),
	(r"\bhot[ -]?dip galvani[sz]ed\b|\bgalvani[sz]ed iron\b|\bgalvani[sz]ed\b|\bhdg\b|\bg\.\s?i\b", "gi"),
	(r"\bmild steel\b", "ms"),
	(r"\balumin(?:i)?um\b", "al"),
)
_MATERIALS = {"gi", "ss", "ms", "al"}
_ATTRIBUTE_WORDS = _MATERIALS | {"fr"}  # words that describe an Item without naming what it is
# unit -> (kind, size of one unit in the kind's base unit: mm for lengths, ml for volumes)
_UNIT_BASE = {"mm": ("len", 1.0), "cm": ("len", 10.0), "m": ("len", 1000.0), "ml": ("vol", 1.0), "l": ("vol", 1000.0)}
SPEC_TOLERANCE = 0.01  # numbers closer than this (in base units) are the same
_UNIT_WORDS = {"mm", "cm", "ml", "sqm", "nos", "pcs", "pc", "ea", "pkt", "roll", "tube", "ton", "lm", "kg"}
_STOPWORDS = {"the", "and", "for", "with", "of", "to", "in", "on", "std", "standard", "item"}

_ITEM_FIELDS = ["item_code", "item_name", "stock_uom", "brand", "disabled"]
_ITEM_SPEC_FIELDS = ["grade", "size", "guage"]  # site custom fields, used only if present


# --------------------------------------------------------------------------
# Text -> comparable tokens
# --------------------------------------------------------------------------

def _num(s):
	return s.rstrip("0").rstrip(".") if "." in s else s


def normalize_description(text, keep_units=False):
	"""Make "1.00 X 1219 mm", "1.0x1219mm", "G.I" and "Galvanized" compare equal.

	The default form drops the units inside dimensions ("12mmx3m" -> "12x3"), which keeps alias keys
	and word tokens stable. keep_units=True keeps them, for comparing specs.
	"""
	if not text:
		return ""
	t = re.sub(r"\s+", " ", str(text).strip().lower()).replace("×", "x")
	t = re.sub(r"(\d)\s+(mm|cm|ml|m|sqm)\b", r"\1\2", t)
	for pattern, code in _MATERIAL_SYNONYMS:
		t = re.sub(pattern, code, t)
	t = re.sub(r"\bss\s+(\d{3}l?)\b", r"ss\1", t)  # "stainless steel 316l" -> "ss316l"
	t = re.sub(r"\bfire[ -]?rated\b", "fr", t)
	if not keep_units:
		t = _DIM_RE.sub(lambda m: "x".join(_num(m.group(i)) for i in (1, 3, 5) if m.group(i)), t)
	t = re.sub(_NUM, lambda m: _num(m.group()), t)
	t = re.sub(r"[,;]+", " ", t)
	return re.sub(r"\s+", " ", t).strip()


# Shop-floor shorthand written before a size: "PC 30" = pocket corner, "OC30" / "OF 40" = open corner / flange.
# Applied to word comparison only (not to saved alias keys).
_SHORTHAND = ((re.compile(r"\bpc\s?(?=\d)"), "pocket "), (re.compile(r"\b(?:oc|of)\s?(?=\d)"), "open "))


def _expand_shorthand(normalized):
	for pattern, word in _SHORTHAND:
		normalized = pattern.sub(word, normalized)
	return normalized


def _stem(word):
	return word[:-1] if len(word) >= 5 and word.endswith("s") and not word.endswith("ss") else word


def _tokens(normalized):
	"""Words and numbers, split at letter/digit boundaries: "gi-fr20-safe4" -> gi, fr, 20, safe, 4."""
	out = set()
	for t in _TOKEN_RE.findall(normalized):
		if t[0].isdigit():
			out.add(_num(t))
		elif len(t) >= 2 and t not in _UNIT_WORDS and t not in _STOPWORDS:
			out.add(_stem(t))
	return out


def _brand_re():
	"""Regex of all Brand master names, built once per request."""
	if not hasattr(frappe.local, "cvs_brand_re"):
		names = sorted(
			{normalize_description(b) for b in frappe.get_all("Brand", pluck="name")} - {""}, key=len, reverse=True
		)
		frappe.local.cvs_brand_re = (
			re.compile(r"\b(" + "|".join(re.escape(n) for n in names) + r")\b") if names else None
		)
	return frappe.local.cvs_brand_re


def _qty(number, unit=None):
	"""A printed number as (as written, kind, in base units): "2m" -> (2.0, "len", 2000.0); a bare "2" has kind None."""
	kind, factor = _UNIT_BASE.get(unit, (None, 1.0))
	raw = float(number)
	return (raw, kind, raw * factor)


def _spec_tokens(text, brand=None, explicit_sizes_only=False):
	"""Comparable specs of a description or Item name. Numbers keep their units (see _qty)."""
	normalized = normalize_description(text, keep_units=True)
	words = set(_WORD_RE.findall(normalized))
	grades = set(_GRADE_RE.findall(normalized))
	brand_re = _brand_re()
	brands = set(brand_re.findall(normalized)) if brand_re else set()
	if brand:
		brands.add(normalize_description(brand))
	return {
		"dims": [[_qty(m.group(i), m.group(i + 1)) for i in (1, 3, 5) if m.group(i)] for m in _DIM_RE.finditer(normalized)],
		"sizes": [_qty(n, unit) for n, unit in _SIZE_RE.findall(normalized) if unit or not explicit_sizes_only],
		"grades": grades,
		"materials": (words & _MATERIALS) | {g[:2] for g in grades if g[:2] in ("ss", "ms")},
		"brands": brands,
	}


def _same_qty(a, b):
	"""Two printed numbers are equal. With units on both they must be the same kind (mm/cm/m, not ml) and equal
	once converted; a bare number (no unit written) equals the other's figure as written or converted."""
	(a_raw, a_kind, a_base), (b_raw, b_kind, b_base) = a, b
	if a_kind and b_kind:
		return a_kind == b_kind and abs(a_base - b_base) <= SPEC_TOLERANCE
	return (
		abs(a_raw - b_raw) <= SPEC_TOLERANCE
		or (a_kind and abs(a_base - b_raw) <= SPEC_TOLERANCE)
		or (b_kind and abs(b_base - a_raw) <= SPEC_TOLERANCE)
	)


def _same_dims(a, b):
	"""Same dimensions in any order (0.8x1219 is 1219x0.8), element by element."""
	return len(a) == len(b) and any(all(_same_qty(x, y) for x, y in zip(a, order)) for order in itertools.permutations(b))


def _contradiction(paper, cand):
	"""Why the candidate conflicts with what is printed, or "" if it doesn't. Missing data is neutral."""
	if paper["dims"] and cand["dims"] and not any(_same_dims(a, b) for a in paper["dims"] for b in cand["dims"]):
		return "dimensions differ"
	cand_numbers = cand["sizes"] + [q for d in cand["dims"] for q in d]
	if cand_numbers and paper["sizes"]:
		with_units = [q for q in paper["sizes"] if q[1]]
		# Every printed size with a unit must be on the Item (0.6mm must not pass because 1219mm matches);
		# bare numbers are only a hint, so one of them in common is enough.
		missing = (
			any(not any(_same_qty(p, c) for c in cand_numbers) for p in with_units)
			if with_units
			else not any(_same_qty(p, c) for p in paper["sizes"] for c in cand_numbers)
		)
		if missing:
			return "size differs"
	for key, label in (("grades", "grade"), ("materials", "material"), ("brands", "brand")):
		if paper[key] and cand[key] and not (paper[key] & cand[key]):
			return f"{label} differs"
	return ""


def _unverified(paper, cand):
	"""What the Item specifies that the paper never prints. That is unknown, not a match: it can't be auto-accepted."""
	if cand["dims"] and not paper["dims"]:
		return "the Item's dimensions are not printed on the document"
	if cand["sizes"] and not paper["sizes"] and not paper["dims"]:
		return "the Item's size is not printed on the document"
	return ""


# --------------------------------------------------------------------------
# Item master index (built once per request)
# --------------------------------------------------------------------------

def _item_fields():
	meta = frappe.get_meta("Item")
	return _ITEM_FIELDS + [f for f in _ITEM_SPEC_FIELDS if meta.has_field(f)]


def _candidate_text(item):
	# Structured spec fields are more reliable than the name alone.
	parts = [item.get("item_name") or "", item.get("grade") or "", item.get("size") or ""]
	if item.get("guage"):
		parts.append("%gmm" % float(item["guage"]))
	return " ".join(parts)


def _entry(item, alt_uoms, text=None):
	text = text or _candidate_text(item)
	return frappe._dict(
		item=item,
		tokens=_tokens(_expand_shorthand(normalize_description(text))),
		spec=_spec_tokens(text, item.brand, explicit_sizes_only=True),
		uoms=alt_uoms | {(item.stock_uom or "").lower()},
	)


EXCEL_PATTERN = "*Item List*.xlsx"
_excel_cache = {}  # path -> (mtime, items, batches)


def _excel_path():
	"""The newest item list in the app's doc folder (so a revised file simply replaces the old one)."""
	files = glob.glob(os.path.join(frappe.get_app_path("cvs_internal_improvements"), "..", "doc", EXCEL_PATTERN))
	files = [f for f in files if not os.path.basename(f).startswith("~$")]  # skip Excel lock files
	return max(files, key=os.path.getmtime) if files else ""


def _excel_list():
	"""(items, batches) from the Excel item list: {item_code: item}, {BATCH ID (upper case): item_code}.
	Reads every sheet that has an "Item" column and an "Item Name" or "Description" column.
	Empty when the file is missing or unreadable, so matching simply falls back to ERPNext alone."""
	path = os.path.normpath(_excel_path()) if _excel_path() else ""
	try:
		mtime = os.path.getmtime(path)
	except OSError:
		return {}, {}
	cached = _excel_cache.get(path)
	if cached and cached[0] == mtime:
		return cached[1], cached[2]

	items, batches = {}, {}
	try:
		import openpyxl

		wb = openpyxl.load_workbook(path, read_only=True, data_only=True)
		for ws in wb.worksheets:
			rows = ws.iter_rows(values_only=True)
			header = [str(c or "").strip().lower() for c in next(rows, [])]
			name_col = next((n for n in ("item name", "description") if n in header), None)
			if "item" not in header or not name_col:
				continue
			col = {n: header.index(n) for n in ("item", name_col, "stock uom", "uom", "batch") if n in header}
			for r in rows:
				code = str(r[col["item"]]).strip() if r[col["item"]] is not None else ""
				name = str(r[col[name_col]] or "").strip()
				if not code or not name or code.lower() == "total":
					continue
				uom = next((str(r[col[k]]).strip() for k in ("stock uom", "uom") if k in col and r[col[k]]), "")
				items.setdefault(code, frappe._dict(
					item_code=code, item_name=name, stock_uom=uom, brand=None, disabled=0, from_excel=True,
				))
				if "batch" in col and r[col["batch"]]:
					batches.setdefault(str(r[col["batch"]]).strip().upper(), code)
		wb.close()
	except Exception:
		frappe.log_error(title="CVS Stock Entry Import: could not read the Excel item list")
		return {}, {}
	_excel_cache[path] = (mtime, items, batches)
	return items, batches


def _alt_uoms():
	alt_uoms = defaultdict(set)
	for r in frappe.get_all("UOM Conversion Detail", filters={"parenttype": "Item"}, fields=["parent", "uom"], limit_page_length=0):
		alt_uoms[r.parent].add((r.uom or "").lower())
	return alt_uoms


def _excel_entries():
	"""Matching entries for the Excel list: (entries, vocab). The Excel name is what is compared (it is the
	company's own wording); the returned Item is the ERPNext record when there is one, else the Excel row.
	Items disabled in ERPNext are left out."""
	if not hasattr(frappe.local, "cvs_excel_entries"):
		items, _ = _excel_list()
		entries = []
		if items:
			db = {
				r.item_code: r
				for r in frappe.get_all("Item", filters={"name": ["in", list(items)]}, fields=_item_fields(), limit_page_length=0)
			}
			alt_uoms = _alt_uoms()
			for code, xl in items.items():
				record = db.get(code)
				if record and record.disabled:
					continue
				entries.append(_entry(record or xl, alt_uoms[code], text=xl.item_name))
		vocab = _vocabulary(entries)
		frappe.local.cvs_excel_entries = (entries, vocab)
	return frappe.local.cvs_excel_entries


def _index():
	if not hasattr(frappe.local, "cvs_item_index"):
		alt_uoms = _alt_uoms()
		items = frappe.get_all(
			"Item", filters={"disabled": 0, "is_stock_item": 1}, fields=_item_fields(), limit_page_length=0
		)
		entries = [_entry(it, alt_uoms[it.item_code]) for it in items]
		vocab = _vocabulary(entries)
		frappe.local.cvs_item_index = (entries, vocab)
	return frappe.local.cvs_item_index


def find_item(item_code):
	code = (item_code or "").strip()
	if not code:
		return None
	item = frappe.db.get_value("Item", code, _item_fields(), as_dict=True)
	if item:
		return item if not item.disabled else None
	return _excel_list()[0].get(code)  # on the Excel list but not in ERPNext (flagged in _result)


def _find_alias(normalized):
	return find_item(
		frappe.db.get_value("CVS Item Matching Alias", {"normalized_description": normalized, "active": 1}, "item_code")
	)


def _batch_item(batch_id):
	batch = frappe.db.get_value("Batch", (batch_id or "").strip(), ["item", "disabled"], as_dict=True) if batch_id else None
	if batch:
		return find_item(batch.item) if not batch.disabled else None
	return find_item(_excel_batch_item(batch_id))


def _excel_batch_item(batch_id):
	"""Item code the Excel list gives for a Batch that is not in ERPNext, else ""."""
	return _excel_list()[1].get((batch_id or "").strip().upper(), "")


# Characters handwriting confuses: compared as the same when looking for a Batch ID that was misread.
_CONFUSABLE = str.maketrans("OQILSBZ", "0011582")


def _canon_batch(batch_id):
	return re.sub(r"[^A-Z0-9]", "", (batch_id or "").upper()).translate(_CONFUSABLE)


def _known_batches():
	"""({UPPER ID: name to use}, {look-alike key: {UPPER IDs}}) over ERPNext Batches and the Excel list."""
	if not hasattr(frappe.local, "cvs_known_batches"):
		names = {n.upper(): n for n in frappe.get_all("Batch", filters={"disabled": 0}, pluck="name", limit_page_length=0)}
		for upper in _excel_list()[1]:
			names.setdefault(upper, upper)
		by_canon = defaultdict(set)
		for upper in names:
			by_canon[_canon_batch(upper)].add(upper)
		frappe.local.cvs_known_batches = (names, by_canon)
	return frappe.local.cvs_known_batches


def _resolve_batch(batch_id):
	"""(batch id to use, whether it was corrected). A Batch ID that exists is kept as is. One that doesn't
	(handwriting: 0/O, 1/I, 5/S, 8/B ...) is replaced by the known Batch it is unmistakably meant to be:
	the same once look-alike characters are ignored, or a single very close one. Ambiguous -> unchanged."""
	batch_id = (batch_id or "").strip()
	if not batch_id or frappe.db.exists("Batch", batch_id) or batch_id.upper() in _excel_list()[1]:
		return batch_id, False
	names, by_canon = _known_batches()
	key = _canon_batch(batch_id)
	if len(by_canon.get(key, ())) == 1:
		return names[next(iter(by_canon[key]))], True
	if len(key) >= 6:
		hits = process.extract(key, list(by_canon), scorer=fuzz.ratio, score_cutoff=90, limit=2)
		if hits and (len(hits) == 1 or hits[0][1] - hits[1][1] >= 4) and len(by_canon[hits[0][0]]) == 1:
			return names[next(iter(by_canon[hits[0][0]]))], True
	return batch_id, False


def _resembles(normalized, entry):
	"""Whether the description names the same kind of thing as the Item: a type word in common (e.g. flange,
	coil), allowing for a misread word. Attribute words like GI/FR don't count; no type word at all is neutral."""
	words = {t for t in _tokens(_expand_shorthand(normalized)) if t.isalpha() and t not in _ATTRIBUTE_WORDS}
	if not words:
		return True
	names = {t for t in entry.tokens if t.isalpha()}
	return any(
		w in names or (len(w) >= 5 and process.extractOne(w, names, scorer=fuzz.ratio, score_cutoff=TYPO_CUTOFF))
		for w in words
	)


def conversion_factor(item_code, uom, stock_uom=None):
	"""Stock UOM units in one `uom` of the Item: its own UOM table (or its template's), else the global UOM
	Conversion Factor. None when neither defines it - ERPNext would quietly use 1, which would issue
	20 Sqm of a Ton item as 20 Ton."""
	item = frappe.db.get_value("Item", item_code, ["stock_uom", "variant_of"], as_dict=True)
	if not item:
		return None
	stock_uom = stock_uom or item.stock_uom
	if not uom or uom.lower() == (stock_uom or "").lower():
		return 1.0
	factor = frappe.db.get_value(
		"UOM Conversion Detail",
		{"parenttype": "Item", "parent": ["in", [item_code, item.variant_of or item_code]], "uom": uom},
		"conversion_factor",
	)
	if not factor:
		from erpnext.stock.doctype.item.item import get_uom_conv_factor

		factor = get_uom_conv_factor(item_uom(uom), stock_uom)
	return flt(factor) or None


def item_uom(uom):
	"""The stored name of a UOM (the paper may write "sqm" for "Sqm")."""
	return frappe.db.get_value("UOM", uom, "name") or uom


# --------------------------------------------------------------------------
# Matching
# --------------------------------------------------------------------------

def _result(item, status, confidence, notes, alternatives=()):
	"""alternatives: [(item, reason)] named in the notes and offered first in the Item Code dropdown."""
	if alternatives:
		notes += " " + "; ".join(
			f"{a.item_code} ({a.item_name})" + (f" [{why}]" if why else "") for a, why in alternatives[:NOTE_CANDIDATES]
		)
	excel_only = ""
	if item and item.get("from_excel"):
		# The right Item per the Excel list, but it does not exist in ERPNext: the Item Code link cannot hold it
		# (saving would fail with "Could not find Item Code"), so it stays blank and the user is told why.
		excel_only = f"{item.item_code} ({item.item_name})"
		notes = (
			f"ERROR: Item {excel_only} matches this row on the Excel item list, but it is NOT in ERPNext. "
			"Create it in the Item master, then run Match Again or select it. " + notes
		)
		item, status = None, "No Match"
	return {
		"excel_only": excel_only,
		"item_code": item.item_code if item else "",
		"item_name": item.item_name if item else "",
		"stock_uom": item.stock_uom if item else "",
		"match_status": status,
		"match_confidence": round(confidence),
		"match_notes": notes.strip(),
		"suggested_items": "\n".join(a.item_code for a, _ in alternatives[:SUGGESTIONS_KEPT]),
	}


def _hand_similarity(a, b, **kwargs):
	"""How alike a (possibly misread or cut-short) handwritten word and a known word are. Also compares against
	the start of the known word, so "conn" / "corn" find "corner"; a full-word match still scores higher."""
	return max(fuzz.ratio(a, b), 0.97 * fuzz.ratio(a, b[: len(a)]))


def _vocabulary(entries):
	"""Words of the Items, most common first, so that among equally close words the usual one is chosen."""
	counts = defaultdict(int)
	for e in entries:
		for t in e.tokens:
			if t.isalpha() and len(t) >= 4:
				counts[t] += 1
	return sorted(counts, key=lambda w: (-counts[w], w))


def common_words(limit=60):
	"""The most used descriptive words on the Excel item list (corner, flange, pocket ...): a spelling guide
	that is given to the AI so unclear handwriting is read as a real item word."""
	entries, _ = _excel_entries()
	return [w for w in _vocabulary(entries) if w not in _STOPWORDS and w not in _UNIT_WORDS][:limit]


def _paper_weights(normalized, vocab, brands):
	"""Token -> weight for the paper description, with misread words corrected from the Item vocabulary."""
	known, weights, alts = set(vocab), {}, {}
	brand_words = {w for b in brands for w in _TOKEN_RE.findall(b)}
	for t in _tokens(_expand_shorthand(normalized)):
		if t[0].isdigit():
			weights[t] = NUMBER_WEIGHT
			continue
		if len(t) >= 4 and t not in known:
			hits = process.extract(
				t, vocab, scorer=_hand_similarity, limit=4,
				score_cutoff=TYPO_CUTOFF if len(t) >= 5 else SHORT_TYPO_CUTOFF,
			)
			if hits:
				# Handwriting can be read more than one way ("conn": corner or connector?): the best reading
				# counts, and any other close reading counts too, so the rest of the row decides.
				alts[hits[0][0]] = {w for w, score, _ in hits[1:] if score >= hits[0][1] - 30}
				t = hits[0][0]
		weights[t] = 1.0 if t in _ATTRIBUTE_WORDS else BRAND_WEIGHT if t in brand_words else TYPE_WEIGHT
	return weights, alts


def _match_description(description, uom):
	"""The Excel item list has priority: its (company-worded) item names are searched first, and the whole
	Item master only when nothing on that list fits."""
	excel_entries, excel_vocab = _excel_entries()
	db_entries, db_vocab = _index()
	if excel_entries:
		result = _match_entries(description, uom, excel_entries, list(dict.fromkeys(excel_vocab + db_vocab)))
		if result["item_code"] or result["excel_only"]:
			result["match_notes"] += " Matched from the Excel item list."
			return result
	return _match_entries(description, uom, db_entries, db_vocab)


def _match_entries(description, uom, entries, vocab):
	normalized = normalize_description(description)
	paper = _spec_tokens(description)
	weights, alts = _paper_weights(normalized, vocab, paper["brands"])
	total = sum(weights.values())
	words = {t for t in weights if not t[0].isdigit()}
	uom = (uom or "").strip().lower()

	scored, rejected = [], []
	for e in entries:
		if not total or (words and not any(t in e.tokens or alts.get(t, set()) & e.tokens for t in words)):
			continue
		score = 100 * sum(w for t, w in weights.items() if t in e.tokens or alts.get(t, set()) & e.tokens) / total
		if uom:
			score += UOM_BONUS if uom in e.uoms else -UOM_BONUS
		reason = _contradiction(paper, e.spec)
		(rejected if reason else scored).append((max(0.0, min(100.0, score)), e, reason))

	for group in (scored, rejected):
		group.sort(key=lambda s: (-s[0], len(s[1].tokens)))

	if scored and scored[0][0] >= REVIEW_THRESHOLD:
		top_score, top, _ = scored[0]
		close = [s for s in scored if top_score - s[0] <= CLOSE_CANDIDATE_MARGIN]
		if len(close) > 1:
			# Several Items fit equally: never show that as high confidence.
			# The most likely one is filled in (never silently trusted: it stays flagged for review).
			paper_material = bool(_MATERIALS & set(weights))
			close.sort(key=lambda s: (
				-s[0],
				0 if paper_material or "gi" in s[1].tokens else 1,  # galvanised is the usual default material
				1 if s[1].item.get("from_excel") else 0,  # an Item that exists in ERPNext beats an Excel-only one
				len(s[1].tokens),
			))
			return _result(
				close[0][1].item, "Multiple Matches", min(top_score, REVIEW_THRESHOLD - 1),
				f"{len(close)} Items fit equally well (e.g. Brand or type not printed); the first was filled in. "
				"Please check it, or select the correct one:",
				[(e.item, "") for _, e, _ in close],
			)
		if top_score >= AUTO_SELECT_THRESHOLD:
			if unknown := _unverified(paper, top.spec):
				return _result(
					top.item, "Possible Match", min(top_score, AUTO_SELECT_THRESHOLD - 1),
					f"Only candidate, but {unknown}. Please verify.",
				)
			return _result(top.item, "High Confidence", top_score, "Best match with no close alternative.")
		return _result(
			top.item, "Possible Match", top_score, "Best available match, below auto-accept. Please verify.",
			[(e.item, "") for _, e, _ in scored[:NOTE_CANDIDATES]],
		)

	closest = [s for s in sorted(scored[:3] + rejected[:3], key=lambda s: -s[0]) if s[0] >= HINT_MIN_SCORE][:NOTE_CANDIDATES]
	best = closest[0][0] if closest else 0
	note = (
		"No Item fits without conflicting with what is printed. Closest:" if closest
		else "No Item in ERPNext resembles this description."
	)
	return _result(None, "No Match", best, note, [(e.item, why) for _, e, why in closest])


def _match(item_code, description, uom, batch_id):
	normalized = normalize_description(description)
	item = find_item(item_code)
	if item:
		# The printed code is taken. Only when the printed description clearly contradicts that Item (so a
		# digit of the code was probably misread) is the row flagged for the user to confirm.
		if normalized and (conflict := _contradiction(_spec_tokens(description), _entry(item, set()).spec)):
			return _result(
				item, "Possible Match", 70,
				f"Item Code {item.item_code} exists, but the description conflicts with it ({conflict}). "
				"A digit of the code may have been misread. Please verify.",
			)
		return _result(item, "Exact Item Code", 100, "Item Code on the document exists in the Item master.")

	paper = _spec_tokens(description) if normalized else None
	batch_item = _batch_item(batch_id)

	alias_item = _find_alias(normalized) if normalized else None
	if alias_item:
		# A saved alias is a past human decision, but it is re-checked against this document.
		problems = []
		if conflict := _contradiction(paper, _entry(alias_item, set()).spec):
			problems.append(f"the description conflicts with it ({conflict})")
		if batch_item and batch_item.item_code != alias_item.item_code:
			problems.append(f"Batch {batch_id} belongs to {batch_item.item_code} ({batch_item.item_name})")
		if not problems:
			return _result(alias_item, "Exact Item Code", 98, "Matched via a saved alias from a previous manual selection.")
		return _result(
			alias_item, "Possible Match", 80,
			f"A saved alias points to this Item, but {'; '.join(problems)}. Please verify.",
		)

	batch_note = ""
	if batch_item:
		entry = _entry(batch_item, set())
		conflict = _contradiction(paper, entry.spec) if normalized else ""
		if not conflict:
			if not normalized or _resembles(normalized, entry):
				return _result(batch_item, "Batch Match", 96, f"Batch {batch_id} belongs to this Item.")
			return _result(
				batch_item, "Possible Match", 75,
				f"Batch {batch_id} belongs to this Item, but the description does not name the same kind of Item. Please verify.",
			)
		batch_note = (
			f"Batch {batch_id} belongs to {batch_item.item_code} ({batch_item.item_name}), "
			f"which conflicts with the description ({conflict})."
		)

	if not normalized:
		return _result(None, "No Match", 0, "No valid Item Code, Batch or description was extracted.")

	result = _match_description(description, uom)
	result["match_notes"] = f"{batch_note} {result['match_notes']}".strip()
	return result


def match_row(item_code_on_document, description, uom="", batch_id=""):
	"""Match one extracted row. Returns the Item (if any), status, notes, suggestions and a usable Batch."""
	raw_batch = (batch_id or "").strip()
	batch_id, batch_corrected = _resolve_batch(raw_batch)
	result = _match(item_code_on_document, description, uom, batch_id)
	notes = result["match_notes"]
	if batch_corrected:
		notes += f' Batch "{raw_batch}" does not exist; the closest known Batch "{batch_id}" was used. Please verify.'
		if result["match_status"] == "Batch Match":
			result["match_status"], result["match_confidence"] = "Possible Match", min(result["match_confidence"], 80)

	printed = (item_code_on_document or "").strip()
	if printed and printed != result["item_code"] and not result["excel_only"].startswith(printed + " "):
		notes = f'Item Code "{printed}" on the document was not found. {notes}'

	result["batch_no"] = ""
	batch_id = (batch_id or "").strip()
	if batch_id:
		batch_item_code = frappe.db.get_value("Batch", batch_id, "item")
		excel_batch = False
		if not batch_item_code and (batch_item_code := _excel_batch_item(batch_id)):
			excel_batch = True
			notes += f' Batch "{batch_id}" is on the Excel item list but is not in ERPNext yet.'
		if not batch_item_code:
			notes += f' Batch "{batch_id}" was not found. Please verify.'
		elif not result["item_code"]:
			notes += f' Batch "{batch_id}" belongs to Item {batch_item_code}.'
		elif batch_item_code != result["item_code"]:
			if f"Batch {batch_id} belongs to" not in notes:
				notes += f' Batch "{batch_id}" belongs to Item {batch_item_code}, not this Item.'
		elif not excel_batch:
			result["batch_no"] = batch_id

	if result["item_code"] and uom and frappe.db.exists("Item", result["item_code"]):
		factor = conversion_factor(result["item_code"], uom, result["stock_uom"])
		if factor is None:
			notes += f' UOM "{uom}" has no conversion to Stock UOM {result["stock_uom"]} for this Item - add one on the Item, or correct the UOM.'
		elif factor != 1:
			notes += f" 1 {uom} = {factor:g} {result['stock_uom']}."

	result["match_notes"] = notes.strip()
	return result


def save_alias(original_description, item_code, created_from=None):
	"""Remember a manual correction so the same description resolves automatically next time."""
	normalized = normalize_description(original_description)
	if not normalized or not find_item(item_code):
		return

	name = frappe.db.get_value("CVS Item Matching Alias", {"normalized_description": normalized})
	if name:
		doc = frappe.get_doc("CVS Item Matching Alias", name)
		if doc.item_code != item_code or not doc.active:
			doc.update({"item_code": item_code, "active": 1}).save()
		return

	frappe.get_doc({
		"doctype": "CVS Item Matching Alias",
		"normalized_description": normalized,
		"original_description": original_description,
		"item_code": item_code,
		"source": "CVS Stock Entry Import",
		"created_from_stock_entry_import": created_from,
	}).insert()
