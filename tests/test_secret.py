import contextlib
import io
import unittest
from typing import Any

from dbus_fast import DBusError

from krunner_keepassxc.dhcrypto import DHCrypto
from krunner_keepassxc.keepass import KeepassPasswords, SecretError

from .crypto_helpers import encrypt

NO_SESSION = 'org.freedesktop.Secret.Error.NoSession'


class FakeServer(KeepassPasswords):
	"""KeePassXC's side of the sessions: a key pair per OpenSession, the item encrypts with it"""

	def __init__(self, failures: list[str], value: str | bytes = 'secret', content_type: str = 'text/plain') -> None:
		super().__init__()
		self.value = value
		self.content_type = content_type
		# per GetSecret: 'ok', 'wrong-key' (garbage for the client), a D-Bus error name
		self.failures = failures
		self.sessions: list[DHCrypto] = []
		self.client_keys: list[bytes] = []

	async def get_session(self) -> str | None:
		if not self._session:
			server = DHCrypto()
			server.set_server_public_key(self.crypto.pubkey_as_bytes())
			self.crypto.set_server_public_key(server.pubkey_as_bytes())
			self.sessions.append(server)
			self.client_keys.append(self.crypto.pubkey_as_bytes())
			self._session = f'/session/{len(self.sessions)}'
		return self._session

	async def call_get_secret(self, _session: str) -> Any:
		failure = self.failures.pop(0) if self.failures else 'ok'
		if failure == 'wrong-key':
			return encrypt(bytes(16), self.value, self.content_type)
		if failure != 'ok':
			raise DBusError(failure, 'failed')
		return encrypt(self.sessions[-1].aes_key, self.value, self.content_type)


async def read(server: FakeServer) -> str:
	with contextlib.redirect_stdout(io.StringIO()):
		return await server._read_secret(server)


class ReadSecretTests(unittest.IsolatedAsyncioTestCase):

	async def test_secret(self) -> None:
		server = FakeServer([])
		self.assertEqual(await read(server), 'secret')
		self.assertEqual(len(server.sessions), 1)

	async def test_decryption_error_retries_with_a_new_key_pair(self) -> None:
		server = FakeServer(['wrong-key'])
		self.assertEqual(await read(server), 'secret')
		self.assertEqual(len(server.sessions), 2)
		self.assertNotEqual(server.client_keys[0], server.client_keys[1])

	async def test_lost_session_retries(self) -> None:
		server = FakeServer([NO_SESSION])
		self.assertEqual(await read(server), 'secret')
		self.assertEqual(len(server.sessions), 2)

	async def test_fails_only_once_retried(self) -> None:
		with self.assertRaises(SecretError):
			await read(FakeServer(['wrong-key', 'wrong-key']))

	async def test_other_dbus_errors_are_not_retried(self) -> None:
		server = FakeServer(['org.freedesktop.DBus.Error.ServiceUnknown'])
		with self.assertRaises(SecretError):
			await read(server)
		self.assertEqual(len(server.sessions), 1)


class ContentTypeTests(unittest.IsolatedAsyncioTestCase):

	async def test_text_types_and_charsets(self) -> None:
		for content_type, value in (
			('text/plain', 'Grüße'.encode()),
			('', 'Grüße'.encode()),
			('text/plain; charset=utf8', 'Grüße'.encode()),
			('TEXT/PLAIN; Charset="ISO-8859-1"', 'Grüße'.encode('latin-1')),
			('text/plain; charset=unknown-charset', 'Grüße'.encode()),
		):
			with self.subTest(content_type):
				self.assertEqual(await read(FakeServer([], value, content_type)), 'Grüße')

	async def test_other_types_are_not_retried(self) -> None:
		server = FakeServer([], b'\x00\x01', 'application/octet-stream')
		with self.assertRaises(SecretError):
			await read(server)
		self.assertEqual(len(server.sessions), 1)
