import ast
import unittest
from pathlib import Path


BOT_PATH = Path(__file__).resolve().parents[1] / "bot.py"
TREE = ast.parse(BOT_PATH.read_text(encoding="utf-8"))


class CustomerInteractionConnectionTests(unittest.TestCase):
    def test_interaction_logger_sets_busy_timeout_once(self):
        function = next(
            node for node in TREE.body
            if isinstance(node, ast.FunctionDef)
            and node.name == "log_customer_interaction"
        )
        pragmas = [
            node for node in ast.walk(function)
            if isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr == "execute"
            and node.args
            and isinstance(node.args[0], ast.Constant)
            and node.args[0].value == "PRAGMA busy_timeout=30000"
        ]
        self.assertEqual(len(pragmas), 1)


if __name__ == "__main__":
    unittest.main()
