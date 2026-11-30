import unittest

from krunner_keepassxc.commands import Command, parse
from krunner_keepassxc.search import search
from krunner_keepassxc.types import Entry


class ParseTests(unittest.TestCase):

	def test_no_command(self) -> None:
		self.assertEqual(parse('github stefan'), ('github stefan', Command()))

	def test_single_and_combined_letters(self) -> None:
		self.assertEqual(parse('github !c'), ('github', Command('copy')))
		self.assertEqual(parse('github !t'), ('github', Command('type')))
		self.assertEqual(parse('github !u'), ('github', Command(field='user')))
		self.assertEqual(parse('github !o'), ('github', Command(field='totp')))
		self.assertEqual(parse('github !cu'), ('github', Command('copy', 'user')))
		self.assertEqual(parse('github !ot'), ('github', Command('type', 'totp')))

	def test_anywhere_and_in_several_words(self) -> None:
		self.assertEqual(parse('!c github'), ('github', Command('copy')))
		self.assertEqual(parse('git !c hub !u'), ('git hub', Command('copy', 'user')))

	def test_repeated_letters_are_harmless(self) -> None:
		self.assertEqual(parse('github !cc'), ('github', Command('copy')))
		self.assertEqual(parse('github !c !uc'), ('github', Command('copy', 'user')))

	def test_contradicting_letters(self) -> None:
		text, command = parse('github !ct')
		self.assertEqual(text, 'github')
		self.assertEqual(command.error, '!ct: c (copy) and t (type) exclude each other')
		self.assertIsNone(command.mode)
		self.assertEqual(parse('github !uo')[1].error, '!uo: o (TOTP) and u (user name) exclude each other')
		# also spread over several words
		self.assertEqual(parse('github !c !t')[1].error, '!c !t: c (copy) and t (type) exclude each other')

	def test_other_words_stay_search_text(self) -> None:
		for query in ('github !x', 'github !cx', 'github !copy', 'github!c', 'yahoo!', 'github !C', 'github !!c'):
			with self.subTest(query):
				self.assertEqual(parse(query), (query, Command()))

	def test_lone_prefix_while_typing_is_ignored(self) -> None:
		self.assertEqual(parse('github !'), ('github', Command()))

	def test_commands_alone_are_searched_as_text(self) -> None:
		self.assertEqual(parse('!cu'), ('!cu', Command()))
		self.assertEqual(parse(' !c '), ('!c', Command()))


ENTRIES: list[Entry] = [  # type: ignore[assignment]
	{'label': label, 'path': f'/{i}', 'attributes': {'Path': f'/Work/{label}', 'URL': url, 'UserName': user}}
	for i, (label, url, user) in enumerate([
		('GitHub', 'https://github.com', 'stefan'),
		('GitLab', 'https://gitlab.com', 'stefan'),
		('Cloud', 'https://c.example.org', 'c'),
		('Mail', '', 'stefan@example.org'),
	])
]


class SearchIsUnaffectedTests(unittest.TestCase):

	def test_same_results_with_and_without_command(self) -> None:
		for query in ('git', 'git stefan', 'work', 'cloud', 'stefan'):
			for command in ('!c', '!t', '!u', '!o', '!cu', '!to', '!'):
				for combined in (f'{query} {command}', f'{command} {query}'):
					with self.subTest(combined):
						text, _ = parse(combined)
						self.assertEqual(search(ENTRIES, text), search(ENTRIES, query))
