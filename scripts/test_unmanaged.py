"""离线核对测试：真实 SQLite 查询，Telegram / Emby 使用替身，不连接外部服务。"""
import ast
import asyncio
import importlib.util
import re
import sys
import types
import unittest
from pathlib import Path
from unittest.mock import patch

from sqlalchemy import create_engine, event
from sqlalchemy.orm import declarative_base, sessionmaker

ROOT = Path(__file__).resolve().parents[1]
engine = create_engine('sqlite:///:memory:')
Base = declarative_base()
Session = sessionmaker(bind=engine)
statements = []
event.listen(engine, 'before_cursor_execute',
             lambda conn, cursor, statement, *args: statements.append(statement))


class Filter:
    def __and__(self, other):
        return self


class Client:
    def on_message(self, *args, **kwargs):
        return lambda fn: fn

    on_callback_query = on_message


config = types.SimpleNamespace(owner=1, admins=[2])
bot_stub = types.ModuleType('bot')
bot_stub.__path__ = [str(ROOT / 'bot')]
bot_stub.bot = Client()
bot_stub.config = config
bot_stub.prefixes = ['/']
bot_stub.LOGGER = types.SimpleNamespace(info=lambda *a: None, error=lambda *a: None)
sys.modules['bot'] = bot_stub
sql_stub = types.ModuleType('bot.sql_helper')
sql_stub.__path__ = [str(ROOT / 'bot/sql_helper')]
sql_stub.Base = Base
sql_stub.Session = Session
sys.modules['bot.sql_helper'] = sql_stub
from bot.sql_helper import sql_emby as se, sql_emby2 as se2

pyrogram = types.ModuleType('pyrogram')
pyrogram.filters = types.SimpleNamespace(command=lambda *a: Filter(),
                                        regex=lambda *a: Filter(), private=Filter())
sys.modules['pyrogram'] = pyrogram
enums = types.ModuleType('pyrogram.enums')
enums.ParseMode = types.SimpleNamespace(DISABLED='disabled')
sys.modules['pyrogram.enums'] = enums
filters_stub = types.ModuleType('bot.func_helper.filters')
filters_stub.admins_on_filter = Filter()
sys.modules['bot.func_helper.filters'] = filters_stub
events = []
documents = []


async def call_answer(call, text, alert=False):
    events.append(('answer', text, alert))


msg_stub = types.ModuleType('bot.func_helper.msg_utils')
msg_stub.callAnswer = call_answer
sys.modules['bot.func_helper.msg_utils'] = msg_stub


class EmbyService:
    def __init__(self):
        self.result = (True, [])
        self.calls = 0

    async def users(self):
        self.calls += 1
        return self.result


service = EmbyService()
emby_stub = types.ModuleType('bot.func_helper.emby')
emby_stub.emby = service
sys.modules['bot.func_helper.emby'] = emby_stub
spec = importlib.util.spec_from_file_location('unmanaged_under_test',
                                            ROOT / 'bot/modules/commands/unmanaged.py')
um = importlib.util.module_from_spec(spec)
spec.loader.exec_module(um)


class Message:
    def __init__(self, uid=2, chat_id=None):
        self.from_user = types.SimpleNamespace(id=uid) if uid else None
        self.chat = types.SimpleNamespace(id=uid if chat_id is None else chat_id)

    async def reply(self, text, **kwargs):
        events.append(('reply', text, kwargs))
        return Message(uid=99)

    async def edit(self, text, **kwargs):
        events.append(('edit', text, kwargs))

    async def reply_document(self, document, **kwargs):
        documents.append((document.name, document.getvalue(), kwargs))


def user(eid, name=None, **policy):
    return {'Id': eid, 'Name': name or eid, 'Policy': policy}


def run(coro):
    return asyncio.run(coro)


class UnmanagedTests(unittest.TestCase):
    def setUp(self):
        Base.metadata.drop_all(engine)
        Base.metadata.create_all(engine)
        config.admins = [2]
        service.calls = 0
        service.result = (True, [])
        events.clear()
        documents.clear()
        statements.clear()

    def scan(self, users):
        service.result = (True, users)
        run(um.unmanaged_command(None, Message()))
        return events[-1][1]

    def test_both_tables_all_statuses_and_empty_ids(self):
        with Session() as session:
            session.add_all([
                se.Emby(tg=1, embyid='white', lv='a'),
                se.Emby(tg=2, embyid='disabled', lv='c'),
                se.Emby(tg=3, embyid=None, name='unknown'),
                se.Emby(tg=4, embyid=''),
                se2.Emby2(embyid='unbound', lv='c'),
                se2.Emby2(embyid='white'),
            ])
            session.commit()
        self.assertEqual(se.sql_managed_emby_ids(), {'white', 'disabled', 'unbound'})
        statements.clear()
        report = self.scan([user('white'), user('disabled'), user('unbound'), user('unknown')])
        self.assertIn('已托管账号：3', report)
        self.assertIn('未托管账号：1', report)
        self.assertIn('Emby ID: unknown', report)
        self.assertTrue(statements)
        self.assertTrue(all(sql.lstrip().upper().startswith('SELECT') for sql in statements))

    def test_same_name_different_id_is_unmanaged(self):
        with Session() as session:
            session.add(se.Emby(tg=1, embyid='old', name='same'))
            session.commit()
        self.assertIn('未托管账号：1', self.scan([user('new', 'same')]))

    def test_uuid_formats_match(self):
        summary, report = um.build_unmanaged_report(
            [user('ABCDEFAB-1234-5678-90AB-ABCDEFABCDEF')],
            {'abcdefab1234567890ababcdefabcdef'})
        self.assertIn('已托管账号：1', summary)
        self.assertIn('未发现未托管账号', report)

    def test_admin_and_disabled_accounts_are_listed(self):
        report = self.scan([user('root', IsAdministrator=True), user('locked', IsDisabled=True)])
        self.assertIn('root [管理员]', report)
        self.assertIn('locked [已禁用]', report)
        self.assertIn('未托管账号：2', report)

    def test_empty_emby_is_valid(self):
        self.assertIn('未发现未托管账号', self.scan([]))

    def test_empty_database_does_not_hide_accounts(self):
        self.assertIn('未托管账号：1', self.scan([user('external')]))

    def test_short_report_is_plain_text_and_sorted(self):
        report = self.scan([user('z'), user('a', '<b>**A**</b>\nnext')])
        self.assertIn('<b>**A**</b> next', report)
        self.assertLess(report.index('Emby ID: a'), report.index('Emby ID: z'))
        self.assertEqual(events[-1][2]['parse_mode'], 'disabled')
        self.assertFalse(documents)

    def test_long_report_exports_complete_utf8_file(self):
        users = [user(f'id{i:03}', '测试😀' * 20 + str(i)) for i in range(100)]
        report = self.scan(users)
        self.assertIn('未托管账号：100', report)
        self.assertIn('TXT', report)
        name, content, _ = documents[0]
        self.assertEqual(name, 'unmanaged_emby_users.txt')
        text = content.decode('utf-8')
        for item in users:
            self.assertIn('Emby ID: ' + item['Id'], text)
        self.assertFalse(content.startswith(b'\xef\xbb\xbf'))

    def test_api_failure_has_no_report_or_database_query(self):
        service.result = (False, {'error': 'private connection details'})
        run(um.unmanaged_command(None, Message()))
        self.assertIn('核对失败', events[-1][1])
        self.assertNotIn('private connection', events[-1][1])
        self.assertFalse(statements)
        self.assertFalse(documents)

    def test_database_failure_is_not_empty_managed_list(self):
        service.result = (True, [user('external')])
        with patch.object(se, 'Session', side_effect=RuntimeError('database unavailable')):
            with self.assertRaises(RuntimeError):
                se.sql_managed_emby_ids()
            run(um.unmanaged_command(None, Message()))
        self.assertIn('核对失败', events[-1][1])
        self.assertNotIn('未托管账号：', events[-1][1])
        self.assertFalse(documents)

    def test_invalid_api_response_fails_instead_of_reporting_no_users(self):
        for invalid in (None, {}, [user('ok'), {}], [{'Id': ''}], [{'Id': 123}]):
            with self.subTest(invalid=invalid):
                self.assertIn('核对失败', self.scan(invalid))
                self.assertFalse(documents)

    def test_only_admin_private_messages_can_scan(self):
        for msg in (Message(uid=3), Message(chat_id=-1001), Message(uid=None, chat_id=-1001)):
            run(um.unmanaged_command(None, msg))
        self.assertEqual(service.calls, 0)
        self.assertFalse(events)
        run(um.unmanaged_command(None, Message(uid=1)))
        self.assertEqual(service.calls, 1)

    def test_any_owner_in_list_can_scan(self):
        old = config.owner
        try:
            config.owner = [8, 1]
            run(um.unmanaged_command(None, Message(uid=8)))
            self.assertEqual(service.calls, 1)
            run(um.unmanaged_command(None, Message(uid=3)))
            self.assertEqual(service.calls, 1)
        finally:
            config.owner = old

    def test_panel_checks_permission_and_privacy(self):
        for uid, chat_id in ((3, 3), (2, -1001)):
            call = types.SimpleNamespace(from_user=types.SimpleNamespace(id=uid),
                                         message=Message(uid=99, chat_id=chat_id))
            run(um.unmanaged_menu(None, call))
        self.assertEqual(service.calls, 0)
        self.assertTrue(all(item[0] == 'answer' for item in events))
        call = types.SimpleNamespace(from_user=types.SimpleNamespace(id=2),
                                     message=Message(uid=99, chat_id=2))
        run(um.unmanaged_menu(None, call))
        self.assertEqual(service.calls, 1)
        self.assertIn('未发现未托管账号', events[-1][1])

    def test_revoked_admin_cannot_scan(self):
        config.admins.clear()
        run(um.unmanaged_command(None, Message()))
        self.assertEqual(service.calls, 0)

    def test_panel_callback_does_not_match_existing_handlers(self):
        matches = []
        for path in (ROOT / 'bot/modules').rglob('*.py'):
            tree = ast.parse(path.read_text(encoding='utf-8'))
            for node in ast.walk(tree):
                if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    continue
                for decorator in node.decorator_list:
                    if not (isinstance(decorator, ast.Call)
                            and isinstance(decorator.func, ast.Attribute)
                            and decorator.func.attr == 'on_callback_query'):
                        continue
                    for part in ast.walk(decorator):
                        if (isinstance(part, ast.Call) and isinstance(part.func, ast.Attribute)
                                and part.func.attr == 'regex' and part.args
                                and isinstance(part.args[0], ast.Constant)
                                and re.search(part.args[0].value, 'audit_unbound')):
                            matches.append(node.name)
        self.assertEqual(matches, ['unmanaged_menu'])
        self.assertIn("('🔍 未托管账号', 'audit_unbound')",
                      (ROOT / 'bot/func_helper/fix_bottons.py').read_text(encoding='utf-8'))


if __name__ == '__main__':
    unittest.main()
