"""Account management from the server shell, e.g. to create the first admin:

    .venv/bin/python -m app.manage add-user alice --alliance "My Alliance" --admin
"""
import argparse
import getpass
import sys

from . import auth, store


def ask_password() -> str:
    password = getpass.getpass("Password: ")
    if password != getpass.getpass("Repeat password: "):
        sys.exit("Passwords do not match.")
    return password


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(prog="python -m app.manage")
    sub = parser.add_subparsers(dest="cmd", required=True)
    add = sub.add_parser("add-user", help="create an account")
    add.add_argument("username")
    add.add_argument("--alliance", required=True, help="the alliance this account manages")
    add.add_argument("--admin", action="store_true", help="allow managing accounts")
    sub.add_parser("set-password", help="reset an account's password").add_argument("username")
    sub.add_parser("list-users", help="show all accounts")
    rename = sub.add_parser("rename-alliance", help="rename an alliance (its accounts and all its data)")
    rename.add_argument("old")
    rename.add_argument("new")
    args = parser.parse_args(argv)

    try:
        if args.cmd == "add-user":
            auth.create_user(args.username, ask_password(), args.alliance, args.admin)
            print(f"Created {'admin ' if args.admin else ''}account {args.username}.")
        elif args.cmd == "set-password":
            auth.set_password(args.username, ask_password())
            print(f"Password changed for {args.username}; it was signed out everywhere.")
        elif args.cmd == "rename-alliance":
            store.rename_alliance(args.old, args.new)
            print(f"Renamed alliance {args.old} to {args.new}.")
        else:
            for u in auth.list_users():
                print(f"{u['username']}{'  (admin)' if u['is_admin'] else ''}  [{u['alliance']}]")
    except (ValueError, LookupError) as e:
        sys.exit(str(e))


if __name__ == "__main__":
    main()
