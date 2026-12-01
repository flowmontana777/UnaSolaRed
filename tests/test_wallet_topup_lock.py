import ast
import asyncio
import pathlib
import unittest


ROOT = pathlib.Path(__file__).resolve().parents[1]
BOT_SOURCE = (ROOT / "bot.py").read_text(encoding="utf-8")
BOT_TREE = ast.parse(BOT_SOURCE)


def load_wallet_topup_lock_factory():
    node = next(
        item for item in BOT_TREE.body
        if isinstance(item, ast.FunctionDef) and item.name == "get_wallet_topup_lock"
    )
    module = ast.Module(body=[node], type_ignores=[])
    namespace = {"asyncio": asyncio, "_WALLET_TOPUP_LOCKS": {}}
    exec(compile(module, "bot.py", "exec"), namespace)
    return namespace["get_wallet_topup_lock"]


class WalletTopupLockTests(unittest.IsolatedAsyncioTestCase):
    async def test_same_user_shares_lock_and_different_users_do_not(self):
        get_lock = load_wallet_topup_lock_factory()
        first = get_lock(77)
        self.assertIs(first, get_lock(77))
        self.assertIsNot(first, get_lock(78))

        entered = []
        first_entered = asyncio.Event()
        release_first = asyncio.Event()

        async def first_request():
            async with get_lock(77):
                entered.append("first")
                first_entered.set()
                await release_first.wait()

        async def second_request():
            await first_entered.wait()
            async with get_lock(77):
                entered.append("second")

        first_task = asyncio.create_task(first_request())
        second_task = asyncio.create_task(second_request())
        await first_entered.wait()
        await asyncio.sleep(0)
        self.assertEqual(entered, ["first"])
        release_first.set()
        await asyncio.gather(first_task, second_task)
        self.assertEqual(entered, ["first", "second"])

    def test_wallet_invoice_lookup_and_creation_are_inside_lock(self):
        handler = next(
            node for node in BOT_TREE.body
            if isinstance(node, ast.AsyncFunctionDef) and node.name == "receive_request"
        )
        lock_acquire_line = next(
            node.lineno for node in ast.walk(handler)
            if isinstance(node, ast.Await)
            and isinstance(node.value, ast.Call)
            and isinstance(node.value.func, ast.Attribute)
            and node.value.func.attr == "acquire"
            and isinstance(node.value.func.value, ast.Name)
            and node.value.func.value.id == "topup_lock"
        )
        reuse_line = next(
            node.lineno for node in ast.walk(handler)
            if isinstance(node, ast.Call)
            and isinstance(node.func, ast.Name)
            and node.func.id == "reuse_pending_invoice_if_available"
        )
        post_line = next(
            node.lineno for node in ast.walk(handler)
            if isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr == "post"
        )
        self.assertLess(lock_acquire_line, reuse_line)
        self.assertLess(lock_acquire_line, post_line)

        release_in_finally = any(
            isinstance(node, ast.Try)
            and any(
                isinstance(item, ast.Expr)
                and isinstance(item.value, ast.Call)
                and isinstance(item.value.func, ast.Attribute)
                and item.value.func.attr == "release"
                and isinstance(item.value.func.value, ast.Name)
                and item.value.func.value.id == "topup_lock"
                for item in node.finalbody
            )
            for node in ast.walk(handler)
        )
        self.assertTrue(release_in_finally)


if __name__ == "__main__":
    unittest.main()
