import asyncio
import contextlib
import importlib
import io
import os
import tempfile
import unittest
from pathlib import Path
from typing import Any, cast
from unittest import mock

from dbus_fast import Message, MessageFlag
from dbus_fast.aio import MessageBus

import krunner_keepassxc.config
from krunner_keepassxc.autotype import AutotypeError
from krunner_keepassxc.keepass import SecretError
from krunner_keepassxc.osd import show_osd
from krunner_keepassxc.runner import KeepassRunner
from krunner_keepassxc.types import Config, Entry

# the dbus_method decorator wraps the methods, the originals are still reachable
match = KeepassRunner.Match.__wrapped__  # type: ignore[attr-defined]
run = KeepassRunner.Run.__wrapped__  # type: ignore[attr-defined]
actions = KeepassRunner.Actions.__wrapped__  # type: ignore[attr-defined]
set_activation_token = KeepassRunner.SetActivationToken.__wrapped__  # type: ignore[attr-defined]


def entry(label: str, user: str = '', otp: bool = False) -> Entry:
	return cast(Entry, {
		'label': label,
		'path': f'/org/freedesktop/secrets/collection/x/{label.replace(" ", "_")}',
		'attributes': {'Path': f'Root/{label}', 'URL': '', 'UserName': user, **({'TOTP': '123456'} if otp else {})},
	})


class FakeKeepass:
	BUS_NAME = 'org.keepassxc.KeePassXC.MainWindow'

	def __init__(self, entries: list[Entry], installed: bool = True) -> None:
		self.entries = entries
		self.installed = installed
		self.opened = False
		self.otp = any(e['attributes'].get('TOTP') for e in entries)

	async def update_properties(self) -> None:
		pass

	async def get_entries(self) -> list[Entry]:
		return self.entries

	def is_keepass_installed(self) -> bool:
		return self.installed

	def open_keepass(self, activation_token: str = '') -> None:
		self.opened = True
		self.activation_token = activation_token

	def mark_stale(self) -> None:
		self.stale = True

	def _attribute(self, path: str, name: str) -> str:
		return next(e['attributes'].get(name, '') for e in self.entries if e['path'] == path)

	async def get_username(self, path: str) -> str:
		return self._attribute(path, 'UserName')

	async def get_secret(self, path: str) -> str:
		return 'secret of ' + path.rsplit('/', 1)[1]

	async def get_totp(self, path: str) -> str:
		return self._attribute(path, 'TOTP')


class FakeClipboard:

	def __init__(self, can_clip: bool = True) -> None:
		self.can_clip = can_clip
		self.checked = 0
		self.copied: list[str] = []

	async def check_executables(self) -> None:
		self.checked += 1

	async def copy(self, text: str, primary: bool = False) -> None:
		self.copied.append(text)

	async def clear(self, primary: bool = False) -> None:
		self.copied.append('<cleared>')


class FakeAutotype:

	def __init__(self, fail: bool = False) -> None:
		self.fail = fail
		self.typed: list[str] = []

	async def type(self, text: str) -> None:
		if self.fail:
			raise AutotypeError('no portal')
		self.typed.append(text)


def make_runner(entries: list[Entry] | None = None, installed: bool = True, can_clip: bool = True,
		**config: object) -> KeepassRunner:
	settings = {'trigger': '', 'max_entries': 5, 'icon': 'object-unlocked', 'autotype': 'false',
		'totp_as_extra_entry': 'True', 'clipboard_clear_delay': 0, 'feedback': 'none', **config}
	runner = KeepassRunner(cast(Config, settings), cast(MessageBus, object()))
	runner.kp = cast(Any, FakeKeepass(entries or [], installed))
	runner.cp = cast(Any, FakeClipboard(can_clip))
	return runner


def texts(matches: list) -> list[str]:
	return [m[1] for m in matches]


class MatchTests(unittest.IsolatedAsyncioTestCase):

	async def test_queries_up_to_two_characters_are_ignored(self) -> None:
		runner = make_runner([entry('Mail')])
		self.assertEqual(await match(runner, 'ma'), [])
		self.assertEqual(texts(await match(runner, 'mai')), ['Mail'])

	async def test_trigger_word(self) -> None:
		# read_config() appends the space to a configured trigger
		runner = make_runner([entry('Mail')], trigger='kp ')
		self.assertEqual(await match(runner, 'mail'), [])
		self.assertEqual(texts(await match(runner, 'kp mail')), ['Mail'])

	async def test_results_ranking_limit_and_properties(self) -> None:
		entries = [entry(f'Git {i}', user=f'user{i}') for i in range(7)] + [entry('Other')]
		runner = make_runner(entries, max_entries=3)
		matches = await match(runner, 'git')
		self.assertEqual(texts(matches), ['Git 0', 'Git 1', 'Git 2'])
		path, _text, icon, category_relevance, relevance, properties = matches[1]
		self.assertEqual(path, entries[1]['path'])
		self.assertEqual(icon, 'object-unlocked')
		self.assertEqual(category_relevance, 100)
		self.assertAlmostEqual(relevance, 0.75)  # second of three results
		self.assertGreater(matches[-1][4], 0)
		self.assertEqual(properties['subtext'].value, 'user1')
		self.assertEqual(properties['category'].value, 'KeePassXC: copy to clipboard')

	async def test_subtext_shows_where_a_match_was_found(self) -> None:
		in_group = cast(Entry, {'label': 'Mail', 'path': '/1', 'attributes': {'Path': '/Work/Mail', 'URL': '', 'UserName': 'stefan'}})
		no_user = cast(Entry, {'label': 'Forum', 'path': '/2', 'attributes': {'Path': '/Work/Forum', 'URL': '', 'UserName': ''}})
		runner = make_runner([in_group, no_user])
		subtexts = {m[1]: m[5]['subtext'].value for m in await match(runner, 'work')}
		self.assertEqual(subtexts, {'Mail': 'stefan · Work', 'Forum': 'Work'})
		# found through the title: only the user name
		self.assertEqual([m[5]['subtext'].value for m in await match(runner, 'mail')], ['stefan'])

	async def test_no_clipboard(self) -> None:
		runner = make_runner([entry('Mail')], can_clip=False)
		matches = await match(runner, 'mail')
		self.assertEqual(texts(matches), ['No clipboard available'])
		self.assertEqual(cast(FakeClipboard, runner.cp).checked, 1)  # tries to find a clipboard again
		self.assertEqual(matches[0][5]['category'].value, 'KeePassXC: copy to clipboard')

	async def test_keepassxc_not_installed(self) -> None:
		runner = make_runner([], installed=False)
		self.assertEqual(texts(await match(runner, 'mail')), ['KeepassXC does not seem to be installed'])

	async def test_database_locked_offers_to_open_keepassxc(self) -> None:
		runner = make_runner([])
		matches = await match(runner, 'mail')
		self.assertEqual(texts(matches), ['No passwords or database locked'])
		self.assertEqual(matches[0][5]['subtext'].value, 'Open KeepassXC')

		await run(runner, '', '')
		self.assertTrue(cast(FakeKeepass, runner.kp).opened)
		# only once, the next empty Run doesn't open it again
		cast(FakeKeepass, runner.kp).opened = False
		await run(runner, '', '')
		self.assertFalse(cast(FakeKeepass, runner.kp).opened)

	async def test_activation_token_is_passed_to_keepassxc_once(self) -> None:
		runner = make_runner([])
		kp = cast(FakeKeepass, runner.kp)
		await match(runner, 'mail')
		set_activation_token(runner, 'kwin-42')
		await run(runner, '', '')
		self.assertEqual(kp.activation_token, 'kwin-42')
		# a later Run without a new token from krunner doesn't reuse it
		await match(runner, 'mail')
		await run(runner, '', '')
		self.assertEqual(kp.activation_token, '')

	async def test_activation_token_of_an_entry_run_is_not_kept(self) -> None:
		runner = make_runner([entry('Mail')])
		set_activation_token(runner, 'kwin-42')
		await run(runner, entry('Mail')['path'], '')
		self.assertEqual(runner.activation_token, '')


class RunTests(unittest.IsolatedAsyncioTestCase):

	async def asyncSetUp(self) -> None:
		self.entries = [entry('Mail', user='stefan', otp=True), entry('Shop', user='alice')]
		self.runner = make_runner(self.entries)
		self.clipboard = cast(FakeClipboard, self.runner.cp)

	async def test_default_action_copies_the_password(self) -> None:
		await run(self.runner, self.entries[0]['path'], '')
		self.assertEqual(self.clipboard.copied, ['secret of Mail'])

	async def test_user_action_copies_the_username(self) -> None:
		await run(self.runner, self.entries[1]['path'], 'user')
		self.assertEqual(self.clipboard.copied, ['alice'])

	async def test_totp_action_and_totp_entries(self) -> None:
		await run(self.runner, self.entries[0]['path'], 'totp')
		# the extra TOTP entries carry the action in their id
		await run(self.runner, self.entries[0]['path'] + ':totp', '')
		self.assertEqual(self.clipboard.copied, ['123456', '123456'])

	async def test_nothing_is_copied_without_totp(self) -> None:
		await run(self.runner, self.entries[1]['path'], 'totp')
		self.assertEqual(self.clipboard.copied, [])

	async def test_autotype(self) -> None:
		autotype = FakeAutotype()
		self.runner.autotype = cast(Any, autotype)
		await run(self.runner, self.entries[0]['path'], '')
		await asyncio.gather(*self.runner._tasks)
		self.assertEqual(autotype.typed, ['secret of Mail'])
		self.assertEqual(self.clipboard.copied, [])

	async def test_autotype_failure_falls_back_to_the_clipboard(self) -> None:
		self.runner.autotype = cast(Any, FakeAutotype(fail=True))
		with contextlib.redirect_stdout(io.StringIO()) as output:
			await run(self.runner, self.entries[0]['path'], 'user')
			await asyncio.gather(*self.runner._tasks)
		self.assertEqual(self.clipboard.copied, ['stefan'])
		self.assertIn('autotype failed', output.getvalue())

	async def test_copy_action_copies_despite_autotype(self) -> None:
		autotype = FakeAutotype()
		self.runner.autotype = cast(Any, autotype)
		await run(self.runner, self.entries[0]['path'], 'copy')
		# on the extra TOTP entries it copies the TOTP
		await run(self.runner, self.entries[0]['path'] + ':totp', 'copy')
		await asyncio.gather(*self.runner._tasks)
		self.assertEqual(autotype.typed, [])
		self.assertEqual(self.clipboard.copied, ['secret of Mail', '123456'])

	async def test_secret_error_shows_feedback(self) -> None:
		async def fail(_path: str) -> str:
			raise SecretError('no session')
		cast(Any, self.runner.kp).get_secret = fail
		self.runner.config['feedback'] = 'error'
		shown: list[tuple[str, str]] = []
		async def osd(_bus: object, text: str, icon: str) -> None:
			shown.append((text, icon))
		with mock.patch('krunner_keepassxc.runner.show_osd', osd), contextlib.redirect_stdout(io.StringIO()):
			await run(self.runner, self.entries[0]['path'], '')
		self.assertEqual(self.clipboard.copied, [])
		self.assertEqual(shown, [('Could not get the password from KeePassXC', 'dialog-warning')])

	async def test_clipboard_is_cleared_after_the_delay(self) -> None:
		self.runner.config['clipboard_clear_delay'] = 1
		await run(self.runner, self.entries[0]['path'], '')
		self.assertTrue(self.runner.busy)
		await asyncio.sleep(1.1)
		self.assertEqual(self.clipboard.copied, ['secret of Mail', '<cleared>'])
		self.assertFalse(self.runner.busy)


class CommandTests(unittest.IsolatedAsyncioTestCase):

	async def asyncSetUp(self) -> None:
		self.entries = [entry('Mail', user='stefan', otp=True), entry('Mailbox')]
		self.runner = make_runner(self.entries)
		self.clipboard = cast(FakeClipboard, self.runner.cp)

	async def test_match_ids_and_category(self) -> None:
		matches = await match(self.runner, 'mail !cu')
		# only entries with a user name
		self.assertEqual([m[0] for m in matches], [self.entries[0]['path'] + ':user:copy'])
		self.assertEqual(matches[0][5]['category'].value, 'KeePassXC: copy user name')

	async def test_totp_command_skips_the_extra_entries(self) -> None:
		self.runner.kp.entries.append({**self.entries[0], 'label': 'Mail TOTP', 'path': self.entries[0]['path'] + ':totp'})  # type: ignore[attr-defined]
		matches = await match(self.runner, 'mail !o')
		self.assertEqual([m[0] for m in matches], [self.entries[0]['path'] + ':totp'])
		self.assertEqual(matches[0][5]['category'].value, 'KeePassXC: copy TOTP')
		# a mode keeps them, with their field
		ids = [m[0] for m in await match(self.runner, 'mail !c')]
		self.assertIn(self.entries[0]['path'] + ':totp:copy', ids)

	async def test_contradicting_command(self) -> None:
		matches = await match(self.runner, 'mail !ct')
		self.assertEqual(texts(matches), ['Invalid command !ct: c (copy) and t (type) exclude each other'])
		await run(self.runner, matches[0][0], '')
		self.assertEqual(self.clipboard.copied, [])

	async def test_minimum_length_without_commands(self) -> None:
		self.assertEqual(await match(self.runner, 'ma !c'), [])

	async def test_run_with_commands(self) -> None:
		path = self.entries[0]['path']
		await run(self.runner, path + ':user:copy', '')
		await run(self.runner, path + ':totp', '')
		# the field of the command wins over the action (Shift+Enter)
		await run(self.runner, path + ':copy', 'user')
		await run(self.runner, path + ':totp:copy', 'user')
		self.assertEqual(self.clipboard.copied, ['stefan', '123456', 'stefan', '123456'])

	async def test_copy_command_with_autotype(self) -> None:
		autotype = FakeAutotype()
		self.runner.autotype = cast(Any, autotype)
		await run(self.runner, self.entries[0]['path'] + ':copy', '')
		await asyncio.gather(*self.runner._tasks)
		self.assertEqual(autotype.typed, [])
		self.assertEqual(self.clipboard.copied, ['secret of Mail'])

	async def test_type_command_without_autotype_setting(self) -> None:
		autotype = FakeAutotype()
		with mock.patch('krunner_keepassxc.runner.autotype_available', return_value=True), \
				mock.patch('krunner_keepassxc.runner.Autotype', return_value=autotype):
			await run(self.runner, self.entries[0]['path'] + ':user:type', '')
			await asyncio.gather(*self.runner._tasks)
		self.assertEqual(autotype.typed, ['stefan'])
		self.assertEqual(self.clipboard.copied, [])

	async def test_type_command_falls_back_to_the_clipboard(self) -> None:
		with mock.patch('krunner_keepassxc.runner.autotype_available', return_value=False):
			await run(self.runner, self.entries[0]['path'] + ':type', '')
		self.assertEqual(self.clipboard.copied, ['secret of Mail'])


class ActionsTests(unittest.IsolatedAsyncioTestCase):

	async def ids(self, runner: KeepassRunner) -> list[str]:
		return [a[0] for a in await actions(runner)]

	async def test_without_autotype(self) -> None:
		self.assertEqual(await self.ids(make_runner([entry('Mail', otp=True)])), ['user'])

	async def test_copy_action_with_autotype(self) -> None:
		runner = make_runner([entry('Mail', otp=True)], totp_as_extra_entry='False')
		runner.autotype = cast(Any, FakeAutotype())
		self.assertEqual(await self.ids(runner), ['user', 'totp', 'copy'])

	async def test_copy_action_can_be_disabled(self) -> None:
		runner = make_runner([entry('Mail')], autotype_add_copy_action='false')
		runner.autotype = cast(Any, FakeAutotype())
		self.assertEqual(await self.ids(runner), ['user'])


class FeedbackTests(unittest.IsolatedAsyncioTestCase):

	async def asyncSetUp(self) -> None:
		self.entries = [entry('Mail', user='stefan', otp=True)]
		self.runner = make_runner(self.entries, feedback='info', clipboard_clear_delay=10)
		patcher = mock.patch('krunner_keepassxc.runner.show_osd', new_callable=mock.AsyncMock)
		self.osd = patcher.start()
		self.addCleanup(patcher.stop)

	def texts(self) -> list[tuple[str, str]]:
		return [(c.args[1], c.args[2]) for c in self.osd.await_args_list]

	async def asyncTearDown(self) -> None:
		for task in list(self.runner._tasks):
			task.cancel()

	async def test_copied(self) -> None:
		await run(self.runner, self.entries[0]['path'], '')
		await run(self.runner, self.entries[0]['path'], 'user')
		await run(self.runner, self.entries[0]['path'], 'totp')
		self.assertEqual(self.texts(), [
			('Password copied, cleared in 10 s', 'edit-copy'),
			('User name copied, cleared in 10 s', 'edit-copy'),
			('TOTP copied, cleared in 10 s', 'edit-copy'),
		])

	async def test_without_clearing(self) -> None:
		self.runner.config['clipboard_clear_delay'] = 0
		await run(self.runner, self.entries[0]['path'], '')
		self.assertEqual(self.texts(), [('Password copied', 'edit-copy')])

	async def test_autotype(self) -> None:
		self.runner.autotype = cast(Any, FakeAutotype())
		await run(self.runner, self.entries[0]['path'], '')
		await asyncio.gather(*[t for t in self.runner._tasks if t is not self.runner._clear_task])
		self.assertEqual(self.texts(), [])  # typing is the feedback

		self.runner.autotype = cast(Any, FakeAutotype(fail=True))
		with contextlib.redirect_stdout(io.StringIO()):
			await run(self.runner, self.entries[0]['path'], 'user')
			await asyncio.gather(*[t for t in self.runner._tasks if t is not self.runner._clear_task])
		self.assertEqual(self.texts(), [('Auto-type not possible, user name copied instead, cleared in 10 s', 'dialog-warning')])

	async def test_no_clipboard(self) -> None:
		async def fail(text: str, primary: bool = False) -> None:
			raise NotImplementedError
		cast(Any, self.runner.cp).copy = fail
		with contextlib.redirect_stdout(io.StringIO()):
			await run(self.runner, self.entries[0]['path'], '')
		self.assertEqual(self.texts(), [('Could not copy the password, no clipboard available', 'dialog-warning')])

	async def test_errors_only(self) -> None:
		self.runner.config['feedback'] = 'error'
		await run(self.runner, self.entries[0]['path'], '')
		self.osd.assert_not_awaited()
		self.runner.autotype = cast(Any, FakeAutotype(fail=True))
		with contextlib.redirect_stdout(io.StringIO()):
			await run(self.runner, self.entries[0]['path'], '')
			await asyncio.gather(*[t for t in self.runner._tasks if t is not self.runner._clear_task])
		self.assertEqual(self.texts(), [('Auto-type not possible, password copied instead, cleared in 10 s', 'dialog-warning')])

	async def test_none(self) -> None:
		self.runner.config['feedback'] = 'none'
		self.runner.autotype = cast(Any, FakeAutotype(fail=True))
		with contextlib.redirect_stdout(io.StringIO()):
			await run(self.runner, self.entries[0]['path'], '')
			await asyncio.gather(*[t for t in self.runner._tasks if t is not self.runner._clear_task])
		self.osd.assert_not_awaited()

	async def test_case_and_unknown_values(self) -> None:
		for value, shown in (('INFO', True), ('whatever', True), ('NONE', False), ('Error', False)):
			with self.subTest(value=value):
				self.osd.reset_mock()
				self.runner.config['feedback'] = value
				await run(self.runner, self.entries[0]['path'], '')  # copied: an info, no error
				self.assertEqual(self.osd.await_count, 1 if shown else 0)


class OsdMessageTests(unittest.IsolatedAsyncioTestCase):

	async def test_message_to_plasmashell(self) -> None:
		sent: list[Message] = []

		class FakeBus:
			async def send(self, message: Message) -> None:
				sent.append(message)

		await show_osd(cast(MessageBus, FakeBus()), 'Password copied', 'edit-copy')
		message = sent[0]
		self.assertEqual((message.destination, message.path, message.interface, message.member),
			('org.kde.plasmashell', '/org/kde/osdService', 'org.kde.osdService', 'showText'))
		self.assertEqual((message.signature, message.body), ('ss', ['edit-copy', 'Password copied']))
		self.assertIn(MessageFlag.NO_REPLY_EXPECTED, message.flags)

	async def test_errors_are_only_logged(self) -> None:
		with contextlib.redirect_stdout(io.StringIO()) as output:
			await show_osd(cast(MessageBus, object()), 'x', 'y')
		self.assertIn('could not show the OSD', output.getvalue())


class ConfigReloadTests(unittest.IsolatedAsyncioTestCase):

	async def test_config_file_changes_apply_on_the_next_request(self) -> None:
		with tempfile.TemporaryDirectory() as tmp, mock.patch.dict(os.environ, {'XDG_CONFIG_HOME': tmp}):
			module = importlib.reload(krunner_keepassxc.config)
			config = module.read_config()
			runner = KeepassRunner(config, cast(MessageBus, object()))
			runner.kp = cast(Any, FakeKeepass([entry('Git 1'), entry('Git 2'), entry('Git 3')]))
			runner.cp = cast(Any, FakeClipboard())
			self.assertEqual(len(await match(runner, 'git')), 3)

			file = Path(tmp) / 'krunner-keepassxc' / 'config'
			file.write_text(file.read_text().replace('max_entries = 5', 'max_entries = 1'))
			stat = file.stat()
			os.utime(file, ns=(stat.st_atime_ns, stat.st_mtime_ns + 1_000_000_000))

			with contextlib.redirect_stdout(io.StringIO()), \
					mock.patch('krunner_keepassxc.runner.show_osd', new_callable=mock.AsyncMock) as osd:
				self.assertEqual(len(await match(runner, 'git')), 1)
				await asyncio.gather(*runner._tasks)
			self.assertTrue(getattr(runner.kp, 'stale', False))
			osd.assert_awaited_once_with(runner.bus, 'KeePassXC runner: settings changed', 'configure')

			# no message with feedback = error, and none when nothing changed
			file.write_text(file.read_text().replace('feedback = info', 'feedback = error'))
			stat = file.stat()
			os.utime(file, ns=(stat.st_atime_ns, stat.st_mtime_ns + 2_000_000_000))
			with contextlib.redirect_stdout(io.StringIO()), \
					mock.patch('krunner_keepassxc.runner.show_osd', new_callable=mock.AsyncMock) as osd:
				await match(runner, 'git')
				await match(runner, 'git')
				await asyncio.gather(*runner._tasks)
			self.assertEqual(config['feedback'], 'error')
			osd.assert_not_awaited()

	async def test_invalid_config_file_is_reported(self) -> None:
		invalid = 'KeePassXC runner: invalid settings file, previous settings kept'
		with tempfile.TemporaryDirectory() as tmp, mock.patch.dict(os.environ, {'XDG_CONFIG_HOME': tmp}), \
				contextlib.redirect_stdout(io.StringIO()):
			module = importlib.reload(krunner_keepassxc.config)
			config = module.read_config()
			file = Path(tmp) / 'krunner-keepassxc' / 'config'

			# broken while running: reported once, as an error (the edit to feedback doesn't apply, the file is invalid)
			file.write_text(file.read_text().replace('feedback = info', 'feedback = error') + 'broken line without section\n[')
			with mock.patch('krunner_keepassxc.runner.show_osd', new_callable=mock.AsyncMock) as osd:
				runner = KeepassRunner(config, cast(MessageBus, object()))
				runner.kp = cast(Any, FakeKeepass([entry('Git')]))
				runner.cp = cast(Any, FakeClipboard())
				await match(runner, 'git')
				await match(runner, 'git')
				await asyncio.gather(*runner._tasks)
			osd.assert_awaited_once_with(runner.bus, invalid, 'dialog-warning')

			# broken already when the service starts: reported on the first request
			module = importlib.reload(krunner_keepassxc.config)
			config = module.read_config()
			with mock.patch('krunner_keepassxc.runner.show_osd', new_callable=mock.AsyncMock) as osd:
				runner = KeepassRunner(config, cast(MessageBus, object()))
				runner.kp = cast(Any, FakeKeepass([entry('Git')]))
				runner.cp = cast(Any, FakeClipboard())
				await match(runner, 'git')
				await match(runner, 'git')
				await asyncio.gather(*runner._tasks)
			osd.assert_awaited_once_with(runner.bus, invalid, 'dialog-warning')


if __name__ == '__main__':
	unittest.main()
