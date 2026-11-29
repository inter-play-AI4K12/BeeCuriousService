from dataclasses import dataclass
from typing import Any
from uuid import uuid4


ALLOWED_COMMANDS = {"say", "fly_to", "done"}


@dataclass(frozen=True)
class AgentCommand:
    """A validated command that Fabric can execute in Minecraft."""
    type: str
    args: list[str]
    command_id: str | None = None

    def to_dict(self) -> dict[str, Any]:
        """Return the command in the JSON wire format."""
        command = {"type": self.type, "args": self.args}
        if self.command_id:
            command["command_id"] = self.command_id
        return command

    def issued(self) -> "AgentCommand":
        """Return this command with a service-generated execution identifier."""
        return AgentCommand(self.type, self.args, self.command_id or str(uuid4()))


def validate_commands(raw_commands: Any, *, strict: bool = False) -> list[AgentCommand]:
    """Validate model output and return supported agent commands.

    Lenient mode (default, legacy) skips individually invalid entries. Strict mode
    (used for live model output) rejects the whole response if ANY entry is not a
    complete, allowlisted, well-typed command, so a partly malformed reply is never
    partly executed.
    """
    if not isinstance(raw_commands, list):
        raise ValueError("commands must be a list")
    if strict and len(raw_commands) > 32:
        raise ValueError("too many commands in one response")

    commands: list[AgentCommand] = []
    for raw_command in raw_commands:
        command = _validate_one(raw_command, strict)
        if command is not None:
            commands.append(command)
        elif strict:
            raise ValueError("response contained an invalid command")

    if not commands:
        raise ValueError("response did not contain a valid command")
    return commands


def _validate_one(raw_command: Any, strict: bool) -> AgentCommand | None:
    if not isinstance(raw_command, dict):
        return None
    command_type = raw_command.get("type")
    args = raw_command.get("args")
    if command_type not in ALLOWED_COMMANDS or not isinstance(args, list):
        return None
    if strict and not all(isinstance(arg, str) for arg in args):
        return None

    string_args = [str(arg) for arg in args]
    if command_type == "say" and len(string_args) == 1 and string_args[0].strip():
        if strict and len(string_args[0]) > 2000:
            return None
        return AgentCommand(command_type, string_args)
    if command_type == "fly_to" and _valid_fly_to_args(string_args):
        return AgentCommand(command_type, string_args)
    if command_type == "done" and (not strict or not string_args):
        # A signal, not a physical action — tells Fabric this conversational exchange is
        # genuinely finished (not just that Bip stopped talking), so the game can advance
        # precisely instead of guessing with a timer. No args needed.
        return AgentCommand(command_type, [])
    return None


def _valid_fly_to_args(args: list[str]) -> bool:
    if args in (["player"], ["beehive"]):
        return True
    return (len(args) == 2 and args[0] == "flower" and len(args[1]) <= 9
            and args[1].isascii() and args[1].isdecimal())
