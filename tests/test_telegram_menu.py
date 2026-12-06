"""Navigation, flow ownership and paged spool buttons without Telegram/network access."""
import ast
from copy import copy
import importlib.util
from pathlib import Path
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import Mock

APP = Path(__file__).resolve().parents[1] / 'bambu_telegram_bot'
def load(name):
    spec = importlib.util.spec_from_file_location(name, APP / (name + '.py'))
    result = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(result)
    return result
menu = load('telegram_menu')
display = load('spool_display')


class Keyboard:
    def __init__(self, row_width=3):
        self.row_width, self.buttons, self.rows = row_width, [], []
    def add(self, *buttons):
        for i in range(0, len(buttons), self.row_width):
            self.row(*buttons[i:i + self.row_width])
    def row(self, *buttons):
        self.buttons.extend(buttons)
        self.rows.append(list(buttons))

TYPES = SimpleNamespace(InlineKeyboardMarkup=Keyboard,
                        InlineKeyboardButton=lambda text, **kw: SimpleNamespace(text=text, **kw),
                        BotCommand=lambda command, description: SimpleNamespace(command=command, description=description))


class MenuTest(unittest.TestCase):
    def test_main_and_submenus_are_small_localized_and_have_back_navigation(self):
        for language in ('he', 'en'):
            for page in ('main', 'ams', 'spools', 'control', 'more', 'gadget'):
                title, keyboard = menu.menu_view(TYPES, language, page, 'RUNNING')
                self.assertTrue(title)
                self.assertLessEqual(len(keyboard.buttons), 6)
                self.assertTrue(all(len(row) <= 2 for row in keyboard.rows))
                if page != 'main':
                    self.assertTrue(keyboard.buttons[-1].callback_data.startswith('menu:page:'))
                self.assertTrue(all(len(b.callback_data.encode()) < 64 for b in keyboard.buttons))

    def test_print_controls_follow_printer_state(self):
        for state, present, absent in [('RUNNING', 'pause', 'resume'), ('PAUSE', 'resume', 'pause')]:
            _, keyboard = menu.menu_view(TYPES, 'he', 'control', state)
            data = [b.callback_data for b in keyboard.buttons]
            self.assertIn('menu:action:' + present, data)
            self.assertNotIn('menu:action:' + absent, data)
            self.assertIn('menu:action:cancel', data)
        _, keyboard = menu.menu_view(TYPES, 'he', 'control', 'FINISH')
        self.assertEqual([b.callback_data for b in keyboard.buttons], ['menu:action:light', 'menu:page:main'])

    def test_command_picker_has_five_shortcuts(self):
        self.assertEqual([n for n, _ in menu.command_entries('he')], ['menu', 'status', 'cam', 'ams', 'spools'])
        self.assertIn('ראשי', menu.command_entries('he')[0][1])


class HandlersTest(unittest.TestCase):
    def setUp(self):
        self.bot = Mock()
        self.env = {
            "_command_guard": __import__("types").SimpleNamespace(blocked=False, sent_command=lambda c: None, observe=lambda d: [], state_changed=lambda g: None), "PRINTER_CONTROL": True, "_remind_printer_slot": lambda slot, spool: None, "_control_warning": lambda: "",
            'bot': self.bot, 'copy': copy, 'log': Mock(), 'LANGUAGE': 'he',
            'TELEGRAM_CHAT_ID': '123', 'telebot': SimpleNamespace(types=TYPES),
            'command_entries': menu.command_entries, 'menu_view': menu.menu_view,
            '_lock': threading.Lock(), '_state': {'gcode_state': 'RUNNING', 'printing': True},
            '_clear_mapping': Mock(), '_mapping_key': lambda m: (str(m.chat.id), m.from_user.id),
            '_spool_wizard': SimpleNamespace(lock=threading.RLock(), sessions={}, start=Mock()),
            't': lambda key, **kw: key, 'SPOOLMAN_URL': 'http://spoolman.invalid',
            '_spoolman_get': Mock(), 'spool_description': display.spool_description,
            'split_messages': display.split_messages, 'color_to_emoji': lambda color: '🔵', 'filament_hex': display.filament_hex,
            '_gadget_status_text': lambda: 'Gadget status', 'printer_cmd': Mock(),
        }
        for name in ('status', 'cam', 'ams', 'map', 'spools', 'opened', 'pause', 'resume', 'light',
                     'history', 'printerinfo', 'debug', 'gadget_retry', 'octo'):
            self.env['cmd_' + name] = Mock()
        self.message = SimpleNamespace(chat=SimpleNamespace(id='123'), from_user=SimpleNamespace(id=7),
                                       text='/menu', message_id=10)
        selected = {'setup_bot_commands', 'chat_ok', '_clear_menu_inputs', '_show_menu', 'cmd_help',
                    'cmd_commands', 'cb_menu', 'cmd_update', '_show_weight_choices', 'cb_weight_page',
                    'cmd_cancel', 'cb_cancel', 'cb_update', 'process_spool_create_weight', 'process_spool_update_weight'}
        nodes = []
        source = APP / 'bambu_monitor.py'
        for node in ast.parse(source.read_text()).body:
            if isinstance(node, ast.FunctionDef) and node.name in selected:
                node.decorator_list = []
                nodes.append(node)
        exec(compile(ast.Module(body=nodes, type_ignores=[]), str(source), 'exec'), self.env)

    def call(self, data, chat='123'):
        return SimpleNamespace(data=data, id='callback', from_user=SimpleNamespace(id=7),
                               message=SimpleNamespace(chat=SimpleNamespace(id=chat),
                                                       from_user=SimpleNamespace(id=999), text='menu', message_id=10))

    def test_setup_replaces_long_command_list(self):
        self.env['setup_bot_commands']()
        self.assertEqual(len(self.bot.set_my_commands.call_args.args[0]), 5)

    def test_back_edits_same_message_and_clears_draft_inputs(self):
        self.env['_spool_wizard'].sessions[('123', 7)] = {'step': 'color'}
        self.env['cb_menu'](self.call('menu:page:spools'))
        self.bot.edit_message_text.assert_called_once()
        self.bot.send_message.assert_not_called()
        self.assertFalse(self.env['_spool_wizard'].sessions)
        self.bot.clear_step_handler_by_chat_id.assert_called_once_with('123')

    def test_callbacks_use_clicking_user_and_command_text_for_mapping(self):
        call = self.call('menu:action:map')
        self.env['cb_menu'](call)
        forwarded = self.env['cmd_map'].call_args.args[0]
        self.assertEqual(forwarded.from_user.id, 7)
        self.assertEqual(forwarded.text, '/map')
        self.assertEqual(call.message.from_user.id, 999)
        self.assertEqual(call.message.text, 'menu')

    def test_add_spool_uses_existing_wizard_and_correct_owner(self):
        self.env['cb_menu'](self.call('menu:action:addspool'))
        self.assertEqual(self.env['_spool_wizard'].start.call_args.args[0].from_user.id, 7)
        self.env['printer_cmd'].assert_not_called()

    def test_unauthorized_and_unknown_callbacks_do_nothing(self):
        self.env['cb_menu'](self.call('menu:action:pause', chat='999'))
        self.env['cb_menu'](self.call('menu:action:unrecognized'))
        self.env['cmd_pause'].assert_not_called()
        self.env['printer_cmd'].assert_not_called()
        self.env['_clear_mapping'].assert_not_called()

    def test_cancel_print_still_requires_explicit_confirmation(self):
        self.env['cb_menu'](self.call('menu:action:cancel'))
        self.env['printer_cmd'].assert_not_called()
        buttons = self.bot.reply_to.call_args.kwargs['reply_markup'].buttons
        self.assertEqual([b.callback_data for b in buttons], ['cancel_yes', 'cancel_no'])
        self.env['cb_cancel'](self.call('cancel_no'))
        self.env['printer_cmd'].assert_not_called()
        self.env['cb_cancel'](self.call('cancel_yes'))
        self.env['printer_cmd'].assert_called_once_with({'command': 'stop'})

    def spools(self, count):
        return [{'id': n, 'remaining_weight': 0 if n == 1 else 100,
                 'filament': {'name': 'Entire long filament name ' + str(n), 'material': 'PLA',
                              'vendor': {'name': 'Brand'}}} for n in range(1, count + 1)]

    def test_weight_choices_paginate_keep_full_names_and_include_empty_spools(self):
        self.env['_spoolman_get'].return_value = self.spools(83)
        self.env['cmd_update'](self.message)
        sent = self.bot.send_message.call_args
        self.assertIn('Entire long filament name 1', sent.args[1])
        buttons = sent.kwargs['reply_markup'].buttons
        self.assertEqual([b.callback_data for b in buttons if b.callback_data.startswith('update_')],
                         [f'update_{i}' for i in range(1, 7)])
        self.assertIn('weightpage:1', [b.callback_data for b in buttons])
        self.env['cb_weight_page'](self.call('weightpage:13'))
        edited = self.bot.edit_message_text.call_args
        self.assertIn('Entire long filament name 83', edited.args[0])
        self.assertIn('update_83', [b.callback_data for b in edited.kwargs['reply_markup'].buttons])
        self.env['printer_cmd'].assert_not_called()

    def test_oversized_names_are_split_without_losing_text(self):
        spools = self.spools(1)
        name = '🧵' * 2200
        spools[0]['filament']['name'] = name
        self.env['_spoolman_get'].return_value = spools
        self.env['cmd_update'](self.message)
        texts = [c.args[1] for c in self.bot.send_message.call_args_list]
        self.assertIn(name, ''.join(texts))
        self.assertTrue(all(len(text.encode('utf-16-le')) // 2 <= 3500 for text in texts))

    def test_weight_paging_rejects_unauthorized_and_malformed_requests(self):
        self.env['cb_weight_page'](self.call('weightpage:1', chat='999'))
        self.env['cb_weight_page'](self.call('weightpage:invalid'))
        self.env['_spoolman_get'].assert_not_called()

    def test_menu_command_exits_legacy_weight_prompts_without_writes(self):
        self.env['process_spool_update_weight'](self.message, 75)
        self.env['process_spool_create_weight'](self.message, 0, 'Brand', 'PLA', 'FFFFFF')
        self.assertEqual(self.bot.send_message.call_count, 2)
        self.bot.register_next_step_handler.assert_not_called()

    def test_selecting_another_spool_replaces_old_weight_prompt_and_draft(self):
        self.env['_spool_wizard'].sessions[('123', 7)] = {'step': 'weight'}
        self.env['cb_update'](self.call('update_1'))
        self.env['cb_update'](self.call('update_75'))
        self.assertFalse(self.env['_spool_wizard'].sessions)
        self.assertEqual(self.bot.clear_step_handler_by_chat_id.call_count, 2)
        self.assertEqual(self.bot.register_next_step_handler.call_args.args[-1], 75)
        calls = [c[0] for c in self.bot.method_calls]
        self.assertLess(calls.index('clear_step_handler_by_chat_id'), calls.index('register_next_step_handler'))
