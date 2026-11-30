"""KeePassXC's side of the transport encryption, only needed by the tests"""
import os

from cryptography.hazmat.primitives import padding
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes


def encrypt(aes_key: bytes, message: str | bytes, content_type: str = 'text/plain') -> tuple[str, bytes, bytes, str]:
	"""a secret as returned by GetSecret: (session, parameters = IV, value, content type)"""
	if isinstance(message, str):
		message = message.encode('utf-8')
	aes_iv = os.urandom(16)
	padder = padding.PKCS7(128).padder()
	padded = padder.update(message) + padder.finalize()
	encryptor = Cipher(algorithms.AES(aes_key), modes.CBC(aes_iv)).encryptor()
	return '', aes_iv, encryptor.update(padded) + encryptor.finalize(), content_type
