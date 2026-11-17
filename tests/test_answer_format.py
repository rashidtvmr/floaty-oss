import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "apps/socket_stream_desktop/ui"))
from answer_format import (MAX_BLOCKS, answer_parts, markdown_blocks, markdown_runs,
                           question_title, _width)


class AnswerFormatTests(unittest.TestCase):
    def test_streaming_envelope_never_echoes_question_in_answer_area(self):
        answer = "Question: Find two indices.\nAnswer: Use a hash map."
        split = answer.index("Use a hash map.")
        for index in range(1, split):
            self.assertEqual(answer_parts(answer[:index])[1], "", index)
        self.assertEqual(answer_parts(answer), ("Find two indices.", "Use a hash map."))

    def test_plain_answers_and_code_containing_answer_label_are_not_stripped(self):
        raw = "Use this:\n```python\nprint('Answer: yes')\n```"
        self.assertEqual(answer_parts(raw), ("", raw))
        self.assertEqual(answer_parts("**Answer:** hello"), ("", "hello"))

    def test_code_preserves_operators_indentation_and_markdown_characters(self):
        raw = "## Solution\n```python\ndef f(x):\n    return x ** 2  # `code`\n```\n**Time:** O(n)\n"
        runs = markdown_runs(raw)
        self.assertIn(("Solution\n", "heading"), runs)
        self.assertIn(("PYTHON\n", "code_language"), runs)
        self.assertIn(("    return x ** 2  # `code`\n", "code_block"), runs)
        self.assertIn(("Time:", "strong"), runs)
        self.assertNotIn("```", "".join(text for text, _ in runs))

    def test_partial_fence_remains_code_until_stream_finishes(self):
        self.assertEqual(markdown_runs("```rust\n    let value = 1;"), [
            ("RUST\n", "code_language"), ("    let value = 1;", "code_block")])
        runs = markdown_runs("~~~\n**literal**\n~~~\n- **Done** with `x`\n")
        self.assertIn(("**literal**\n", "code_block"), runs)
        self.assertIn(("•  ", "body"), runs)
        self.assertIn(("x", "code"), runs)

    def test_title_uses_summary_and_bounds_without_losing_original(self):
        question = "A large\n recognized task " * 100
        self.assertLessEqual(len(question_title(question)), 220)
        self.assertEqual(question_title(question, "Question: Two Sum\nAnswer: A"), "Two Sum")
        self.assertEqual(question_title("line one\nline two"), "line one line two")

    def test_html_and_uris_are_inert_text(self):
        text = "<img src='https://example.test/track'>\n[open](file:///private/data)"
        self.assertEqual("".join(part for part, _ in markdown_runs(text)), text)

    def test_comparison_table_is_aligned_and_not_raw_markdown(self):
        raw = "| Aspect | type | interface |\n| --- | --- | --- |\n| Union | Yes | No |\n| Merge | No | Yes |\n"
        runs = markdown_runs(raw)
        rows = [text for text, tag in runs if tag in ("table_header", "table_row")]
        self.assertEqual(len(set(_width(row.rstrip("\n")) for row in rows)), 1)
        self.assertIn(("\n", "body"), runs)
        self.assertTrue(any(tag == "table_header" and "interface" in text for text, tag in runs))
        self.assertIn("Union", "".join(rows))
        self.assertNotIn("---", "".join(rows))

    def test_table_pipes_in_code_and_escaped_cells_do_not_split_columns(self):
        raw = "A | B\n--- | ---\n`A | B` | x\\|y\n"
        text = "".join(part for part, _ in markdown_runs(raw))
        self.assertIn("A | B", text)
        self.assertIn("x|y", text)

    def test_table_cjk_and_long_cells_wrap_without_losing_content(self):
        raw = "| Feature | 内容 |\n| :--- | ---: |\n| " + "x" * 110 + " | 漢字 |\n"
        rows = [text for text, tag in markdown_runs(raw) if tag.startswith("table_")]
        self.assertEqual(len(set(_width(row.rstrip("\n")) for row in rows)), 1)
        self.assertEqual("".join(rows).count("x"), 110)
        self.assertIn("漢字", "".join(rows))

    def test_code_fences_and_incomplete_tables_are_not_parsed_as_tables(self):
        raw = "```text\nA | B\n--- | ---\n```\n"
        self.assertFalse(any(tag.startswith("table_") for _, tag in markdown_runs(raw)))
        incomplete = "| A | B |\n| --"
        self.assertEqual("".join(text for text, _ in markdown_runs(incomplete)), incomplete)
        self.assertTrue(any(tag == "table_header" for _, tag in
                            markdown_runs("| A | B |\n| --- | --- |\n| unfinished")))


class MarkdownBlocksTests(unittest.TestCase):
    def test_blocks_split_prose_code_table_and_pills_in_order(self):
        raw = ("Intro line\n"
               "```python\nprint('x')\n```\n"
               "| A | B |\n| --- | --- |\n| 1 | 2 |\n"
               "1. first\n2. second\n"
               "Closing prose\n")
        blocks = markdown_blocks(raw)
        self.assertEqual([block['type'] for block in blocks],
                         ['prose', 'code', 'table', 'pills', 'prose'])
        self.assertEqual(blocks[1]['language'], 'python')
        self.assertEqual(blocks[1]['text'], "print('x')\n")
        self.assertEqual(blocks[2]['rows'], [['A', 'B'], ['1', '2']])
        self.assertEqual(blocks[3]['items'], ['first', 'second'])
        self.assertIn("Closing prose", blocks[4]['text'])

    def test_unfinished_fence_stays_one_inert_code_block(self):
        blocks = markdown_blocks("```rust\nlet x = 1;")
        self.assertEqual(len(blocks), 1)
        self.assertEqual(blocks[0]['type'], 'code')
        self.assertEqual(blocks[0]['language'], 'rust')
        self.assertEqual(blocks[0]['text'], "let x = 1;")

    def test_html_urls_and_control_text_are_never_executable_nodes(self):
        raw = ("<img src='https://example.test/track'>\n"
               "[open](file:///private/data)\n"
               "```html\n<script>alert(1)</script>\n```\n")
        blocks = markdown_blocks(raw)
        self.assertEqual(blocks[0]['type'], 'prose')
        self.assertIn("<img", blocks[0]['text'])
        self.assertEqual(blocks[1]['type'], 'code')
        self.assertIn("<script>", blocks[1]['text'])

    def test_pathological_input_is_bounded_to_max_blocks(self):
        blocks = markdown_blocks("\n".join(f"line {n}" for n in range(4000)))
        self.assertLessEqual(len(blocks), MAX_BLOCKS)
        # No content is lost: the tail is folded into the final prose block.
        self.assertIn("line 3999", blocks[-1]['text'])

    def test_empty_and_whitespace_inputs_have_no_blocks(self):
        self.assertEqual(markdown_blocks(""), [])
        self.assertEqual(markdown_blocks(None), [])
        self.assertEqual(markdown_blocks("   \n\n"), [{'type': 'prose', 'text': '   \n\n'}])


if __name__ == "__main__":
    unittest.main()
