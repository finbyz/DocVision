"""Match what the AI read on the invoice to ERP Supplier, Purchase Order and Items.

The rule throughout: when unsure, do not match. A line left unmatched is shown
to the store user; a wrong match silently books the wrong item.
"""

import re

import frappe
from frappe.utils import add_days, flt, getdate, nowdate, strip_html
from rapidfuzz import fuzz, process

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


def line_score(read, candidate_texts, strict=False):
	"""0-100 similarity between an invoice line and the best of the candidate's texts."""
	read = norm(read)
	best = 0
	for text in candidate_texts:
		text = norm(text)
		if not text or not read:
			continue
		if strict:
			score = (fuzz.token_set_ratio(read, text) + fuzz.token_sort_ratio(read, text)) / 2
		else:
			score = fuzz.token_set_ratio(read, text)
		best = max(best, score - number_penalty(read, text))
	return round(max(best, 0), 1)


def line_text(line):
	return " ".join(filter(None, [line.get("supplier_item_code"), line.get("description")]))


# --------------------------------------------------------------------------- supplier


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

	suppliers = frappe.get_all("Supplier", filters={"disabled": 0}, fields=["name", "supplier_name"])
	choices = {s.name: norm(s.supplier_name or s.name) for s in suppliers}
	hits = process.extract(norm(name), choices, scorer=fuzz.token_sort_ratio, limit=2)
	if hits and hits[0][1] >= SUPPLIER_NAME_THRESHOLD:
		if len(hits) == 1 or hits[0][1] - hits[1][1] > AMBIGUITY_GAP:
			return hits[0][2], "Name (similar)"
	return None, f"No ERP supplier matches '{name}'" + (f" / GSTIN {gstin}" if gstin else "")


# --------------------------------------------------------------------------- purchase order


def find_purchase_order(po_no_read, supplier=None):
	"""Find a submitted, open Purchase Order by the number printed on the invoice."""
	po_no = (po_no_read or "").strip().upper()
	if len(norm_code(po_no)) < 4:
		return None

	filters = {"docstatus": 1, "status": ["in", OPEN_PO_STATUSES]}
	if supplier:
		filters["supplier"] = supplier

	if frappe.db.exists("Purchase Order", {**filters, "name": po_no}):
		return po_no

	# Invoices often print the PO number with extra text ("PO NO: SD2600729 DT 08/12").
	for token in re.findall(r"[A-Z0-9][A-Z0-9/\-]{3,}", po_no):
		if frappe.db.exists("Purchase Order", {**filters, "name": token}):
			return token

	# Same characters, different separators: compare with punctuation removed.
	code = norm_code(po_no)
	candidates = frappe.get_all(
		"Purchase Order", filters={**filters, "name": ["like", f"%{code[-6:]}%"]}, pluck="name", limit=50
	)
	for name in candidates:
		if norm_code(name) == code or norm_code(name) in code:
			return name
	return None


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

	rows = frappe.db.sql(
		f"""
		select poi.name, poi.parent as purchase_order, po.supplier, po.transaction_date, poi.idx,
			poi.item_code, poi.item_name, poi.description, poi.uom, poi.rate,
			poi.qty - poi.received_qty as pending_qty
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


def match_lines_to_po(lines, po_lines, threshold, preferred_po=None):
	"""Assign invoice lines to pending PO lines. Mutates `lines` with match results."""
	pairs = []
	for li, line in enumerate(lines):
		read = line_text(line)
		code = norm_code(line.get("supplier_item_code"))
		scored = []
		for pi, po_line in enumerate(po_lines):
			if code and code == norm_code(po_line.item_code):
				score = 100.0
			else:
				score = line_score(read, [po_line.item_name, po_line.description, po_line.item_code])
			if preferred_po and po_line.purchase_order == preferred_po:
				score += 5
			if flt(line.get("qty")) and abs(flt(line.get("qty")) - flt(po_line.pending_qty)) < 0.001:
				score += 3
			# Not capped at 100, so the named-PO and exact-qty bonuses still break ties.
			scored.append((score, pi))

		scored.sort(key=lambda s: -s[0])
		# Ambiguous when a *different* item scores about as well as the best one.
		if scored:
			best_score, best_pi = scored[0]
			rival = next((s for s in scored[1:] if po_lines[s[1]].item_code != po_lines[best_pi].item_code), None)
			if rival and best_score >= threshold and best_score - rival[0] <= AMBIGUITY_GAP and best_score < 100:
				line["_ambiguous"] = f"{po_lines[best_pi].item_code} or {po_lines[rival[1]].item_code}"
				continue
		pairs.extend((score, li, pi) for score, pi in scored if score >= threshold)

	# Greedy: best scores first; on ties the older PO line wins (po_lines is oldest-first).
	pairs.sort(key=lambda p: (-p[0], p[2]))
	used_lines, used_po_lines = set(), set()
	for score, li, pi in pairs:
		if li in used_lines or pi in used_po_lines:
			continue
		used_lines.add(li)
		used_po_lines.add(pi)
		po_line = po_lines[pi]
		lines[li].update(
			{
				"matched": 1,
				"item_code": po_line.item_code,
				"match_method": "Purchase Order Item",
				"match_score": min(score, 100.0),
				"purchase_order": po_line.purchase_order,
				"purchase_order_item": po_line.name,
				"_po_line": po_line,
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
