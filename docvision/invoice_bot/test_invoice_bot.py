# Copyright (c) 2026, Finbyz and contributors
# For license information, please see license.txt

import base64
import io
import unittest
from importlib.util import find_spec
from unittest.mock import patch

import frappe
from frappe.tests import IntegrationTestCase, UnitTestCase
from PIL import Image
from werkzeug.test import EnvironBuilder
from werkzeug.wrappers import Request

from docvision.invoice_bot import matching
from docvision.invoice_bot.extraction import ExtractionError, UsageTracker, add_page_messages, to_jpeg_base64, to_jpeg_pages


def po_line(
	name, item_code, item_name, pending_qty=1, purchase_order="PO-1", uom="Nos", description=None,
	stock_uom=None, conversion_factor=1,
):
	return frappe._dict(
		name=name,
		purchase_order=purchase_order,
		item_code=item_code,
		item_name=item_name,
		description=description or item_name,
		pending_qty=pending_qty,
		uom=uom,
		stock_uom=stock_uom or uom,
		conversion_factor=conversion_factor,
		rate=10,
	)


def casting_line(name, item_code, part, kg, pieces, purchase_order="PO-1", size='1"', klass="150#", grade="A351 CF3M"):
	"""A casting PO line: bought by Kg, stocked by piece, like our real casting POs."""
	short = {"END COVER": "EC", "BODY": "BD"}[part]
	return po_line(
		name, item_code, f"2-FBV {size.strip(chr(34))} {klass.strip('#')} RF {short} {grade.split()[-1]} IC", kg, purchase_order,
		uom="Kg", description=f"2-FBV {size} {klass} RF {part} {grade} IC CASTING", stock_uom="Nos",
		conversion_factor=pieces / kg,
	)


class TestMatching(UnitTestCase):
	def test_norm_strips_html_and_punctuation(self):
		self.assertEqual(matching.norm("<p>Pkg (2-BRD) 45x35</p>"), "PKG 2 BRD 45X35")

	def test_number_penalty_flags_wrong_size(self):
		self.assertEqual(matching.number_penalty("STUD M20 70MM", "STUD M20 70MM"), 0)
		self.assertGreater(matching.number_penalty("STUD M16 70MM", "STUD M20 70MM"), 0)

	def test_line_matches_reworded_description(self):
		lines = [{"description": "packing graphite 132x103x15 2-braided+7-die moulded", "qty": 4}]
		po_lines = [
			po_line("a", "P085", "PACKING(2-BRD+7-DM) 132X103X15 GRAPHITE BO", 4),
			po_line("b", "GS01", "GSKT(SPW) 320X296X3.2 A240 SS316L+GRAPHITE BO", 1),
		]
		matching.match_lines_to_po(lines, po_lines, threshold=70)
		self.assertEqual(lines[0].get("item_code"), "P085")
		self.assertEqual(lines[0].get("purchase_order_item"), "a")

	def test_wrong_size_is_not_matched(self):
		lines = [{"description": "STUD M16 2P 90MM B7M", "qty": 10}]
		po_lines = [po_line("a", "S20", "STUD M20 2.5P 70mm B7M/2HM BO", 10)]
		matching.match_lines_to_po(lines, po_lines, threshold=70)
		self.assertFalse(lines[0].get("matched"))

	def test_ambiguous_line_is_left_unmatched(self):
		lines = [{"description": "GASKET SPW 150", "qty": 1}]
		po_lines = [
			po_line("a", "G1", "GASKET SPW 150 SS316", 1),
			po_line("b", "G2", "GASKET SPW 150 SS304", 1),
		]
		matching.match_lines_to_po(lines, po_lines, threshold=60)
		self.assertFalse(lines[0].get("matched"))
		self.assertIn("G1", lines[0].get("_ambiguous", ""))

	def test_unrelated_line_is_not_called_ambiguous(self):
		lines = [{"description": "Hydraulic test pump spare kit", "qty": 1}]
		po_lines = [po_line("a", "G1", "GASKET SPW 150 SS316"), po_line("b", "G2", "GASKET SPW 150 SS304")]
		matching.match_lines_to_po(lines, po_lines, threshold=70)
		self.assertFalse(lines[0].get("matched") or lines[0].get("_ambiguous"))

	def test_same_po_line_is_used_once(self):
		lines = [{"description": "DRILL 19 MM HSS", "qty": 1}, {"description": "DRILL 19 MM HSS", "qty": 1}]
		po_lines = [po_line("a", "D19", "DRILL 19 MM HSS", 1)]
		matching.match_lines_to_po(lines, po_lines, threshold=70)
		self.assertEqual(sum(1 for line in lines if line.get("matched")), 1)
		self.assertEqual(next(line for line in lines if not line.get("matched")).get("_used_up"), "D19")

	def test_named_po_wins_over_older_po(self):
		lines = [{"description": "DRILL 19 MM HSS", "qty": 1}]
		po_lines = [
			po_line("old", "D19", "DRILL 19 MM HSS", 1, purchase_order="PO-OLD"),
			po_line("new", "D19", "DRILL 19 MM HSS", 1, purchase_order="PO-NEW"),
		]
		matching.match_lines_to_po(lines, po_lines, threshold=70, preferred_po="PO-NEW")
		self.assertEqual(lines[0]["purchase_order"], "PO-NEW")

	def test_older_po_wins_when_no_po_named(self):
		lines = [{"description": "DRILL 19 MM HSS", "qty": 1}]
		po_lines = [
			po_line("old", "D19", "DRILL 19 MM HSS", 1, purchase_order="PO-OLD"),
			po_line("new", "D19", "DRILL 19 MM HSS", 1, purchase_order="PO-NEW"),
		]
		matching.match_lines_to_po(lines, po_lines, threshold=70)
		self.assertEqual(lines[0]["purchase_order"], "PO-OLD")

	def test_parse_date(self):
		self.assertEqual(str(matching.parse_date("2026-12-09")), "2026-12-09")
		self.assertIsNone(matching.parse_date("not a date"))


class TestCastingAndMultiPO(UnitTestCase):
	"""Delivery memos for castings: one invoice line, many PO lines; several POs per invoice."""

	def test_invoice_line_is_split_over_one_piece_po_lines(self):
		# Atul Technocast: PO has one line per piece; invoice bills 5 Nos, 5.625 Kg on one line.
		po_lines = [casting_line(f"ec{i}", "EC1", "END COVER", 1.11, 1) for i in range(5)]
		po_lines += [casting_line(f"bd{i}", "BD1", "BODY", 1.335, 1) for i in range(5)]
		lines = [
			{"description": '2 FBV 1" 150# RF END COVER CF3M (KG)', "qty": 5.625, "uom": "Kg", "pieces": 5},
			{"description": '2 FBV 1" 150# RF BODY CF3M (KG)', "qty": 6.6, "uom": "Kg", "pieces": 5},
		]
		matching.match_lines_to_po(lines, po_lines, threshold=70)
		end_cover, body = lines
		self.assertEqual([a["po_line"].name for a in end_cover["allocations"]], [f"ec{i}" for i in range(5)])
		self.assertEqual([a["po_line"].name for a in body["allocations"]], [f"bd{i}" for i in range(5)])
		for allocation in end_cover["allocations"]:
			self.assertAlmostEqual(allocation["qty"], 1.125)
			self.assertEqual(allocation["pieces"], 1)
			self.assertAlmostEqual(allocation["qty"] * allocation["conversion_factor"], 1)
		self.assertAlmostEqual(sum(a["qty"] for a in body["allocations"]), 6.6)

	def test_body_and_end_cover_are_not_confused(self):
		self.assertGreater(matching.conflict_penalty("RF BODY CF3M", ["RF EC CF3M", "RF END COVER CF3M"]), 0)
		self.assertEqual(matching.conflict_penalty("RF END COVER CF3M", ["RF EC CF3M"]), 0)

	def test_material_grade_must_agree(self):
		po_lines = [
			po_line("w", "ECW", "2-FBV 1 150 RF EC WCB IC", description='2-FBV 1" 150# RF END COVER A216 WCB IC CASTING'),
			po_line("c", "ECC", "2-FBV 1 150 RF EC CF3M IC", description='2-FBV 1" 150# RF END COVER A351 CF3M IC CASTING'),
		]
		lines = [{"description": '2 FBV 1" 150# RF END COVER CF3M (KG)', "qty": 1}]
		matching.match_lines_to_po(lines, po_lines, threshold=70)
		self.assertEqual(lines[0]["item_code"], "ECC")
		only_wcb = [{"description": '2 FBV 1" 150# RF END COVER CF3M (KG)', "qty": 1}]
		matching.match_lines_to_po(only_wcb, po_lines[:1], threshold=70)
		self.assertFalse(only_wcb[0].get("matched"))

	def test_size_decides_between_3_and_4_inch(self):
		# Prathana Alloys: same PO has 3" and 4" bodies; the memo line says 4", 30 pcs, 881.1 Kg.
		po_lines = [
			casting_line("b3", "BD3", "BODY", 701.2, 37, size='3"', klass="300#", grade="A216 WCB"),
			casting_line("b4", "BD4", "BODY", 391.5, 13, size='4"', klass="300#", grade="A216 WCB"),
			casting_line("e4", "EC4", "END COVER", 344.2, 13, size='4"', klass="300#", grade="A216 WCB"),
		]
		lines = [{"description": '2-FBV 4" x 300# RF BODY ASTM A216 Gr. WCB CASTING', "qty": 881.1, "uom": "Kg", "pieces": 30}]
		matching.match_lines_to_po(lines, po_lines, threshold=70)
		self.assertEqual(lines[0]["item_code"], "BD4")

	def test_whole_lot_on_one_po_line_gets_actual_weight_per_piece(self):
		po_lines = [casting_line("b3", "BD3", "BODY", 701.2, 37, size='3"', klass="300#", grade="A216 WCB")]
		lines = [{"description": '2-FBV 3" x 300# RF BODY', "qty": 559.2, "uom": "Kg", "pieces": 30}]
		matching.match_lines_to_po(lines, po_lines, threshold=70)
		(allocation,) = lines[0]["allocations"]
		self.assertAlmostEqual(allocation["qty"], 559.2)
		self.assertAlmostEqual(allocation["conversion_factor"], 30 / 559.2)
		self.assertFalse(lines[0].get("_over"))

	def test_extra_pieces_go_on_the_last_po_line_and_are_flagged(self):
		po_lines = [casting_line(f"ec{i}", "EC1", "END COVER", 1.11, 1) for i in range(2)]
		lines = [{"description": '2 FBV 1" 150# RF END COVER CF3M', "qty": 3.3, "uom": "Kg", "pieces": 3}]
		matching.match_lines_to_po(lines, po_lines, threshold=70)
		self.assertEqual([a["pieces"] for a in lines[0]["allocations"]], [1, 2])
		self.assertTrue(lines[0]["_over"])

	def test_qty_is_spread_over_lines_without_pieces(self):
		po_lines = [po_line("a", "D19", "DRILL 19 MM HSS", 10), po_line("b", "D19", "DRILL 19 MM HSS", 10)]
		lines = [{"description": "DRILL 19 MM HSS", "qty": 15}]
		matching.match_lines_to_po(lines, po_lines, threshold=70)
		self.assertEqual([(a["po_line"].name, a["qty"]) for a in lines[0]["allocations"]], [("a", 10), ("b", 5)])

	def test_each_line_goes_to_the_po_printed_on_it(self):
		po_lines = [
			po_line("old", "D19", "DRILL 19 MM HSS", 5, purchase_order="PO-OLD"),
			po_line("new", "D19", "DRILL 19 MM HSS", 5, purchase_order="PO-NEW"),
		]
		lines = [
			{"description": "DRILL 19 MM HSS", "qty": 5, "_po": "PO-NEW"},
			{"description": "DRILL 19 MM HSS", "qty": 5, "_po": "PO-OLD"},
		]
		matching.match_lines_to_po(lines, po_lines, threshold=70)
		self.assertEqual([line["purchase_order"] for line in lines], ["PO-NEW", "PO-OLD"])

	def test_open_qty_is_shared_between_matching_passes(self):
		remaining = {}
		po_lines = [po_line("a", "D19", "DRILL 19 MM HSS", 5)]
		first = [{"description": "DRILL 19 MM HSS", "qty": 5}]
		matching.match_lines_to_po(first, po_lines, threshold=70, remaining=remaining)
		second = [{"description": "DRILL 19 MM HSS", "qty": 5}]
		matching.match_lines_to_po(second, [po_line("a", "D19", "DRILL 19 MM HSS", 5)], threshold=70, remaining=remaining)
		self.assertFalse(second[0].get("matched"))

	def test_weight_only_line_gets_estimated_whole_pieces(self):
		po_lines = [casting_line(f"ec{i}", "EC1", "END COVER", 1.11, 1) for i in range(5)]
		lines = [{"description": '2 FBV 1" 150# RF END COVER CF3M', "qty": 5.625, "uom": "kg"}]
		matching.match_lines_to_po(lines, po_lines, threshold=70)
		self.assertEqual(lines[0]["_pieces_estimated"], 5)
		self.assertEqual([a["pieces"] for a in lines[0]["allocations"]], [1] * 5)

	def test_po_rounding_does_not_make_fractional_pieces(self):
		# 5.34 Kg pending at 0.18692 pieces/Kg is 0.998 pieces: that is one piece.
		po_lines = [
			po_line("old", "W6", 'GTV 6" 150# WEDGE WCB', 5.34, "PO-OLD", uom="Kg", stock_uom="Nos", conversion_factor=0.18692),
			po_line("new", "W6", 'GTV 6" 150# WEDGE WCB', 10.72, "PO-NEW", uom="Kg", stock_uom="Nos", conversion_factor=0.18657),
		]
		lines = [{"description": 'GTV 6" 150# WEDGE WCB', "qty": 16.2, "uom": "Kg", "pieces": 3}]
		matching.match_lines_to_po(lines, po_lines, threshold=70)
		self.assertEqual([(a["po_line"].name, a["pieces"]) for a in lines[0]["allocations"]], [("old", 1), ("new", 2)])

	def test_pieces_billed_on_a_kg_po_use_amount_over_rate(self):
		po_lines = [po_line("w", "WD", 'GTV 18" 150# WEDGE (FLEXIBLE) A216 WCB', 144, uom="Kg", stock_uom="Nos", conversion_factor=2 / 144)]
		lines = [{"description": '18"X150# GTV (FLEXIBLE) WEDGE', "qty": 2, "uom": "Nos", "rate": 140, "amount": 20720}]
		matching.match_lines_to_po(lines, po_lines, threshold=70)
		(allocation,) = lines[0]["allocations"]
		self.assertEqual((allocation["qty"], allocation["pieces"]), (148, 2))

	def test_misread_piece_count_is_taken_from_the_po_weight(self):
		po_lines = [po_line("y", "YK", 'GTV 18 150 YK WCB C', 49.5, uom="Kg", stock_uom="Nos", conversion_factor=2 / 49.5)]
		lines = [{"description": '18"X150# GTV YOKE', "qty": 25, "uom": "Kg", "pieces": 2}]
		matching.match_lines_to_po(lines, po_lines, threshold=40)
		(allocation,) = lines[0]["allocations"]
		self.assertEqual((allocation["qty"], allocation["pieces"]), (25, 1))
		self.assertEqual(lines[0]["_pieces_read"], 2)

	def test_line_on_a_fully_received_po_takes_the_other_invoice_po(self):
		from docvision.invoice_bot import processor

		yoke = po_line("y", "YK", "GTV 18 150 YK WCB C", 49.5, "SD2600626", uom="Kg", stock_uom="Nos", conversion_factor=2 / 49.5)
		lines = [
			{"line_no": 2, "description": '18"X150# GTV YOKE', "qty": 25, "uom": "Kg", "pieces": 1, "_po_done": "SD2600608"},
			{"line_no": 4, "description": '18"X150# GTV YOKE', "qty": 24.5, "uom": "Kg", "pieces": 1, "_po": "SD2600626"},
		]
		settings = frappe._dict(po_item_match_threshold=70, match_open_purchase_orders=0)
		with (
			patch.object(matching, "get_open_po_lines", return_value=[yoke]),
			patch.object(processor.frappe.db, "get_single_value", return_value="Yes"),
		):
			processor.match_items(lines, settings, "Gold Techno Art", "SD2600626")
		self.assertEqual([(l.get("purchase_order"), l.get("_pieces_used")) for l in lines], [("SD2600626", 1), ("SD2600626", 1)])
		self.assertIn("already fully received", lines[0]["note"])
		self.assertNotIn("_over", lines[0])

	def test_drawing_number_matches_even_with_a_dropped_zero(self):
		self.assertTrue(matching.drawing_matches("23T4500104_C", {"description": "WEDGE Drg No.: 23T450014_C"}))
		self.assertFalse(matching.drawing_matches("23T4500101_C", {"description": "WEDGE Drg No.: 23T450014_C"}))

	def test_supplier_wording_for_packing_and_grades(self):
		self.assertEqual(matching.grades_in("SPW GASKET (SS-316L+GRAPHITE)"), matching.grades_in("A240 SS316L"))
		lines = [{"description": "BRAIDED AND GRAPHITE RING SETS 132X103X15 MM", "qty": 4, "uom": "SETS"}]
		po_lines = [po_line("p", "P085", "PACKING(2-BRD+7-DM) 132X103X15 GRAPHITE BO", 4, uom="Set")]
		matching.match_lines_to_po(lines, po_lines, threshold=70)
		self.assertEqual(lines[0].get("item_code"), "P085")

	def test_heat_and_drawing_numbers_are_not_scored_as_text(self):
		self.assertEqual(matching.clean_description('18"X150# GTV BONNET Drg No.: 23T4500102_C Heat No.: GTA-369-2'), '18" X 150# GTV BONNET')

	def test_supplier_name_typo_and_legal_words(self):
		score = matching.supplier_name_score
		key = matching.company_key
		self.assertGreaterEqual(score(key("Everest Tools & Hardware Stores"), key("Everst Tools & Hardware S Tores")), 90)
		self.assertEqual(key("PRECISE TECHNOCAST PVT. LTD."), key("Precise Technocast Private Limited"))
		self.assertLess(score(key("Atul Technocast Pvt Ltd"), key("Precise Technocast Private Limited")), 90)

	def test_drawing_number_with_scanned_letters(self):
		line = {"description": "RF FBV BODY Cust, Drg. No : BE023G001001 REV.00"}
		self.assertTrue(matching.drawing_matches("BE023G00100I", line))
		self.assertTrue(matching.drawing_matches("BE023G00100I", {"description": "Drg No BE023G00100"}))
		self.assertFalse(matching.drawing_matches("BE023G02100I", line))

	def test_rf_and_bw_are_different_items(self):
		read = '2" X 300# RF FBV BODY'
		self.assertEqual(matching.conflict_penalty(read, ['2-FBV 2" 300# RF BODY A216 WCB']), 0)
		self.assertGreater(matching.conflict_penalty(read, ['2-FBV 2" 300# BW(40) BODY A216 WCB']), 0)

	def test_piece_units_are_the_same(self):
		from docvision.invoice_bot.processor import same_uom

		self.assertTrue(same_uom("Pcs", "Nos"))
		self.assertTrue(same_uom("SETS", "Set"))
		self.assertFalse(same_uom("Kg", "Nos"))

	def test_cut_item_names_inside_one_po(self):
		# ERP item names cut short; the invoice prints the full wording.
		po_lines = [
			po_line("a", "EC", '4496 2 FBV 1" 150# RF END C', 5, "PO-A", uom="Kg"),
			po_line("b", "BD", '4496 2 FBV 1" 150# RF BODY CF3M (KG)', 5, "PO-A", uom="Kg"),
		]
		lines = [
			{"description": '4496 2 FBV 1" 150# RF END COVER CF3M (KG)', "qty": 5, "uom": "Kg", "_po": "PO-A"},
			{"description": '4496 2 FBV 1" 150# RF BODY CF3M', "qty": 5, "uom": "Kg", "_po": "PO-A"},
		]
		matching.match_lines_to_po(lines, po_lines, threshold=45, preferred_po="PO-A")
		self.assertEqual([l.get("item_code") for l in lines], ["EC", "BD"])
		self.assertEqual(matching.complete_cut_words("RF END C", "RF END COVER CF3M"), "RF END COVER")

	def test_clash_rules_an_item_out_even_with_a_low_bar(self):
		po_lines = [po_line("a", "EC3M", '2-FBV 1" 150# RF END COVER A351 CF3M', 5, uom="Kg")]
		lines = [{"description": '2 FBV 1" 150# RF END COVER CF8M', "qty": 5, "uom": "Kg"}]
		matching.match_lines_to_po(lines, po_lines, threshold=45)
		self.assertFalse(lines[0].get("matched"))

	def test_po_number_shape_and_missing_po_message(self):
		from docvision.invoice_bot.processor import missing_po_message

		self.assertTrue(matching.looks_like_our_po("PO NO: SD2600440 DT 05/08"))
		self.assertFalse(matching.looks_like_our_po("PD0211/26-27"))
		text = missing_po_message({"SD2611111": ["2", "3"]})
		self.assertIn("SD2611111", text)
		self.assertIn("line 2, 3", text)
		self.assertIn("not added", text)

	def test_misread_separator_is_still_a_duplicate(self):
		from docvision.invoice_bot import receipt

		rows = [frappe._dict(name="PR-1", bill_no="GST/26-27/199")]
		with (
			patch.object(receipt.frappe.db, "get_value", return_value=None),
			patch.object(receipt.frappe, "get_all", return_value=rows),
		):
			self.assertEqual(receipt.find_existing_receipt("Prathana", "GSTI26-27/199"), "PR-1")
			self.assertIsNone(receipt.find_existing_receipt("Prathana", "GST/26-27/200"))

	def test_leading_zero_is_still_a_duplicate(self):
		from docvision.invoice_bot import receipt

		rows = [frappe._dict(name="PR-2", supplier_delivery_note="G/602/26-27")]
		with (
			patch.object(receipt.frappe.db, "get_value", return_value=None),
			patch.object(receipt.frappe, "get_all", return_value=rows) as get_all,
		):
			self.assertEqual(receipt.find_existing_receipt("Gold Techno Art", "G/0602/26-27"), "PR-2")
			self.assertEqual(get_all.call_args_list[0].kwargs["filters"]["bill_no"], ["like", "%602%"])
			self.assertIsNone(receipt.find_existing_receipt("Gold Techno Art", "G/0603/26-27"))


class TestExtraction(UnitTestCase):
	def _png(self, size=(3000, 1000)):
		buffer = io.BytesIO()
		Image.new("RGB", size, "white").save(buffer, format="PNG")
		return buffer.getvalue()

	def test_image_becomes_resized_jpeg(self):
		b64, pages = to_jpeg_base64(self._png(), "image/png")
		image = Image.open(io.BytesIO(base64.b64decode(b64)))
		self.assertEqual((image.format, pages), ("JPEG", 1))
		self.assertLessEqual(max(image.size), 2400)

	def test_pdf_uses_first_page_and_counts_pages(self):
		page = Image.new("RGB", (800, 1000), "white")
		buffer = io.BytesIO()
		page.save(buffer, format="PDF", save_all=True, append_images=[page, page])
		_b64, pages = to_jpeg_base64(buffer.getvalue(), "application/pdf")
		self.assertEqual(pages, 3)

	def test_pdf_gives_one_image_per_page_up_to_the_limit(self):
		page = Image.new("RGB", (800, 1000), "white")
		buffer = io.BytesIO()
		page.save(buffer, format="PDF", save_all=True, append_images=[page] * 6)
		images, total = to_jpeg_pages(buffer.getvalue(), "application/pdf")
		self.assertEqual((len(images), total), (5, 7))

	def test_extra_pages_are_added_after_the_first_image(self):
		class Agent:
			def __init__(self):
				self.messages = [
					frappe._dict(type="system", content_type="text", content="prompt"),
					frappe._dict(type="human", content_type="image", content="base64:{image_b64}"),
				]

			def append(self, _field, row):
				self.messages.append(frappe._dict(row))

		agent = Agent()
		add_page_messages(agent, 3)
		self.assertEqual(
			[row.content for row in agent.messages],
			["prompt", "base64:{image_b64}", "base64:{page_2_b64}", "base64:{page_3_b64}"],
		)

	def test_store_instructions_and_answer_reach_the_ai(self):
		from docvision.invoice_bot import extraction

		seen = {}

		class Service:
			def __init__(self, agent_doc):
				self.agent_doc = frappe._dict(llm="test-llm")

			def invoke(self, query, **kwargs):
				seen["query"] = query
				return {"is_invoice": True, "items": [{"description": "x", "qty": 1}]}

		with (
			patch("finbyzai.ai.agent.agent_service.AgentService", Service),
			patch.object(frappe, "get_doc", return_value=frappe._dict(messages=[])),
		):
			extraction.read_invoice("Agent", "img", caption="Skip row 3", question="Which row?", answer="Row 3")
		self.assertIn("Skip row 3", seen["query"])
		self.assertIn("You asked the store: Which row?", seen["query"])
		self.assertIn("The store answered: Row 3", seen["query"])

	def test_bad_files_give_a_plain_message(self):
		with self.assertRaises(ExtractionError):
			to_jpeg_base64(b"not a pdf", "application/pdf")
		with self.assertRaises(ExtractionError):
			to_jpeg_base64(b"not an image", "image/jpeg")


class TestReviewFixes(UnitTestCase):
	def test_network_error_does_not_leak_token(self):
		import requests

		from docvision.invoice_bot import telegram

		def boom(*args, **kwargs):
			raise requests.ConnectionError(f"Max retries exceeded with url: {args[1]}")

		with patch.object(telegram, "_token", return_value="SECRET-TOKEN"), patch("requests.request", side_effect=boom):
			with self.assertRaises(telegram.TelegramError) as ctx:
				telegram.call("getMe")
		self.assertNotIn("SECRET-TOKEN", str(ctx.exception))
		self.assertTrue(ctx.exception.__suppress_context__)  # traceback in Error Log has no URL either

	def test_reason_shows_only_user_facing_text(self):
		from docvision.invoice_bot.actions import reason

		frappe.local.message_log = []
		self.assertNotIn("SECRET", reason(RuntimeError("https://api.telegram.org/botSECRET/x")))
		self.assertEqual(reason(frappe.ValidationError("Accepted qty is missing")), "Accepted qty is missing")

	def test_submit_comment_failure_is_not_a_failed_submit(self):
		from docvision.invoice_bot import actions

		class Doc:
			name = "PR-TEST"

			def add_comment(self, *args):
				raise RuntimeError("comment table locked")

		with patch.object(actions, "safe_log") as log:
			actions.add_submit_comment(Doc(), "store@example.com", "Store (Telegram 1)")  # must not raise
		log.assert_called_once()

	def test_oversized_image_is_refused(self):
		from docvision.invoice_bot import extraction

		buffer = io.BytesIO()
		Image.new("RGB", (200, 200), "white").save(buffer, format="PNG")
		with patch.object(extraction, "MAX_IMAGE_PIXELS", 1000):
			with self.assertRaises(ExtractionError):
				to_jpeg_base64(buffer.getvalue(), "image/png")

	def test_very_wide_pdf_page_is_rendered_within_the_cap(self):
		page = Image.new("RGB", (9000, 100), "white")
		buffer = io.BytesIO()
		page.save(buffer, format="PDF", resolution=72)  # a page 9000 points wide
		b64, _pages = to_jpeg_base64(buffer.getvalue(), "application/pdf")
		self.assertLessEqual(max(Image.open(io.BytesIO(base64.b64decode(b64))).size), 2400)


class TestCodeReviewFixes(UnitTestCase):
	"""Cases from reports/Docvision_Invoice_Bot_Code_Review.md (21 Dec 2026)."""

	def test_zero_less_drawing_match_does_not_pick_between_two_items(self):
		self.assertEqual(matching.drawing_matches("23T4500140_C", {"description": "BODY 23T4500104_C"}), matching.DRAWING_LOOSE)
		po_lines = [
			frappe._dict(po_line("a", "BODY-104", "GTV BODY CASTING", 1, "PO-A"), drawing_no="23T4500104_C"),
			frappe._dict(po_line("b", "BODY-140", "GTV BODY CASTING", 1, "PO-B"), drawing_no="23T4500140_C"),
		]
		lines = [{"description": "GTV BODY CASTING Drg No.: 23T4500104_C", "qty": 1, "uom": "Nos"}]
		matching.match_lines_to_po(lines, po_lines, threshold=70)
		self.assertEqual(lines[0].get("item_code"), "BODY-104")
		# Only the zero-less look-alike is open: not taken at 100 without a check.
		lines = [{"description": "GTV BODY CASTING Drg No.: 23T4500104_C", "qty": 1, "uom": "Nos"}]
		matching.match_lines_to_po(lines, po_lines[1:], threshold=70)
		self.assertEqual(lines[0].get("_by_drawing_loose"), {"BODY-140"})

	def test_nos_with_pieces_filled_is_not_booked_as_kg(self):
		po_lines = [po_line("w", "WD", 'GTV 18" 150# WEDGE (FLEXIBLE) A216 WCB', 370, uom="Kg", stock_uom="Nos", conversion_factor=5 / 370)]
		lines = [{"description": '18"X150# GTV (FLEXIBLE) WEDGE', "qty": 5, "uom": "Nos", "pieces": 5, "rate": 140, "amount": 51800}]
		matching.match_lines_to_po(lines, po_lines, threshold=70)
		(allocation,) = lines[0]["allocations"]
		self.assertEqual((allocation["qty"], allocation["pieces"]), (370, 5))

	def test_supplier_order_number_in_line_po_field_is_ignored(self):
		from docvision.invoice_bot import processor

		lines = [{"line_no": 1, "description": "BODY", "po_no": "PD0211/26-27"}]
		with patch.object(matching, "find_purchase_order", return_value=None) as find:
			processor.resolve_line_pos(lines, "Precise")
		find.assert_not_called()
		self.assertNotIn("_po_missing", lines[0])

	def test_gstin_fallback_picks_the_closest_of_two_same_name_suppliers(self):
		suppliers = [
			frappe._dict(name="ACME-GJ", supplier_name="Acme Castings", gstin="24AAACA1234A1Z5"),
			frappe._dict(name="ACME-MH", supplier_name="Acme Castings", gstin="27AAACA1234A1Z5"),
		]
		with (
			patch.object(matching.frappe.db, "get_value", return_value=None),
			patch.object(matching.frappe.db, "sql", return_value=[]),
			patch.object(matching.frappe, "get_all", return_value=suppliers),
		):
			self.assertEqual(matching.match_supplier("ACME CASTINGS PVT LTD", "27AAACA1234A1Z6")[0], "ACME-MH")
			# One character off both: no guess.
			self.assertIsNone(matching.match_supplier("ACME CASTINGS PVT LTD", "25AAACA1234A1Z5")[0])

	def test_auto_submit_holds_a_receipt_that_needs_checking(self):
		from docvision.invoice_bot import processor

		request = frappe._dict(items_matched=2, items_read=2, instructions_applied=None, invoice_total=1000)
		pr = frappe._dict(grand_total=1000, flags=frappe._dict(dropped_charges=None))
		clean = [{"matched": 1, "note": None}, {"matched": 1, "note": "Matched by drawing number."}]
		self.assertEqual(processor.review_reasons(request, clean, pr, {}), [])
		unsure = [{"matched": 1, "note": "Closest item in PO X (names differ). Check it.", "_review": True}]
		self.assertEqual(processor.review_reasons(request, unsure, pr, {}), ["some lines need checking"])
		pr.grand_total = 900
		self.assertIn("the receipt total differs from the invoice", processor.review_reasons(request, clean, pr, {}))

	def test_every_warning_note_holds_auto_submit(self):
		"""UOM mismatch, another PO than printed and qty over the PO must keep the receipt a draft."""
		from docvision.invoice_bot import processor

		def matched(**extra):
			po = po_line("p", "BODY-3", "BODY 3 150 WCB", 10, "SD2600002")
			line = {
				"line_no": 1, "description": "BODY", "qty": 5, "uom": "Nos", "matched": 1, "match_score": 100,
				"item_code": "BODY-3", "purchase_order": "SD2600002", "_po_line": po,
				"allocations": [{"po_line": po, "qty": 5, "pieces": 0}],
			}
			line.update(extra)
			return line

		cases = {
			"uom": matched(uom="Kg"),
			"other po": matched(_po="SD2600001"),
			"over": matched(_over=True),
			"clean": matched(),
			"info only": matched(_weight_from="amount", _weight=5),
		}
		settings = frappe._dict(po_item_match_threshold=70, match_open_purchase_orders=0)
		with (
			patch.object(matching, "get_open_po_lines", return_value=[]),
			patch.object(processor.frappe.db, "get_single_value", return_value="Yes"),
		):
			processor.match_items(list(cases.values()), settings, "Supplier", None)
		self.assertEqual({k for k, line in cases.items() if line.get("_review")}, {"uom", "other po", "over"})

		request = frappe._dict(items_matched=1, items_read=1, instructions_applied=None, invoice_total=0)
		pr = frappe._dict(grand_total=0, flags=frappe._dict(dropped_charges=None))
		for key in ("uom", "other po", "over"):
			self.assertEqual(processor.review_reasons(request, [cases[key]], pr, {}), ["some lines need checking"], key)
		self.assertEqual(processor.review_reasons(request, [cases["clean"], cases["info only"]], pr, {}), [])


class TestUsageCost(UnitTestCase):
	def result(self, usage, meta=None, model="openrouter/openai/gpt-4.1"):
		from langchain_core.messages import AIMessage
		from langchain_core.outputs import ChatGeneration, LLMResult

		message = AIMessage(content="{}", usage_metadata=meta) if meta else AIMessage(content="{}")
		return LLMResult(generations=[[ChatGeneration(message=message)]], llm_output={"token_usage": usage, "model": model})

	def test_billed_cost_is_used_and_summed(self):
		tracker = UsageTracker()
		meta = {"input_tokens": 1000, "output_tokens": 200, "total_tokens": 1200}
		tracker.add(self.result({"cost": 0.004}, meta))
		tracker.add(self.result({"cost": 0.001}, meta))
		self.assertEqual((tracker.input_tokens, tracker.output_tokens), (2000, 400))
		self.assertEqual(tracker.cost(), (0.005, "Billed by provider"))

	def test_price_list_used_when_provider_gives_no_cost(self):
		tracker = UsageTracker()
		tracker.add(self.result({"prompt_tokens": 1_000_000, "completion_tokens": 0}))
		with patch("litellm.cost_per_token", return_value=(2.0, 0.0)):
			cost, source = tracker.cost()
		self.assertEqual((cost, source), (2.0, "LiteLLM price list"))

	def test_partial_provider_cost_falls_back_to_price_list(self):
		tracker = UsageTracker()
		meta = {"input_tokens": 1000, "output_tokens": 200, "total_tokens": 1200}
		tracker.add(self.result({"cost": 0.004}, meta))
		tracker.add(self.result({}, meta))
		with patch("litellm.cost_per_token", return_value=(0.01, 0.0)):
			self.assertEqual(tracker.cost(), (0.01, "LiteLLM price list"))

	def test_set_usage_keeps_configured_model(self):
		from docvision.invoice_bot.processor import set_usage

		tracker = UsageTracker()
		tracker.add(self.result({"cost": 0.004}, {"input_tokens": 10, "output_tokens": 5, "total_tokens": 15}, model="gpt-4.1-2025-04-14"))
		request = frappe._dict(ai_model="openrouter/openai/gpt-4.1")
		set_usage(request, tracker)
		self.assertEqual(request.ai_model, "openrouter/openai/gpt-4.1")
		self.assertEqual((request.total_tokens, request.ai_cost, request.cost_source), (15, 0.004, "Billed by provider"))

	def test_unknown_model_has_no_cost(self):
		tracker = UsageTracker()
		tracker.add(self.result({"prompt_tokens": 10, "completion_tokens": 5}, model="someone/made-up-model"))
		self.assertEqual(tracker.cost(), (None, "Not available"))


class TestReplyButtons(UnitTestCase):
	def test_draft_gets_open_print_submit_and_submitted_drops_submit(self):
		from docvision.invoice_bot import actions

		with (
			patch("frappe.utils.get_url_to_form", return_value="http://erp.example.com/desk/purchase-receipt/PR-1"),
			patch("frappe.db.get_value", return_value=0),
		):
			draft = actions.receipt_buttons("PR-1")
		self.assertEqual(draft[0][0]["url"], "https://erp.example.com/desk/purchase-receipt/PR-1")
		self.assertEqual([b["callback_data"] for b in draft[1]], ["pr:print:PR-1", "pr:submit:PR-1"])
		self.assertFalse(any("copy_text" in b for row in draft for b in row))

		with patch("frappe.db.get_value", return_value=1):
			submitted = actions.receipt_buttons("PR-1")
		self.assertEqual([b.get("callback_data") for b in submitted[0]], [None, "pr:print:PR-1"])

	def test_reply_is_resent_without_buttons_when_rejected(self):
		from docvision.invoice_bot import telegram

		calls = []

		def fake_call(method, timeout=15, **params):
			calls.append(params)
			if "reply_markup" in params:
				raise telegram.TelegramError("Bad Request: button URL invalid")

		with patch.object(telegram, "call", side_effect=fake_call), patch("frappe.log_error"):
			telegram.send_message(1, "done", buttons=[[{"text": "Open", "url": "http://localhost/x"}]])
		self.assertEqual(len(calls), 2)
		self.assertNotIn("reply_markup", calls[1])


class TestWebhook(IntegrationTestCase):
	TELEGRAM_ID = "999000555"

	def setUp(self):
		frappe.set_user("Administrator")
		settings = frappe.get_single("Invoice Bot Settings")
		self._saved = {"enabled": settings.enabled, "run_as_user": settings.run_as_user}
		frappe.db.set_single_value("Invoice Bot Settings", {"enabled": 1, "run_as_user": "Administrator"})
		settings.reload()
		settings.save()
		self.secret = settings.get_password("webhook_secret")
		self.sent, self.queued = [], []
		self._patches = [
			patch("docvision.invoice_bot.telegram.send_message", side_effect=lambda c, t, reply_to=None, buttons=None: self.sent.append(t)),
			patch("frappe.enqueue", side_effect=lambda *a, **k: self.queued.append(k)),
		]
		for p in self._patches:
			p.start()

	def tearDown(self):
		for p in self._patches:
			p.stop()
		frappe.db.rollback()  # each test starts with no bot users or requests
		frappe.db.set_single_value("Invoice Bot Settings", self._saved)

	def post(self, update, token=None):
		from docvision.invoice_bot.webhook import receive_update

		headers = {"X-Telegram-Bot-Api-Secret-Token": self.secret if token is None else token}
		frappe.local.request = Request(EnvironBuilder(method="POST", json=update, headers=headers).get_environ())
		frappe.local.response = frappe._dict()
		self.sent.clear()
		self.queued.clear()
		return receive_update()

	def message(self, update_id, **extra):
		return {
			"update_id": update_id,
			"message": {
				"message_id": update_id,
				"chat": {"id": 4242, "type": "private"},
				"from": {"id": int(self.TELEGRAM_ID), "first_name": "Store"},
				**extra,
			},
		}

	def allow(self):
		self.post(self.message(1, text="/start"))
		frappe.db.set_value("Invoice Bot User", self.TELEGRAM_ID, "allow_access", 1)

	def test_only_system_manager_can_link_erp_user(self):
		self.allow()
		doc = frappe.get_doc("Invoice Bot User", self.TELEGRAM_ID)
		frappe.set_user("Guest")  # any user without System Manager
		try:
			doc.user = "Administrator"
			with self.assertRaises(frappe.PermissionError):
				doc.save(ignore_permissions=True)
		finally:
			frappe.set_user("Administrator")

	def test_wrong_secret_is_rejected(self):
		self.assertEqual(self.post(self.message(1, text="/start"), token="wrong"), {"ok": False})
		self.assertEqual(frappe.local.response.http_status_code, 403)
		self.assertFalse(frappe.db.exists("Invoice Bot User", self.TELEGRAM_ID))

	def test_new_user_is_added_without_access(self):
		self.post(self.message(1, photo=[{"file_id": "f"}]))
		self.assertEqual(frappe.db.get_value("Invoice Bot User", self.TELEGRAM_ID, "allow_access"), 0)
		self.assertIn("do not have access", self.sent[0])
		self.assertFalse(self.queued)

	def test_photo_is_logged_and_queued_once(self):
		self.allow()
		self.post(self.message(2, photo=[{"file_id": "small"}, {"file_id": "big"}]))
		self.assertEqual(len(self.queued), 1)
		self.assertEqual(self.queued[0]["file_id"], "big")
		request = frappe.get_doc("Invoice Bot Request", self.queued[0]["request_name"])
		self.assertEqual((request.status, request.chat_id), ("Queued", "4242"))

		self.post(self.message(2, photo=[{"file_id": "big"}]))  # Telegram retry
		self.assertFalse(self.queued)

		self.post(self.message(3, photo=[{"file_id": "next"}]))  # while busy
		self.assertFalse(self.queued)
		self.assertIn("still being processed", self.sent[0])

	def test_unsupported_document_is_refused(self):
		self.allow()
		self.post(self.message(2, document={"file_id": "z", "mime_type": "application/zip"}))
		self.assertFalse(self.queued)
		self.assertIn("Only JPG", self.sent[0])

	def test_pdf_document_is_queued(self):
		self.allow()
		self.post(self.message(2, document={"file_id": "p", "mime_type": "application/pdf", "file_name": "inv.pdf"}))
		self.assertEqual(len(self.queued), 1)

	def tap(self, data, telegram_id=None):
		return {
			"update_id": 99,
			"callback_query": {
				"id": "cb1",
				"data": data,
				"from": {"id": int(telegram_id or self.TELEGRAM_ID)},
				"message": {"message_id": 50, "chat": {"id": 4242, "type": "private"}},
			},
		}

	def make_bot_request(self, receipt):
		frappe.get_doc(
			{"doctype": "Invoice Bot Request", "status": "Completed", "chat_id": "4242", "purchase_receipt": receipt}
		).insert(ignore_permissions=True, ignore_links=True)

	def test_button_tap_from_unknown_user_is_refused(self):
		with patch("docvision.invoice_bot.telegram.answer_callback") as answer:
			self.post(self.tap("pr:print:PR-X", telegram_id="12345"))
		self.assertIn("do not have access", answer.call_args.args[1])
		self.assertFalse(self.queued)

	def test_button_tap_on_receipt_not_made_by_bot_is_refused(self):
		self.allow()
		bot_made = frappe.get_all("Invoice Bot Request", filters={"purchase_receipt": ["is", "set"]}, pluck="purchase_receipt")
		receipt = frappe.db.get_value("Purchase Receipt", {"docstatus": 0, "name": ["not in", bot_made or [""]]}, "name")
		with patch("docvision.invoice_bot.telegram.answer_callback") as answer:
			self.post(self.tap(f"pr:submit:{receipt}"))
		self.assertIn("not created by the bot", answer.call_args.args[1])
		self.assertFalse(self.queued or self.sent)

	def test_print_and_submit_need_a_linked_erp_user(self):
		self.allow()
		receipt = frappe.db.get_value("Purchase Receipt", {"docstatus": 0}, "name")
		self.make_bot_request(receipt)
		with patch("docvision.invoice_bot.telegram.answer_callback") as answer:
			self.post(self.tap(f"pr:print:{receipt}"))
		self.assertIn("not linked to an ERP user", answer.call_args.args[1])
		self.assertFalse(self.queued)

	def test_print_and_submit_need_the_users_own_permission(self):
		self.allow()
		frappe.db.set_value("Invoice Bot User", self.TELEGRAM_ID, "user", "Guest")
		receipt = frappe.db.get_value("Purchase Receipt", {"docstatus": 0}, "name")
		self.make_bot_request(receipt)
		with patch("docvision.invoice_bot.telegram.answer_callback") as answer:
			self.post(self.tap(f"pr:submit:{receipt}"))
			self.assertIn("does not have permission to submit", answer.call_args.args[1])
			self.post(self.tap(f"pr:print:{receipt}"))
			self.assertIn("does not have permission to print", answer.call_args.args[1])
		self.assertFalse(self.queued or self.sent)

	def test_print_queues_pdf_and_submit_asks_first(self):
		self.allow()
		frappe.db.set_value("Invoice Bot User", self.TELEGRAM_ID, "user", "Administrator")
		receipt = frappe.db.get_value("Purchase Receipt", {"docstatus": 0}, "name")
		self.make_bot_request(receipt)
		with patch("docvision.invoice_bot.telegram.answer_callback"):
			self.post(self.tap(f"pr:print:{receipt}"))
			self.assertEqual(self.queued[0]["receipt"], receipt)
			self.assertTrue(self.queued[0]["job_id"].startswith("invoice-bot::send_print"))

			self.post(self.tap(f"pr:submit:{receipt}"))  # only asks; nothing submitted yet
			self.assertFalse(self.queued)
			self.assertIn("Submit Purchase Receipt", self.sent[0])

			with patch("docvision.invoice_bot.telegram.edit_buttons"):
				self.post(self.tap(f"pr:confirm:{receipt}:50"))
			self.assertTrue(self.queued[0]["job_id"].startswith("invoice-bot::submit_receipt"))
			self.assertEqual(self.queued[0]["source_message"], "50")
		self.assertEqual(frappe.db.get_value("Purchase Receipt", receipt, "docstatus"), 0)

	def test_group_chats_are_ignored(self):
		update = self.message(2, photo=[{"file_id": "big"}])
		update["message"]["chat"]["type"] = "group"
		self.post(update)
		self.assertFalse(self.queued or self.sent)

	def waiting_request(self):
		self.allow()
		self.post(self.message(2, document={"file_id": "p", "mime_type": "application/pdf", "file_name": "inv.pdf"}, caption="skip that row"))
		name = self.queued[0]["request_name"]
		frappe.db.set_value("Invoice Bot Request", name, {"status": "Waiting for Answer", "bot_question": "Which row?"})
		return name

	def test_caption_is_kept_as_instructions(self):
		name = self.waiting_request()
		request = frappe.get_doc("Invoice Bot Request", name)
		self.assertEqual((request.caption, request.telegram_file_id), ("skip that row", "p"))

	def test_typed_answer_reads_the_invoice_again(self):
		name = self.waiting_request()
		self.post(self.message(3, text="row 3"))
		self.assertEqual(len(self.queued), 1)
		self.assertEqual((self.queued[0]["request_name"], self.queued[0]["file_id"]), (name, "p"))
		self.assertEqual(frappe.db.get_value("Invoice Bot Request", name, ["status", "user_answer"]), ("Queued", "row 3"))

	def test_text_with_no_open_question_gets_help(self):
		self.allow()
		self.post(self.message(2, text="hello"))
		self.assertFalse(self.queued)
		self.assertIn("caption", self.sent[0])

	def test_new_invoice_drops_the_open_question(self):
		name = self.waiting_request()
		self.post(self.message(3, document={"file_id": "q", "mime_type": "application/pdf", "file_name": "b.pdf"}))
		self.assertEqual(frappe.db.get_value("Invoice Bot Request", name, "status"), "Failed")
		self.assertEqual(len(self.queued), 1)

	def test_question_buttons(self):
		name = self.waiting_request()
		with patch("docvision.invoice_bot.telegram.answer_callback") as toast, patch("docvision.invoice_bot.telegram.edit_buttons"):
			self.post(self.tap(f"iq:go:{name}", 111))  # someone else
			self.assertIn("not yours", toast.call_args[0][1])
			self.assertFalse(self.queued)

			self.post(self.tap(f"iq:go:{name}"))
			self.assertEqual(self.queued[0]["as_printed"], True)
			self.assertEqual(self.queued[0]["file_id"], "p")

			frappe.db.set_value("Invoice Bot Request", name, "status", "Waiting for Answer")
			self.post(self.tap(f"iq:cancel:{name}"))
			self.assertEqual(frappe.db.get_value("Invoice Bot Request", name, "status"), "Failed")


class TestWithoutHub(IntegrationTestCase):
	"""A finbyzai before 16.2.0 has no hub: no AI Function doctype and no ai_function field."""

	def setUp(self):
		from docvision.invoice_bot import setup

		real_exists, real_meta = frappe.db.exists, frappe.get_meta

		def exists(doctype, name=None, *args, **kwargs):
			if (doctype, name) == ("DocType", "AI Function"):
				return None
			return real_exists(doctype, name, *args, **kwargs)

		def get_meta(doctype, *args, **kwargs):
			if doctype == "AI Agent":
				return frappe._dict(has_field=lambda field: field != "ai_function")
			return real_meta(doctype, *args, **kwargs)

		self.agent = setup.AGENT_NAME
		for target, new in (("exists", exists), ("get_meta", get_meta)):
			patcher = patch.object(frappe.db if target == "exists" else frappe, target, new)
			patcher.start()
			self.addCleanup(patcher.stop)
		# any import of the hub fails, as it does on that version
		blocked = patch.dict("sys.modules", {"finbyzai.hub": None})
		blocked.start()
		self.addCleanup(blocked.stop)

	def test_setup_does_not_need_the_hub(self):
		from docvision.invoice_bot import setup

		self.assertIsNone(setup._ensure_function())
		setup._link_unchanged_agent(None)

	def test_every_page_is_read_by_the_agent(self):
		from docvision.invoice_bot import extraction

		self.assertEqual(extraction.pages_supported(self.agent), extraction.MAX_PAGES)
		agent = frappe._dict(
			llm="openai/gpt-4.1",
			messages=[frappe._dict(type="human", content_type="image", content="base64:{image_b64}")],
		)
		agent.append = lambda field, row: agent[field].append(frappe._dict(row))
		output = {"is_invoice": True, "items": [{"description": "Body casting", "qty": 2}]}
		with (
			patch.object(extraction.frappe, "get_doc", return_value=agent),
			patch("finbyzai.ai.agent.agent_service.AgentService") as service,
		):
			service.return_value.invoke.return_value = output
			service.return_value.agent_doc = agent
			data, model = extraction.read_invoice(self.agent, ["AAAA", "BBBB"])
		sent = service.return_value.invoke.call_args.kwargs
		self.assertEqual((sent["image_b64"], sent["page_2_b64"]), ("AAAA", "BBBB"))
		self.assertEqual((data["items"][0]["description"], model), ("Body casting", "openai/gpt-4.1"))


@unittest.skipUnless(find_spec("finbyzai.hub"), "the installed finbyzai has no hub")
class TestHubReader(IntegrationTestCase):
	"""The reading runs as the hub AI Function supplier_invoice_reader (TASK41818)."""

	def linked_agent(self):
		from docvision.invoice_bot import setup

		setup.ensure_agent()
		frappe.db.set_value("AI Agent", setup.AGENT_NAME, "ai_function", setup.FUNCTION_NAME)
		# the old engine would make a real model call
		blocked = patch("finbyzai.ai.agent.agent_service.AgentService.invoke", side_effect=AssertionError("old engine"))
		blocked.start()
		self.addCleanup(blocked.stop)
		return setup.AGENT_NAME

	def test_function_keeps_the_agents_prompt_and_schema(self):
		from docvision.invoice_bot import setup

		(prompt,) = setup.prompts()
		(function,) = setup.functions()
		self.assertEqual((prompt["system"], prompt["user"]), (setup.SYSTEM_PROMPT, "{{ query }}"))
		self.assertEqual((function["kind"], function["output_schema"]), ("JSON", setup.OUTPUT_SCHEMA))
		self.assertEqual(function["temperature"], 0)

	def test_agent_links_to_the_function_unless_its_prompt_was_changed(self):
		from docvision.invoice_bot import setup

		setup.ensure_agent()
		self.assertEqual(frappe.db.get_value("AI Agent", setup.AGENT_NAME, "ai_function"), setup.FUNCTION_NAME)
		self.assertEqual(frappe.db.get_value("AI Function", setup.FUNCTION_NAME, "engine"), "docvision")

		message = {"parent": setup.AGENT_NAME, "type": "system"}
		self.addCleanup(frappe.db.set_value, "Chat Message", message, "content", setup.SYSTEM_PROMPT)
		self.addCleanup(frappe.db.set_value, "AI Agent", setup.AGENT_NAME, "ai_function", setup.FUNCTION_NAME)
		frappe.db.set_value("AI Agent", setup.AGENT_NAME, "ai_function", None)
		frappe.db.set_value("Chat Message", message, "content", "Our own prompt")
		setup.ensure_agent()
		self.assertFalse(frappe.db.get_value("AI Agent", setup.AGENT_NAME, "ai_function"))

	def test_linked_agent_reads_through_the_function_and_counts_usage(self):
		from docvision.invoice_bot import extraction, setup

		self.linked_agent()
		call = frappe.get_doc(
			{
				"doctype": "AI Call", "status": "Success", "model": "openrouter/openai/gpt-4.1", "input_tokens": 1200,
				"output_tokens": 300, "cost": 0.0042, "cost_source": "Provider",
			}
		)
		call.flags.ignore_mandatory = call.flags.ignore_links = True
		call.insert(ignore_permissions=True)
		output = {"is_invoice": True, "items": [{"description": "Ball valve 2in", "qty": 4}, {"description": " ", "qty": 0}]}
		tracker = UsageTracker()
		with patch("finbyzai.hub.functions.run_function", return_value={"output": output, "ai_call": call.name}) as run:
			data, model = extraction.read_invoice(setup.AGENT_NAME, "AAAA", caption="urgent", tracker=tracker)
		name, inputs = run.call_args.args
		self.assertEqual(name, setup.FUNCTION_NAME)
		self.assertEqual(inputs["image_urls"], ["data:image/jpeg;base64,AAAA"])
		self.assertNotIn("pages", inputs["query"])
		self.assertIn("urgent", inputs["query"])
		self.assertEqual([item["description"] for item in data["items"]], ["Ball valve 2in"])
		self.assertEqual(model, "openrouter/openai/gpt-4.1")
		self.assertEqual((tracker.input_tokens, tracker.output_tokens), (1200, 300))
		self.assertEqual(tracker.cost(), (0.0042, "AI Call (Provider)"))

	def test_too_large_image_is_refused_before_the_call(self):
		from docvision.invoice_bot import extraction, setup

		self.linked_agent()
		with patch("finbyzai.hub.functions.run_function") as run, patch("finbyzai.hub.functions.MAX_IMAGE_URL_LENGTH", 10):
			with self.assertRaises(ExtractionError):
				extraction.read_invoice(setup.AGENT_NAME, "A" * 100)
		run.assert_not_called()

	def _pdf(self, pages):
		page = Image.new("RGB", (800, 1000), "white")
		buffer = io.BytesIO()
		page.save(buffer, format="PDF", save_all=True, append_images=[page] * (pages - 1))
		return buffer.getvalue()

	def test_three_page_pdf_sends_three_images_through_the_function(self):
		from docvision.invoice_bot import extraction, setup

		agent = self.linked_agent()
		self.assertEqual(extraction.pages_supported(agent), extraction.MAX_PAGES)
		images, total = to_jpeg_pages(self._pdf(3), "application/pdf", extraction.pages_supported(agent))
		self.assertEqual((len(images), total), (3, 3))
		output = {"is_invoice": True, "items": [{"description": "Body casting", "qty": 2}]}
		with patch("finbyzai.hub.functions.run_function", return_value={"output": output, "ai_call": None}) as run:
			data, _model = extraction.read_invoice(agent, images)
		run.assert_called_once()
		name, inputs = run.call_args.args
		self.assertEqual(name, setup.FUNCTION_NAME)
		self.assertNotIn("image_url", inputs)
		self.assertEqual(inputs["image_urls"], [f"data:image/jpeg;base64,{image}" for image in images])
		self.assertIn("It has 3 pages", inputs["query"])
		self.assertEqual(data["items"][0]["description"], "Body casting")

	def test_pages_over_the_total_size_are_refused_before_the_call(self):
		from docvision.invoice_bot import extraction

		agent = self.linked_agent()
		with patch("finbyzai.hub.functions.run_function") as run, patch("finbyzai.hub.functions.MAX_TOTAL_IMAGE_URL_LENGTH", 100):
			with self.assertRaises(ExtractionError):
				extraction.read_invoice(agent, ["A" * 40, "A" * 40])
		run.assert_not_called()

	def test_older_hub_reads_one_page_with_image_url(self):
		from finbyzai.hub import functions

		from docvision.invoice_bot import extraction

		agent = self.linked_agent()
		limit = functions.MAX_IMAGE_URLS
		del functions.MAX_IMAGE_URLS  # a hub from before image_urls
		self.addCleanup(setattr, functions, "MAX_IMAGE_URLS", limit)
		self.assertEqual(extraction.pages_supported(agent), 1)
		output = {"is_invoice": True, "items": []}
		with patch("finbyzai.hub.functions.run_function", return_value={"output": output, "ai_call": None}) as run:
			extraction.read_invoice(agent, ["AAAA"])
			_name, inputs = run.call_args.args
			self.assertEqual(inputs["image_url"], "data:image/jpeg;base64,AAAA")
			self.assertNotIn("image_urls", inputs)
			with self.assertRaises(frappe.ValidationError):
				extraction.read_invoice(agent, ["AAAA", "BBBB"])
		self.assertEqual(run.call_count, 1)
