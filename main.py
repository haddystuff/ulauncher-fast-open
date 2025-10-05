import os
import re
import shlex
import subprocess
from functools import cache
from logging import getLogger
from pathlib import Path
from shutil import which

from ulauncher.api.client.EventListener import EventListener
from ulauncher.api.client.Extension import Extension
from ulauncher.api.shared.action.BaseAction import BaseAction
from ulauncher.api.shared.action.ExtensionCustomAction import ExtensionCustomAction
from ulauncher.api.shared.action.HideWindowAction import HideWindowAction
from ulauncher.api.shared.action.RenderResultListAction import RenderResultListAction
from ulauncher.api.shared.event import ItemEnterEvent, KeywordQueryEvent
from ulauncher.api.shared.item.ExtensionResultItem import ExtensionResultItem
from ulauncher.api.shared.item.ExtensionSmallResultItem import ExtensionSmallResultItem

logger = getLogger(__name__)

ULAUNCHER_MAX_OUTPUT_LENGTH = 75


class FastOpenExtension(Extension):
    """Ulauncher extension for fast file and directory opening using fzf and fd."""

    def __init__(self):
        super().__init__()
        self.subscribe(KeywordQueryEvent, KeywordQueryEventListener())
        self.subscribe(ItemEnterEvent, ItemEnterEventListener())

    @cache
    @staticmethod
    def which(name: str) -> str:
        """Find a path of an executable."""
        path = which(name)
        if not path:
            msg = f"Executable {name} not found in PATH."
            logger.error(msg)
            raise FileNotFoundError(msg)
        return path

    @cache
    @staticmethod
    def full_path(path: str) -> str:
        """Expand user directory and return an absolute path."""
        return Path(path).expanduser().resolve().as_posix()

    @staticmethod
    def search(fd_cmd: list[str] | str, fzf_cmd: list[str] | str) -> list[str]:
        """Run fd and fzf commands to search for files and directories."""
        with subprocess.Popen(fd_cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True) as fd_proc:
            try:
                output = subprocess.check_output(
                    fzf_cmd, stdin=fd_proc.stdout, stderr=subprocess.PIPE, text=True
                )
            except subprocess.CalledProcessError as e:
                if e.returncode == 1:
                    logger.info("No results found for the search.")
                    logger.debug("fzf command returned error %s", e.stderr)
                    results = []
                else:
                    logger.exception("fzf command failed with return code %d", e.returncode)
                    raise
            else:
                results = output.splitlines()
            if fd_proc.stdout:
                fd_proc.stdout.close()  # Allow fd_proc to receive a SIGPIPE if fzf exits.
            fd_proc.wait()
            if fd_proc.returncode != 0:
                logger.error("fd command failed with return code %d", fd_proc.returncode)
                raise subprocess.CalledProcessError(
                    fd_proc.returncode, fd_cmd, stderr=fd_proc.stderr.read() if fd_proc.stderr else ""
                )
        return results

    @staticmethod
    def return_error(message: str) -> RenderResultListAction:
        """Return an error message as a single result item."""
        logger.error(message)
        return RenderResultListAction(
            [ExtensionResultItem(icon="images/error.svg", name="Error", description=message)]
        )

    @staticmethod
    def return_message(message: str) -> RenderResultListAction:
        """Return a message as a single result item."""
        logger.info(message)
        return RenderResultListAction([ExtensionResultItem(icon="images/icon.svg", name=message)])

    @staticmethod
    def clean_output(text: str) -> str:
        """Make string more clean and save for Ulauncher output."""
        result = []
        for line in text.splitlines():
            # Ulauncher seems to have issues with printing < and > characters, so we clean them up
            line = re.sub(r"<(.*?)>", r"\1", line)

            while len(line) > ULAUNCHER_MAX_OUTPUT_LENGTH:
                result.append(line[:ULAUNCHER_MAX_OUTPUT_LENGTH])
                line = line[ULAUNCHER_MAX_OUTPUT_LENGTH:]
            result.append(line)

        return "\n".join(result).strip()


class KeywordQueryEventListener(EventListener):
    """Event listener for handling keyword queries."""

    def on_event(self, event, extension) -> BaseAction:
        """Handle keyword query events by searching for files and directories."""
        query = event.get_argument()
        preferences = extension.preferences
        base_dir_path = FastOpenExtension.full_path(preferences["base_dir"])

        try:
            fzf_bin = FastOpenExtension.which("fzf")
        except FileNotFoundError:
            logger.exception("Fuzzy Finder executable not found: %s")
            return FastOpenExtension.return_error("fzf executable not found. Please install it.")
        try:
            fd_bin = FastOpenExtension.which("fd")
        except FileNotFoundError:
            logger.exception("fd executable not found: %s")
            return FastOpenExtension.return_error("fd executable not found. Please install it.")

        result_limit = int(preferences["result_limit"])
        if result_limit < 1:
            logger.error("Result limit must be at least 1, got %d", preferences["result_limit"])
            return FastOpenExtension.return_error("Result limit must be at least 1.")

        if not query:
            logger.debug("Empty query received")
            return FastOpenExtension.return_message("Please enter a search query.")
        logger.debug("Finding results for %s", query)

        fd_cmd = shlex.split(f"{fd_bin} . {preferences['fd_args']}  --color never {base_dir_path}")
        fzf_cmd = shlex.split(f"{fzf_bin} {preferences['fzf_args']} --filter '{query}'")
        logger.debug(fzf_cmd)

        try:
            results = FastOpenExtension.search(fd_cmd, fzf_cmd)
        except subprocess.CalledProcessError as e:
            logger.exception("Error running command: %s", e.cmd)
            logger.exception("Command failed with return code %d", e.returncode)
            logger.debug("Command stderr: %s", e.stderr)
            clean_stderr = FastOpenExtension.clean_output(e.stderr)
            return FastOpenExtension.return_error(clean_stderr)

        if not results:
            logger.info("No results found for the query: %s", query)
            return FastOpenExtension.return_message("No results found.")

        return RenderResultListAction(
            [
                ExtensionSmallResultItem(
                    icon="images/red_triangle.svg",
                    name=result,
                    on_enter=ExtensionCustomAction({"path": result, "event": "enter"}, keep_app_open=True),
                    on_alt_enter=ExtensionCustomAction(
                        {"path": result, "event": "alt_enter"}, keep_app_open=True
                    ),
                )
                for result in results[:result_limit]
            ]
        )


class ItemEnterEventListener(EventListener):
    """Event listener for handling item enter events."""

    def on_event(self, event, extension) -> BaseAction:
        """Handle item enter events by executing the selected file or directory."""
        data = event.get_data()
        logger.debug(data)
        if data["event"] == "enter":
            command_template = extension.preferences["enter_command"]
        elif data["event"] == "alt_enter":
            command_template = extension.preferences["alt_enter_command"]
        else:
            logger.error("Unknown event type: %s", data["event"])
            return FastOpenExtension.return_error(f"Unknown event type: {data['event']}")

        # Ugly hack to avoid issues with no % in the command template
        if "%s" in command_template:
            command = shlex.split(command_template % data["path"])
        else:
            command = shlex.split(command_template)
        new_env = os.environ.copy()
        del new_env["PYTHONPATH"]

        logger.info("Executing command: %s", command)
        try:
            subprocess.run(command, env=new_env, check=True, stderr=subprocess.PIPE)
        except subprocess.CalledProcessError as e:
            logger.exception("Error running command: %s", command)
            logger.exception("Command failed with return code %d", e.returncode)
            logger.debug("Command stderr: %s", e.stderr)
            return FastOpenExtension.return_error(f"Command '{command}' failed to execute.")
        return HideWindowAction()


if __name__ == "__main__":
    FastOpenExtension().run()
