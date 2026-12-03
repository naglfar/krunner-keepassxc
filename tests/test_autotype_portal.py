import contextlib
import io
import unittest
from typing import cast

from dbus_fast import Message
from dbus_fast.aio import MessageBus

from krunner_keepassxc.autotype import IFACE_REGISTRY, PORTAL_BUS, PORTAL_PATH, _Portal


class FakeBus:

	def __init__(self, error: str | None = None) -> None:
		self.error = error
		self.sent: list[Message] = []

	def add_message_handler(self, _handler: object) -> None:
		pass

	async def call(self, msg: Message) -> Message:
		self.sent.append(msg)
		# the real bus assigns the serial the reply refers to
		msg.serial = msg.serial or len(self.sent)
		if self.error:
			return Message.new_error(msg, self.error, 'failed')
		return Message.new_method_return(msg)


class RegisterTests(unittest.IsolatedAsyncioTestCase):

	async def test_registers_the_app_id(self) -> None:
		bus = FakeBus()
		portal = _Portal(cast(MessageBus, bus), timeout=1)
		self.assertTrue(await portal.register('de.naglfar.krunner-keepassxc'))
		msg = bus.sent[0]
		self.assertEqual((msg.destination, msg.path, msg.interface, msg.member, msg.signature),
			(PORTAL_BUS, PORTAL_PATH, IFACE_REGISTRY, 'Register', 'sa{sv}'))
		self.assertEqual(msg.body, ['de.naglfar.krunner-keepassxc', {}])

	async def test_older_portals_are_no_error(self) -> None:
		portal = _Portal(cast(MessageBus, FakeBus('org.freedesktop.DBus.Error.UnknownInterface')), timeout=1)
		with contextlib.redirect_stdout(io.StringIO()) as output:
			self.assertFalse(await portal.register('de.naglfar.krunner-keepassxc'))
		self.assertIn('could not register the app ID', output.getvalue())
