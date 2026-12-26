import contextlib
import os
import sys
from functools import update_wrapper

import click

from django import get_version
from django.core.management import CommandError


class ArgumentParserDefaults:
    def __init__(self, args):
        self._args = args

    def _get_kwargs(self):
        return {
            "args": self._args,
        }


class ArgumentParserAdapter:
    def __init__(self):
        self._actions = []
        self._mutually_exclusive_groups = []

    def parse_args(self, args):
        return ArgumentParserDefaults(args)


class DjangoCommandMixin:
    use_argparse = False
    option_list = []
    base_stealth_options = ["stderr", "stdout"]

    @staticmethod
    def _keyword_names(param):
        seen = set()
        if param.name and param.name not in seen:
            seen.add(param.name)
            yield param.name, False
        for opt in getattr(param, "opts", ()):
            name = opt.lstrip("-").replace("-", "_")
            if name and name not in seen:
                seen.add(name)
                yield name, False
        for opt in getattr(param, "secondary_opts", ()):
            name = opt.lstrip("-").replace("-", "_")
            if name and name not in seen:
                seen.add(name)
                yield name, True

    @classmethod
    def _routable_names(cls, params):
        return {
            name for param in params for name, _negated in cls._keyword_names(param)
        }

    def _all_routable_names(self):
        names = set(self._routable_names(self.params))
        if isinstance(self, click.Group):
            for command in self.commands.values():
                names.update(self._routable_names(command.params))
        return names

    @property
    def stealth_options(self):
        names = set(self.base_stealth_options)
        names.add("skip_checks")
        names.update(self._all_routable_names())
        return sorted(names)

    @staticmethod
    def _as_argv(param, value):
        if isinstance(param, click.Argument):
            raise TypeError(
                f"'{param.name}' cannot be passed to call_command as a keyword."
            )
        if value is None:
            return []
        primary = next(
            (opt for opt in param.opts if opt.startswith("--")), param.opts[0]
        )
        if getattr(param, "is_flag", False):
            if value:
                return [primary]
            return [param.secondary_opts[0]] if param.secondary_opts else []
        if getattr(param, "multiple", False):
            values = value if isinstance(value, (list, tuple)) else [value]
            return [
                item
                for val in values
                for item in (primary, str(val))
            ]
        if getattr(param, "nargs", 1) != 1:
            values = value if isinstance(value, (list, tuple)) else [value]
            return [primary, *[str(val) for val in values]]
        return [primary, str(value)]

    @classmethod
    def _keyword_argv(cls, params, kwargs):
        argv = []
        for param in params:
            for name, negated in cls._keyword_names(param):
                if name not in kwargs:
                    continue
                value = kwargs.pop(name)
                if negated and not value:
                    break
                argv.extend(cls._as_argv(param, not bool(value) if negated else value))
                break
        return argv

    def invoke(self, ctx):
        try:
            return super().invoke(ctx)
        except CommandError as e:
            # Honor the --traceback flag
            if ctx.traceback:  # NOCOV
                raise
            styled_message = click.style(
                f"{e.__class__.__name__}: {e}", fg="red", bold=True
            )
            click.echo(styled_message, err=True)
            ctx.exit(1)

    def run_from_argv(self, argv):
        """
        Called when run from the command line.
        """
        prog_name = f"{os.path.basename(argv[0])} {argv[1]}"
        try:
            # We won't get an exception here in standalone_mode=False
            exit_code = self.main(
                args=argv[2:], prog_name=prog_name, standalone_mode=False
            )
            if exit_code:
                sys.exit(exit_code)
        except click.ClickException as e:
            if getattr(e, "ctx", False) and getattr(e.ctx, "traceback", False):  # NOCOV
                raise
            e.show()
            sys.exit(e.exit_code)
        except click.Abort:
            # Mirrors click's own standalone_mode handling of Abort (e.g.
            # Ctrl-C, or a command explicitly raising it) - a clean exit
            # instead of an unhandled traceback.
            click.echo("Aborted!", file=sys.stderr)
            sys.exit(1)

    def create_parser(self, progname, subcommand):
        """
        Called when run through `call_command`.
        """
        return ArgumentParserAdapter()

    def print_help(self, prog_name, subcommand):
        prog_name = f"{prog_name} {subcommand}"
        self.main(["--help"], prog_name=prog_name, standalone_mode=False)

    def map_names(self):
        for param in self.params:
            for opt in param.opts:
                yield opt.lstrip("--").replace("-", "_"), param.name

    def execute(self, *args, **kwargs):
        """
        Called when run through `call_command`. `args` are passed through,
        while `kwargs` is the __dict__ of the return value of
        `self.create_parser('', name)` updated with the kwargs passed to
        `call_command`.
        """
        # Remove internal Django command handling machinery
        kwargs.pop("skip_checks", None)
        kwargs.pop("args", None)
        if kwargs.pop("force_color", False):
            color_param = next(
                (param for param in self.params if param.name == "color"), None
            )
            if color_param is not None:
                # Route through click's --color option so its callback runs.
                kwargs.setdefault("color", True)
        # `stdout`/`stderr` are Django's stealth options for capturing a
        # command's output (e.g. in tests) - they aren't real click
        # options, so redirect click's output to them here instead of
        # forwarding them on as unexpected keyword arguments.
        stdout = kwargs.pop("stdout", None)
        stderr = kwargs.pop("stderr", None)
        parent_ctx = click.get_current_context(silent=True)
        positional = [str(arg) for arg in args]
        argv = [*self._keyword_argv(self.params, kwargs), *positional]
        if isinstance(self, click.Group):
            command = next(
                (self.commands[arg] for arg in positional if arg in self.commands),
                None,
            )
            if command is not None:
                argv.extend(self._keyword_argv(command.params, kwargs))
        if kwargs:
            raise TypeError(
                "Unknown option(s): %s" % ", ".join(sorted(kwargs))
            )
        with self.make_context("", argv, parent=parent_ctx) as ctx:
            # Invoke the command
            with contextlib.ExitStack() as stack:
                if stdout is not None:
                    stack.enter_context(contextlib.redirect_stdout(stdout))
                if stderr is not None:
                    stack.enter_context(contextlib.redirect_stderr(stderr))
                self.invoke(ctx)

    def __call__(self, *args, **kwargs):
        """
        When invoked, normal click commands act as entry points for command
        line execution. When using Django, commands get invoked either through
        the `execute_from_command_line` or `call_command` utilities.

        Calling a command directly can thus be just a shortcut for calling its
        `execute` method.
        """
        return self.execute(*args, **kwargs)


class CommandAdapter(DjangoCommandMixin, click.Command):
    pass


class GroupAdapter(DjangoCommandMixin, click.Group):
    pass


def register_on_context(ctx, param, value):
    setattr(ctx, param.name, value)
    return value


def suppress_colors(ctx, param, value):
    # Only set the value if a flag was provided, otherwise we would override
    # the default set by the parent context if one was available.
    if value is not None:
        ctx.color = value
    return value


class BaseRegistrator:
    common_options = [
        click.option(
            "-v",
            "--verbosity",
            expose_value=False,
            default="1",
            callback=register_on_context,
            type=click.IntRange(min=0, max=3),
            help=(
                "Verbosity level; 0=minimal output, 1=normal "
                "output, "
                "2=verbose output, 3=very verbose output."
            ),
        ),
        click.option(
            "--settings",
            metavar="SETTINGS",
            expose_value=False,
            help=(
                "The Python path to a settings module, e.g. "
                '"myproject.settings.main". If this is not provided, the '
                "DJANGO_SETTINGS_MODULE environment variable will be used."
            ),
        ),
        click.option(
            "--pythonpath",
            metavar="PYTHONPATH",
            expose_value=False,
            help=(
                "A directory to add to the Python path, e.g. "
                '"/home/djangoprojects/myproject".'
            ),
        ),
        click.option(
            "--traceback/--no-traceback",
            is_flag=True,
            default=False,
            expose_value=False,
            callback=register_on_context,
            help="Raise on CommandError exceptions.",
        ),
        click.option(
            "--color/--no-color",
            default=None,
            expose_value=False,
            callback=suppress_colors,
            help=(
                "Enable or disable output colorization. Default is to "
                "autodetect the best behavior."
            ),
        ),
    ]

    def __init__(self, **kwargs):
        self.kwargs = kwargs
        self.version = self.kwargs.pop("version", get_version())

        context_settings = kwargs.setdefault("context_settings", {})
        context_settings["help_option_names"] = ["-h", "--help"]

    def get_params(self, name):
        def show_help(ctx, param, value):
            if value and not ctx.resilient_parsing:
                click.echo(ctx.get_help(), color=ctx.color)
                ctx.exit()

        return [
            click.version_option(version=self.version, message="%(version)s"),
            click.option(
                "-h",
                "--help",
                is_flag=True,
                is_eager=True,
                expose_value=False,
                callback=show_help,
                help="Show this message and exit.",
            ),
        ] + self.common_options

    def __call__(self, func):
        module = sys.modules[func.__module__]

        # Get the command name as Django expects it
        self.name = func.__module__.rsplit(".", 1)[-1]

        # Build the click command
        decorators = [
            click.command(name=self.name, cls=self.cls, **self.kwargs),
        ] + self.get_params(self.name)

        for decorator in reversed(decorators):
            func = decorator(func)

        # Django expects the command to be callable (it instantiates the class
        # pointed at by the `Command` module-level property)...
        # ...let's make it happy.
        module.Command = lambda: func

        return func


def pass_verbosity(f):
    """
    Marks a callback as wanting to receive the verbosity as a keyword argument.
    """

    def new_func(*args, **kwargs):
        kwargs["verbosity"] = click.get_current_context().verbosity
        return f(*args, **kwargs)

    return update_wrapper(new_func, f)


class CommandRegistrator(BaseRegistrator):
    cls = CommandAdapter


class GroupRegistrator(BaseRegistrator):
    cls = GroupAdapter
