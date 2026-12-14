import pathlib, re, unittest
HTML = (pathlib.Path(__file__).parent.parent / "dashboard" / "index.html").read_text()
class DashboardTest(unittest.TestCase):
    def test_is_full_html_document(self):
        self.assertTrue(HTML.lstrip().startswith("<!DOCTYPE html>"))
        self.assertIn("<body>", HTML)
        self.assertEqual(HTML.count("<script>"), 1)
        self.assertEqual(HTML.count("</script>"), 1)
        # script must come after markup, raw JS must not be page text
        self.assertLess(HTML.index("<body>"), HTML.index("<script>"))
        self.assertLess(HTML.index("Why was a thread"), HTML.index("<script>"))
    def test_every_js_id_exists_in_markup(self):
        markup = HTML.split("<script>")[0]
        ids = set(re.findall(r'getElementById\(\'([^\']+)\'\)', HTML))
        for i in ids:
            self.assertIn(f'id="{i}"', markup, i)
if __name__ == "__main__":
    unittest.main()
