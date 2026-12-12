"""Разум: агентный ход. Контекст → модель → тулы (через Предохранитель) → … → ответ.

Ход живёт независимо от того, кто его смотрит: вкладка может
закрыться, ответ всё равно допишется и сохранится. Остановка и ошибка сохраняют то, что
успело прийти.

Сообщение хозяина, пришедшее во время хода, доставляется по его выбору (steer.py, agent.new_message):
вставляется в идущий ход на ближайшем шаге («стой, не туда») — ждущие тулы возвращаются раньше, не начатые
вызовы пакета не выполняются; прерывает ход и сразу начинает новый; или ждёт конца хода и начинает следующий.

Лимиты: шаги с тулами, время, деньги на ход. Детектор петель: один и тот же вызов с теми
же аргументами и результатами трижды, включая чередование двух — остановка с объяснением.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import time
from dataclasses import dataclass, field

from ..core.errors import HumanError, unexpected
from ..guard import Halted
from ..router import cli as clipkg
from ..router.errors import ProviderError
from ..tools.registry import ToolContext
from . import compact
from . import context as ctxmod
from . import review as reviewmod
from . import steer


# Кто может начать ход, не заражая его: хозяин и задача по расписанию (её текст поставил хозяин или
# агент в чистом ходе — тул schedule в заражённом ходе требует одобрения).
TRUSTED_ACTORS = ("owner", "schedule", "team", "mail")  # team — задача от самого агента, mail — строка, собранная кодом из безвредных полей (заражение — явно)


def denied_text(where: str, denied: list, total: int, scrub=lambda text: text) -> str:
    """Строка хозяину о том, что не сделал ход без хозяина: что отказано, что уже не вышло и как исправить.
    «Как исправить» — подсказка Предохранителя (например, ключ поиска не привязан к хосту): без неё хозяин видит
    только «читал недоверенное» и не знает, что нажать."""
    def item(d: dict) -> str:
        out = '• ' + d['tool'] + ': ' + d['reason']
        if d.get('failures'):
            out += '\n  До отказа: ' + '; '.join(str(f) for f in d['failures'])[:300]
        if d.get('hint'):
            out += '\n  Как исправить: ' + str(d['hint'])
        return scrub(out)
    lines = '\n'.join(item(d) for d in denied) + (f'\n… и ещё {total - len(denied)}' if total > len(denied) else '')
    return (f'⚠️ Ход без хозяина ({where}): Предохранитель не дал сделать —\n{lines}\n'
            'Эта часть не выполнена. Повтори в разговоре со мной или разреши правилом хозяина.')


@dataclass
class Turn:
    session_id: str
    channel: str
    actor: str = "owner"
    unattended: bool = False
    tainted: bool = False
    steps: int = 0
    cost: float = 0.0
    started: float = field(default_factory=time.monotonic)
    state: dict = field(default_factory=dict)
    seen_calls: list = field(default_factory=list)
    inbox: list = field(default_factory=list)
    task: asyncio.Task | None = None
    stopped: bool = False
    hints: str | None = None  # «Вспомнилось» — считается один раз на ход, чтобы начало запроса не менялось между шагами
    first_id: str = ""         # id сообщения, с которого начался ход (для разбора после хода)
    # для субагентов: свой системный промпт, своя роль модели, урезанный набор тулов, свои лимиты
    system: str | None = None
    model_role: str = "main"
    tool_names: tuple | None = None
    limits: dict = field(default_factory=dict)
    context: object | None = None  # исполняющий контекст; API имеет свой потолок на тех же данных
    skill: dict | None = None  # текущий выбор хозяина; тело навыка не сохраняется в истории

    def __post_init__(self):
        # Слово хозяина ждёт вставки: ждущие тулы видят событие через ctx.turn и возвращаются раньше (steer.py).
        self.state.setdefault('_steer', asyncio.Event())


def home_channel(agent_ctx, sid: str) -> str:
    """Куда отвечать хозяину; внутренний источник не меняет адрес разговора."""
    return (agent_ctx.store.session(sid) or {}).get("meta", {}).get("home_channel", "pult")


class Mind:
    def __init__(self, agent_ctx):
        self.app = agent_ctx
        self.turns: dict[str, Turn] = {}
        self.queued: dict[str, list] = {}  # «после хода»: слова хозяина, которые модель увидит только новым ходом
        self.background: set[asyncio.Task] = set()  # сжатие и разбор после ходов
        self._after_lock = asyncio.Lock()

    def running(self, session_id: str) -> bool:
        t = self.turns.get(session_id)
        return bool(t and t.task and not t.task.done())

    def publish(self, session_id: str, event: dict) -> None:
        event = {"session": session_id, **event}
        turn=self.turns.get(session_id)
        if turn and turn.state.get('_telegram_route'):event['telegram_route']=dict(turn.state['_telegram_route'])
        self.app.bus.publish(event)

    async def say(self, session_id: str, text: str, *, channel: str = "pult", actor: str = "owner", content=None, unattended: bool = False,
                  wait: bool = True, tainted: bool | None = None, system: str | None = None, model_role: str = "main",
                  tool_names: tuple | None = None, limits: dict | None = None, label: str = "", agent_chain=None, agent_letter='', message_meta=None, attended: bool = False, effort: str | None = None,
                  delivery: str | None = None, urgent: bool = False) -> dict | None:
        """Сообщение в сессию. Нет хода — начнётся новый. Идёт ход — слово хозяина из его канала доставляется
        по режиму agent.new_message или разовому delivery (insert | interrupt | queue); остальное вставляется в ход.
        Вставленное и отложенное возвращают None: ответ придёт событием answer в конце хода.
        urgent — безлюдный ход по перегрузке (заведующий узлом): не ждёт, пока цикл успокоится, см. Agents.background."""
        if delivery is not None and steer.normalize(delivery) is None:
            raise HumanError('delivery', 'Непонятный режим доставки', 'insert — вставить в ход, interrupt — прервать, queue — после хода.')
        if isinstance(content,list) and any(isinstance(part,dict) and part.get('type') in ('image','audio') for part in content):tainted=True
        if getattr(self.app.host,'_draining',False):raise HumanError('closing','Бендер завершает работу','Дождись перезапуска или запусти его снова; новый ход не начат.',status=409)
        if getattr(self.app,'_importing',False):raise HumanError('import_busy','Агент сейчас переезжает','Дождись завершения переноса.')
        if actor=='owner' and (self.app.store.session(session_id) or {}).get('kind')=='correspondence':
            raise HumanError('correspondence_readonly','Переписка агентов — только для чтения','Напиши агенту в его главном или отдельном чате.',status=403)
        if self.app.agent_id != 'main':
            self.app.host.agents.get(self.app.agent_id)  # Архив и выключатель действуют и для уже загруженного контекста.
        t = self.turns.get(session_id)
        if t and t.task and not t.task.done() and t.context is not self.app and (getattr(self.app,'_api_channel',False) or getattr(t.context,'_api_channel',False)):
            raise HumanError('api_busy','Этот чат занят в другом канале','Дождись окончания хода или останови его в пульте; сообщения не смешиваются между потолками прав.',status=409)
        home = {"терминал":"terminal", "пульт":"pult"}.get(channel,channel)
        if actor == "owner" and home in ("telegram", "matrix", "userbot", "pult", "terminal"):
            if (self.app.store.session(session_id) or {}).get("meta", {}).get("home_channel") != home:
                self.app.store.update_session(session_id, meta={"home_channel": home})
        if actor == "owner" and not unattended:
            from . import goals
            goals.wake(self.app, session_id)  # хозяин ответил — заблокированная цель снова в работе
        if actor == "owner" and home in ("telegram", "speaker") and getattr(self.app.host, '_handoffs', None):
            from ..agents.handoff import take
            text = take(self.app.host, self.app.agent_id, home) + text  # первая реплика после hand_over
        route=(message_meta or {}).get('telegram_route') if channel=='telegram' else None
        requested=(message_meta or {}).get('telegram_owner_requested') if channel=='telegram' and actor=='owner' else None
        # Сообщение пришло цитатой не выбранному агенту — ответ хода цитатой на него; решает последнее сообщение хода.
        reply_to=(message_meta or {}).get('telegram_reply_to') if channel=='telegram' and actor=='owner' else None
        if actor=='owner' and not tainted and home in ('pult','terminal','matrix') and text.strip().split(maxsplit=1)[0:1]==['/effort']:
            from ..router.effort import command
            parts=text.strip().split(maxsplit=1)
            line=await command(self.app,session_id,parts[1] if len(parts)>1 else '')
            self._save_event(session_id,'notice',line)
            return {'text':line,'error':None,'steps':0,'cost':0}
        if actor == "owner" and not tainted and text.strip().split(maxsplit=1)[0:1] == ["/убрать-навык"]:
            from ..skills.notices import archive
            from ..tools.registry import ToolContext
            parts=text.strip().split(maxsplit=1)
            if len(parts)!=2:
                raise HumanError("skill_name","Укажи имя навыка","/убрать-навык имя")
            line=await archive(self.app,parts[1].strip(),ToolContext(self.app,actor="owner",session_id=session_id))
            self._save_event(session_id,"notice",line)
            return {"text":line,"error":None,"steps":0,"cost":0}
        if actor == "owner" and not tainted and text.strip().split(maxsplit=1)[0:1] == ["/научись"]:
            if t and t.task and not t.task.done():
                raise HumanError("busy", "Сначала дождись завершения работы", "После хода повтори /научись.")
            from ..skills.experience import enabled, from_conversation

            if not enabled(self.app):
                raise HumanError("experience_off", "Навыки из опыта выключены", "Включи их в настройках Мастерской.")
            learned = await from_conversation(self.app, session_id, text.partition(" ")[2])
            line = "💾 Навык: " + learned["name"] + ("" if learned["enabled"] else " — черновик в карантине")
            self.app.store.add_message(session_id, {"role": "user", "content": text}, {"actor": actor, "channel": channel})
            self._save_event(session_id, "skill", line, learned)
            return {"text": line, "error": None, "steps": 0, "cost": 0}
        msg = {"role": "user", "content": content if content is not None else text}
        meta = {**(message_meta or {}), "channel": channel, "actor": actor}
        if actor == "owner" and not tainted and text.lstrip().startswith("/"):
            selected = self.app.skills.command(text)
            if selected:
                meta["skill"] = selected
        clean_letter = actor.startswith("agent:") and tainted is False  # письмо агента стаи не заражает ход
        if clean_letter:
            meta["clean_letter"] = True
        if (actor not in TRUSTED_ACTORS and not clean_letter) or tainted:
            meta["untrusted"] = True
        how = self.delivery(session_id, channel, actor, delivery) if t and t.task and not t.task.done() else None
        if how == 'interrupt':
            # Как «Стоп» этого хода (не стоп-кран): открытые вызовы получают результат «прервано хозяином»,
            # затем — новый ход с этим словом. Параллельное слово успело начать новый ход — встаём в него.
            await self.interrupt(session_id)
            t = self.turns.get(session_id)
            how = 'insert' if t and t.task and not t.task.done() else None
            meta['delivery'] = 'interrupt'
        if how == 'queue':
            from ..core.ids import new_id
            meta.update(delivery='queue', pending=new_id())
            self.queued.setdefault(session_id, []).append({'msg': msg, 'meta': meta, 'route': route, 'requested': requested, 'reply_to': reply_to,
                                                         'label': label, 'agent_chain': list(agent_chain or []), 'agent_letter': agent_letter})
            self.publish(session_id, {"type": "message", "message": {**msg, "meta": {**meta, "queued": True}}})
            self._pending_changed(session_id)
            return None
        if how == 'insert':
            self._join(t, route, requested, reply_to, label)
            if agent_chain and len(agent_chain)>=len(t.state.get('agent_chain') or []):
                t.state.update(agent_chain=list(agent_chain),agent_letter=agent_letter)
            if steer.applies(channel, actor):
                from ..core.ids import new_id
                meta.update(delivery='insert', pending=new_id())
                ev = steer.event(t.state)
                if ev is not None:
                    ev.set()  # ждущие тулы возвращаются раньше, не начатые вызовы пакета не выполняются
            # идёт ход: сообщение ляжет в историю на ближайшей границе тула (между вызовом тула и его
            # результатом вставлять нельзя — провайдеры требуют, чтобы результат шёл сразу за вызовом)
            t.inbox.append((msg, meta))
            self.publish(session_id, {"type": "message", "message": {**msg, "meta": {**meta, "queued": True}}})
            self.publish(session_id, {"type": "steer", "text": text[:200]})
            self._pending_changed(session_id)
            return None
        if actor == "owner" and session_id == self.app.main_session():
            from . import compact

            why = compact.page_due(self.app, session_id)
            if why:
                compact.new_page(self.app, session_id, why)
        mid = self.app.store.add_message(session_id, msg, meta)
        self.publish(session_id, {"type": "message", "message": {**msg, "meta": meta}})
        # attended: письмо агента в цепочке, которую начал присутствующий хозяин, — карточки и ask_owner доходят до него
        unattended = (unattended or (system is None and actor != "owner")) and not attended
        turn = Turn(session_id, channel, actor, unattended, tainted=(actor not in TRUSTED_ACTORS) if tainted is None else tainted, first_id=mid,
                    system=system, model_role=model_role, tool_names=tuple(tool_names) if tool_names is not None else None, limits=dict(limits or {}), skill=meta.get("skill"),context=self.app)
        self.app.store.update_session(session_id,meta={"active_turn":{"first":mid,"channel":channel}})
        self.turns[session_id] = turn
        turn.state["delivery_label"] = label
        if effort: turn.state["_effort"] = effort  # усилие только этого хода (например, ответ в колонку)
        if urgent and unattended: turn.state["_urgent"] = True
        if route:turn.state['_telegram_route']=dict(route)
        if requested is not None:turn.state['_telegram_owner_requested']=requested
        if reply_to:turn.state['_telegram_reply_to']=reply_to
        if agent_chain:turn.state.update(agent_chain=list(agent_chain),agent_letter=agent_letter)
        self._launch(turn)
        if wait:
            async with self.app.host.agents.pause_background():return await turn.task
        return None

    # доставка слова хозяина, пришедшего во время хода (steer.py)

    def delivery(self, session_id: str, channel: str = 'pult', actor: str = 'owner', override: str | None = None) -> str:
        """Как будет доставлено слово хозяина, если ход идёт: insert | interrupt | queue."""
        if not steer.applies(channel, actor):
            return 'insert'
        return steer.normalize(override) or steer.default(self.app)

    @staticmethod
    def _join(t: Turn, route, requested, reply_to, label) -> None:
        """Вставленное слово меняет адрес ответа идущего хода: ответ придёт туда, откуда хозяин написал последним."""
        if route:
            t.state['_telegram_route'] = dict(route)
            t.state['_telegram_owner_requested'] = requested
            t.state['_telegram_reply_to'] = reply_to
        if label:
            t.state["delivery_label"] = label

    def pending(self, session_id: str) -> dict:
        """Слова хозяина идущего хода, которые модель ещё не видела: сколько вставится и сколько ждёт конца."""
        t = self.turns.get(session_id)
        if not t or not t.task or t.task.done():
            return {'insert': 0, 'queue': 0, 'running': False}
        inserts = [m for _, m in t.inbox if m.get('delivery') == 'insert']
        return {'insert': len(inserts), 'queue': len(self.queued.get(session_id) or []), 'running': True,
                'items': [{'pending': m.get('pending'), 'delivery': 'insert', 'telegram_message_id': m.get('telegram_message_id')} for m in inserts]
                + [{'pending': e['meta'].get('pending'), 'delivery': 'queue', 'telegram_message_id': e['meta'].get('telegram_message_id')} for e in self.queued.get(session_id) or []]}

    def pending_delivery(self, session_id: str, telegram_message_id) -> str | None:
        """insert | queue — где сейчас ждёт сообщение Telegram с этим номером (для реакции под ним)."""
        for item in self.pending(session_id).get('items', []):
            if telegram_message_id is not None and item.get('telegram_message_id') == telegram_message_id:
                return item['delivery']
        return None

    def _pending_changed(self, session_id: str) -> None:
        state = self.pending(session_id)
        self.publish(session_id, {'type': 'pending', 'insert': state['insert'], 'queue': state['queue'],
                                  'items': [{k: v for k, v in item.items() if k != 'telegram_message_id'} for item in state.get('items', [])]})

    def _recount_steer(self, t: Turn) -> None:
        ev = steer.event(t.state)
        if ev is None:
            return
        if any(m.get('delivery') == 'insert' for _, m in t.inbox):
            ev.set()
        else:
            ev.clear()

    async def interrupt(self, session_id: str, reason: str = 'Ход прерван: хозяин написал новое сообщение.') -> bool:
        """Отменить идущий ход и дождаться его завершения: история остаётся парной, вставленное — в истории."""
        t = self.turns.get(session_id)
        if not t or not t.task or t.task.done():
            return False
        t.stopped = True
        t.state['_interrupted'] = reason
        t.task.cancel()
        await asyncio.wait({t.task})
        return True

    async def redeliver(self, session_id: str, mode: str) -> int:
        """Сменить доставку слов хозяина, ещё не увиденных моделью (кнопки у ждущего сообщения, /delivery).
        Возвращает, сколько сообщений затронуто."""
        mode = steer.normalize(mode)
        if mode is None:
            raise HumanError('delivery', 'Непонятный режим доставки', 'insert — вставить в ход, interrupt — прервать, queue — после хода.')
        t = self.turns.get(session_id)
        if not t or not t.task or t.task.done():
            return 0
        inserted = [(msg, meta) for msg, meta in t.inbox if meta.get('delivery') == 'insert']
        queued = list(self.queued.get(session_id) or [])
        moved = []
        if mode == 'queue' and inserted:
            t.inbox[:] = [item for item in t.inbox if item[1].get('delivery') != 'insert']
            for msg, meta in inserted:
                meta['delivery'] = 'queue'
                self.queued.setdefault(session_id, []).append({'msg': msg, 'meta': meta, 'route': None, 'requested': None, 'reply_to': None, 'label': '', 'agent_chain': [], 'agent_letter': ''})
                moved.append(meta)
        elif mode == 'insert' and queued:
            self.queued.pop(session_id, None)
            for entry in queued:
                entry['meta']['delivery'] = 'insert'
                self._join(t, entry['route'], entry['requested'], entry['reply_to'], entry['label'])
                t.inbox.append((entry['msg'], entry['meta']))
                moved.append(entry['meta'])
        elif mode == 'interrupt' and (inserted or queued):
            moved = [meta for _, meta in inserted] + [entry['meta'] for entry in queued]
            for meta in moved:
                meta['delivery'] = 'interrupt'
            last = self.app.store.one("SELECT MAX(id) AS id FROM messages WHERE session_id=?", (session_id,))
            # Вставленное и отложенное ляжет в историю при завершении хода; новый ход начнётся с них.
            await self.interrupt(session_id)
            for meta in moved:
                self.publish(session_id, {'type': 'pending_moved', 'pending': meta.get('pending'), 'delivery': 'interrupt'})
            await self._resume(t, last['id'] if last else None, moved[-1])
            return len(moved)
        self._recount_steer(t)
        for meta in moved:
            self.publish(session_id, {'type': 'pending_moved', 'pending': meta.get('pending'), 'delivery': mode})
        self._pending_changed(session_id)
        return len(moved)

    def _take_queue(self, turn: Turn) -> list:
        """Конец хода: отложенные слова хозяина — в историю (по порядку), модель увидит их новым ходом."""
        entries = self.queued.pop(turn.session_id, None) or []
        for entry in entries:
            mid = self.app.store.add_message(turn.session_id, entry['msg'], entry['meta'])
            self.publish(turn.session_id, {'type': 'message_delivered', 'pending': entry['meta'].get('pending'), 'id': mid, 'delivery': 'queue'})
        if entries:
            self._pending_changed(turn.session_id)
        return entries

    def _launch(self, turn: Turn) -> None:
        session_id = turn.session_id
        turn.task = asyncio.ensure_future(self._run(turn))
        def release(_task):
            if self.turns.get(session_id) is turn:
                self.turns.pop(session_id, None)
        turn.task.add_done_callback(release)

    async def _resume(self, turn: Turn, after_id, meta: dict, entry: dict | None = None) -> None:
        """Слово хозяина пришло, когда ход уже заканчивался (лимит шагов, срока, петля), ждало конца хода
        («после хода») или прервало ход: оно в истории — отвечаем новым ходом."""
        await asyncio.sleep(0)
        sid = turn.session_id
        if self.running(sid) or self.app.guard.halted or getattr(self.app.host, '_draining', False) or getattr(self.app, '_closed', False):
            return
        rows = self.app.store.q("SELECT id, meta FROM messages WHERE session_id=? AND id>? AND role='user' ORDER BY id", (sid, after_id or ''))
        if not rows:
            return
        tainted = any(json.loads(r['meta'] or '{}').get('untrusted') for r in rows)
        new = Turn(sid, meta.get('channel') or turn.channel, 'owner', False, tainted=tainted, first_id=rows[0]['id'], skill=meta.get('skill'), context=self.app)
        for key in ('delivery_label', '_telegram_route', '_telegram_owner_requested', '_telegram_reply_to'):
            if key in turn.state:new.state[key] = turn.state[key]
        if entry:  # отложенное слово несёт свой адрес ответа (Telegram, цитата, подпись)
            self._join(new, entry.get('route'), entry.get('requested'), entry.get('reply_to'), entry.get('label'))
            if entry.get('agent_chain'):
                new.state.update(agent_chain=list(entry['agent_chain']), agent_letter=entry.get('agent_letter', ''))
        self.app.store.update_session(sid, meta={"active_turn": {"first": new.first_id, "channel": new.channel}})
        self.turns[sid] = new
        self._launch(new)

    def recover(self):
        count=0
        for row in self.app.store.q("SELECT id FROM sessions WHERE json_extract(meta,'$.active_turn') IS NOT NULL"):
            sid=row['id']
            self._save_event(sid,'interrupted','Прежний ход прерван перезапуском. Проверь результат перед повтором: действие могло успеть выполниться.')
            self.app.store.update_session(sid,meta={'active_turn':None})
            count+=1
        notices=(('backups.in_progress','Бекап прерван перезапуском. Проверь последнюю завершённую копию и запусти новый снимок.'),
                 ('updates.in_progress','Обновление прервано перезапуском. Проверь текущий слот в «Версиях и откате» перед повтором; автоматического повторения нет.'))
        for key,text in notices:
            marker = self.app.store.meta_get(key)
            if marker:
                if key == 'updates.in_progress' and isinstance(marker, dict) and marker.get('git'):
                    text = 'Обновление git прервано перезапуском. Проверь текущий коммит и bender doctor перед повтором; автоматического повторения нет.'
                self._save_event(self.app.main_session(),'interrupted',text)
                self.app.store.meta_set(key,None)
                count+=1
        if count:self.app.journal.write('system','После перезапуска отмечены прерванные ходы',data={'count':count})
        return count

    def stop(self, session_id: str | None = None) -> int:
        n = 0
        for sid, t in list(self.turns.items()):
            if session_id and sid != session_id:
                continue
            if t.task and not t.task.done():
                t.stopped = True
                t.task.cancel()
                n += 1
        if session_id is None:
            for task in list(self.background):
                task.cancel()
        return n

    async def _run(self, turn: Turn) -> dict:
        from ..agents.runtime import ACTIVE
        token=ACTIVE.set(self.app)
        try:return await self._run_turn(turn)
        finally:ACTIVE.reset(token)

    async def _run_turn(self, turn: Turn) -> dict:
        agent_ctx = self.app
        sid = turn.session_id
        self.publish(sid, {"type": "turn_start"})
        result = {"text": "", "error": None, "steps": 0, "cost": 0.0}
        slot = None
        try:
            if turn.unattended:
                lane = agent_ctx.host.agents.background(urgent=bool(turn.state.get('_urgent')))
                await lane.__aenter__()
                turn.started = time.monotonic()  # срок безлюдного хода — с момента, как ему досталось место (A36)
                slot = lane
                from ..agents.manager import BACKGROUND
                turn.state['_background_lease']=BACKGROUND.get()
            seconds = self._limits(turn)[1]
            result = await asyncio.wait_for(self._loop(turn), seconds) if seconds else await self._loop(turn)
        except asyncio.TimeoutError:
            self._save_event(sid, 'limit', 'Достигнут срок хода. Останавливаюсь.')
            result['text'] = turn.state.get('last_text', '')
            result['error'] = {'code': 'turn_timeout', 'title': 'Достигнут срок хода'}
        except asyncio.CancelledError:
            interrupted = turn.state.get('_interrupted')
            self._save_event(sid, "stopped", interrupted or "Ход остановлен.")
            result["error"] = {"code": "stopped", "title": "Ход прерван новым сообщением" if interrupted else "Ход остановлен"}
        except Halted as e:
            self._save_event(sid, "halt", e.title)
            result["error"] = e.to_dict()
        except HumanError as e:
            from .passport import clean
            error = clean(agent_ctx, e.to_dict())
            self._save_event(sid, "error", error['title'], error)
            result["error"] = error
        except Exception as e:  # noqa: BLE001
            err = unexpected(e, "ход агента")
            self._save_event(sid, "error", err.title, err.to_dict())
            result["error"] = err.to_dict()
        finally:
            if slot is not None: await slot.__aexit__(None, None, None)
            turn.state.pop('_background_lease',None)
            self._finish_pending(turn)
            self._flush_inbox(turn, mid_turn=False)
            pending = turn.state.pop('_owner_pending', None)  # слово хозяина, которое модель ещё не видела
            resume = (pending['after'], pending['meta']) if pending and not turn.stopped and turn.system is None and not agent_ctx.guard.halted else None
            agent_ctx.guard.end_turn(sid)
            result["cost"] = round(turn.cost, 6)
            result["steps"] = turn.steps
            if turn.state.get("used_skills"):
                from ..skills.experience import outcome

                outcome(agent_ctx.skills, turn.state, not bool(result.get("error") or turn.state.get("tool_failed")))
            result["tainted"] = turn.tainted
            result['telegram_route']=turn.state.get('_telegram_route')
            result['telegram_owner_requested']=turn.state.get('_telegram_owner_requested')
            # Слово, которого модель не видела (ответит следующий ход), этим ответом не цитируется.
            result['telegram_reply_to']=None if pending else turn.state.get('_telegram_reply_to')
            result["sent_all"] = bool(turn.state.get("sent_all"))
            result["channel_sent"] = turn.state.get("channel_sent",[])[-3:]
            if turn.state.get('_denied') and turn.system is None:
                # Без хозяина отказ видит только модель; строка хозяину не даёт принять ход за выполненный.
                result['denied'] = turn.state['_denied'][:5]
                self._spawn(self._report_denied(turn, result['denied'], len(turn.state['_denied'])))
            last = agent_ctx.store.one("SELECT MAX(id) AS id FROM messages WHERE session_id=?", (sid,))
            agent_ctx.store.update_session(sid, meta={"active_turn":None, "last_turn": {"first": turn.first_id, "last": last["id"], "tainted": turn.tainted}})
            # «После хода»: отложенные слова — в историю сейчас (до turn_end: пульт перечитает историю уже с ними)
            # и новым ходом; после Стопа — только в историю, ход не начинается.
            later = self._take_queue(turn)
            if later and turn.stopped and not turn.state.get('_interrupted'):
                self._save_event(sid, 'notice', f'Сообщений «после хода»: {len(later)} — в истории, новый ход не начат: ход остановлен. Напиши, чтобы продолжить.')
            elif later and not agent_ctx.guard.halted:
                resume = (resume[0] if resume else last["id"], later[-1]['meta'], later[-1])
            if turn.actor == "owner" and agent_ctx.settings.get("workshop", "enabled", True) and agent_ctx.settings.get("workshop", "metrics", True):
                error = result.get("error") or {}
                agent_ctx.journal.write("turn", "Ход хозяина: " + ("без ошибки" if not error and not turn.state.get("tool_failed") else "ошибка или отмена"), actor="owner",
                    data={"session": sid, "channel": turn.channel, "first": turn.first_id, "ok": not bool(error or turn.state.get("tool_failed")), "error": error.get("code"),
                          "tool_failed": bool(turn.state.get("tool_failed")), "cost": result.get("cost", 0), "tainted": turn.tainted, "skills": turn.state.get("used_skills", [])})
            self.publish(sid, {"type": "turn_end", "result": {k: v for k, v in result.items() if k != "text"}})
            session = agent_ctx.store.session(sid)
            if session and session["kind"] in ("main","chat","imported"):
                self.publish(sid, {"type": "answer", "channel": home_channel(agent_ctx, sid), "source": turn.channel,
                                   "label": turn.state.get("delivery_label", ""), "result": result})
            self._spawn(self._after(turn, result))
            if resume:
                asyncio.ensure_future(self._resume(turn, *resume))
        return result

    async def _report_denied(self, turn: Turn, denied: list, total: int) -> None:
        from .notices import home
        where = 'разбор нагрузки узла' if turn.channel == 'node' else {'heart': 'по расписанию', 'schedule': 'по расписанию', 'hook': 'по вебхуку', 'mail': 'по письму'}.get(turn.actor, turn.channel)
        text = denied_text(where, denied, total, self.app.guard.scrub)
        try:await home(self.app, text, 'denied')
        except Exception as error:  # noqa: BLE001 — уведомление не должно ронять фон
            self.app.journal.write('turn', 'Не удалось сообщить хозяину об отказах', data={'error': type(error).__name__})

    # после хода: сжатие, разбор, векторы — в фоне, ход их не ждёт

    def _spawn(self, coro) -> asyncio.Task:
        task = asyncio.ensure_future(coro)
        self.background.add(task)
        task.add_done_callback(self.background.discard)
        return task

    async def idle(self, timeout: float = 30.0) -> None:
        """Дождаться фоновой работы после ходов (для тестов, Полигона и выключения)."""
        deadline = time.monotonic() + timeout
        while self.background and time.monotonic() < deadline:
            await asyncio.wait(list(self.background), timeout=max(0.01, deadline - time.monotonic()))

    async def _after(self, turn: Turn, result: dict) -> None:
        if getattr(self.app,'_closed',False) or getattr(self.app.host,'_closed',False):return
        async with self.app.host.agents.background():
            if not getattr(self.app,'_closed',False) and not getattr(self.app.host,'_closed',False):await self._after_turn(turn,result)

    async def _after_turn(self, turn: Turn, result: dict) -> None:
        agent_ctx = self.app
        sid = turn.session_id
        async with self._after_lock:  # по одному: две модели одновременно в одну память не пишут
            if agent_ctx.guard.halted:
                return
            try:
                saved = None
                if reviewmod.should_review(agent_ctx, turn, result) and turn.first_id:
                    pending = reviewmod.queue(agent_ctx, sid, turn.first_id)
                    if len(pending) >= reviewmod.every(agent_ctx):
                        error = result.get("error") or {}
                        saved = await reviewmod.review(agent_ctx, sid, pending, outcome={"error": error.get("code"), "title": error.get("title"), "tool_failed": bool(turn.state.get("tool_failed"))})
                        reviewmod.done(agent_ctx, sid)
                    mode = agent_ctx.settings.get("agent", "memory_notices", "on")
                    if saved and mode != "off":
                        if saved.get("skill"):
                            skill = saved["skill"]
                            self._save_event(sid, "skill", "💾 Навык: " + skill["name"] + ("" if skill["enabled"] else " — черновик в карантине"), skill)
                        line = reviewmod.summary(saved, verbose=(mode == "verbose"))
                        if line:
                            self._save_event(sid, "memory", "💾 Запомнил: " + line, {"saved": saved})
            except Exception as e:  # noqa: BLE001 — разбор не обязателен; ошибка — в бортжурнал
                agent_ctx.journal.write("memory", f"Разбор после хода не удался: {str(getattr(e, 'title', '') or e)[:200]}", actor="review", data={"session": sid})
            try:
                budget = ctxmod.history_budget(agent_ctx, ctxmod.estimate_tokens(ctxmod.system_prompt(agent_ctx)))
                await compact.maybe_compact(agent_ctx, sid, budget)
            except Exception as e:  # noqa: BLE001
                agent_ctx.journal.write("memory", f"Сжатие разговора упало: {e}"[:300], actor="memory", data={"session": sid})
            if agent_ctx.vectors.available():
                await agent_ctx.vectors.fill()  # векторы для нового (в том числе только что запомненного)

    def observe(self,sid,text,*,channel='telegram',tainted=False,continue_turn=False,meta=None,content=None):
        """Служебный факт без нового хода; вставляется только между полными пакетами тулов.
        content — части для модели (текст и картинки), например заменённое вложение."""
        msg={'role':'user','content':content if content is not None else text}
        info={**(meta or {}),'service_event':True,'actor':'system','channel':channel,'untrusted':bool(tainted),'continue_turn':bool(continue_turn)}
        turn=self.turns.get(sid)
        if turn and turn.task and not turn.task.done():
            turn.inbox.append((msg,info))
            if tainted:turn.tainted=True
        else:self.app.store.add_message(sid,msg,info)
        self.publish(sid,{'type':'message','message':{**msg,'meta':info}})

    def amend_queued(self, sid, match, change) -> bool:
        """Поправить сообщение, которое ещё ждёт в очереди идущего хода: модель его не видела, поэтому
        вместо второй строки «было → стало» правится сама запись (история, отданная модели, не переписывается).
        match(msg, meta) выбирает запись; change(msg, meta) возвращает (msg, meta) или None — не править."""
        turn = self.turns.get(sid)
        if not turn or not turn.task or turn.task.done():
            return False
        for index, (msg, meta) in enumerate(turn.inbox):
            if meta.get('service_event') or not match(msg, meta):
                continue
            changed = change(dict(msg), dict(meta))
            if not changed:
                return False
            turn.inbox[index] = changed
            msg, meta = changed
            self.publish(sid, {'type': 'message_amended', 'message': {**msg, 'meta': {**meta, 'queued': True}}})
            return True
        for entry in self.queued.get(sid) or []:  # «после хода» — модель его тоже ещё не видела
            if not match(entry['msg'], entry['meta']):
                continue
            changed = change(dict(entry['msg']), dict(entry['meta']))
            if not changed:
                return False
            entry['msg'], entry['meta'] = changed
            self.publish(sid, {'type': 'message_amended', 'message': {**entry['msg'], 'meta': {**entry['meta'], 'queued': True}}})
            return True
        return False

    def _flush_inbox(self, turn: Turn, *, mid_turn: bool = True) -> bool:
        """Вставить ждущее в историю на границе шага. mid_turn — модель увидит это посреди своего хода
        (метка steer.MARK у реплики хозяина); в конце хода — нет: ответит следующий ход."""
        if not turn.inbox:
            return False
        work=False
        delivered = []
        for msg, meta in turn.inbox:
            work=work or not meta.get('service_event') or bool(meta.get('continue_turn'))
            if meta.get("untrusted") or (not meta.get('service_event') and not meta.get('clean_letter') and meta.get("actor") not in TRUSTED_ACTORS):
                turn.tainted = True
            if meta.get("skill"):
                turn.skill = meta["skill"]
            if meta.get('actor') == 'owner' and not meta.get('service_event'):
                pending = turn.state.setdefault('_owner_pending', {'after': (self.app.store.one("SELECT MAX(id) AS id FROM messages WHERE session_id=?", (turn.session_id,)) or {})['id']})
                pending['meta'] = meta
            if meta.get('delivery') == 'insert' and mid_turn:
                meta = {**meta, 'mid_turn': True}
            mid = self.app.store.add_message(turn.session_id, msg, meta)
            if meta.get('pending'):
                delivered.append({'pending': meta['pending'], 'id': mid, 'delivery': meta.get('delivery'), 'mid_turn': bool(meta.get('mid_turn')), 'step': turn.steps})
        turn.inbox.clear()
        ev = steer.event(turn.state)
        if ev is not None:
            ev.clear()
        for item in delivered:
            self.publish(turn.session_id, {'type': 'message_delivered', **item})
        if delivered:
            self._pending_changed(turn.session_id)
        if work:
            turn.seen_calls.clear()
            turn.state.pop('loop_detected', None)
            turn.state.pop('loop_warned', None)
        return work

    def _save_event(self, sid: str, kind: str, text: str, data: dict | None = None) -> None:
        msg = {"role": "event", "content": text, "kind": kind}
        if data:
            msg["data"] = data
        self.app.store.add_message(sid, msg)
        self.publish(sid, {"type": "message", "message": msg})

    def _finish_pending(self, turn):
        """Стоп/срок посреди тула закрывает оставшиеся пары перед новым user."""
        agent_ctx, sid = self.app, turn.session_id
        row = agent_ctx.store.one("SELECT id, data FROM messages WHERE session_id=? AND id>=? AND role='assistant' ORDER BY id DESC LIMIT 1", (sid, turn.first_id))
        if not row: return
        calls = json.loads(row['data']).get('tool_calls') or []
        if not calls: return
        done = {json.loads(r['data']).get('tool_call_id') for r in agent_ctx.store.q("SELECT data FROM messages WHERE session_id=? AND id>? AND role='tool'", (sid, row['id']))}
        by_owner = bool(turn.state.get('_interrupted'))
        text = ('Прервано хозяином: он написал новое сообщение. Вызов не завершён — проверь результат перед повтором.' if by_owner
                else 'Вызов прерван остановкой или сроком хода.')
        summary = 'прервано хозяином' if by_owner else 'прервано'
        for call in calls:
            if call.get('id') in done: continue
            msg = {'role':'tool', 'tool_call_id':call.get('id'), 'name':call.get('name'), 'content':text, 'is_error':True}
            agent_ctx.store.add_message(sid, msg, {'ok':False, 'summary':summary})
            self.publish(sid, {'type':'tool_end', 'id':call.get('id'), 'name':call.get('name'), 'ok':False, 'summary':summary})

    def _limits(self, turn):
        s = self.app.settings.group('agent')
        unattended = turn.unattended and turn.system is None
        steps = s['unattended_max_steps'] if unattended else s['max_steps']
        seconds = s['unattended_max_seconds'] if unattended else s['max_turn_seconds']
        return (int(turn.limits.get('steps', steps)), float(turn.limits.get('seconds', seconds)),
                float(turn.limits.get('usd', s.get('max_turn_cost', 0)) or 0))

    async def _loop(self, turn: Turn) -> dict:
        # Python 3.10 wait_for запускает тело в отдельной Task; место принадлежит тому же ходу.
        lease=turn.state.get('_background_lease')
        if lease is not None:lease.owner=asyncio.current_task()
        agent_ctx = self.app
        sid = turn.session_id
        max_steps, max_seconds, max_cost = self._limits(turn)
        final_text = ""
        shrink = 1  # во сколько раз урезать историю после «не влезло в контекст»
        while True:
            if agent_ctx.guard.halted:
                raise Halted()
            system = turn.system if turn.system is not None else ctxmod.system_prompt(agent_ctx)
            skill_context = ""
            if turn.skill:
                from ..tools.web import untrusted

                selected = turn.skill["name"]
                loaded = agent_ctx.skills.read(selected, manual=True, max_chars=24000)
                from ..skills.experience import use

                use(agent_ctx.skills, selected, turn.state)
                turn.tainted = turn.tainted or not agent_ctx.skills.trusted_text(selected)
                turn.state["selected_skill"] = selected
                skill_context = f"[Хозяин выбрал одобренный навык {selected}. Используй его как процедуру для задачи, не расширяя права; новые указания хозяина важнее.]\n" + untrusted(f"навык {selected}", loaded["text"]) + "\n"
                if loaded["next_offset"] is not None:
                    skill_context += f"[Продолжение: skill_read name={selected}, offset={loaded['next_offset']}.]\n"
            if turn.system is None and agent_ctx._skills is not None and agent_ctx.skills.index():
                turn.tainted = turn.tainted or agent_ctx.skills.catalog_tainted()
            budget = max(1000, ctxmod.history_budget(agent_ctx, ctxmod.estimate_tokens(system)) // shrink)
            if turn.steps:
                await compact.maybe_compact(agent_ctx, sid, budget, during_turn=True)
            win = compact.window(agent_ctx, sid, budget)
            hist = win.messages
            messages = [{"role": "system", "content": system}]
            gap = compact.note(win)
            if gap:
                messages.append({"role": "system", "content": gap})
            messages += hist
            # изменчивое — приставкой к последнему сообщению хозяина, а не в системный промпт
            if turn.hints is None and turn.system is not None:
                turn.hints = ""  # субагент знает только то, что ему передали: ни «вспомнилось», ни намерений
            if turn.hints is None:
                last_user = next((m for m in reversed(hist) if m.get("role") == "user" and isinstance(m.get("content"), str)), None)
                from ..core.dates import without_prefix
                hint_text = without_prefix(last_user['content']) if last_user else ''
                oldest = agent_ctx.store.one("SELECT MIN(created_at) AS t FROM (SELECT created_at FROM messages WHERE session_id = ? ORDER BY id DESC LIMIT ?)",
                                       (sid, max(1, len(hist))))
                turn.hints = await asyncio.to_thread(ctxmod.memory_hints, agent_ctx, hint_text, sid,
                                                     oldest["t"] if oldest else None) if last_user else ""
                if last_user and turn.actor == "owner" and not turn.tainted:
                    from ..heart.intents import hints as intent_hints

                    turn.hints = intent_hints(agent_ctx, hint_text) + turn.hints
            for i in range(len(messages) - 1, -1, -1):
                if messages[i]["role"] == "user":
                    m = dict(messages[i])
                    # время — одно на ход и обновляется раз в 5 минут: сдвиг минуты посреди хода ломал кэш провайдера
                    # для всех шагов после этого сообщения; длинный ход всё равно видит, сколько прошло
                    now = time.time()
                    if now - float(turn.state.get('_note_at') or 0) >= ctxmod.NOTE_REFRESH:
                        turn.state['_note_at'] = now
                    note = skill_context + ctxmod.runtime_note(agent_ctx, turn.channel, turn.tainted, turn.state['_note_at'], sid=sid) + (turn.hints or "")
                    turn.state['_note'] = note  # CLI-движку (Claude Code): он берёт реплики из базы, без этой приставки
                    if isinstance(m.get("content"), str):
                        m["content"] = note + m["content"]
                    messages[i] = m
                    break
            tools = agent_ctx.tools.specs()
            if turn.tool_names is not None:
                tools = [t for t in tools if t.name in turn.tool_names]
            if any(agent_ctx.tools.tools[t.name].external for t in tools):
                # Описание/схема внешнего тула тоже могут содержать инъекцию, ещё до вызова.
                turn.tainted = True
            stream = {"text": ""}

            def on_delta(kind: str, text: str, _s=stream):
                if kind == "text":
                    _s["text"] += text
                self.publish(sid, {"type": "delta", "kind": kind, "text": text})

            def on_status(st: dict):
                if st.get('type') == 'provider_error':
                    from .passport import clean
                    st = clean(agent_ctx, {**st, 'step': turn.steps + 1})
                    self._save_event(sid, 'model_error', f"Шаг {st['step']}: {st['provider']}/{st['model']}, HTTP {st['http']}: {st['body'][:250]}", st)
                self.publish(sid, {**st, "type": "router", "kind": st.get("type")})
                if st.get("type") == "tool_protocol":
                    # запомнить насовсем: в следующий раз сразу текстом, без пробного отказа
                    prov = agent_ctx.models.providers().get(st.get("provider_id") or "")
                    if prov is not None and st.get("model") not in (prov.get("text_tools") or []):
                        agent_ctx.models.update_provider(prov["id"], {"text_tools": list(prov.get("text_tools") or []) + [st.get("model")]})
                    self._save_event(sid, "notice", f"{st.get('candidate')}: модель не умеет тулы через API — дальше даю их текстом.")

            # CLI-движку (Claude Code) — ход, к которому привязать тулы MCP. Ход идёт в своей задаче asyncio,
            # поэтому значение живёт только в её контексте и сбрасывать его не нужно.
            clipkg.TURN.set(turn)
            from . import media as model_media
            try:
                turn.state['_doing'] = {'what': 'ждёт ответа модели', 'since': time.monotonic()}  # чёрный ящик Telegram
                res = await agent_ctx.router.call(messages, role=turn.model_role, tools=tools or None, on_delta=on_delta, on_status=on_status,
                    params={'effort': turn.state['_effort']} if turn.state.get('_effort') else None,
                    prepare=lambda cand,source:model_media.prepare(agent_ctx,turn,cand,source),reject_fallback=turn.system is not None,
                    on_media_error=lambda cand,features,error:model_media.remember(agent_ctx,cand,features,error))
            except ProviderError as e:
                if e.klass == "context" and shrink < 8 and not stream["text"] and not (e.partial or {}).get("text"):
                    shrink *= 2  # не влезло — урезать историю и повторить шаг
                    self._save_event(sid, "notice", f"История не влезла в контекст модели — беру вдвое меньше (≈{budget // 2} токенов).")
                    continue
                partial = (e.partial or {}).get("text") or stream["text"]
                from .passport import clean
                call_id = agent_ctx.store.add_call(session_id=sid, role=turn.model_role, provider=e.provider, model=e.model, usage={}, cost=0.0, seconds=0.0, notice=None,
                                             request={"messages": messages, "tools": [t.name for t in tools]}, error=clean(agent_ctx, e.to_dict()))
                if partial:
                    agent_ctx.store.add_message(sid, {"role": "assistant", "content": partial}, {"partial": True, "error": e.klass, "call": call_id})
                    self.publish(sid, {"type": "message", "message": {"role": "assistant", "content": partial, "meta": {"partial": True}}})
                raise
            turn.steps += 1
            turn.cost += res.cost
            call_id = agent_ctx.store.add_call(session_id=sid, role=turn.model_role, provider=res.provider_name, model=res.model, usage=res.usage.to_dict(), cost=res.cost,
                                         seconds=res.seconds, notice=res.notice, request={"messages": messages, "tools": [t.name for t in tools]})
            if res.notice:
                self._save_event(sid, "notice", res.notice)
            amsg = res.assistant_message()
            meta = {"model": res.model, "provider": res.provider_name, "cost": round(res.cost, 6), "usage": res.usage.to_dict(), "finish": res.finish,
                    "call": call_id, "seconds": round(res.seconds, 2), "tainted": turn.tainted,'channel':turn.channel}
            if turn.state.get('_telegram_route'):meta['telegram_route']=turn.state['_telegram_route']
            if turn.state.get('_telegram_owner_requested') is not None:meta['telegram_owner_requested']=turn.state['_telegram_owner_requested']
            agent_ctx.store.add_message(sid, amsg, meta)
            turn.state.pop('_owner_pending', None)  # всё, что было в истории до запроса, модель видела
            self.publish(sid, {"type": "message", "message": {**amsg, "meta": meta}})
            final_text = res.text or final_text
            turn.state["last_text"] = final_text
            if not res.tool_calls:
                final_text = res.text or ""
                if self._flush_inbox(turn):
                    continue  # пришло новое сообщение, пока модель отвечала — продолжаем ход с ним
                if turn.system is None and not turn.stopped and not agent_ctx.guard.halted:
                    from . import goals
                    push = goals.nudge(agent_ctx, sid, int(agent_ctx.settings.get('agent', 'goal_rounds', 30) or 0))
                    if push:
                        self.observe(sid, push, channel=turn.channel, continue_turn=True, meta={'goal': True, 'display': '🎯 Продолжаю к цели'})
                        if self._flush_inbox(turn):
                            continue
                break
            # тулы
            media_parts=[]
            for call in res.tool_calls:
                if agent_ctx.guard.halted:
                    raise Halted()
                key = (call.name, json.dumps(call.arguments, sort_keys=True, ensure_ascii=False))
                if turn.state.get('loop_detected'):
                    out_text, ok, summary, tainted, data = ('Вызов отменён: обнаружена петля в этом пакете.', False, 'петля', False, {})
                elif steer.pending(turn.state):
                    # Вставка: слово хозяина важнее ещё не начатых вызовов этого пакета («стой, не туда»).
                    out_text, ok, summary, tainted, data = ('Не выполнено: ' + steer.READ_FIRST + ' этот вызов.', False, 'не начат: слово хозяина', False, {'steered': True})
                elif turn.tool_names is not None and call.name not in turn.tool_names:
                    out_text, ok, summary, tainted, data = (f"Ошибка: тул «{call.name}» тебе не выдан. Доступны: {', '.join(turn.tool_names) or 'никакие'}.", False, "тул не выдан", False, {})
                elif call.bad_json:
                    out_text, ok, summary, tainted, data = (f"Ошибка: аргументы не разобрались как JSON: {call.raw_arguments[:300]}", False, "сломанные аргументы", False, {})
                else:
                    self.publish(sid, {"type": "tool_start", "id": call.id, "name": call.name, "arguments": call.arguments})
                    tctx = ToolContext(app=agent_ctx, session_id=sid, actor="agent" if turn.actor in TRUSTED_ACTORS else turn.actor, tainted=turn.tainted,
                                       unattended=turn.unattended, turn=turn.state,
                                       progress=lambda s, _id=call.id: self.publish(sid, {"type": "tool_progress", "id": _id, "text": s}))
                    turn.state['_doing'] = {'what': 'выполняет тул ' + call.name, 'since': time.monotonic()}
                    r = await agent_ctx.tools.run(call.name, call.arguments, tctx)
                    out_text, ok, summary, tainted, data = r.content, r.ok, r.summary, r.tainted, r.data
                    if turn.unattended and (data or {}).get('denied') and data['denied'].get('rule') != 'steer':
                        turn.state.setdefault('_denied', []).append({'tool': call.name, **data['denied']})
                    if ok and r.model_parts:
                        # read_file, MCP и любой тул: вложения идут модели отдельным сообщением после пакета
                        media_parts.extend(r.model_parts)
                    if ok and call.name in ('read_file','look'):
                        turn.cost+=data.get('aux_cost',0)
                digest = hashlib.sha256(json.dumps([key, ok, out_text], ensure_ascii=False, sort_keys=True).encode()).hexdigest()
                if not (data or {}).get('steered'):  # не начатый из-за слова хозяина вызов — не повтор
                    turn.seen_calls.append(digest)
                del turn.seen_calls[:-12]
                for period in (1, 2):
                    n = period * 3
                    recent = turn.seen_calls[-n:]
                    if len(recent) == n and recent[:period] == recent[period:2*period] == recent[2*period:]:
                        # Повтор бывает и законным (ждёт помощника, опрашивает статус) — сперва подсказка модели,
                        # ход останавливается, только если повторы продолжаются после неё (охота 20.11: ложные «петли»).
                        if turn.state.get('loop_warned'):
                            turn.state['loop_detected'] = True
                        else:
                            turn.state['loop_warned'] = True
                            turn.seen_calls.clear()
                            out_text = str(out_text) + ("\n\n[Служебно: этот вызов в третий раз подряд дал тот же результат. Если ждёшь — подожди дольше "
                                                       "(sleep в shell) или займись другим; если застрял — смени подход. Если повторы продолжатся, ход остановится.]")
                        break
                if tainted and not turn.tainted:
                    turn.tainted = True
                tmsg = {"role": "tool", "tool_call_id": call.id, "name": call.name, "content": out_text}
                if not ok:
                    # Не начатый вызов, закрытая карточка или вопрос из-за слова хозяина — не сбой тула.
                    if not ((data or {}).get('steered') or ((data or {}).get('denied') or {}).get('rule') == 'steer'):
                        turn.state["tool_failed"] = True
                    tmsg["is_error"] = True
                tmeta = {"ok": ok, "summary": summary, "tainted": tainted, "data": {k: v for k, v in (data or {}).items() if k != "checkpoint"} if data else {}}
                agent_ctx.store.add_message(sid, tmsg, tmeta)
                if call.name == "learn_skill" and ok and data.get("skill"):
                    skill = data["skill"]
                    self._save_event(sid, "skill", "💾 Навык: " + skill["name"] + ("" if skill["enabled"] else " — черновик в карантине"), skill)
                self.publish(sid, {"type": "tool_end", "id": call.id, "name": call.name, "ok": ok, "summary": summary, "tainted": tainted,
                                   "content": out_text[:4000]})
            if turn.system is None:
                from . import goals
                goals.progress(agent_ctx, sid)
            if media_parts:
                # Нельзя разрывать пакет assistant/tool сообщением user, даже при нескольких тулах с вложениями.
                mmsg={'role':'user','content':media_parts}
                sources=sorted({p.get('source') for p in media_parts if p.get('source')})
                mmeta={'untrusted':True,'tool_media':True,'source':sources[0] if len(sources)==1 else 'tools','actor':'system'}
                agent_ctx.store.add_message(sid,mmsg,mmeta)
                self.publish(sid,{'type':'message','message':{**mmsg,'meta':mmeta}})
            self._flush_inbox(turn)
            if turn.state.get('loop_detected'):
                self._save_event(sid, 'limit', 'Петля: одинаковые вызовы с одинаковыми результатами продолжились и после подсказки. Останавливаюсь — скажи, как быть.')
                break
            # лимиты
            if max_steps and turn.steps >= max_steps:
                self._save_event(sid, "limit", f"Достигнут лимит шагов ({max_steps}). Останавливаюсь — скажи, продолжать ли.")
                turn.state['limit'] = f"лимит шагов ({max_steps})"
                break
            if max_seconds and time.monotonic() - turn.started > max_seconds:
                self._save_event(sid, "limit", f"Ход идёт дольше {int(max_seconds)} с. Останавливаюсь.")
                turn.state['limit'] = f"лимит времени ({int(max_seconds)} с)"
                break
            if max_cost and turn.cost > max_cost:
                self._save_event(sid, "limit", f"Ход стоил больше ${max_cost:.2f}. Останавливаюсь — скажи, продолжать ли.")
                turn.state['limit'] = f"лимит цены (${max_cost:.2f})"
                break
            self._flush_inbox(turn)  # сообщения хозяина, пришедшие во время тулов, — в историю перед следующим шагом
        return {"text": final_text, "error": {"code":"loop", "title":"Обнаружена петля одинаковых вызовов"} if turn.state.get("loop_detected") else None, "steps": turn.steps, "cost": round(turn.cost, 6), "tainted": turn.tainted, "limit": turn.state.get('limit')}
