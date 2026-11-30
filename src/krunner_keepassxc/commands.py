"""
Commands appended to the search query, e.g. "github !cu" copies the user name of GitHub.

A command is a word of its own starting with "!", followed by letters, each at most once per kind:
	c  copy to the clipboard        t  type (auto-type)
	u  the user name                o  the TOTP
Without a mode letter the configured mode (autotype setting) applies, without a field letter the
password. Words are only commands when made of these letters only, anything else ("!important",
"Yahoo!") stays part of the search. A lone "!" (while typing a command) is ignored, commands
without any other search text are searched for as text.
"""
from dataclasses import dataclass

PREFIX = '!'
MODES = {'c': 'copy', 't': 'type'}
FIELDS = {'u': 'user', 'o': 'totp'}
NAMES = {'c': 'copy', 't': 'type', 'u': 'user name', 'o': 'TOTP'}


@dataclass(frozen=True)
class Command:
	mode: str | None = None    # 'copy' | 'type' | None (configured mode)
	field: str | None = None   # 'user' | 'totp' | None (password)
	error: str = ''            # contradicting letters, nothing is run then


def _is_command(word: str) -> bool:
	letters = word[len(PREFIX):]
	return word.startswith(PREFIX) and bool(letters) and all(c in MODES or c in FIELDS for c in letters)


def _pick(letters: set[str], options: dict[str, str]) -> tuple[str | None, str]:
	chosen = sorted(c for c in letters if c in options)
	if len(chosen) > 1:
		a, b = chosen
		return None, f'{a} ({NAMES[a]}) and {b} ({NAMES[b]}) exclude each other'
	return (options[chosen[0]] if chosen else None), ''


def parse(query: str) -> tuple[str, Command]:
	"""the query without the commands, and the command"""
	words = query.split()
	commands = [w for w in words if _is_command(w)]
	text = [w for w in words if w != PREFIX and not _is_command(w)]
	if not commands or not text:
		return ' '.join(w for w in words if w != PREFIX) if text else query.strip(), Command()

	letters = {c for w in commands for c in w[len(PREFIX):]}
	mode, mode_error = _pick(letters, MODES)
	field, field_error = _pick(letters, FIELDS)
	error = mode_error or field_error
	if error:
		return ' '.join(text), Command(error=f'{" ".join(commands)}: {error}')
	return ' '.join(text), Command(mode, field)
