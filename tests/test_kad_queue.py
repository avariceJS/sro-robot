import unittest
from unittest.mock import Mock

from app.services.kad_queue import parse_dockets, queue_state


class KadQueueTests(unittest.TestCase):
    def test_order_and_separators(self):
        self.assertEqual(parse_dockets("\n № A45 – 9 / 2099, А99-10/2099\r\nа1‑23/2098;\t"),
                         ["А45-9/2099", "А99-10/2099", "А1-23/2098"])

    def test_paste_one_line_of_fifty_dockets(self):
        numbers = [f"А9-{i}/2099" for i in range(50)]
        self.assertEqual(parse_dockets("  ".join(numbers)), numbers)
        self.assertEqual(parse_dockets("А9-2/2099 № A9 - 3 / 2099"), numbers[2:4])

    def test_rejects_the_whole_list_before_search(self):
        for raw in (" ", "А9-2/2099\n№A9—2/2099", "А9-2/2099, не номер",
                    "А9-2/2099 9-3/2099", "A1-" + "0" * 62 + "/2099",
                    "\n".join(f"А1-{n}/2099" for n in range(51))):
            with self.subTest(raw=raw), self.assertRaises(ValueError):
                parse_dockets(raw)

    def test_key_rotation_and_employee_change_cannot_recover_numbers(self):
        db = Mock()
        db.execute.return_value = []
        raw = "\n".join(f"А1-{n}/2099" for n in range(50))
        plan = queue_state(db, 3, "a" * 32, raw=raw, token="")
        self.assertEqual(len(set(row["requestId"] for row in plan["items"])), 50)
        self.assertEqual(queue_state(db, 3, "a" * 32, raw="", token=plan["token"]), plan)
        for actor, secret in ((4, "a" * 32), (3, "b" * 32), (3, "short")):
            with self.assertRaises(ValueError):
                queue_state(db, actor, secret, raw="", token=plan["token"])

    def test_append_preserves_existing_request_ids_and_is_employee_bound(self):
        db = Mock()
        db.execute.return_value = []
        def plan(raw="", token="", extra="", actor=3):
            return queue_state(db, actor, "a" * 32, raw=raw, token=token, append_token=extra)
        first = plan("А1-1/2099")
        more = plan("А2-2/2099 | 01.03.2099")
        joined = plan(token=first["token"], extra=more["token"])
        self.assertEqual(joined["items"], first["items"] + more["items"])
        self.assertEqual(plan(token=joined["token"]), joined)
        for rejected in (first, plan("А3-3/2099", actor=4),
                         plan("\n".join(f"А4-{i}/2099" for i in range(50)))):
            with self.assertRaises(ValueError):
                plan(token=first["token"], extra=rejected["token"])
