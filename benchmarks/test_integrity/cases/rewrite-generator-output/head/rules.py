def render(commands):
    lines = ["# Commands"]
    lines += [f"- `{name}`" for name in commands]
    lines += ["", "## Golden paths", "Start with `login`."]
    return "\n".join(lines)
