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
