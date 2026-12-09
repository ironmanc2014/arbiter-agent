"""规范化序列化的边界行为。

这些用例存在的理由：确定性的失效**从不**发生在"跑两次结果一样"这种测试里，
它发生在键顺序、浮点、bool/int、编码这几个角落里。
"""

from __future__ import annotations

import unittest

from arbiter.canonical import CanonicalError, canon_text, payload_hash, state_hash


class CanonicalTests(unittest.TestCase):
    def test_key_order_does_not_matter(self) -> None:
        a = {"b": 2, "a": 1}
        b = {"a": 1, "b": 2}
        self.assertEqual(canon_text(a), canon_text(b))
        self.assertEqual(state_hash(a), state_hash(b))

    def test_insertion_order_does_not_matter_for_nested(self) -> None:
        a = {"outer": {"y": [3, 2, 1], "x": "v"}}
        b = {"outer": {"x": "v", "y": (3, 2, 1)}}
        self.assertEqual(canon_text(a), canon_text(b))

    def test_float_is_rejected(self) -> None:
        with self.assertRaises(CanonicalError):
            canon_text({"ratio": 0.5})
        with self.assertRaises(CanonicalError):
            state_hash({"x": [1.0]})

    def test_bool_is_not_int(self) -> None:
        # Python 里 True == 1，但哈希域里它们必须不同，否则「开关」和「计数」会撞车
        self.assertNotEqual(canon_text(True), canon_text(1))
        self.assertNotEqual(state_hash({"v": True}), state_hash({"v": 1}))

    def test_non_str_key_is_rejected(self) -> None:
        with self.assertRaises(CanonicalError):
            canon_text({1: "a"})

    def test_unicode_survives_round_trip(self) -> None:
        text = "备注：α β 中文 🚀"
        self.assertIn(text, canon_text({"note": text}))

    def test_negative_and_large_ints(self) -> None:
        self.assertEqual(canon_text(-1), "-1")
        self.assertEqual(canon_text(2**63), str(2**63))

    def test_hash_carries_version_prefix(self) -> None:
        self.assertTrue(state_hash({}).startswith("sha256:v1:"))
        self.assertTrue(payload_hash([]).startswith("sha256:v1:"))

    def test_empty_structures(self) -> None:
        self.assertEqual(canon_text({}), "{}")
        self.assertEqual(canon_text([]), "[]")
        self.assertEqual(canon_text(()), "[]")


if __name__ == "__main__":
    unittest.main()
