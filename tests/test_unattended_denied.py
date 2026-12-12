"""Ход без хозяина: отказ Предохранителя доходит до хозяина строкой, а не только до модели."""
from tests.helpers import TempDirCase, async_test
from tests.test_mind import MindEnv, call


class UnattendedDeniedTest(TempDirCase):
    @async_test
    async def test_scheduled_turn_reports_what_was_denied(self):
        async with MindEnv(self.tmp) as env:
            app = env.app
            seen = []
            app.bus.listen(lambda ev: seen.append(ev) if ev.get('type') == 'notify' else None)
            env.script([call('write_file', path='/etc/bender-denied-check', content='x'), {'text': 'Готово, всё опубликовал.'}])
            result = await app.mind.say(env.sid, 'опубликуй пост', channel='cron', actor='schedule', unattended=True)
            await app.mind.idle(5)
            self.assertEqual(result['denied'][0]['tool'], 'write_file')
            notice = next(ev for ev in seen if ev.get('kind') == 'denied')
            self.assertIn('по расписанию', notice['text'])
            self.assertIn('write_file', notice['text'])
            self.assertIn('не выполнена', notice['text'])
            events = [m for m in app.store.messages(env.sid) if m.get('role') == 'event' and m.get('kind') == 'denied']
            self.assertEqual(len(events), 1)

    @async_test
    async def test_owner_turn_has_no_extra_notice(self):
        async with MindEnv(self.tmp) as env:
            app = env.app
            seen = []
            app.bus.listen(lambda ev: seen.append(ev) if ev.get('type') == 'notify' and ev.get('kind') == 'denied' else None)
            env.auto_approve('deny')
            env.script([call('write_file', path='/etc/bender-denied-check', content='x'), {'text': 'Не вышло.'}])
            result = await app.mind.say(env.sid, 'запиши')
            await app.mind.idle(5)
            self.assertNotIn('denied', result)
            self.assertEqual(seen, [])


class DeniedTextTest(TempDirCase):
    def test_notice_shows_what_failed_before_and_how_to_fix(self):
        from bender.mind.loop import denied_text
        text = denied_text('по расписанию', [{
            'tool': 'web_search', 'rule': 'unattended',
            'reason': 'В этом ходе агент читал недоверенное. — но спросить некого.',
            'failures': ['duckduckgo: капча'],
            'hint': 'Ключ «search:tavily» не привязан к хосту api.tavily.com. Хозяину: «Настройки → Сейф» → «Привязать к api.tavily.com».',
        }], 1)
        self.assertIn('• web_search: В этом ходе агент читал недоверенное', text)
        self.assertIn('До отказа: duckduckgo: капча', text)
        self.assertIn('Как исправить: Ключ «search:tavily» не привязан к хосту api.tavily.com', text)
        self.assertIn('Привязать к api.tavily.com', text)
        self.assertIn('не выполнена', text)

    def test_without_hint_text_is_as_before_and_scrub_covers_every_line(self):
        from bender.mind.loop import denied_text
        text = denied_text('по расписанию', [
            {'tool': 'write_file', 'reason': 'Нельзя. sensitive-search-key'},
            {'tool': 'web_search', 'reason': 'отказ', 'hint': 'ключ sensitive-search-key'},
        ], 3, scrub=lambda t: t.replace('sensitive-search-key', '***'))
        self.assertIn('• write_file: Нельзя. ***', text)
        self.assertIn('Как исправить: ключ ***', text)
        self.assertIn('… и ещё 1', text)
        self.assertNotIn('sensitive-search-key', text)
        plain = denied_text('по расписанию', [{'tool': 'write_file', 'reason': 'Нельзя.'}], 1)
        self.assertNotIn('Как исправить', plain)
        self.assertNotIn('До отказа', plain)
