import asyncio
import sys
import time
from collections.abc import Callable

from dbus_fast import DBusError, NameFlag, RequestNameReply, Variant
from dbus_fast.aio import MessageBus
from dbus_fast.annotations import Annotated, DBusSignature, DBusStr, DBusVariant
from dbus_fast.service import ServiceInterface, dbus_method

from . import config as config_module
from .autotype import Autotype, AutotypeError
from .autotype import is_available as autotype_available
from .clipboard import Clipboard
from .commands import Command, parse
from .keepass import TOTP_ATTRIBUTE, KeepassPasswords, SecretError
from .osd import show_osd
from .search import match_hint, search
from .types import Config, Entry

BUS_NAME = "de.naglfar.krunner-keepassxc"
OBJ_PATH="/krunner"
IFACE_KRUNNER="org.kde.krunner1"

class KeepassRunner(ServiceInterface):

	app_name = "krunner-keepassxc"

	kp: KeepassPasswords
	cp: Clipboard
	empty_action: str = ""
	last_match: float

	def __init__(self, config: Config, bus: MessageBus, on_activity: Callable[[], None] | None = None) -> None:
		super().__init__(IFACE_KRUNNER)

		# self.check_config()
		self.config = config
		# callback invoked on every incoming krunner call (used for the idle timeout)
		self.on_activity = on_activity

		self.bus = bus
		self.kp = KeepassPasswords(self.config, bus)
		# shares the bus connection, the backend is picked on first use
		self.cp = Clipboard(bus)
		self.last_match = 0
		# set by krunner through SetActivationToken right before Run
		self.activation_token = ''

		self._tasks: set[asyncio.Task] = set()
		self._clear_task: asyncio.Task | None = None
		# an invalid config file at startup is reported on the first krunner call
		self._report_invalid_config = self.config is config_module.config and not config_module.is_valid()
		self._apply_config()

	def _apply_config(self) -> None:
		"""(re)evaluate the settings that are not read on each use"""
		self.autotype: Autotype | None = None
		# created on demand for the type command when auto-type is disabled in the settings
		self._command_autotype: Autotype | None = None
		if str(self.config.get('autotype', 'false')).lower() == 'true':
			if autotype_available():
				self.autotype = Autotype(self.app_name, delay=int(self.config.get('autotype_delay', 300)) / 1000, app_id=BUS_NAME)
			else:
				print('autotype enabled but not available (needs libei on Wayland or libXtst on X11), using the clipboard', flush=True)
		# heading of the result group in krunner, overrides the Name of the .desktop file
		self.category = 'KeePassXC: auto-type' if self.autotype else 'KeePassXC: copy to clipboard'

	def _reload_config(self) -> None:
		# only for the settings of the config file, not for a config passed in directly (tests)
		if self.config is not config_module.config:
			return
		result = config_module.reload_if_changed()
		if self._report_invalid_config:
			# invalid already when the service started
			self._report_invalid_config = False
			result = 'invalid'
		if result == 'reloaded':
			self._apply_config()
			# e.g. totp_as_extra_entry changes the entries, fetch them again on the next search
			self.kp.mark_stale()
			self._feedback_soon('KeePassXC runner: settings changed', icon='configure')
		elif result == 'invalid':
			self._feedback_soon('KeePassXC runner: invalid settings file, previous settings kept', error=True)

	def _feedback_soon(self, text: str, error: bool = False, icon: str | None = None) -> None:
		# for the synchronous parts of the krunner calls, they don't wait for the OSD
		task = asyncio.create_task(self._feedback(text, error, icon))
		self._tasks.add(task)
		task.add_done_callback(self._tasks.discard)

	@property
	def busy(self) -> bool:
		"""background work still pending (auto-type, clearing the clipboard)"""
		return bool(self._tasks)

	def _touch(self) -> None:
		if self.on_activity:
			self.on_activity()
		self._reload_config()

	async def _feedback(self, text: str, error: bool = False, icon: str | None = None) -> None:
		level = str(self.config.get('feedback', 'info')).strip().lower()
		if level == 'none' or (level == 'error' and not error):
			return
		await show_osd(self.bus, text, icon or ('dialog-warning' if error else 'edit-copy'))

	async def copy_to_clipboard(self, string: str, what: str = 'password', autotype_failed: bool = False) -> None:
		"""what: password, user name or TOTP, for the feedback"""
		if not string:
			return
		label = what[0].upper() + what[1:]
		try:
			await self.cp.copy(string)
		except NotImplementedError:
			print('no clipboard available (klipper not running, wl-copy >= 2.3.0 not installed)', flush=True)
			await self._feedback(f'Could not copy the {what}, no clipboard available', error=True)
			return
		except Exception as e:  # noqa: BLE001 - klipper (D-Bus) and wl-copy fail differently, never break the krunner call
			print(str(e), flush=True)
			await self._feedback(f'Could not copy the {what}', error=True)
			return
		self._schedule_clipboard_clear()
		delay = self._clipboard_clear_delay()
		cleared = f', cleared in {delay} s' if delay > 0 else ''
		if autotype_failed:
			await self._feedback(f'Auto-type not possible, {what} copied instead{cleared}', error=True)
		else:
			await self._feedback(f'{label} copied{cleared}')

	def _clipboard_clear_delay(self) -> int:
		try:
			return int(self.config.get('clipboard_clear_delay', 10))
		except (TypeError, ValueError):
			return 10

	def _schedule_clipboard_clear(self) -> None:
		delay = self._clipboard_clear_delay()
		if delay <= 0:
			return
		# the delay always counts from the latest copy
		if self._clear_task is not None:
			self._clear_task.cancel()
		# kept in _tasks, so the idle timeout doesn't end the service before clearing
		task = asyncio.create_task(self._clear_clipboard_later(delay))
		self._clear_task = task
		self._tasks.add(task)
		task.add_done_callback(self._tasks.discard)

	async def _clear_clipboard_later(self, delay: int) -> None:
		await asyncio.sleep(delay)
		self._clear_task = None
		try:
			await self.cp.clear()
		except Exception as e:  # noqa: BLE001 - only log, there is nobody to report to
			print(f'could not clear the clipboard: {e!r}', flush=True)

	def _typer(self) -> Autotype | None:
		"""the auto-type backend for the type command, also when auto-type is disabled in the settings"""
		if self.autotype is None and self._command_autotype is None and autotype_available():
			self._command_autotype = Autotype(self.app_name, delay=int(self.config.get('autotype_delay', 300)) / 1000, app_id=BUS_NAME)
		return self.autotype or self._command_autotype

	async def output(self, string: str, what: str = 'password', force_type: bool = False) -> None:
		"""
		auto-type the value if enabled, otherwise copy it to the clipboard;
		force_type: type even when disabled in the settings (type command)
		"""
		if not string:
			return
		typer = self._typer() if force_type else self.autotype
		if typer is None:
			# when asked to type explicitly, tell why it was copied instead
			await self.copy_to_clipboard(string, what, autotype_failed=force_type)
			return
		# don't block the D-Bus reply, krunner has to close before we can type
		task = asyncio.create_task(self._autotype(typer, string, what))
		self._tasks.add(task)
		task.add_done_callback(self._tasks.discard)

	async def _autotype(self, autotype: Autotype, string: str, what: str = 'password') -> None:
		try:
			await autotype.type(string)
		except (AutotypeError, OSError) as e:
			print(f'autotype failed, copying to clipboard instead: {e}', flush=True)
			await self.copy_to_clipboard(string, what, autotype_failed=True)
		except Exception as e:  # noqa: BLE001 - never lose the value because of a libei/portal issue
			print(f'autotype failed unexpectedly, copying to clipboard instead: {e!r}', flush=True)
			await self.copy_to_clipboard(string, what, autotype_failed=True)

	@dbus_method()
	async def Actions(self) -> Annotated[
		list[tuple[str, str, str]],
		DBusSignature("a(sss)") # type: ignore[reportInvalidTypeForm]
	]:
		self._touch()

		# populate entries to check for otp
		await self.kp.update_properties()

		verb = 'type' if self.autotype else 'copy'
		actions = [
			('user', f'{verb} username', 'username-copy'),
		]

		# if otp entries exist and showing as extra entry is disabled, add an extra TOTP action
		if self.kp.otp and "totp_as_extra_entry" in self.config and self.config["totp_as_extra_entry"].lower() == 'false':
			actions.append(
				('totp', f'{verb} TOTP', 'accept_time_event'),
			)

		# copying instead of typing now and then, e.g. for a field that doesn't take typed input
		if self.autotype is not None and str(self.config.get('autotype_add_copy_action', 'True')).strip().lower() != 'false':
			actions.append(
				('copy', 'copy password', 'edit-copy'),
			)

		return actions

	@dbus_method()
	async def Match(self, query: DBusStr) -> Annotated[
		list[tuple[str, str, str, int, float, dict[str, Variant]]],
		DBusSignature("a(sssida{sv})") # type: ignore[reportInvalidTypeForm]
	]:
		# print(f"KRunner Query received: {query}")
		self._touch()

		matches:list = []

		category = self.category
		self.empty_action = ''

		trigger = self.config['trigger']
		query, command = parse(query[len(trigger):]) if query.startswith(trigger) else ('', Command())

		# commands don't count for the minimum length ("ma !c" searches "ma")
		if query and len(trigger + query) > 2:

			if not self.cp.can_clip:
				await self.cp.check_executables()

			if command.error:
				matches = [
					('', f"Invalid command {command.error}", 'dialog-warning', 100, 0.1, {})
				]

			elif not self.cp.can_clip:
				matches = [
					('', "No clipboard available", self.config['icon'], 100, 0.1, {})
				]

			elif len(await self.kp.get_entries()) == 0:
				if not self.kp.is_keepass_installed():
					matches = [
						('', "KeepassXC does not seem to be installed", self.config['icon'], 100, 0.1, {})
					]
				elif not self.kp.BUS_NAME:
					matches = [
						('', "DBUS bus name not found", self.config['icon'], 100, 0.1, {})
					]
				else:
					# no passwords found, show open keepass message
					matches = [
						('', "No passwords or database locked", self.config['icon'], 100, 0.1, { 'subtext': Variant('s', 'Open KeepassXC') })
					]
					self.empty_action = 'open-keepassxc'
			else:
				entries = search(self._with_field(await self.kp.get_entries(), command), query)[:self.config['max_entries']]
				category = self._category(command)

				matches = [
				#	data, display text, icon, type (Plasma::QueryType), relevance (0-1), properties (subtext, category and urls)
					(
						self._match_id(entry, command),
						entry["label"],
						self.config['icon'],
						100,
						# keeps the order of search(), always within (0, 1]
						1 - i / (len(entries) + 1),
						{
							# user name, plus the group or URL when the match isn't explained by the title
							'subtext': Variant('s', ' · '.join(filter(None, (
								await self.kp.get_username(entry["path"]),
								match_hint(entry, query),
							))))
						}
					) for i, entry in enumerate(entries)
				]

				self.last_match = time.time()

		# same category for all results (including hints), otherwise they end up in separate groups
		return [(*match[:5], {**match[5], 'category': Variant('s', category)}) for match in matches]

	@staticmethod
	def _with_field(entries: list[Entry], command: Command) -> list[Entry]:
		"""with a field command only the entries having that field, once (not the extra TOTP entries)"""
		if command.field is None:
			return entries
		attribute = TOTP_ATTRIBUTE if command.field == 'totp' else 'UserName'
		return [e for e in entries if ':' not in e['path'] and e['attributes'].get(attribute)]

	@staticmethod
	def _match_id(entry: Entry, command: Command) -> str:
		# object paths can't contain ':', the parts after it are read by Run()
		return ':'.join(filter(None, (entry['path'], command.field, command.mode)))

	def _category(self, command: Command) -> str:
		if command.mode is None and command.field is None:
			return self.category
		verb = command.mode or ('type' if self.autotype else 'copy')
		what = {'user': 'user name', 'totp': 'TOTP'}.get(command.field or '', 'password')
		return f'KeePassXC: {verb} {what}'

	@dbus_method()
	def SetActivationToken(self, token: DBusStr) -> None:
		"""krunner sends an xdg-activation token right before Run"""
		self._touch()
		self.activation_token = token

	@dbus_method()
	async def Run(self, match_id: DBusStr, action_id: DBusStr) -> DBusVariant:
		self._touch()

		# the token belongs to this Run only
		activation_token, self.activation_token = self.activation_token, ''

		# matchId is data from Match, actionId is secondary action or empty for primary
		if len(match_id) == 0:
			# empty match_id means error of some kind
			if self.empty_action == 'open-keepassxc':
				self.kp.open_keepass(activation_token)
		else:

			# the match id is the object path plus the field and mode of the extra TOTP entries
			# and of commands ("github !cu"), they take precedence over the action
			path, *options = match_id.split(':')
			field = next((o for o in options if o in ('user', 'totp')), action_id)
			if action_id == 'copy':
				mode = 'copy'
			else:
				mode = next((o for o in options if o in ('copy', 'type')), '')

			if field == 'user':
				value, what = await self.kp.get_username(path), 'user name'
			elif field == 'totp':
				value, what = await self.kp.get_totp(path), 'TOTP'
			else:
				try:
					value, what = await self.kp.get_secret(path), 'password'
				except SecretError as e:
					print(f'could not get the password: {e}', flush=True)
					value, what = '', 'password'
					await self._feedback('Could not get the password from KeePassXC', error=True)

			if mode == 'copy':
				await self.copy_to_clipboard(value, what)
			elif mode == 'type':
				await self.output(value, what, force_type=True)
			else:
				await self.output(value, what)

			# clear last_match to skip needless check_cache
			self.last_match = 0

		self.empty_action = ""

 		# Return empty/success tracking byte
		return Variant('y', 0)

class Runner:
	"""
	D-Bus service for krunner.

	The process is meant to be started on demand by the D-Bus daemon (see the
	de.naglfar.krunner-keepassxc.service activation file) as soon as krunner
	calls the runner for the first time. If ``idle_timeout`` (seconds) is set
	to a value > 0 the process releases its bus name and exits after that time
	without any krunner request (and no auto-type still running); the next
	request simply activates it again. ``run --idle-timeout 0`` keeps it running.
	"""

	def __init__(self, config: Config, idle_timeout: int | None = None) -> None:
		self.config = config
		# overrides idle_timeout of the config (command line), also when the config file is reloaded
		self.idle_timeout_override = idle_timeout
		self._idle_handle: asyncio.TimerHandle | None = None
		self._stop: asyncio.Event | None = None
		self._runner: KeepassRunner | None = None

	def _idle_timeout(self) -> int:
		if self.idle_timeout_override is not None:
			return max(0, self.idle_timeout_override)
		try:
			return max(0, int(self.config.get('idle_timeout', 0)))
		except (TypeError, ValueError):
			return 0

	def _reset_idle_timer(self) -> None:
		timeout = self._idle_timeout()
		if timeout <= 0 or self._stop is None:
			return
		if self._idle_handle:
			self._idle_handle.cancel()
		self._idle_handle = asyncio.get_running_loop().call_later(timeout, self._on_idle)

	def _on_idle(self) -> None:
		if self._runner is not None and self._runner.busy:
			# e.g. auto-type waiting for the portal's consent dialog, check again later
			self._idle_handle = asyncio.get_running_loop().call_later(5, self._on_idle)
			return
		if self._stop is not None:
			self._stop.set()

	async def run(self) -> None:
		bus = await MessageBus().connect()

		runner = KeepassRunner(self.config, bus, on_activity=self._reset_idle_timer)
		self._runner = runner
		bus.export(OBJ_PATH, runner)

		reply = await bus.request_name(BUS_NAME, NameFlag.DO_NOT_QUEUE)
		if reply not in (RequestNameReply.PRIMARY_OWNER, RequestNameReply.ALREADY_OWNER):
			bus.disconnect()
			sys.exit(f'{BUS_NAME} is already owned by another process, exiting')

		self._stop = asyncio.Event()
		self._reset_idle_timer()

		stop_task = asyncio.create_task(self._stop.wait())
		disconnect_task = asyncio.create_task(bus.wait_for_disconnect())
		try:
			await asyncio.wait({stop_task, disconnect_task}, return_when=asyncio.FIRST_COMPLETED)
		finally:
			for task in (stop_task, disconnect_task):
				task.cancel()
			if self._idle_handle:
				self._idle_handle.cancel()

		if disconnect_task.done() and not disconnect_task.cancelled() and disconnect_task.exception():
			print(f'D-Bus connection lost: {disconnect_task.exception()}', file=sys.stderr, flush=True)

		if bus.connected:
			# release the name first so the next krunner call triggers a fresh activation
			try:
				await bus.release_name(BUS_NAME)
			except DBusError as e:
				print(f'could not release {BUS_NAME}: {e}', file=sys.stderr, flush=True)
			bus.disconnect()
