import ast
import pathlib
import unittest


ROOT = pathlib.Path(__file__).resolve().parents[1]
SOURCE = (ROOT / "bot.py").read_text(encoding="utf-8")
TREE = ast.parse(SOURCE)


class WolvPayInvoiceDescriptionTests(unittest.TestCase):
    def test_product_invoice_description_uses_selected_button_label(self):
        handler = next(
            node for node in TREE.body
            if isinstance(node, ast.AsyncFunctionDef) and node.name == "handle_callback"
        )
        calls = [
            node for node in ast.walk(handler)
            if isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr == "post"
        ]
        demo_call = next(
            node for node in calls
            if any(
                isinstance(child, ast.Constant)
                and isinstance(child.value, str)
                and "UNARED_SANDBOX_DEMO" in child.value
                for child in ast.walk(node)
            )
        ) if any(
            isinstance(child, ast.Constant)
            and isinstance(child.value, str)
            and "UNARED_SANDBOX_DEMO" in child.value
            for call in calls for child in ast.walk(call)
        ) else None
        # Locate the product checkout by its amount and product-specific label.
        if demo_call is None:
            product_post = next(
                node for node in calls
                if any(
                    isinstance(child, ast.JoinedStr)
                    and any(
                        isinstance(part, ast.FormattedValue)
                        and isinstance(part.value, ast.Subscript)
                        and isinstance(part.value.value, ast.Name)
                        and part.value.value.id == "labels"
                        for part in child.values
                    )
                    for child in ast.walk(node)
                )
            )
            self.assertIsNotNone(product_post)
        else:
            self.fail("The legacy SANDBOX_DEMO invoice description remains.")

    def test_invoice_descriptions_do_not_expose_telegram_ids_or_sandbox_codes(self):
        descriptions = []
        for node in ast.walk(TREE):
            if not isinstance(node, ast.Dict):
                continue
            for key, value in zip(node.keys, node.values):
                if isinstance(key, ast.Constant) and key.value == "description":
                    descriptions.append(ast.get_source_segment(SOURCE, value) or "")
        self.assertTrue(descriptions)
        joined = "\n".join(descriptions).upper()
        self.assertNotIn("SANDBOX_DEMO", joined)
        self.assertNotIn("TELEGRAM_ID", joined)
        self.assertIn("Páginas de CC", "\n".join(descriptions))
        self.assertIn("Recarga de saldo", "\n".join(descriptions))
        self.assertIn("BOT EXTRATO BANCARIO", "\n".join(descriptions))


if __name__ == "__main__":
    unittest.main()
