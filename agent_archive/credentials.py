"""Read exactly one private profile without executing dotenv or exporting secrets."""
import os
from pathlib import Path
import stat

from .fs import Failure, check


def profile(source, prefix='OSS', *, importing=False):
    names = [prefix + '_' + k for k in ('ACCESS_KEY_ID', 'ACCESS_KEY_SECRET', 'ENDPOINT')]
    try:
        source = Path(source)
        check(source.resolve() == source, 'CREDENTIALS_UNSAFE')
        fd = os.open(source, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, encoding='utf-8') as stream:
            info = os.fstat(fd)
            check(stat.S_ISREG(info.st_mode) and info.st_uid == os.getuid()
                  and info.st_nlink == 1 and info.st_mode & 0o077 == 0
                  and info.st_size <= 1024 * 1024, 'CREDENTIALS_UNSAFE')
            values = {}
            for line in stream:
                line = line.strip()
                if not line or line.startswith('#'):
                    continue
                key, sep, value = line.removeprefix('export ').partition('=')
                if importing and key not in names:
                    continue
                check(sep and key in names and key not in values, 'CREDENTIALS_INVALID')
                value = value.strip()
                if value[:1] in ("'", '"'):
                    check(len(value) >= 2 and value[-1] == value[0], 'CREDENTIALS_INVALID')
                    value = value[1:-1]
                check(value and value.isascii() and value.isprintable() and ' ' not in value,
                      'CREDENTIALS_INVALID')
                values[key] = value
        check(len(values) == 3, 'CREDENTIALS_MISSING')
        return tuple(values[name] for name in names)
    except (OSError, UnicodeError, RuntimeError):
        raise Failure('CREDENTIALS_MISSING') from None
