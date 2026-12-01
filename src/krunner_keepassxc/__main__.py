import argparse
import asyncio

from krunner_keepassxc.keepass import KeepassPasswords, SecretError
from krunner_keepassxc.runner import Runner

from . import __version__
from .config import config, read_config
from .search import search
from .types import Entry


async def main() -> None:

	parser = argparse.ArgumentParser(prog="krunner-keepassxc", description="krunner plugin for querying KeepassXC, includes a small cli for querying manually.")
	subparsers = parser.add_subparsers(dest="command")
	run_parser = subparsers.add_parser('run', help='starts the krunner service')
	run_parser.add_argument("--idle-timeout", type=int, dest="idle_timeout", metavar="SECONDS",
		help="overrides idle_timeout from the config file, 0 keeps the service running (useful for development)")
	parser.add_argument("-l", "--list", help="list the entries in your opened databases", action="store_true", dest="list")
	parser.add_argument("-u", "--user", help="get the username for entries looked up by label", dest="user", metavar=("label",))
	parser.add_argument("-t", "--totp", help="get the TOTP for entries looked up by label", dest="totp", metavar=("label",))
	parser.add_argument("-p", "--password", help="get the password for entries looked up by label", dest="password", metavar=("label",))
	parser.add_argument("-s", "--search", help="Search for entries", dest="search", metavar=("query",))
	parser.add_argument("-V", "--version", action="version", version=f"%(prog)s {__version__}")

	args = parser.parse_args()

	# after parsing: --version and --help must not create the config file
	read_config()

	if args.command == "run":

		# the service is started on demand by the D-Bus daemon (see
		# install/de.naglfar.krunner-keepassxc.service), so it inherits the
		# session's activation environment and no startup workarounds are needed
		runner = Runner(config, idle_timeout=args.idle_timeout)
		try:
			await runner.run()
		except asyncio.exceptions.CancelledError:
			print("\nStopping runner.")

	else:
		kp = await KeepassPasswords(config)

		async def entries_labeled(label: str) -> list[Entry]:
			"""
			the entries with this label; the extra TOTP entries of the krunner results ("… TOTP") stand
			for their entry, but only when no entry of KeePassXC itself has that label
			"""
			found = [e for e in await kp.get_entries() if e["label"] == label]
			own = [e for e in found if ':' not in e["path"]]
			if own:
				return own
			# the object path without ':totp', the option decides what is shown
			return [{**e, 'path': e["path"].split(':', 1)[0]} for e in found]

		if args.list:
			print("\n".join([f'{e["label"]} ({e["attributes"]["Path"]})' for e in await kp.get_entries()]))

		elif args.user:
			entries = await entries_labeled(args.user)
			if len(entries) > 0:
				for entry in entries:
					user = await kp.get_username(entry["path"])
					print(f'{entry["label"]} ({entry["attributes"]["Path"]}): {user}')
			else:
				print('Nothing found')

		elif args.totp:
			entries = await entries_labeled(args.totp)
			if len(entries) > 0:
				found = False
				for entry in entries:
					totp = await kp.get_totp(entry["path"])
					if totp:
						found = True
						print(f'{entry["label"]} ({entry["attributes"]["Path"]}): {totp}')
				if not found:
					print('Nothing found')
			else:
				print('Nothing found')

		elif args.password:
			entries = await entries_labeled(args.password)
			if len(entries) > 0:
				for entry in entries:
					try:
						secret = await kp.get_secret(entry["path"])
					except SecretError as e:
						print(f'{entry["label"]} ({entry["attributes"]["Path"]}): could not get the password ({e})')
						continue
					print(f'{entry["label"]} ({entry["attributes"]["Path"]}): {secret}')
			else:
				print('Nothing found')

		elif args.search:
			for entry in search(await kp.get_entries(), args.search):
				print(f'{entry["label"]} ({entry["attributes"]["Path"]})')

		else:
			parser.print_help()

def runner() -> None:
	import sys
	sys.argv.insert(1, 'run')
	sys.argv.insert(2, '--idle-timeout')
	sys.argv.insert(3, '0')
	asyncio.run(main())

def cli() -> None:
	asyncio.run(main())

if __name__ == '__main__':
	cli()
