"""Stands in for `docker` while a test runs one of the check scripts in `scripts/`.

Run as a program and never imported, so nothing here can reach the real stack. It knows the three
calls those scripts make:

- `docker ps` lists enough containers for the stack to count as up;
- `docker compose exec [-T] postgres psql [...] -tAc SQL` runs the SQL in the test database, read
  only, and prints the rows the way psql does;
- `docker compose exec [-T] <service> <program> [...]` runs the program from this environment, as
  the service's own would run in its container.

Any other call is an error. The scripts throw docker's error output away, so the error is also
written to the file named by STAND_IN_PROBLEMS, which the test reads.
"""

import getopt
import os
import subprocess
import sys
from pathlib import Path
from typing import NoReturn

import psycopg
from sqlalchemy import make_url


def refuse(why: str) -> NoReturn:
    with Path(os.environ["STAND_IN_PROBLEMS"]).open("a") as problems:
        problems.write(f"{why}\n")
    raise SystemExit(f"docker stand-in: {why}")


def psql(arguments: list[str]) -> None:
    """`psql` with the flags the scripts use: unaligned rows only, `|` between the columns. It has
    no `-v`, because psql itself does not fill variables into the SQL of `-c`."""
    try:
        options, rest = getopt.getopt(arguments, "U:d:tAqXc:")
    except getopt.GetoptError as error:
        refuse(f"psql: {error}")
    given = dict(options)
    if rest or not {"-t", "-A", "-c"} <= given.keys():
        refuse(f"psql called with {arguments}")
    url = make_url(os.environ["DATABASE_URL"]).set(drivername="postgresql")
    connection = psycopg.connect(url.render_as_string(hide_password=False))
    try:
        connection.read_only = True
        with connection.cursor() as cursor:
            cursor.execute(given["-c"])
            for row in cursor.fetchall():
                print("|".join("" if value is None else str(value) for value in row))
    except psycopg.Error as error:
        refuse(f"psql: {error}")
    finally:
        connection.close()


def main(arguments: list[str]) -> int:
    if arguments[:1] == ["ps"]:
        print("\n".join(f"quantpulse-{i}" for i in range(1, 9)))
        return 0
    if arguments[:2] != ["compose", "exec"]:
        refuse(f"called with {arguments}")
    call = arguments[3:] if arguments[2:3] == ["-T"] else arguments[2:]
    if len(call) < 2 or call[0].startswith("-"):
        refuse(f"called with {arguments}")
    service, program, *rest = call
    if (service, program) == ("postgres", "psql"):
        psql(rest)
        return 0
    if program in ("python", "python3"):
        return subprocess.run([sys.executable, *rest]).returncode
    own = Path(sys.executable).parent / program
    if not own.is_file():
        refuse(f"no program {program} for {service}")
    return subprocess.run([str(own), *rest]).returncode


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
