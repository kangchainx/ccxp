import unittest

from linecount import count_lines


class LineCountTest(unittest.TestCase):
    def test_empty(self):
        self.assertEqual(count_lines(""), 0)

    def test_last_line_without_newline(self):
        self.assertEqual(count_lines("first\nsecond"), 2)

    def test_two_lines(self):
        self.assertEqual(count_lines("first\nsecond\n"), 2)


if __name__ == "__main__":
    unittest.main()
