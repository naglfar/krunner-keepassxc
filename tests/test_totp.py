import contextlib
import io
import unittest

from dbus_fast import DBusError

from krunner_keepassxc.keepass import KeepassPasswords
from krunner_keepassxc.types import Entry


class FakeKeepass(KeepassPasswords):
	"""cached entries from an earlier fetch, the item attributes as KeePassXC has them now"""

	def __init__(self, cached: dict[str, str], current: dict[str, str] | Exception) -> None:
		super().__init__()
		self.cached: list[Entry] = [{'label': 'Mail', 'path': '/item/1', 'attributes': cached}]
		self.current = current

	async def get_entries(self) -> list[Entry]:
		return self.cached

	async def _item_attributes(self, path: str) -> dict[str, str]:
		if isinstance(self.current, Exception):
			raise self.current
		return self.current


class TotpTests(unittest.IsolatedAsyncioTestCase):

	async def test_current_code_instead_of_the_cached_one(self) -> None:
		kp = FakeKeepass({'TOTP': '111111'}, {'TOTP': '222222'})
		self.assertEqual(await kp.get_totp('/item/1'), '222222')

	async def test_no_totp(self) -> None:
		# the secret alone (KeePassXC < 2.8 exposed it) isn't used, KeePassXC computes the code
		kp = FakeKeepass({'otp': 'otpauth://totp/x?secret=JBSWY3DPEHPK3PXP'}, {'otp': 'x'})
		self.assertEqual(await kp.get_totp('/item/1'), '')

	async def test_locked_meanwhile(self) -> None:
		kp = FakeKeepass({'TOTP': '111111'}, DBusError('org.freedesktop.Secret.Error.IsLocked', 'locked'))
		with contextlib.redirect_stdout(io.StringIO()):
			self.assertEqual(await kp.get_totp('/item/1'), '')
