"""
Transport encryption of the Secret Service sessions, the only algorithm besides 'plain':
dh-ietf1024-sha256-aes128-cbc-pkcs7, see
https://specifications.freedesktop.org/secret-service/latest/ch07s03.html

The 1024 bit group, AES-128-CBC without MAC and HKDF without salt are fixed by the specification.
"""
import os

from cryptography.hazmat.primitives import hashes, padding
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
from cryptography.hazmat.primitives.kdf.hkdf import HKDF


class DHCrypto:

	# Second Oakley Group prime number for use in Diffie-Hellman exchange
	# https://tools.ietf.org/html/rfc2409#section-6.2
	DH_PRIME_1024_BYTES = (
		0xFF, 0xFF, 0xFF, 0xFF, 0xFF, 0xFF, 0xFF, 0xFF, 0xC9, 0x0F, 0xDA, 0xA2, 0x21, 0x68, 0xC2, 0x34,
		0xC4, 0xC6, 0x62, 0x8B, 0x80, 0xDC, 0x1C, 0xD1, 0x29, 0x02, 0x4E, 0x08, 0x8A, 0x67, 0xCC, 0x74,
		0x02, 0x0B, 0xBE, 0xA6, 0x3B, 0x13, 0x9B, 0x22, 0x51, 0x4A, 0x08, 0x79, 0x8E, 0x34, 0x04, 0xDD,
		0xEF, 0x95, 0x19, 0xB3, 0xCD, 0x3A, 0x43, 0x1B, 0x30, 0x2B, 0x0A, 0x6D, 0xF2, 0x5F, 0x14, 0x37,
		0x4F, 0xE1, 0x35, 0x6D, 0x6D, 0x51, 0xC2, 0x45, 0xE4, 0x85, 0xB5, 0x76, 0x62, 0x5E, 0x7E, 0xC6,
		0xF4, 0x4C, 0x42, 0xE9, 0xA6, 0x37, 0xED, 0x6B, 0x0B, 0xFF, 0x5C, 0xB6, 0xF4, 0x06, 0xB7, 0xED,
		0xEE, 0x38, 0x6B, 0xFB, 0x5A, 0x89, 0x9F, 0xA5, 0xAE, 0x9F, 0x24, 0x11, 0x7C, 0x4B, 0x1F, 0xE6,
		0x49, 0x28, 0x66, 0x51, 0xEC, 0xE6, 0x53, 0x81, 0xFF, 0xFF, 0xFF, 0xFF, 0xFF, 0xFF, 0xFF, 0xFF
	)

	DH_PRIME_1024 = int.from_bytes(DH_PRIME_1024_BYTES, 'big')
	KEY_LENGTH = len(DH_PRIME_1024_BYTES)

	aes_key: bytes
	pkey: int
	pubkey: int

	def __init__(self) -> None:
		self.pkey = int.from_bytes(os.urandom(self.KEY_LENGTH), 'big')
		self.pubkey = pow(2, self.pkey, self.DH_PRIME_1024)

	def pubkey_as_bytes(self) -> bytes:
		return self.pubkey.to_bytes(self.KEY_LENGTH, 'big')

	def set_server_public_key(self, server_public_key: bytes | bytearray) -> None:
		server_pubkey = int.from_bytes(server_public_key, 'big')
		# 0, 1 and p-1 (and anything outside the group) would give a predictable shared secret
		if not 1 < server_pubkey < self.DH_PRIME_1024 - 1:
			raise ValueError('invalid public key of the Secret Service')
		common_secret_int = pow(server_pubkey, self.pkey, self.DH_PRIME_1024)
		# always the full length of the prime (big-endian, leading zero bytes kept) like libsecret and
		# KeePassXC, otherwise about 1 in 256 sessions derives a different key
		common_secret = common_secret_int.to_bytes(self.KEY_LENGTH, 'big')

		hkdf = HKDF(algorithm=hashes.SHA256(), length=16, salt=None, info=None)
		self.aes_key = hkdf.derive(common_secret)

	def decrypt(self, aes_iv: bytes, encrypted: bytes) -> bytes:
		"""raises ValueError when the padding is wrong, i.e. most likely a different key"""
		decryptor = Cipher(algorithms.AES(self.aes_key), modes.CBC(aes_iv)).decryptor()
		padded = decryptor.update(encrypted) + decryptor.finalize()

		unpadder = padding.PKCS7(128).unpadder()
		return unpadder.update(padded) + unpadder.finalize()

	def decrypt_message(self, result: tuple[str, bytes, bytes] | tuple[str, bytes, bytes, str]) -> str:
		"""the value of a secret (session, parameters = IV, value, content type) as UTF-8 text"""
		return self.decrypt(bytes(result[1]), bytes(result[2])).decode('utf-8')
