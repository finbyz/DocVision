"""Match what the AI read on the invoice to ERP Supplier, Purchase Order and Items.

The rule throughout: when unsure, do not match. A line left unmatched is shown
to the store user; a wrong match silently books the wrong item.
"""

import re

import frappe
from frappe.utils import add_days, flt, getdate, nowdate, strip_html
from rapidfuzz import fuzz, process
from rapidfuzz.distance import OSA

GSTIN_RE = re.compile(r"^[0-9]{2}[A-Z0-9]{13}$")
NUMBER_RE = re.compile(r"\d+(?:\.\d+)?")
AMBIGUITY_GAP = 3  # two different items scoring this close = do not guess
OPEN_PO_STATUSES = ("To Receive and Bill", "To Receive")
SUPPLIER_NAME_THRESHOLD = 90
HISTORY_DAYS = 730


def norm(text):
	text = strip_html(text or "").upper().replace("&", " AND ")
	return " ".join(re.sub(r"[^A-Z0-9.]+", " ", text).split())


def norm_code(text):
	return re.sub(r"[^A-Z0-9]", "", (text or "").upper())


def number_penalty(read, candidate):
	"""Sizes and grades matter: penalise numbers on the ERP side that the invoice line lacks."""
	cand_numbers = set(NUMBER_RE.findall(candidate))
	if not cand_numbers:
		return 0
	read_numbers = set(NUMBER_RE.findall(read))
	missing = len(cand_numbers - read_numbers)
	return 20 * missing / len(cand_numbers)


SIZE_RE = re.compile(r'(\d+(?:\.\d+)?(?:\s*/\s*\d+)?)\s*(?:"|”|″|\'\'|INCH\b|IN\b)', re.I)
CLASS_RE = re.compile(r"(\d{3,4})\s*#")
# Valve parts; abbreviations as used in our item names map to the same part.
PARTS = {
	"BODY": ("BODY", "BD"),
	"END COVER": ("END COVER", "ENDCOVER", "EC"),
	"BONNET": ("BONNET", "BNT"),
	"COVER": ("COVER",),
	"DISC": ("DISC", "DISK"),
	"WEDGE": ("WEDGE",),
	"BALL": ("BALL",),
	"STEM": ("STEM",),
	"SEAT": ("SEAT",),
	"GLAND": ("GLAND",),
	"YOKE": ("YOKE",),
	"SIDE PIECE": ("SIDE PIECE", "SIDEPIECE"),
}
CONFLICT_PENALTY = 30
WEIGHT_UOMS = {"KG", "KGS", "KILOGRAM", "KILOGRAMS", "KILO"}
PIECE_UOMS = {"NOS", "NO", "NUMBER", "NUMBERS", "PCS", "PC", "PIECE", "PIECES", "EA", "EACH", "UNIT", "UNITS"}
# Material grades: a CF3M casting is never a WCB one. Compared as whole words.
GRADES = {
	"WCB", "WCC", "LCB", "LCC", "WC6", "WC9", "C5", "C12", "C12A", "CA15", "CA6NM",
	"CF3", "CF3M", "CF8", "CF8M", "CF8C", "CN7M", "CD4MCU", "CE8MN", "CK3MCUN",
	"A105", "LF2", "F11", "F22", "F51", "F53", "F55", "F304", "F304L", "F316", "F316L",
	"304", "304L", "316", "316L", "410", "SS304", "SS304L", "SS316", "SS316L", "SS410",
	"B7", "B7M", "2H", "2HM", "L7", "L7M", "B8", "B8M", "MONEL", "INCONEL", "HASTELLOY",
}


def grades_in(text):
	"""Grades in canonical form: SS316L, SS-316L and 316L are the same grade."""
	text = re.sub(r"\b(SS|F)\s*-?\s*(?=(304|316|410)L?\b)", "", norm(text.replace("-", " ")))
	return {word for word in text.replace("/", " ").split() if word in GRADES}


ENDS = {"RF": "RF", "RTJ": "RTJ", "FF": "FF", "BW": "BW", "BUTTWELD": "BW", "SW": "SW", "NPT": "NPT", "SCRD": "NPT", "SCREWED": "NPT"}


def ends_in(text):
	"""End connection (RF flanged, BW butt weld, SW socket weld...): RF and BW are different items."""
	words = f" {norm(text)} "
	found = {end for word, end in ENDS.items() if f" {word} " in words}
	for phrase, end in (("RAISED FACE", "RF"), ("BUTT WELD", "BW"), ("SOCKET WELD", "SW")):
		if phrase in words:
			found.add(end)
	return found


def parts_in(text):
	words = f" {norm(text)} "
	found = set()
	for part, names in PARTS.items():
		if any(f" {name} " in words for name in names):
			found.add(part)
	if "END COVER" in found:
		found.discard("COVER")
	return found


def conflict_penalty(read, candidate_texts):
	"""A clear clash in size, class, part or grade (3" vs 4", BODY vs END COVER, CF3M vs WCB) rules a line out.

	Read from the raw text, since the inch mark and # are lost in norm(). Only applies
	when both sides state the value, so a line that leaves it out is not punished.
	"""
	candidate = " ".join(filter(None, candidate_texts))
	penalty = 0
	for finder in (
		lambda t: {v.replace(" ", "") for v in SIZE_RE.findall(t or "")},
		lambda t: set(CLASS_RE.findall(t or "")),
		parts_in,
		grades_in,
		ends_in,
	):
		read_values, candidate_values = finder(read), finder(candidate)
		if read_values and candidate_values and not read_values & candidate_values:
			penalty += CONFLICT_PENALTY
	return penalty


# Short forms in our item names and the words suppliers print instead.
SYNONYMS = {
	"GSKT": "GASKET", "GSKTS": "GASKET", "GASKETS": "GASKET",
	"PKG": "PACKING", "PACKINGS": "PACKING",
	"BRD": "BRAIDED", "BRAID": "BRAIDED",
	"DM": "DIE MOULDED", "MLD": "MOULDED", "MOLDED": "MOULDED", "MOULDING": "MOULDED", "MOLDING": "MOULDED",
	"SPW": "SPIRAL WOUND", "SPRL": "SPIRAL",
	"GRAPHOIL": "GRAPHITE", "GRAFOIL": "GRAPHITE", "GRPH": "GRAPHITE",
	"RINGS": "RING", "SETS": "SET", "BOLTS": "BOLT", "NUTS": "NUT", "STUDS": "STUD", "WASHERS": "WASHER",
	"BNT": "BONNET", "BD": "BODY", "EC": "END COVER", "WD": "WEDGE", "YK": "YOKE",
}


PHRASES = {"RING SETS": "PACKING", "RING SET": "PACKING", "PACKING SET": "PACKING", "PACKING SETS": "PACKING"}
NOISE = {"AND", "OF", "WITH", "FOR", "THE", "MM", "BO"}


def expand(text):
	text = f" {norm(text)} "
	for phrase, word in PHRASES.items():
		text = text.replace(f" {phrase} ", f" {word} ")
	return " ".join(SYNONYMS.get(word, word) for word in text.split() if word not in NOISE)


def complete_cut_words(text, read):
	"""Item names cut short by the name length limit ("... RF END C" for "... RF END COVER"):
	a cut word that starts the next word on the invoice line is taken as that word."""
	words, read_words = text.split(), read.split()
	if not words or not read_words:
		return text
	for i, word in enumerate(words):
		if word in read_words or not word.isalpha():
			continue
		last = i == len(words) - 1
		if not last and len(word) < 3:
			continue
		previous = words[i - 1] if i else None
		if previous in read_words:
			following = read_words.index(previous) + 1
			if following < len(read_words) and read_words[following].startswith(word):
				words[i] = read_words[following]
				continue
		starts = {w for w in read_words if w.startswith(word)}
		if len(word) >= 3 and len(starts) == 1:
			words[i] = starts.pop()
	return " ".join(words)


def line_score(read, candidate_texts, strict=False):
	"""0-100 similarity between an invoice line and the best of the candidate's texts."""
	penalty = conflict_penalty(read, candidate_texts)
	read = expand(read)
	best = 0
	for text in candidate_texts:
		text = complete_cut_words(expand(text), read)
		if not text or not read:
			continue
		if strict:
			score = (fuzz.token_set_ratio(read, text) + fuzz.token_sort_ratio(read, text)) / 2
		else:
			score = fuzz.token_set_ratio(read, text)
		best = max(best, score - number_penalty(read, text))
	return round(max(best - penalty, 0), 1)


HEAT_RE = re.compile(r"\b(?:HEAT\s*NO|HT\s*NO|HT)\b\.?\s*:?.*$", re.I)
DRAWING_RE = re.compile(r"\b(?:DRG|DRAWING|DWG)\.?\s*(?:NO|NUMBER)?\.?\s*:?\s*[A-Z0-9][A-Z0-9_\-/.]*", re.I)
SIZE_BY_CLASS_RE = re.compile(r'(\d)\s*("|”|″)?\s*[X×]\s*(\d)', re.I)


def clean_description(text):
	"""Drop heat and drawing numbers (noise for the text score) and split '18"X150#' into '18" X 150#'."""
	text = HEAT_RE.sub("", text or "")
	text = DRAWING_RE.sub(" ", text)  # compared on its own in drawing_matches()
	return SIZE_BY_CLASS_RE.sub(lambda m: f'{m.group(1)}{m.group(2) or ""} X {m.group(3)}', text).strip()


def line_text(line):
	return " ".join(filter(None, [line.get("supplier_item_code"), clean_description(line.get("description"))]))


def ocr_safe(code):
	"""Letters a scan often turns into digits: I/L read as 1, O as 0 (BE023G00100I printed, BE023G001001 read)."""
	return code.translate(str.maketrans("ILO", "110"))


DRAWING_EXACT, DRAWING_LOOSE = 2, 1


def drawing_matches(drawing_no, line):
	"""How the PO line's drawing number is printed on the invoice line.

	DRAWING_EXACT: the same number (allowing OCR look-alikes, I/1 and O/0).
	DRAWING_LOOSE: the same once zeros are removed ("23T450014_C" for "23T4500104_C",
	a supplier dropping a zero) or with a suffix letter left off. Loose can also join
	two different drawings (104 and 140 both become 14), so callers use it only when
	no other item matches the line that way. 0 when it is not printed.
	"""
	raw = norm_code(drawing_no)
	code = ocr_safe(raw)
	if len(code) < 5:
		return 0
	tokens = {ocr_safe(norm_code(t)) for t in re.findall(r"[A-Z0-9][A-Z0-9_\-/.]{4,}", (line.get("description") or "").upper())}
	if code in tokens:
		return DRAWING_EXACT
	if code.replace("0", "") in {t.replace("0", "") for t in tokens if any(c.isdigit() for c in t)}:
		return DRAWING_LOOSE
	# A suffix letter left off: BE023G00100 printed for BE023G00100I.
	if raw[-1:].isalpha() and any(len(t) >= 6 and code[:-1] == t for t in tokens):
		return DRAWING_LOOSE
	return 0


# --------------------------------------------------------------------------- supplier


LEGAL_WORDS = {"PVT", "PRIVATE", "LTD", "LIMITED", "LLP", "CO", "COMPANY", "AND", "THE", "M", "S", "MS", "INDIA", "P"}


def company_key(name):
	"""Name without legal words and spaces: 'PRECISE TECHNOCAST PVT. LTD.' -> 'PRECISETECHNOCAST'."""
	words = [w for w in re.findall(r"[A-Z0-9]+", norm(name)) if w not in LEGAL_WORDS]
	return "".join(words) or norm_code(name)


def supplier_name_score(a, b):
	return fuzz.ratio(a, b) if a and b else 0


def match_supplier(name_read, gstin_read):
	"""Return (supplier, how) or (None, reason)."""
	gstin = norm_code(gstin_read)
	if GSTIN_RE.match(gstin):
		supplier = frappe.db.get_value("Supplier", {"gstin": gstin, "disabled": 0}, "name")
		if not supplier:
			supplier = frappe.db.sql(
				"""
				select dl.link_name
				from `tabAddress` a
				join `tabDynamic Link` dl on dl.parent = a.name and dl.parenttype = 'Address'
				join `tabSupplier` s on s.name = dl.link_name and s.disabled = 0
				where a.gstin = %s and dl.link_doctype = 'Supplier'
				limit 1
				""",
				gstin,
			)
			supplier = supplier[0][0] if supplier else None
		if supplier:
			return supplier, "GSTIN"

	name = (name_read or "").strip()
	if not name:
		return None, "Supplier name not read"

	exact = frappe.db.get_value("Supplier", {"supplier_name": name, "disabled": 0}, "name")
	if exact:
		return exact, "Name"

	suppliers = frappe.get_all("Supplier", filters={"disabled": 0}, fields=["name", "supplier_name", "gstin"])
	read = company_key(name)
	ranked = sorted(
		((supplier_name_score(read, company_key(s.supplier_name or s.name)), s) for s in suppliers),
		key=lambda x: -x[0],
	)
	scored = ranked[:2]
	if scored and scored[0][0] >= SUPPLIER_NAME_THRESHOLD:
		if len(scored) == 1 or scored[0][0] - scored[1][0] > AMBIGUITY_GAP:
			return scored[0][1].name, "Name (similar)"
	# GSTIN misread by a character or two (or mistyped in ERP) and a name that is close:
	# both together are safe enough. Look at every close name, not only the top one
	# (one company can have a supplier per state), and take the single closest GSTIN.
	if GSTIN_RE.match(gstin):
		close = []
		for score, s in ranked:
			if score < 75:
				break
			if s.gstin:
				distance = OSA.distance(norm_code(s.gstin), gstin)
				if distance <= 2:
					close.append((distance, s))
		close.sort(key=lambda c: c[0])
		if close and (len(close) == 1 or close[0][0] < close[1][0]):
			return close[0][1].name, "Name + GSTIN (close)"
	return None, f"No ERP supplier matches '{name}'" + (f" / GSTIN {gstin}" if gstin else "")


# --------------------------------------------------------------------------- purchase order


def find_purchase_order(po_no_read, supplier=None):
	"""Find a submitted, open Purchase Order by the number printed on the invoice.

	Also finds an amended PO (printed SD2600394, in ERP SD2600394-1) and, for a known
	supplier, a PO number misread by one character or two swapped digits
	(SD2060666 for SD2600666) when exactly one open PO of that supplier is that close.
	"""
	po_no = (po_no_read or "").strip().upper()
	if len(norm_code(po_no)) < 4:
		return None

	filters = {"docstatus": 1, "status": ["in", OPEN_PO_STATUSES]}
	if supplier:
		filters["supplier"] = supplier

	def open_po(name):
		if frappe.db.exists("Purchase Order", {**filters, "name": name}):
			return name
		amended = frappe.get_all(
			"Purchase Order", filters={**filters, "name": ["like", f"{name}-%"]}, pluck="name", order_by="name desc"
		)
		return next((a for a in amended if re.fullmatch(re.escape(name) + r"-\d+", a)), None)

	found = open_po(po_no)
	if found:
		return found

	# Invoices often print the PO number with extra text ("PO NO: SD2600729 DT 08/12").
	tokens = re.findall(r"[A-Z0-9][A-Z0-9/\-]{3,}", po_no)
	for token in tokens:
		found = open_po(token)
		if found:
			return found

	# Same characters, different separators: compare with punctuation removed.
	code = norm_code(po_no)
	candidates = frappe.get_all(
		"Purchase Order", filters={**filters, "name": ["like", f"%{code[-6:]}%"]}, pluck="name", limit=50
	)
	for name in candidates:
		if norm_code(name) == code or norm_code(name) in code:
			return name

	if not supplier:
		return None
	# One misread character or two swapped digits, only when a single open PO of
	# this supplier is that close (otherwise we would be guessing).
	codes = {norm_code(t) for t in tokens if len(norm_code(t)) >= 6} or {code}
	close = set()
	for name in frappe.get_all("Purchase Order", filters=filters, pluck="name", limit=2000):
		base = norm_code(re.sub(r"-\d+$", "", name))
		if any(len(c) == len(base) and OSA.distance(c, base) <= 1 for c in codes):
			close.add(name)
	return close.pop() if len(close) == 1 else None


MAX_PO_LINES = 2000


def get_open_po_lines(purchase_orders=None, supplier=None, branch=None):
	"""Pending Purchase Order lines, oldest PO first."""
	conditions = ["po.docstatus = 1", "po.status in %(statuses)s", "poi.qty > poi.received_qty"]
	values = {"statuses": OPEN_PO_STATUSES}
	if purchase_orders:
		conditions.append("po.name in %(pos)s")
		values["pos"] = tuple(purchase_orders)
	elif supplier:
		conditions.append("po.supplier = %(supplier)s")
		values["supplier"] = supplier
		if branch:
			conditions.append("po.branch = %(branch)s")
			values["branch"] = branch
	else:
		return []

	drawing = (
		"poi.custom_drawing_no as drawing_no"
		if frappe.get_meta("Purchase Order Item").has_field("custom_drawing_no")
		else "null as drawing_no"
	)
	rows = frappe.db.sql(
		f"""
		select poi.name, poi.parent as purchase_order, {drawing}, po.supplier, po.transaction_date, poi.idx,
			poi.item_code, poi.item_name, poi.description, poi.uom, poi.stock_uom, poi.conversion_factor,
			poi.rate, poi.qty - poi.received_qty as pending_qty
		from `tabPurchase Order Item` poi
		join `tabPurchase Order` po on po.name = poi.parent
		where {" and ".join(conditions)}
		order by po.transaction_date, po.name, poi.idx
		limit {MAX_PO_LINES + 1}
		""",
		values,
		as_dict=True,
	)
	if len(rows) > MAX_PO_LINES:
		# Too many pending lines to compare: the newest are left out. Say so instead of
		# silently reporting "No pending PO line" for those items.
		frappe.log_error(
			"Invoice Bot: too many pending PO lines",
			f"More than {MAX_PO_LINES} pending Purchase Order lines for {purchase_orders or supplier}. "
			"Only the oldest were compared; newer lines may show as not matched. "
			"Close or complete old Purchase Orders, or ask the sender to include the PO number.",
		)
		rows = rows[:MAX_PO_LINES]
	return rows


PO_NAME_RE = re.compile(r"\b[A-Z]{2}\d{7}(?:-\d+)?\b")


def looks_like_our_po(text):
	"""Our PO numbers look like SD2600440 (series letters + 7 digits)."""
	return bool(PO_NAME_RE.search(norm_code_keep_dash(text)))


def norm_code_keep_dash(text):
	return re.sub(r"[^A-Z0-9\-]", " ", (text or "").upper())


def match_lines_to_po(lines, po_lines, threshold, preferred_po=None, remaining=None):
	"""Assign invoice lines to pending PO lines. Mutates `lines` with match results.

	One invoice line can fill several PO lines of the same item: castings are ordered
	one piece per PO line, but the supplier bills "5 Nos, 5.625 Kg" on one line. The
	quantity is then spread over those PO lines in order (by pieces when the invoice
	gives them, else by quantity). `remaining` tracks what is still open per PO line
	across calls; pass the same dict when matching in stages.
	"""
	remaining = {} if remaining is None else remaining
	for po_line in po_lines:
		remaining.setdefault(po_line.name, flt(po_line.pending_qty))

	ranked = []  # (best score, line index, candidates)
	for li, line in enumerate(lines):
		if line.get("matched"):
			continue
		line.pop("_ambiguous", None)
		line.pop("_used_up", None)
		read = line_text(line)
		code = norm_code(line.get("supplier_item_code"))
		line_po = line.get("_po") or preferred_po
		drawing = {pi: drawing_matches(po_line.get("drawing_no"), line) for pi, po_line in enumerate(po_lines)}
		exact_items = {po_lines[pi].item_code for pi, how in drawing.items() if how == DRAWING_EXACT}
		loose_items = {po_lines[pi].item_code for pi, how in drawing.items() if how}
		scored = []
		for pi, po_line in enumerate(po_lines):
			how = drawing[pi]
			# A loose drawing match counts only when no other item matches the line by
			# drawing at all; an exact one always wins over loose ones.
			by_drawing = how == DRAWING_EXACT or (how == DRAWING_LOOSE and not exact_items and len(loose_items) == 1)
			if code and code == norm_code(po_line.item_code):
				score = 100.0
			elif conflict_penalty(read, [po_line.item_name, po_line.description]):
				continue  # a clear clash (3" vs 4", BODY vs END COVER, CF3M vs CF8M, RF vs BW) is never this item
			elif by_drawing:
				score = 100.0
				line.setdefault("_by_drawing", set()).add(po_line.item_code)
				if how == DRAWING_LOOSE:
					line.setdefault("_by_drawing_loose", set()).add(po_line.item_code)
			else:
				score = line_score(read, [po_line.item_name, po_line.description, po_line.item_code])
			if line_po and po_line.purchase_order == line_po:
				score += 5
			if flt(line.get("qty")) and abs(flt(line.get("qty")) - flt(po_line.pending_qty)) < 0.001:
				score += 3
			# Not capped at 100, so the named-PO and exact-qty bonuses still break ties.
			scored.append((score, pi))
		if not scored:
			continue

		scored.sort(key=lambda s: (-s[0], s[1]))
		best_score, best_pi = scored[0]
		if best_score < threshold:
			continue
		best_item = po_lines[best_pi].item_code
		# Ambiguous when a *different* item scores about as well as the best one.
		rival = next((s for s in scored[1:] if po_lines[s[1]].item_code != best_item), None)
		if rival and best_score - rival[0] <= AMBIGUITY_GAP and best_score < 100:
			line["_ambiguous"] = f"{best_item} or {po_lines[rival[1]].item_code}"
			continue
		# Same item on several PO lines: all are candidates. Lines of the PO the invoice
		# names come first, then oldest first (po_lines is oldest-first).
		candidates = [
			pi for score, pi in scored if po_lines[pi].item_code == best_item and score >= best_score - AMBIGUITY_GAP - 5
		]
		candidates.sort(key=lambda pi: (0 if line_po and po_lines[pi].purchase_order == line_po else 1, pi))
		ranked.append((best_score, li, candidates))

	# Best matches first, so a weak line cannot take PO lines a strong one needs.
	ranked.sort(key=lambda r: (-r[0], r[1]))
	for score, li, candidates in ranked:
		allocate(lines[li], [po_lines[pi] for pi in candidates], remaining, score)


def allocate(line, candidates, remaining, score):
	"""Spread one invoice line over candidate PO lines of one item."""
	qty, pieces = flt(line.get("qty")), flt(line.get("pieces"))
	weight_po = bool(candidates) and all(
		flt(p.conversion_factor) and p.uom != p.stock_uom and norm_code(p.stock_uom) in PIECE_UOMS for p in candidates
	)
	if weight_po and pieces and abs(pieces - qty) < 0.001 and norm_code(line.get("uom")) in PIECE_UOMS:
		# "5 Nos" with pieces also filled as 5: the qty is the piece count, not a weight.
		pieces = 0
	if weight_po and not pieces and qty and norm_code(line.get("uom")) in PIECE_UOMS:
		# Billed as "2 Nos" against a PO in Kg: the 2 is the piece count. The weight is
		# amount / rate when both are printed (the rate is per Kg), else the PO's weight.
		pieces = qty
		rate, amount = flt(line.get("rate")), flt(line.get("amount"))
		if rate and amount:
			qty = amount / rate
			line["_weight_from"] = "amount"
		else:
			qty = pieces / flt(candidates[0].conversion_factor)
			line["_weight_from"] = "po"
		line["_weight"] = qty
	elif weight_po and not pieces and qty and norm_code(line.get("uom")) in WEIGHT_UOMS:
		# Weight only, no piece count printed: estimate pieces from the PO weight per
		# piece (stock qty must be whole pieces). Flagged so the store checks it.
		pieces = max(round(qty * flt(candidates[0].conversion_factor)), 1)
		line["_pieces_estimated"] = pieces
	elif weight_po and pieces and qty and norm_code(line.get("uom")) in WEIGHT_UOMS:
		# A misread piece count (2 for one 25 Kg yoke) shows as a weight per piece far
		# from the PO's. Use the count the weight gives when that one fits the PO.
		po_weight = 1 / flt(candidates[0].conversion_factor)
		estimate = max(round(qty / po_weight), 1)

		def off(count):
			return abs(qty / count - po_weight) / po_weight

		if estimate != pieces and off(pieces) > 0.35 and off(estimate) <= 0.2:
			line["_pieces_read"] = pieces
			pieces = estimate
			line["_pieces_estimated"] = pieces
	if qty <= 0 and not pieces:
		# Quantity not read: take what is pending on the first open PO line.
		open_line = next((p for p in candidates if remaining.get(p.name, 0) > 0.0005), None)
		if open_line:
			qty = remaining[open_line.name]
			line["_qty_from_po"] = True
	by_pieces = bool(pieces and qty and all(flt(p.conversion_factor) and p.uom != p.stock_uom for p in candidates))
	weight_per_piece = qty / pieces if by_pieces else 0
	allocations = []
	left = pieces if by_pieces else qty
	for po_line in candidates:
		if left <= 0.0005:
			break
		open_qty = remaining.get(po_line.name, 0)
		if open_qty <= 0.0005:
			continue
		if by_pieces:
			open_pieces = open_qty * flt(po_line.conversion_factor)
			if abs(open_pieces - round(open_pieces)) < 0.05:
				open_pieces = round(open_pieces)  # 0.998 from PO rounding is one piece
			take = min(left, open_pieces)
			if take < 0.5:
				continue
			row_qty = take * weight_per_piece
			allocations.append(
				{"po_line": po_line, "qty": row_qty, "pieces": take, "conversion_factor": take / row_qty}
			)
			remaining[po_line.name] = open_qty - take / flt(po_line.conversion_factor)
		else:
			take = min(left, open_qty)
			allocations.append({"po_line": po_line, "qty": take, "pieces": 0, "conversion_factor": 0})
			remaining[po_line.name] = open_qty - take
		left -= take

	if not allocations:
		# Every matching PO line is already used up: do not book it over the PO.
		line["_used_up"] = candidates[0].item_code if candidates else None
		return
	if left > 0.0005:
		last = allocations[-1]
		if by_pieces:
			last["pieces"] += left
			last["qty"] = last["pieces"] * weight_per_piece
			last["conversion_factor"] = last["pieces"] / last["qty"]
		else:
			last["qty"] += left
		line["_over"] = True

	line["_pieces_used"] = sum(flt(a["pieces"]) for a in allocations)
	line["_qty_used"] = sum(flt(a["qty"]) for a in allocations)
	first = allocations[0]["po_line"]
	line.update(
		{
			"matched": 1,
			"item_code": first.item_code,
			"match_method": "Purchase Order Item",
			"match_score": min(score, 100.0),
			"purchase_order": first.purchase_order,
			"purchase_order_item": first.name,
			"_po_line": first,
			"allocations": allocations,
		}
	)


# --------------------------------------------------------------------------- item master


def match_lines_to_items(lines, supplier, threshold):
	"""Match still-unmatched lines to the Item master. Only used when POs are optional."""
	pending = [line for line in lines if not line.get("matched")]
	if not pending:
		return

	items = frappe.get_all(
		"Item",
		filters={"disabled": 0, "is_purchase_item": 1, "has_variants": 0},
		fields=["name", "item_name"],
	)
	by_code = {norm_code(i.name): i.name for i in items}
	choices = {i.name: norm(f"{i.item_name} {i.name}") for i in items}

	history = set()
	if supplier:
		history = set(
			frappe.db.sql_list(
				"""
				select distinct poi.item_code
				from `tabPurchase Order Item` poi join `tabPurchase Order` po on po.name = poi.parent
				where po.supplier = %s and po.docstatus = 1 and po.transaction_date >= %s
				""",
				(supplier, add_days(nowdate(), -HISTORY_DAYS)),
			)
		)

	for line in pending:
		code = norm_code(line.get("supplier_item_code"))
		if code and code in by_code:
			line.update({"matched": 1, "item_code": by_code[code], "match_method": "Item Code", "match_score": 100})
			continue

		read = norm(line_text(line))
		history_choices = {k: v for k, v in choices.items() if k in history}
		for method, pool, min_score in (
			("Supplier History", history_choices, threshold - 8),
			("Item Master", choices, threshold),
		):
			if not pool:
				continue
			hits = process.extract(read, pool, scorer=fuzz.token_set_ratio, limit=5)
			rescored = sorted(
				((line_score(read, [pool[key]], strict=True), key) for _text, _score, key in hits),
				reverse=True,
			)
			if not rescored or rescored[0][0] < min_score:
				continue
			if len(rescored) > 1 and rescored[0][0] - rescored[1][0] <= AMBIGUITY_GAP:
				line["_ambiguous"] = f"{rescored[0][1]} or {rescored[1][1]}"
				break
			line.update(
				{"matched": 1, "item_code": rescored[0][1], "match_method": method, "match_score": rescored[0][0]}
			)
			break


def parse_date(value):
	try:
		return getdate(value) if value else None
	except Exception:
		return None
