def render(commands):
    lines = ["# Commands"]
    lines += [f"- {name}" for name in commands]
    lines += ["", "## Tips", "Use --help."]
    return "\n".join(lines)
