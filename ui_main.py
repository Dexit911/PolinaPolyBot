"""Entrypoint for the PolinaPolyBot Tkinter UI.

Separate from main.py (the CLI entrypoint) on purpose -- run this with
`python ui_main.py` for the GUI, or main.py directly for the CLI. This
never imports bot.runner/bot.session itself; the Run tab always launches the
bot as a `python main.py ...` subprocess (see ui/bot_process.py for why).
"""

from ui.app import App


def main() -> None:
    App().run()


if __name__ == "__main__":
    main()


