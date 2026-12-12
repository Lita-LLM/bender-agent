"""Выключенный учёт заражения (guard.taint = False): ход после чужого текста ведёт себя как обычный.

Остаются отдельные требования: ключ поиска без привязки к хосту спрашивается всегда, независимо от заражения."""
from bender.core.app import App
from bender.guard.policy import Action
from tests.helpers import TempDirCase, async_test


class TaintSettingTest(TempDirCase):
    async def start(self):
        self.app = App(self.tmp / "data")
        self.app.secrets.set("search:tavily", "sensitive-key", allow={"tools": ["web_search"]})

    async def close(self):
        await self.app.close()

    def act(self, capability, target, **detail):
        return Action(capability, target, actor="schedule", tool="web_search", tainted=True, unattended=True, detail=detail)

    @async_test
    async def test_taint_off_background_read_and_bound_key_run(self):
        await self.start()
        try:
            self.app.settings.set("guard", {"taint": False})
            self.assertEqual(self.app.guard.policy.decide(self.act("net.read", "https://example.org/")).verdict, "allow")
            d = self.app.guard.policy.decide(self.act("secret.use", "search:tavily", search_key="tavily", host="api.tavily.com"))
            self.assertEqual(d.verdict, "allow")
        finally:
            await self.close()

    @async_test
    async def test_taint_on_unbound_key_is_denied_by_taint(self):
        await self.start()
        try:
            self.app.settings.set("guard", {"taint": True})
            d = self.app.guard.policy.decide(self.act("secret.use", "search:tavily"))
            self.assertEqual(d.verdict, "deny")
            self.assertEqual(d.rule, "unattended")
            self.assertIn("читал недоверенное", d.reason)
        finally:
            await self.close()

    @async_test
    async def test_taint_off_unbound_key_still_denied_but_not_as_taint(self):
        await self.start()
        try:
            self.app.settings.set("guard", {"taint": False})
            d = self.app.guard.policy.decide(self.act("secret.use", "search:tavily"))
            self.assertEqual(d.verdict, "deny")
            self.assertEqual(d.rule, "unattended")
            self.assertNotIn("недоверенное", d.reason)
        finally:
            await self.close()
