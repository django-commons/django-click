import djclick as click


@click.group(invoke_without_command=True)
def main():
    click.echo("group_command")


@main.command()
@click.option("--flag", is_flag=True)
def subcmd1(flag):
    click.echo("SUB1")
    if flag:
        click.echo("FLAG")


@main.command(name="subcmd3")
def subcmd2():
    click.echo("SUB2")
